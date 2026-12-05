"""The graph: nodes, versions, edges, limits, boundaries, drafts.

Every change is an "op" (a small dict). An op is applied inside one transaction and
then checked. A broken rule (missing node, stranded node, cycle, closed boundary)
rejects it outright. A broken *size limit* rejects it too, but the op is kept as a
draft that can be fixed and landed later; drafts are re-checked against the live graph.

Every change to a node writes a new version (id:version) with a timestamp and the
agent that made it. Nothing in `history` is ever overwritten.
"""
import hashlib
import json
import os
import pathlib
import re
import textwrap

from .db import Abort, chunks, ins, now

# [[12]]  [[tracks:12]]  [[12:3]] (pinned to version 3)  [[12|label]]
REF = re.compile(r"\[\[(?:([a-z_]+):)?#?(\d+)(?::\d+)?(?:\|[^\]]*)?\]\]")
MARKER = ".okg"
NO_PROJECT = (
    "this session is not linked to a project. See them with `okg projects`, link one with "
    "`okg use ID`, or make one with `okg new project \"Name\"` and then `okg use ID`."
)


class OkgError(Exception):
    pass


def text_hash(text):
    return hashlib.sha1(text.encode()).hexdigest()[:16]


def split_report(text, cap):
    """Cut a long report into pieces of at most `cap` characters, at headings where possible."""
    sections, cur = [], []
    for line in text.split("\n"):
        if line.startswith("#") and cur:
            sections.append("\n".join(cur))
            cur = []
        cur.append(line)
    sections.append("\n".join(cur))
    pieces, buf = [], ""
    for s in sections:
        while len(s) > cap:  # one section too long: cut at a line break
            cut = s.rfind("\n", 0, cap)
            cut = cut if cut > 0 else cap
            if buf:
                pieces.append(buf)
                buf = ""
            pieces.append(s[:cut])
            s = s[cut:].lstrip("\n")
        if buf and len(buf) + len(s) + 1 > cap:
            pieces.append(buf)
            buf = ""
        buf = f"{buf}\n{s}" if buf else s
    if buf.strip():
        pieces.append(buf)
    return pieces


