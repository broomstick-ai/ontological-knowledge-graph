"""Showing the graph to an agent: show, find, route, and the query language.

okg never shows the same thing twice to the same viewer (an agent id). It records
which parts of which nodes each viewer has seen: the handle, each flag, the body, and
each cluster of relationships. A part is shown again only if it changed.

Output is paged at those same boundaries: a command prints whole parts until the page
is full and holds the rest back. Running the command again continues, because what was
printed is now marked seen. Marks are saved only after the output has been written.
"""
import json
import re
import textwrap

from .db import chunks, ins
from .graph import NO_PROJECT, OkgError, text_hash

PARTS = ("handle", "flags", "rules", "body", "parents", "children", "links")


_hash = text_hash


def terms(text):
    return [t for t in re.findall(r"\w+", text.lower()) if len(t) > 1]


def score(words, handle, body=""):
    """Keyword relevance. A hit in the handle counts for more than one in the body."""
    handle, body, total, hit = handle.lower(), body.lower(), 0, 0
    for w in words:
        s = 5 * min(handle.count(w), 2) + min(body.count(w), 5)
        total, hit = total + s, hit + bool(s)
    return total * (2 if words and hit == len(words) else 1)


class Viewer:
    def __init__(self, graph):
        self.g, self.q, self.agent = graph, graph.q, graph.agent
        self.marks = {}                                   # (node, part) -> hash, saved by commit()
        self.left = graph.defaults.get("page_chars") or 24000
        self.held, self.used = [], False

    # ---- the seen-record -----------------------------------------------------

    def seen(self, node, part, content, marks):
        """True if this viewer already saw exactly this content. Otherwise note it in `marks`."""
        h = _hash(content)
        if self.marks.get((node, part)) == h:
            return True
        rows = self.q("select hash from views where agent = ? and node = ? and part = ?", self.agent, node, part)
        if rows and rows[0]["hash"] == h:
            return True
        marks[(node, part)] = h
        return False

    def mark(self, node):
        """Record a node's handle and body as seen (used for what an agent has just written)."""
        self.marks[(node["id"], "handle")] = _hash(node["handle"])
        self.marks[(node["id"], "body")] = _hash(node["body"])

    def commit(self):
        for (node, part), h in self.marks.items():
            self.q("insert into views values (?,?,?,?) on conflict (agent, node, part) do update set hash = excluded.hash",
                   self.agent, node, part, h)
        self.marks = {}

    def forget(self, node=None):
        before = self.q("select count(*) c from views where agent = ?", self.agent)[0]["c"]
        self.q("delete from views where agent = ?" + (" and node = ?" if node is not None else ""),
               self.agent, *([node] if node is not None else []))
        return before - self.q("select count(*) c from views where agent = ?", self.agent)[0]["c"]

    def _emit(self, out, label, text, marks):
        """Add one whole part to the page if it fits; otherwise hold it for the next command."""
        if self.held or (len(text) > self.left and self.used):  # a part larger than a page still gets a page to itself
            self.held.append(label)
            return
        self.used = True
        out.append(text)
        self.left -= len(text) + 1
        self.marks.update(marks)

    # ---- show ----------------------------------------------------------------

    def line(self, n, marks):
        """One line for a neighbouring node. Its handle is left out if already seen."""
        handle = "·" if self.seen(n["id"], "handle", n["handle"], marks) else n["handle"]
        return f"{n['id']} [{n['type']}] {handle}"

    def show(self, id, parts=None):
        g, n = self.g, self.g.node(id)
        if id in g.hidden():
            raise OkgError(f"node {id} is inside a project that is closed to outside sessions (egress_open=false)")
        want = lambda p: not parts or p in parts
        out, skipped = [f"{n['id']} [{n['type']}] v{n['version']}"], []

        if want("handle"):
            m = {}
            if self.seen(id, "handle", n["handle"], m):
                skipped.append("handle")
            else:
                self._emit(out, f"{id} handle", f"handle: {n['handle']}", m)

        if want("flags"):
            m, flags = {}, dict(n["flags"])
            for d in g.dirty(id):  # derived: a tracked node has moved on
                flags.setdefault(d["flag"], []).append(f"{d['dst']} (you track v{d['synced']}, it is now v{d['version']})")
            fresh = [f"{k}={json.dumps(v)}" for k, v in sorted(flags.items())
                     if not self.seen(id, f"flag:{k}", json.dumps(v), m)]
            if fresh:
                self._emit(out, f"{id} flags", "flags: " + ", ".join(fresh), m)

        if want("rules"):
            m, lines = {}, []
            for parent, rule in g.inherited_rules(id):
                new_handle = not self.seen(rule["id"], "handle", rule["handle"], m)
                full = parent["flags"].get("show_child_bodies", True) and rule["body"]
                new_body = full and not self.seen(rule["id"], "body", rule["body"], m)
                if new_handle or new_body:
                    lines.append(f"  {rule['id']} [{rule['type']}] {rule['handle'] if new_handle else '·'}  (set on {parent['id']})")
                    if new_body:
                        lines.append(textwrap.indent(rule["body"], "      "))
            if lines:
                self._emit(out, f"{id} rules", "rules that apply here, set on the regions and projects above:\n" + "\n".join(lines), m)

        if want("body") and n["body"]:
            m = {}
            if self.seen(id, "body", n["body"], m):
                skipped.append("body")
            else:
                self._emit(out, f"{id} body", f"body ({len(n['body']):,} characters):\n{n['body']}", m)

        clusters = {}
        for dir, mine, other in (("out", "src", "dst"), ("in", "dst", "src")):
            for r in self.q(f"select distinct type, {other} id from edges where {mine} = ?", id):
                clusters.setdefault((r["type"], dir), set()).add(r["id"])
        order = sorted(clusters, key=lambda k: (k != ("contains", "in"), k != ("contains", "out"), k))
        for etype, dir in order:
            kids = [k for k in g.nodes(clusters[(etype, dir)]) if k["id"] not in g.hidden()]
            if (etype, dir) == ("contains", "in"):
                part = label = "parents"
            elif (etype, dir) == ("contains", "out"):
                part, lim = "children", g.limits(n)
                label = (f"children ({len(kids)}; handles {sum(len(k['handle']) for k in kids):,}"
                         f"/{lim.get('children_handle_chars') or '∞'} characters)")
            else:
                part, label = "links", (f"→ {etype}" if dir == "out" else f"← {etype}")
            if not want(part) or not kids:
                continue
            m, with_bodies = {}, part == "children"
            full = g.children_text(n if with_bodies else {"flags": {"show_child_bodies": False}}, kids)
            if self.seen(id, f"rel:{etype}:{dir}", full, m):
                skipped.append(label.split(" (")[0])
                continue
            lines = [label + ":"]
            for k in kids:
                lines.append("  " + self.line(k, m))
                if with_bodies and g.shows_body(n, k) and not self.seen(k["id"], "body", k["body"], m):
                    lines.append(textwrap.indent(k["body"], "      "))
            self._emit(out, f"{id} {label.split(' (')[0]}", "\n".join(lines), m)

        if skipped:
            out.append(f"(already shown to you and unchanged: {', '.join(skipped)}. `okg forget {id}` re-shows)")
        return "\n".join(out)

    def footer(self):
        if not self.held:
            return ""
        return ("\n\n-- page full. Not shown yet: " + "; ".join(self.held) +
                ". Run the same command again for the rest (what you have seen will be skipped). --")

    def old_version(self, id, version):
        rows = self.q("select * from history where id = ? and version = ?", id, version)
        if not rows:
            raise OkgError(f"node {id} has no version {version}")
        r = rows[0]
        state = " (this version is the deletion)" if r["deleted"] else ""
        return (f"{id}:{version} [{r['type']}] written {r['at']} by {r['agent']}{state}\nhandle: {r['handle']}\n"
                f"flags: {r['flags']}\nbody:\n{r['body']}")

    # ---- find and route --------------------------------------------------------

    def scope(self, root, contains_only=False):
        """Nodes reachable from `root` going forward: down through contains, and (unless
        contains_only) along other links. Returns {id: path of ids from the root}."""
        paths, frontier = {root: [root]}, [root]
        while frontier:
            nxt = []
            for part in chunks(frontier):
                where = " and type = 'contains'" if contains_only else ""
                for r in self.q(f"select src, dst, type from edges where src in {ins(part)}{where} order by (type <> 'contains'), dst", *part):
                    if r["dst"] not in paths:
                        paths[r["dst"]] = paths[r["src"]] + [r["dst"]]
                        nxt.append(r["dst"])
            frontier = nxt
        for id in self.g.hidden():
            paths.pop(id, None)
        return paths

    def _scope_for(self, within, everything, out):
        if everything:
            return {r["id"]: None for r in self.q("select id from nodes") if r["id"] not in self.g.hidden()}
        root = within or self.g.project()
        if root is None:
            raise OkgError(NO_PROJECT + " (Or look across the whole graph with --all.)")
        self.g.node(root)
        if not within:  # every agent searching a project is shown what the project holds, once
            listing = self.show(root, parts=["children"])
            if "children (" in listing:
                out += [listing, ""]
        return self.scope(root, contains_only=bool(within))

    def _matches(self, words, type=None):
        if not words:
            raise OkgError("give at least one word of two or more letters to look for")
        clause = " or ".join(["lower(handle) like ? or lower(body) like ?"] * len(words))
        args = [a for w in words for a in (f"%{w}%", f"%{w}%")]
        return self.q(f"select id, type, handle, body from nodes where ({clause})" + (" and type = ?" if type else ""),
                      *args, *([type] if type else []))

    @staticmethod
    def _where(path):
        return f"   (under {' > '.join(map(str, path[:-1]))})" if path and len(path) > 1 else ""

    def find(self, text, within=None, everything=False, type=None, limit=15):
        """The nodes that best match some words, and where each one lives."""
        out, words = [], terms(text)
        paths = self._scope_for(within, everything, out)
        hits = [(score(words, r["handle"], r["body"]), r) for r in self._matches(words, type) if r["id"] in paths]
        hits = sorted(hits, key=lambda h: (-h[0], h[1]["id"]))[:limit]
        m, lines = {}, [f'{len(hits)} match(es) for "{text}"' + (" (· = handle already shown to you)" if hits else "")]
        lines += ["  " + self.line(r, m) + self._where(paths[r["id"]]) for _, r in hits]
        self._emit(out, "matches", "\n".join(lines), m)
        return "\n".join(out)

    def route(self, text, within=None, everything=False, limit=8):
        """The regions and projects most worth opening for some words: where to look, or where to file."""
        g, out, words = self.g, [], terms(text)
        paths = self._scope_for(within, everything, out)
        if not words:
            raise OkgError("give at least one word of two or more letters to look for")
        kinds = [t for t, spec in g.ntypes.items() if spec.get("ontological")]
        regions = {r["id"]: r for r in self.q(f"select id, type, handle, body from nodes where type in {ins(kinds)}", *kinds)
                   if r["id"] in paths}
        totals, counts = {id: 3 * score(words, r["handle"], r["body"]) for id, r in regions.items()}, {}
        for part in chunks(regions):
            for r in self.q(f"select e.src, n.handle from edges e join nodes n on n.id = e.dst "
                            f"where e.type = 'contains' and e.src in {ins(part)}", *part):
                counts[r["src"]] = counts.get(r["src"], 0) + 1
                totals[r["src"]] += score(words, r["handle"])
        best = sorted((id for id in regions if totals[id] > 0), key=lambda id: (-totals[id], id))[:limit]
        m, lines = {}, [f'{len(best)} place(s) to look for "{text}", best first' if best else f'nowhere obvious for "{text}"']
        lines += [f"  {self.line(regions[id], m)}   ({counts.get(id, 0)} children){self._where(paths[id])}" for id in best]
        self._emit(out, "places", "\n".join(lines), m)
        return "\n".join(out)

    # ---- the query language ----------------------------------------------------

    NODE = re.compile(r'\(\s*(?:(\d+)|([A-Za-z_]\w*))?\s*(?::\s*(\w+))?\s*(?:~\s*"([^"]*)")?\s*\)')
    EDGE = re.compile(r"(<)?-(?:\[\s*(?::\s*(\w+))?\s*(\*)?\s*(\d+)?\s*\])?-(>)?")

    def query(self, text, limit=50):
        """A small Cypher-shaped language. One path of nodes and edges:

            (1)-[:contains*]->(n:node ~"token expiry")
            (n:region)<-[:contains]-(4)
            (a ~"rotation")-[:tracks]->(b) RETURN a

        Node: (ID) or (name:type ~"words"), every piece optional. Edge: -[:type]->, <-[:type]-,
        --, with * for one or more hops and *N for at most N. Returns the last node unless RETURN names one.
        """
        g, src = self.g, re.sub(r"^\s*match\s+", "", text.strip(), flags=re.I)
        tail = re.search(r"\s+(return\s+(\w+))?\s*(limit\s+(\d+))?\s*$", src, flags=re.I)
        want = None
        if tail and (tail.group(1) or tail.group(3)):
            want, src = tail.group(2), src[:tail.start()]
            limit = int(tail.group(4)) if tail.group(4) else limit
        pats, hops, pos = [], [], 0
        while True:
            m = self.NODE.match(src, pos)
            if not m:
                raise OkgError(f"query: expected a node like (12) or (n:region ~\"words\") at: {src[pos:pos + 30]!r}")
            pats.append({"id": int(m.group(1)) if m.group(1) else None, "name": m.group(2), "type": m.group(3),
                         "words": terms(m.group(4) or "")})
            pos = m.end()
            if not src[pos:].strip():
                break
            e = self.EDGE.match(src, pos)
            if not e or e.end() == pos:
                raise OkgError(f"query: expected an edge like -[:contains]-> at: {src[pos:pos + 30]!r}")
            if e.group(2) and e.group(2) not in g.etypes:
                raise OkgError(f"query: unknown edge type '{e.group(2)}'. Known: {', '.join(sorted(g.etypes))}")
            hops.append({"type": e.group(2), "star": bool(e.group(3) or e.group(4)), "max": int(e.group(4)) if e.group(4) else None,
                         "out": bool(e.group(5)) or not e.group(1), "in": bool(e.group(1)) or not e.group(5)})
            pos = e.end()
        index = len(pats) - 1
        if want:
            names = [p["name"] for p in pats]
            if want not in names:
                raise OkgError(f"query: RETURN {want}, but no node in the pattern is named {want}")
            index = names.index(want)

        def step(ids, hop, backwards=False):
            go_out, go_in = (hop["in"], hop["out"]) if backwards else (hop["out"], hop["in"])
            found, frontier, depth = set(), set(ids), 0
            while frontier and (depth == 0 or hop["star"]) and (hop["max"] is None or depth < hop["max"]):
                nxt, extra = set(), ((" and type = ?", [hop["type"]]) if hop["type"] else ("", []))
                for part in chunks(frontier):
                    if go_out:
                        nxt |= {r["dst"] for r in self.q(f"select dst from edges where src in {ins(part)}" + extra[0], *part, *extra[1])}
                    if go_in:
                        nxt |= {r["src"] for r in self.q(f"select src from edges where dst in {ins(part)}" + extra[0], *part, *extra[1])}
                frontier, depth = nxt - found, depth + 1
                found |= nxt
            return found

        scores = {}

        def keep(ids, pat):
            if pat["id"] is not None:
                ids = ids & {pat["id"]} if ids is not None else {pat["id"]}
            rows = g.nodes(ids) if ids is not None else g._parse(self.q("select id, version, type, handle, body, flags from nodes"))
            ok = set()
            for r in rows:
                s = score(pat["words"], r["handle"], r["body"]) if pat["words"] else 1
                if s and (not pat["type"] or r["type"] == pat["type"]) and r["id"] not in g.hidden():
                    ok.add(r["id"])
                    scores[(pats.index(pat), r["id"])] = s
            return ok

        sets = [keep(None, pats[0])]
        for hop, pat in zip(hops, pats[1:]):
            sets.append(keep(step(sets[-1], hop), pat))
        result = sets[-1]
        for i in range(len(pats) - 2, index - 1, -1):  # walk back so RETURN of an earlier node is exact
            result = sets[i] & step(result, hops[i], backwards=True)
        ranked = sorted(result, key=lambda id: (-scores.get((index, id), 0), id))
        out, m = [], {}
        rows = {n["id"]: n for n in g.nodes(ranked[:limit])}
        lines = [f"{len(ranked)} node(s)" + (f", showing the first {limit}" if len(ranked) > limit else "")]
        lines += ["  " + self.line(rows[id], m) for id in ranked[:limit]]
        self._emit(out, "results", "\n".join(lines), m)
        return "\n".join(out)
