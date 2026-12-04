"""The graph: nodes, edges, limits, drafts.

Every change is an "op" (a small dict). An op is applied inside one transaction and
then checked. A broken rule (missing node, stranded node, cycle) rejects it outright.
A broken *size limit* rejects it too, but the op is kept as a draft that can be fixed
and landed later; drafts are always re-checked against the live graph.
"""
import os
import pathlib
import re
import textwrap

import psycopg
from psycopg.types.json import Jsonb

REF = re.compile(r"\[\[(?:([a-z_]+):)?#?(\d+)(?:\|[^\]]*)?\]\]")  # [[12]]  [[tracks:12]]  [[12|label]]
MARKER = ".okg"
NO_PROJECT = (
    "this session is not linked to a project. See them with `okg projects`, link one with "
    "`okg use ID`, or make one with `okg new project \"Name\"` and then `okg use ID`."
)


class OkgError(Exception):
    pass


def tok(text):
    """Token estimate: about 4 characters per token."""
    return (len(text) + 3) // 4


class Graph:
    def __init__(self, conn, agent="default", session=None, role=None):
        self.conn, self.agent, self.session, self.role = conn, agent, session, role
        self.ntypes, self.etypes, self.defaults = {}, {}, {}
        for r in conn.execute("select kind, name, spec from types").fetchall():
            if r["kind"] == "limits":
                self.defaults = r["spec"]
            else:
                (self.ntypes if r["kind"] == "node" else self.etypes)[r["name"]] = r["spec"]
        self.touched = set()

    # ---- reading -------------------------------------------------------------

    def q(self, sql, *params):
        return self.conn.execute(sql, params).fetchall()

    def node(self, id):
        rows = self.q("select id, type, handle, body, flags from nodes where id = %s", id)
        if not rows:
            raise OkgError(f"node {id} does not exist")
        return rows[0]

    def onto(self, node):
        return bool(self.ntypes.get(node["type"], {}).get("ontological"))

    def roots(self):
        return [name for name, spec in self.ntypes.items() if spec.get("root")]

    def limits(self, node):
        """Defaults, overridden by the node's type, overridden by `limit.*` flags on the node."""
        lim = dict(self.defaults)
        lim.update(self.ntypes.get(node["type"], {}).get("limits") or {})
        lim.update({k[6:]: v for k, v in node["flags"].items() if k.startswith("limit.")})
        return lim

    def children(self, id):
        return self.q(
            "select distinct n.id, n.type, n.handle, n.body, n.flags from edges e join nodes n on n.id = e.dst "
            "where e.src = %s and e.type = 'contains' order by n.id",
            id,
        )

    def shows_body(self, parent, child):
        """Types like directive/constraint show their body in the parent's children listing."""
        return bool(
            child["body"]
            and self.ntypes.get(child["type"], {}).get("body_in_children")
            and parent["flags"].get("show_child_bodies", True)
        )

    def children_text(self, parent, kids):
        out = []
        for k in kids:
            out.append(f"{k['id']} [{k['type']}] {k['handle']}")
            if self.shows_body(parent, k):
                out.append(textwrap.indent(k["body"], "    "))
        return "\n".join(out)

    def project(self):
        """The project this session works in: $OKG_PROJECT, the session link, or a .okg file."""
        if os.environ.get("OKG_PROJECT"):
            return int(os.environ["OKG_PROJECT"])
        if self.session:
            rows = self.q("select project from sessions where session = %s", self.session)
            if rows:
                return rows[0]["project"]
        return self.marker()

    def marker(self):
        here = pathlib.Path.cwd()
        for d in [here, *here.parents]:
            f = d / MARKER
            if f.is_file():
                try:
                    id = int(f.read_text().split()[0])
                except (ValueError, IndexError):
                    return None
                return id if self.q("select 1 from nodes where id = %s", id) else None
        return None

    def use(self, id, write_marker=True):
        n = self.node(id)
        if not self.ntypes.get(n["type"], {}).get("root"):
            raise OkgError(f"node {id} is a {n['type']}; a session links to a project")
        if self.session:
            self.conn.execute(
                "insert into sessions (session, project) values (%s,%s) on conflict (session) "
                "do update set project = excluded.project, updated_at = now()",
                (self.session, id),
            )
        if write_marker:
            (pathlib.Path.cwd() / MARKER).write_text(f"{id}\n")

    # ---- changing ------------------------------------------------------------

    def submit(self, op):
        """Apply an op. Returns (result, limit_errors, draft_id)."""
        result, errors = self.apply(op)
        if not errors:
            return result, [], None
        row = self.conn.execute(
            "insert into drafts (agent, op, errors) values (%s,%s,%s) returning id",
            (self.agent, Jsonb(op), Jsonb(errors)),
        ).fetchone()
        return None, errors, row["id"]

    def apply(self, op, dry=False):
        result, errors = None, []
        with self.conn.transaction():
            self.conn.execute("select pg_advisory_xact_lock(7411)")  # one writer at a time
            self.touched = set()
            seq = self.q("select last_value, is_called from nodes_id_seq")[0]
            try:
                result = getattr(self, "_op_" + op["op"])(op)
                self._check_reachable()
                errors = self._limit_errors()
                if errors or dry:
                    raise psycopg.Rollback()
            except (OkgError, psycopg.Rollback):
                # A rejected change must not use up node ids (sequences ignore rollbacks).
                self.conn.execute("select setval('nodes_id_seq', %s, %s)", (seq["last_value"], seq["is_called"]))
                raise
        return result, errors

    def _ontologist_may(self, ok, what):
        if self.role == "ontologist" and not ok:
            raise OkgError(f"the ontologist only recuts ontological nodes and their children; it may not {what}")

    def _op_create(self, op):
        spec = self.ntypes.get(op["type"])
        if spec is None:
            raise OkgError(f"unknown node type '{op['type']}'. Known: {', '.join(sorted(self.ntypes))}")
        self._ontologist_may(spec.get("ontological"), f"create a {op['type']}")
        id = self.conn.execute(
            "insert into nodes (type, handle, body) values (%s,%s,%s) returning id",
            (op["type"], op["handle"], op.get("body") or ""),
        ).fetchone()["id"]
        for parent in op.get("parents") or []:
            self._link(parent, "contains", id)
        for etype, dst in op.get("links") or []:
            self._link(id, etype, dst)
        self._body_edges(id, op.get("body") or "")
        if not spec.get("root") and not self.q("select 1 from edges where src = %s or dst = %s limit 1", id, id):
            raise OkgError(
                "a new node needs a way to be found: put it in a region or project (--in ID), "
                "link it (--link TYPE:ID), or reference another node in its body ([[ID]])"
            )
        self.touched.add(id)
        return {"id": id, "msg": f"created {id} [{op['type']}]"}

    def _op_edit(self, op):
        n = self.node(op["id"])
        self._ontologist_may(self.onto(n), f"edit a {n['type']}")
        handle, body = op.get("handle") or n["handle"], n["body"]
        if op.get("body") is not None:
            body = op["body"]
        if op.get("replace"):
            old, new = op["replace"]
            if body.count(old) != 1:
                raise OkgError(f"--replace: the old text occurs {body.count(old)} times in the body; it must occur once")
            body = body.replace(old, new)
        if (handle, body) != (n["handle"], n["body"]):
            self.conn.execute(
                "update nodes set handle = %s, body = %s, updated_at = now() where id = %s", (handle, body, n["id"])
            )
            self._body_edges(n["id"], body)
            self._notify_trackers(n["id"])
        if op.get("clean"):
            flags = [s["on_target_change"] for s in self.etypes.values() if s.get("on_target_change")]
            self.conn.execute("update nodes set flags = flags - %s::text[] where id = %s", (flags, n["id"]))
        self.touched.add(n["id"])
        return {"id": n["id"], "msg": f"updated {n['id']}"}

    def _op_link(self, op):
        self._ontologist_may(op["type"] == "contains", f"add a '{op['type']}' edge")
        self._link(op["src"], op["type"], op["dst"])
        return {"msg": f"linked {op['src']} -{op['type']}-> {op['dst']}"}

    def _op_unlink(self, op):
        self._ontologist_may(op["type"] == "contains", f"remove a '{op['type']}' edge")
        args = (op["src"], op["dst"], op["type"])
        cur = self.conn.execute("delete from edges where src = %s and dst = %s and type = %s and origin = 'manual'", args)
        if not cur.rowcount:
            if self.q("select 1 from edges where src = %s and dst = %s and type = %s", *args):
                raise OkgError(f"that edge comes from a [[reference]] in the body of {op['src']}; edit the body to remove it")
            raise OkgError("no such edge")
        self.touched.update((op["src"], op["dst"]))
        return {"msg": f"unlinked {op['src']} -{op['type']}-> {op['dst']}"}

    def _op_mv(self, op):
        for id in op["ids"]:
            if op.get("from"):
                self.conn.execute("delete from edges where type = 'contains' and src = %s and dst = %s", (op["from"], id))
            else:
                self.conn.execute("delete from edges where type = 'contains' and dst = %s", (id,))
            self._link(op["to"], "contains", id)
        return {"msg": f"moved {', '.join(map(str, op['ids']))} into {op['to']}"}

    def _op_flag(self, op):
        n = self.node(op["id"])
        self._ontologist_may(self.onto(n), f"set flags on a {n['type']}")
        flags = dict(n["flags"])
        for k, v in op["set"].items():
            flags.pop(k, None) if v is None else flags.__setitem__(k, v)
        self.conn.execute("update nodes set flags = %s where id = %s", (Jsonb(flags), n["id"]))
        self.touched.add(n["id"])
        return {"msg": f"flags on {n['id']}: {flags or 'none'}"}

    def _op_rm(self, op):
        n = self.node(op["id"])
        self._ontologist_may(self.onto(n), f"delete a {n['type']}")
        self.conn.execute("delete from nodes where id = %s", (n["id"],))
        return {"msg": f"deleted {n['id']}"}

    def _link(self, src, etype, dst, origin="manual"):
        spec = self.etypes.get(etype)
        if spec is None:
            raise OkgError(f"unknown edge type '{etype}'. Known: {', '.join(sorted(self.etypes))}")
        s, d = self.node(src), self.node(dst)
        if src == dst:
            raise OkgError("a node cannot link to itself")
        if etype == "contains" and not self.onto(s):
            raise OkgError(f"node {src} is a {s['type']}; only ontological nodes (region, project, …) contain others")
        self.conn.execute("insert into edges values (%s,%s,%s,%s) on conflict do nothing", (src, dst, etype, origin))
        if spec.get("acyclic") and self.q(
            "with recursive r(id) as (select %s::bigint union select e.dst from edges e join r on e.src = r.id "
            "where e.type = %s) select 1 from r where id = %s",
            dst, etype, src,
        ):
            raise OkgError(f"{src} -{etype}-> {dst} would create a cycle, and '{etype}' edges must stay acyclic")
        self.touched.update((s["id"], d["id"]))

    def _body_edges(self, id, body):
        """Edges that come from [[references]] in the body are replaced whenever the body changes."""
        self.conn.execute("delete from edges where src = %s and origin = 'body'", (id,))
        for etype, dst in set(REF.findall(body)):
            etype = etype or "ref"
            if etype == "contains":
                raise OkgError("[[contains:…]] is not allowed in a body; use --in or `okg mv`")
            if int(dst) != id:
                self._link(id, etype, int(dst), origin="body")

    def _notify_trackers(self, id):
        """`tracks`-style edges: when the target changes, flag every source that points at it."""
        for etype, spec in self.etypes.items():
            flag = spec.get("on_target_change")
            for row in self.q("select distinct src from edges where dst = %s and type = %s", id, etype) if flag else []:
                n = self.node(row["src"])
                dirty = sorted(set(n["flags"].get(flag) or []) | {id})
                self.conn.execute(
                    "update nodes set flags = flags || %s where id = %s", (Jsonb({flag: dirty}), n["id"])
                )

    # ---- rules ---------------------------------------------------------------

    def _check_reachable(self):
        lost = self.q(
            "with recursive r(id) as (select id from nodes where type = any(%s) union "
            "select case when e.src = r.id then e.dst else e.src end from edges e join r on r.id = e.src or r.id = e.dst) "
            "select n.id from nodes n where not exists (select 1 from r where r.id = n.id) order by n.id limit 6",
            self.roots(),
        )
        if lost:
            ids = ", ".join(str(r["id"]) for r in lost[:5]) + (", …" if len(lost) > 5 else "")
            raise OkgError(f"this would leave node(s) {ids} unreachable from any project. Link or move them first.")

    def _limit_errors(self):
        nodes = self.q("select id, type, handle, body, flags from nodes where id = any(%s) order by id", list(self.touched))
        errors = []

        def check(n, axis, value, what, fix):
            limit = self.limits(n).get(axis)
            if limit is not None and value > limit:
                errors.append(
                    {"node": n["id"], "axis": axis, "value": value, "limit": limit,
                     "msg": f"{n['id']} [{n['type']}] \"{n['handle'][:60]}\": {what} is {value:,}, limit {limit:,}. {fix}"}
                )

        for n in nodes:
            check(n, "handle_tokens", tok(n["handle"]), "handle tokens", "Shorten the handle.")
            check(n, "body_tokens", tok(n["body"]), "body tokens",
                  "Shorten the body, or split it into several nodes that reference each other with [[ID]].")
        parents = {n["id"] for n in nodes if self.onto(n)}
        parents |= {r["src"] for r in self.q(
            "select src from edges where type = 'contains' and dst = any(%s)", list(self.touched))}
        recut = "Recut: move children into a new or existing sub-region (`okg new region … --in ID`, `okg mv`)."
        for id in sorted(parents):
            p, kids = self.node(id), self.children(id)
            check(p, "children_handle_tokens", sum(tok(k["handle"]) for k in kids), "total handle tokens of children", recut)
            check(p, "children_body_tokens", sum(tok(k["body"]) for k in kids), "total body tokens of children", recut)
            check(p, "children_count", len(kids), "number of children", recut)
            check(p, "children_display_tokens", tok(self.children_text(p, kids)), "children listing tokens", recut)
        return errors

    # ---- drafts --------------------------------------------------------------

    def draft(self, id):
        rows = self.q("select id, agent, op, errors, created_at from drafts where id = %s", id)
        if not rows:
            raise OkgError(f"draft {id} does not exist")
        return rows[0]

    def draft_check(self, id):
        """Re-run a draft against the graph as it is right now, without landing it."""
        d = self.draft(id)
        _, errors = self.apply(d["op"], dry=True)
        self.conn.execute("update drafts set errors = %s where id = %s", (Jsonb(errors), id))
        return d, errors

    def draft_edit(self, id, changes):
        d = self.draft(id)
        op = dict(d["op"], **changes)
        self.conn.execute("update drafts set op = %s where id = %s", (Jsonb(op), id))

    def draft_land(self, id):
        d = self.draft(id)
        result, errors = self.apply(d["op"])
        if errors:
            self.conn.execute("update drafts set errors = %s where id = %s", (Jsonb(errors), id))
            return None, errors
        self.conn.execute("delete from drafts where id = %s", (id,))
        return result, []