class Graph:
    def __init__(self, store, agent="default", session=None, role=None):
        self.s, self.agent, self.session, self.role = store, agent, session, role
        self.q = store.q
        self.ntypes, self.etypes, self.defaults = {}, {}, {}
        for r in self.q("select kind, name, spec from types"):
            spec = json.loads(r["spec"])
            if r["kind"] == "limits":
                self.defaults = spec
            else:
                (self.ntypes if r["kind"] == "node" else self.etypes)[r["name"]] = spec
        self.touched, self.loosened, self.exclusive_needed = set(), set(), False
        self._hidden = None

    # ---- reading -------------------------------------------------------------

    @staticmethod
    def _parse(rows):
        for r in rows:
            r["flags"] = json.loads(r["flags"])
        return rows

    def nodes(self, ids):
        out = []
        for part in chunks(ids):
            out += self._parse(self.q(f"select id, version, type, handle, body, flags from nodes where id in {ins(part)}", *part))
        return sorted(out, key=lambda n: n["id"])

    def node(self, id):
        rows = self.nodes([id])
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
        return self._parse(self.q(
            "select distinct n.id, n.version, n.type, n.handle, n.body, n.flags from edges e join nodes n "
            "on n.id = e.dst where e.src = ? and e.type = 'contains' order by n.id", id))

    def walk(self, start, down=True, etype="contains"):
        """Every node reached from `start` along `etype` edges (down = src to dst). Includes the start."""
        seen, frontier = set(start), list(start)
        a, b = ("src", "dst") if down else ("dst", "src")
        while frontier:
            nxt = set()
            for part in chunks(frontier):
                nxt |= {r[b] for r in self.q(f"select {b} from edges where type = ? and {a} in {ins(part)}", etype, *part)}
            frontier = list(nxt - seen)
            seen |= nxt
        return seen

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

    def inherited_rules(self, id):
        """Directives, constraints and the like set on any region or project above this node."""
        above = self.walk([id], down=False) - {id}
        kinds = [t for t, spec in self.ntypes.items() if spec.get("shown_to_descendants")]
        if not above or not kinds:
            return []
        rows = []
        for part in chunks(above):
            rows += self.q(
                f"select distinct e.src parent, e.dst id from edges e join nodes n on n.id = e.dst "
                f"where e.type = 'contains' and n.type in {ins(kinds)} and e.src in {ins(part)}", *kinds, *part)
        parents = {n["id"]: n for n in self.nodes({r["parent"] for r in rows})}
        rules = {n["id"]: n for n in self.nodes({r["id"] for r in rows})}
        return [(parents[r["parent"]], rules[r["id"]]) for r in sorted(rows, key=lambda r: (r["parent"], r["id"]))]

    def dirty(self, id=None):
        """Tracking edges whose target has a newer version than the source last caught up with."""
        kinds = [t for t, spec in self.etypes.items() if spec.get("on_target_change")]
        sql = (f"select e.src, e.dst, e.type, e.synced, n.version from edges e join nodes n on n.id = e.dst "
               f"where e.type in {ins(kinds)} and n.version > coalesce(e.synced, 0)")
        rows = self.q(sql + (" and e.src = ?" if id else "") + " order by e.src, e.dst", *kinds, *([id] if id else []))
        return [dict(r, flag=self.etypes[r["type"]]["on_target_change"]) for r in rows]

    def hidden(self):
        """Nodes this session may not see: the insides of projects that are closed to
        the outside (egress_open = false), unless the session works inside them."""
        if self._hidden is None:
            self._hidden, mine = set(), self.project()
            for p in self._closed("egress_open"):
                inside = self.walk([p["id"]])
                if mine is not None and mine not in inside:
                    self._hidden |= inside
        return self._hidden

    def _closed(self, flag):
        roots = self.roots()
        rows = self._parse(self.q(f"select id, handle, flags from nodes where type in {ins(roots)}", *roots))
        return [r for r in rows if r["flags"].get(flag) is False]

    def project(self):
        """The project this session works in: $OKG_PROJECT, the session link, or a .okg file."""
        if os.environ.get("OKG_PROJECT"):
            return int(os.environ["OKG_PROJECT"])
        if self.session:
            rows = self.q("select project from sessions where session = ?", self.session)
            if rows and self.q("select 1 from nodes where id = ?", rows[0]["project"]):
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
                return id if self.q("select 1 from nodes where id = ?", id) else None
        return None

    def use(self, id, write_marker=True):
        n = self.node(id)
        if not self.ntypes.get(n["type"], {}).get("root"):
            raise OkgError(f"node {id} is a {n['type']}; a session links to a project")
        if self.session:
            self.q("insert into sessions values (?,?,?) on conflict (session) do update "
                   "set project = excluded.project, at = excluded.at", self.session, id, now())
        if write_marker:
            (pathlib.Path.cwd() / MARKER).write_text(f"{id}\n")

    # ---- changing ------------------------------------------------------------

    def submit(self, op):
        """Apply an op. Returns (result, limit_errors, draft_id)."""
        result, errors = self.apply(op)
        if not errors:
            return result, [], None
        with self.s.tx():
            self.s.lock(everything=True)
            id = (self.q("select max(id) m from drafts")[0]["m"] or 0) + 1
            self.q("insert into drafts values (?,?,?,?,?)", id, self.agent, json.dumps(op), json.dumps(errors), now())
        return None, errors, id

    def apply(self, op, dry=False):
        exclusive = False
        while True:
            result, errors, retry = None, [], False
            try:
                with self.s.tx():
                    self.s.lock(everything=exclusive)
                    self.touched, self.loosened, self.exclusive_needed = set(), set(), False
                    result = getattr(self, "_op_" + op["op"])(op)
                    if self.exclusive_needed and self.s.pg and not exclusive:
                        retry = True
                        raise Abort()
                    self._check_reachable()
                    self._check_boundaries()
                    errors = self._limit_errors()
                    if errors or dry:
                        raise Abort()
            except Abort:
                pass
            except self.s.conflicts:  # two writers collided (Postgres): go again, alone
                if exclusive:
                    raise
                retry = True
            if not retry:
                return result, errors
            exclusive = True

    def _ontologist_may(self, ok, what):
        if self.role == "ontologist" and not ok:
            raise OkgError(f"the ontologist only recuts ontological nodes and their children; it may not {what}")

    def _insert(self, type, handle, body, id=None):
        spec = self.ntypes.get(type)
        if spec is None:
            raise OkgError(f"unknown node type '{type}'. Known: {', '.join(sorted(self.ntypes))}")
        self._ontologist_may(spec.get("ontological"), f"create a {type}")
        id = id or self.s.new_node_id()
        row = (id, 1, type, handle, body, "{}")
        self.q("insert into nodes values (?,?,?,?,?,?,?,?)", *row, now(), self.agent)
        self.q("insert into history values (?,?,?,?,?,?,0,?,?)", *row, now(), self.agent)
        self.touched.add(id)
        return id

    def _wire(self, id, type, body, parents=(), links=()):
        for parent in parents:
            self._link(parent, "contains", id)
        for etype, dst in links:
            self._link(id, etype, dst)
        self._body_edges(id, body)
        if not self.ntypes[type].get("root") and not self.q("select 1 from edges where src = ? or dst = ? limit 1", id, id):
            raise OkgError(
                f"node {id} needs a way to be found: put it in a region or project (--in ID), "
                "link it (--link TYPE:ID), or reference another node in its body ([[ID]])"
            )

    def _create(self, type, handle, body="", parents=(), links=()):
        id = self._insert(type, handle, body)
        self._wire(id, type, body, parents, links)
        return id

    def _op_batch(self, op):
        """Create several nodes at once. They may cite each other before they exist, as [[@name]]."""
        items, ids, last = op["items"], {}, None
        for item in items:  # give every node its id first, so references between them resolve
            last = self.s.new_node_id() if self.s.pg or last is None else last + 1
            item["id"] = last
            ids[item.get("name") or f"#{last}"] = last

        def resolve(text):
            def sub(m):
                if m.group(2) not in ids:
                    raise OkgError(f"[[@{m.group(2)}]] does not match the name of any node in this batch")
                return f"[[{m.group(1) or ''}{ids[m.group(2)]}"
            return re.sub(r"\[\[([a-z_]+:)?@([\w-]+)", sub, text or "")

        for item in items:
            item["body"] = resolve(item.get("body"))
            self._insert(item["type"], item["handle"], item["body"], id=item["id"])
        for item in items:
            parents = [ids[p[1:]] if isinstance(p, str) and p.startswith("@") else int(p) for p in item.get("in") or []]
            self._wire(item["id"], item["type"], item["body"], parents)
        made = ", ".join(f"{name}={id}" if not name.startswith("#") else str(id) for name, id in ids.items())
        return {"ids": list(ids.values()), "msg": f"created {len(items)} node(s): {made}"}

    def _save(self, n, deleted=False):
        """Write the next version of a node."""
        self.s.lock([n["id"]])
        version = self.q("select max(version) m from history where id = ?", n["id"])[0]["m"] + 1
        row = (n["type"], n["handle"], n["body"], json.dumps(n["flags"]))
        self.q("insert into history values (?,?,?,?,?,?,?,?,?)", n["id"], version, *row, int(deleted), now(), self.agent)
        if deleted:
            self.q("delete from nodes where id = ?", n["id"])
        else:
            self.q("update nodes set version = ?, type = ?, handle = ?, body = ?, flags = ?, at = ?, agent = ? where id = ?",
                   version, *row, now(), self.agent, n["id"])
        self.touched.add(n["id"])
        return version

    def _op_create(self, op):
        id = self._create(op["type"], op["handle"], op.get("body") or "", op.get("parents") or [], op.get("links") or [])
        return {"id": id, "msg": f"created {id} [{op['type']}]"}

    def _op_report(self, op):
        cap = dict(self.defaults, **(self.ntypes["report"].get("limits") or {})).get("body_chars")
        body, handle, parents = op.get("body") or "", op["handle"], op.get("parents") or []
        if not cap or len(body) <= cap:
            id = self._create("report", handle, body, parents)
            return {"id": id, "msg": f"report stored as node {id}"}
        # Too long for one node: store it as one report node that lists its parts.
        pieces = split_report(body, cap)
        main = self._create("report", handle, "", parents)
        lines = [f"This report is stored in {len(pieces)} parts:"]
        for i, piece in enumerate(pieces, 1):
            title = (piece.strip().split("\n")[0].strip("# ").strip() or "untitled")[:100]
            part = self._create("report", f"{handle[:140]} (part {i} of {len(pieces)}): {title}", piece, links=[["ref", main]])
            lines.append(f"- [[{part}]] {title}")
        n = self.node(main)
        n["body"] = "\n".join(lines)
        self._save(n)
        self._body_edges(main, n["body"])
        return {"id": main, "msg": f"report stored as node {main}, in {len(pieces)} parts"}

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
        version = n["version"]
        for part, new in (("handle", handle), ("body", body)):
            # Two agents working on the same node: you may only change what you have read as it is now.
            if new != n[part] and not op.get("force"):
                seen = self.q("select hash from views where agent = ? and node = ? and part = ?", self.agent, n["id"], part)
                if n[part] and (not seen or seen[0]["hash"] != text_hash(n[part])):
                    raise OkgError(f"the {part} of node {n['id']} has changed since you last read it, or you never read it. "
                                   f"Run `okg show {n['id']}` and then edit again. (--force skips this check.)")
        if (handle, body) != (n["handle"], n["body"]):
            n["handle"], n["body"] = handle, body
            version = self._save(n)
            self._body_edges(n["id"], body)
        if op.get("clean"):  # "I have caught up with what I track"
            for d in self.dirty(n["id"]):
                self.q("update edges set synced = ? where src = ? and dst = ? and type = ?", d["version"], d["src"], d["dst"], d["type"])
        self.touched.add(n["id"])
        return {"id": n["id"], "msg": f"updated {n['id']} (now version {version})"}

    def _op_link(self, op):
        self._ontologist_may(op["type"] == "contains", f"add a '{op['type']}' edge")
        self._link(op["src"], op["type"], op["dst"])
        return {"msg": f"linked {op['src']} -{op['type']}-> {op['dst']}"}

    def _op_unlink(self, op):
        self._ontologist_may(op["type"] == "contains", f"remove a '{op['type']}' edge")
        args = (op["src"], op["dst"], op["type"])
        if not self.q("select 1 from edges where src = ? and dst = ? and type = ? and origin = 'manual'", *args):
            if self.q("select 1 from edges where src = ? and dst = ? and type = ?", *args):
                raise OkgError(f"that edge comes from a [[reference]] in the body of {op['src']}; edit the body to remove it")
            raise OkgError("no such edge")
        self._unlink(*args)
        return {"msg": f"unlinked {op['src']} -{op['type']}-> {op['dst']}"}

    def _op_mv(self, op):
        """Add nodes to a region/project. With `from`, also take them out of that one."""
        for id in op["ids"]:
            self._link(op["to"], "contains", id)
            if op.get("from"):
                self._unlink(op["from"], id, "contains")
        gone = f" (and out of {op['from']})" if op.get("from") else ""
        return {"msg": f"put {', '.join(map(str, op['ids']))} into {op['to']}{gone}"}

    def _op_recut(self, op):
        """In one step: make a new region inside `parent` and move some of its children into it."""
        new = self._create(op.get("type") or "region", op["handle"], op.get("body") or "", [op["parent"]])
        for id in op["ids"]:
            self._link(new, "contains", id)
            if not op.get("keep"):
                self._unlink(op["parent"], id, "contains")
        return {"id": new, "msg": f"created {new} [{op.get('type') or 'region'}] in {op['parent']} "
                                  f"and moved {len(op['ids'])} node(s) into it"}

    def _op_flag(self, op):
        n = self.node(op["id"])
        self._ontologist_may(self.onto(n), f"set flags on a {n['type']}")
        for k, v in op["set"].items():
            n["flags"].pop(k, None) if v is None else n["flags"].__setitem__(k, v)
        self._save(n)
        return {"msg": f"flags on {n['id']}: {n['flags'] or 'none'}"}

    def _op_rm(self, op):
        n = self.node(op["id"])
        self._ontologist_may(self.onto(n), f"delete a {n['type']}")
        near = self.q("select src, dst from edges where src = ? or dst = ?", n["id"], n["id"])
        self.loosened |= {r["src"] for r in near} | {r["dst"] for r in near}
        self.exclusive_needed = True
        self.q("delete from edges where src = ? or dst = ?", n["id"], n["id"])
        self.q("delete from views where node = ?", n["id"])
        self._save(n, deleted=True)
        return {"msg": f"deleted {n['id']} (its versions stay in history)"}

    def _link(self, src, etype, dst, origin="manual", synced=None):
        spec = self.etypes.get(etype)
        if spec is None:
            raise OkgError(f"unknown edge type '{etype}'. Known: {', '.join(sorted(self.etypes))}")
        s, d = self.node(src), self.node(dst)
        if src == dst:
            raise OkgError("a node cannot link to itself")
        if etype == "contains" and not self.onto(s):
            raise OkgError(f"node {src} is a {s['type']}; only ontological nodes (region, project, …) contain others")
        self.q("insert into edges values (?,?,?,?,?) on conflict do nothing", src, dst, etype, origin, synced or d["version"])
        if spec.get("acyclic"):
            self.exclusive_needed = True
            if src in self.walk([dst], etype=etype):
                raise OkgError(f"{src} -{etype}-> {dst} would create a cycle, and '{etype}' edges must stay acyclic")
        self.touched.update((src, dst))

    def _unlink(self, src, dst, etype, origin="manual"):
        self.q("delete from edges where src = ? and dst = ? and type = ? and origin = ?", src, dst, etype, origin)
        self.loosened.update((src, dst))
        self.exclusive_needed = True
        self.touched.update((src, dst))

    def _body_edges(self, id, body):
        """Edges that come from [[references]] in the body are replaced whenever the body changes."""
        old = {(r["dst"], r["type"]): r["synced"] for r in self.q("select dst, type, synced from edges where src = ? and origin = 'body'", id)}
        new = {(int(dst), etype or "ref") for etype, dst in REF.findall(body) if int(dst) != id}
        for dst, etype in set(old) - new:
            self._unlink(id, dst, etype, origin="body")
        for dst, etype in sorted(new - set(old)):
            if etype == "contains":
                raise OkgError("[[contains:…]] is not allowed in a body; use --in or `okg mv`")
            self._link(id, etype, dst, origin="body")

    # ---- rules ---------------------------------------------------------------

    def _check_reachable(self):
        """Any node that lost an edge must still connect to a project."""
        roots, lost = self.roots(), []
        for n in self.nodes(self.loosened):
            seen, frontier, found = {n["id"]}, [n["id"]], False
            while frontier and not found:
                nxt = set()
                for part in chunks(frontier):
                    if self.q(f"select 1 from nodes where id in {ins(part)} and type in {ins(roots)} limit 1", *part, *roots):
                        found = True
                        break
                    for r in self.q(f"select src, dst from edges where src in {ins(part)} or dst in {ins(part)}", *part, *part):
                        nxt.update((r["src"], r["dst"]))
                frontier = list(nxt - seen)
                seen |= nxt
            if not found:
                lost.append(n["id"])
        if lost:
            raise OkgError(f"this would leave node(s) {', '.join(map(str, lost[:5]))} unreachable from any project. "
                           "Link or move them first.")

    def _check_boundaries(self):
        """ingress_open = false: nothing inside the project may link to (or contain) the outside.
        egress_open = false: nothing outside may link to (or contain) anything inside."""
        closed = {p["id"]: p for p in self._closed("ingress_open") + self._closed("egress_open")}
        for p in closed.values():
            inside = self.walk([p["id"]])
            if not inside & self.touched:
                continue
            for part in chunks(inside):
                for e in self.q(f"select src, dst, type from edges where src in {ins(part)} or dst in {ins(part)}", *part, *part):
                    out_of, into = e["src"] in inside and e["dst"] not in inside, e["dst"] in inside and e["src"] not in inside
                    if out_of and p["flags"].get("ingress_open") is False:
                        raise OkgError(f"project {p['id']} \"{p['handle'][:50]}\" has ingress_open=false: "
                                       f"{e['src']} (inside) may not link to {e['dst']} (outside)")
                    if into and p["flags"].get("egress_open") is False:
                        raise OkgError(f"project {p['id']} \"{p['handle'][:50]}\" has egress_open=false: "
                                       f"{e['src']} (outside) may not link to {e['dst']} (inside)")

    def _limit_errors(self):
        nodes = self.nodes(self.touched)
        parents = {n["id"] for n in nodes if self.onto(n)}
        for part in chunks(self.touched):
            parents |= {r["src"] for r in self.q(f"select src from edges where type = 'contains' and dst in {ins(part)}", *part)}
        self.s.lock(parents)  # from here on, nobody else can change what these parents hold
        errors = []

        def check(n, axis, value, what, fix):
            limit = self.limits(n).get(axis)
            if limit is not None and value > limit:
                errors.append(
                    {"node": n["id"], "axis": axis, "value": value, "limit": limit,
                     "msg": f"{n['id']} [{n['type']}] \"{n['handle'][:60]}\": {what} is {value:,}, limit {limit:,}. {fix}"}
                )

        for n in nodes:
            check(n, "handle_chars", len(n["handle"]), "handle length (characters)", "Shorten the handle.")
            check(n, "body_chars", len(n["body"]), "body length (characters)",
                  "Shorten the body, or split it into several nodes that reference each other with [[ID]].")
        recut = "Recut it: `okg recut ID \"new region handle\" CHILD…` moves children into a new sub-region in one step."
        for p in self.nodes(parents):
            kids = self.children(p["id"])
            check(p, "children_handle_chars", sum(len(k["handle"]) for k in kids), "total handle length of its children", recut)
            check(p, "children_body_chars", sum(len(k["body"]) for k in kids), "total body length of its children", recut)
            check(p, "children_count", len(kids), "number of children", recut)
            check(p, "children_display_chars", len(self.children_text(p, kids)), "length of its children listing", recut)
        return errors

    # ---- drafts --------------------------------------------------------------

    def draft(self, id):
        rows = self.q("select id, agent, op, errors, at from drafts where id = ?", id)
        if not rows:
            raise OkgError(f"draft {id} does not exist")
        return dict(rows[0], op=json.loads(rows[0]["op"]), errors=json.loads(rows[0]["errors"]))

    def draft_check(self, id):
        """Re-run a draft against the graph as it is right now, without landing it."""
        d = self.draft(id)
        _, errors = self.apply(d["op"], dry=True)
        self.q("update drafts set errors = ? where id = ?", json.dumps(errors), id)
        return d, errors

    def draft_edit(self, id, changes):
        self.q("update drafts set op = ? where id = ?", json.dumps(dict(self.draft(id)["op"], **changes)), id)

    def draft_land(self, id):
        result, errors = self.apply(self.draft(id)["op"])
        if errors:
            self.q("update drafts set errors = ? where id = ?", json.dumps(errors), id)
            return None, errors
        self.q("delete from drafts where id = ?", id)
        return result, []
