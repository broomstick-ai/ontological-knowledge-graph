"""Showing nodes to an agent, without ever showing the same thing twice.

Each viewer (an agent id) has a record of which parts of which nodes it has seen:
the handle, each flag, the body (as line ranges), and each cluster of relationships.
A part is shown again only if it changed. `forget` wipes the record, which is what
happens after a context compaction.
"""
import hashlib
import json
import textwrap

from psycopg.types.json import Jsonb

from .graph import NO_PROJECT, OkgError, tok

PARTS = ("handle", "flags", "body", "parents", "children", "links")


def _hash(text):
    return hashlib.sha1(text.encode()).hexdigest()[:16]


class Viewer:
    def __init__(self, graph):
        self.g, self.conn, self.agent = graph, graph.conn, graph.agent

    # ---- the seen-record -----------------------------------------------------

    def _get(self, node, part):
        return self.conn.execute(
            "select hash, spans from views where agent = %s and node = %s and part = %s", (self.agent, node, part)
        ).fetchone()

    def _put(self, node, part, hash, spans=None):
        self.conn.execute(
            "insert into views values (%s,%s,%s,%s,%s) on conflict (agent, node, part) "
            "do update set hash = excluded.hash, spans = excluded.spans",
            (self.agent, node, part, hash, Jsonb(spans)),
        )

    def seen(self, node, part, content):
        """True if this viewer already saw exactly this content; otherwise record it."""
        h, row = _hash(content), self._get(node, part)
        if row and row["hash"] == h:
            return True
        self._put(node, part, h)
        return False

    def forget(self, node=None):
        sql, args = "delete from views where agent = %s", [self.agent]
        if node is not None:
            sql, args = sql + " and node = %s", args + [node]
        return self.conn.execute(sql, args).rowcount

    def unseen_lines(self, n, first=None, last=None):
        """The line ranges of a body, within [first, last], that this viewer has not seen yet."""
        total = n["body"].count("\n") + 1
        a, b = max(first or 1, 1), min(last or total, total)
        h, row = _hash(n["body"]), self._get(n["id"], "body")
        spans = sorted(row["spans"] or []) if row and row["hash"] == h else []
        fresh, cur = [], a
        for s, e in spans:
            if e < cur or s > b:
                continue
            if s > cur:
                fresh.append([cur, s - 1])
            cur = max(cur, e + 1)
        if cur <= b:
            fresh.append([cur, b])
        merged = []
        for s, e in sorted(spans + fresh):
            if merged and s <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        self._put(n["id"], "body", h, merged)
        return fresh, total

    # ---- rendering -----------------------------------------------------------

    def line(self, n):
        """One line for a neighbouring node. Its handle is left out if already seen."""
        handle = "·" if self.seen(n["id"], "handle", n["handle"]) else n["handle"]
        return f"{n['id']} [{n['type']}] {handle}"

    def show(self, id, parts=None, first=None, last=None):
        g, n = self.g, self.g.node(id)
        want = lambda p: not parts or p in parts
        out, skipped = [f"{n['id']} [{n['type']}]"], []

        if want("handle"):
            if self.seen(id, "handle", n["handle"]):
                skipped.append("handle")
            else:
                out.append(f"handle: {n['handle']}")

        if want("flags"):
            fresh = [f"{k}={json.dumps(v)}" for k, v in sorted(n["flags"].items())
                     if not self.seen(id, f"flag:{k}", json.dumps(v))]
            if fresh:
                out.append("flags: " + ", ".join(fresh))

        if want("body") and n["body"]:
            fresh, total = self.unseen_lines(n, first, last)
            lines = n["body"].split("\n")
            if fresh == [[1, total]]:
                out += [f"body ({total} lines, {tok(n['body']):,} tok):", n["body"]]
            elif fresh:
                out.append(f"body (only the lines you have not seen; {total} lines in all):")
                for a, b in fresh:
                    out += [f"-- lines {a}-{b} --", "\n".join(lines[a - 1:b])]
            else:
                skipped.append("body" if not (first or last) else f"body lines {first or 1}-{last or total}")

        clusters = {}
        for r in g.q(
            "select distinct e.type etype, 'out' dir, n.id, n.type, n.handle, n.body, n.flags from edges e "
            "join nodes n on n.id = e.dst where e.src = %s union all "
            "select distinct e.type, 'in', n.id, n.type, n.handle, n.body, n.flags from edges e "
            "join nodes n on n.id = e.src where e.dst = %s order by 1, 2, 3",
            id, id,
        ):
            clusters.setdefault((r["etype"], r["dir"]), []).append(r)
        order = sorted(clusters, key=lambda k: (k != ("contains", "in"), k != ("contains", "out"), k))
        for etype, dir in order:
            kids = clusters[(etype, dir)]
            if (etype, dir) == ("contains", "in"):
                part, label = "parents", "parents"
            elif (etype, dir) == ("contains", "out"):
                part = "children"
                lim = g.limits(n)
                label = (f"children ({len(kids)}; handles {sum(tok(k['handle']) for k in kids):,}"
                         f"/{lim.get('children_handle_tokens') or '∞'} tok; bodies "
                         f"{sum(tok(k['body']) for k in kids):,}/{lim.get('children_body_tokens') or '∞'} tok)")
            else:
                part = "links"
                label = f"→ {etype}" if dir == "out" else f"← {etype}"
            if not want(part):
                continue
            with_bodies = part == "children"
            full = g.children_text(n if with_bodies else {"flags": {"show_child_bodies": False}}, kids)
            if self.seen(id, f"rel:{etype}:{dir}", full):
                skipped.append(label.split(" (")[0])
                continue
            out.append(label + ":")
            for k in kids:
                out.append("  " + self.line(k))
                if with_bodies and g.shows_body(n, k):
                    fresh, total = self.unseen_lines(k)
                    if fresh == [[1, total]]:
                        out.append(textwrap.indent(k["body"], "      "))

        if skipped:
            out.append(f"(already shown to you and unchanged: {', '.join(skipped)}. `okg forget {id}` re-shows)")
        return "\n".join(out)

    def search(self, query, within=None, everything=False, type=None, limit=20):
        g, cte, where, args = self.g, "", "", {"q": query, "like": f"%{query}%", "limit": limit, "type": type}
        out = []
        if not everything:
            root = within or g.project()
            if root is None:
                raise OkgError(NO_PROJECT + " (Or search the whole graph with --all.)")
            g.node(root)
            args["root"] = root
            # --in: only what the node contains. Default: the project's contents plus whatever they link to.
            follow = ("e.src = s.id and e.type = 'contains'" if within
                      else "e.src = s.id or (e.dst = s.id and e.type <> 'contains')")
            cte = ("with recursive s(id) as (select %(root)s::bigint union select case when e.src = s.id "
                   f"then e.dst else e.src end from edges e join s on {follow}) ")
            where = " and n.id in (select id from s)"
            if not within:
                listing = self.show(root, parts=["children"])
                if "children (" in listing:
                    out += [listing, ""]
        if type:
            where += " and n.type = %(type)s"
        rows = self.conn.execute(
            cte + "select n.id, n.type, n.handle from nodes n where (n.tsv @@ websearch_to_tsquery('english', %(q)s) "
            "or n.handle ilike %(like)s or n.body ilike %(like)s)" + where +
            " order by ts_rank(n.tsv, websearch_to_tsquery('english', %(q)s)) desc, n.id limit %(limit)s",
            args,
        ).fetchall()
        out.append(f'{len(rows)} result(s) for "{query}"' + (" (· = handle already shown to you)" if rows else ""))
        out += ["  " + self.line(r) for r in rows]
        return "\n".join(out)
