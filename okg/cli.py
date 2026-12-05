"""okg: an ontological knowledge graph for agents. Run `okg --help`."""
import argparse
import difflib
import json
import os
import pathlib
import re
import shlex
import sys

from . import __version__

STATE = {}  # the graph and viewer of this run, for logging and for saving what was shown


def node_id(text):
    return int(text.lstrip("#n"))


def context():
    from .db import connect, now
    from .graph import Graph
    from .view import Viewer

    if "g" not in STATE:
        session = os.environ.get("OKG_SESSION_ID")
        g = Graph(connect(), agent=os.environ.get("OKG_AGENT_ID") or session or "default",
                  session=session, role=os.environ.get("OKG_ROLE"))
        g.q("insert into agents (agent, session, last_at) values (?,?,?) on conflict (agent) do update "
            "set last_at = excluded.last_at, ended_at = null", g.agent, session, now())
        STATE["g"], STATE["v"] = g, Viewer(g)
    return STATE["g"], STATE["v"]


def emit(text):
    """Print, and only then record what the viewer has now seen."""
    g, v = context()
    sys.stdout.write(text + v.footer() + "\n")
    sys.stdout.flush()
    v.commit()


def read_body(args):
    if getattr(args, "file", None):
        return sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).expanduser().read_text()
    return getattr(args, "body", None)


def finish(op):
    """Submit an op and report: landed, or rejected into a draft."""
    g, v = context()
    result, errors, draft = g.submit(op)
    if errors:
        print(rejected(errors, draft))
        STATE["outcome"] = f"draft {draft}"
        sys.exit(2)
    for id in [result["id"]] if result.get("id") else result.get("ids", []):
        v.mark(g.node(id))  # the author already knows what they wrote; don't show it back later
    v.commit()
    return result


def rejected(errors, draft):
    return "\n".join(
        [f"REJECTED: nothing was written. Kept as draft {draft}. Limits exceeded:"]
        + ["  - " + e["msg"] for e in errors]
        + [f"When the cause is fixed:  okg draft land {draft}",
           f"  change the draft:       okg draft edit {draft} --handle … | --body … | --file … | --in ID",
           "  or make room in the graph (the okg ontologist agent recuts regions), then land it",
           f"  or give up:             okg draft drop {draft}"]
    )


# ---- commands -----------------------------------------------------------------

def cmd_new(a):
    links = []
    for item in a.link or []:
        etype, _, dst = item.rpartition(":")
        links.append([etype or "ref", node_id(dst)])
    op = {"op": "create", "type": a.type, "handle": a.handle, "body": read_body(a) or "",
          "parents": a.into or [], "links": links}
    print(finish(op)["msg"])


def cmd_batch(a):
    import yaml
    from .graph import OkgError

    text = sys.stdin.read() if a.file == "-" else pathlib.Path(a.file).expanduser().read_text()
    items = yaml.safe_load(text)
    if not isinstance(items, list) or not all(isinstance(i, dict) and i.get("handle") for i in items):
        raise OkgError("a batch is a YAML list of nodes, each with at least a handle (see `okg batch --help`)")
    for item in items:
        item.setdefault("type", "node")
        item["in"] = item["in"] if isinstance(item.get("in"), list) else [item["in"]] if item.get("in") else []
    print(finish({"op": "batch", "items": items})["msg"])


def cmd_report(a):
    g, v = context()
    from .graph import NO_PROJECT, OkgError

    body = sys.stdin.read() if a.path == "-" else pathlib.Path(a.path).expanduser().read_text()
    first = next((l.strip("# ").strip() for l in body.splitlines() if l.strip("# ").strip()), a.path)
    parents = a.into or [g.project()]
    if parents == [None]:
        raise OkgError(NO_PROJECT + " (Or say where the report goes with --in ID.)")
    r = finish({"op": "report", "handle": a.handle or first[:200], "body": body, "parents": parents})
    print(f"{r['msg']} (in {', '.join(map(str, parents))}). Refer to it as [[{r['id']}]]; "
          f"read it with `okg show {r['id']}`. The file is no longer needed.")


def cmd_show(a):
    g, v = context()
    from .graph import OkgError
    from .view import PARTS

    parts = a.part.split(",") if a.part else None
    if parts and set(parts) - set(PARTS):
        raise OkgError(f"--part takes: {', '.join(PARTS)}")
    out = []
    for ref in a.ids:
        id, _, version = ref.partition(":")
        out.append(v.old_version(node_id(id), int(version)) if version else v.show(node_id(id), parts))
    emit("\n\n".join(out))


def cmd_ls(a):
    g, v = context()
    from .graph import NO_PROJECT, OkgError

    ids = a.ids or [g.project()]
    if ids == [None]:
        raise OkgError(NO_PROJECT)
    emit("\n\n".join(v.show(id, ["handle", "children"]) for id in ids))


def cmd_find(a):
    g, v = context()
    emit(v.find(" ".join(a.words), within=a.into, everything=a.all, type=a.type, limit=a.limit))


def cmd_route(a):
    g, v = context()
    emit(v.route(" ".join(a.words), within=a.into, everything=a.all, limit=a.limit))


def cmd_q(a):
    g, v = context()
    emit(v.query(" ".join(a.query)))


def cmd_edit(a):
    op = {"op": "edit", "id": a.id, "handle": a.handle, "body": read_body(a), "replace": a.replace,
          "clean": a.clean, "force": a.force}
    print(finish(op)["msg"])


def cmd_link(a):
    print(finish({"op": a.cmd, "src": a.src, "type": a.type, "dst": a.dst})["msg"])


def cmd_mv(a):
    print(finish({"op": "mv", "ids": a.ids, "to": a.to, "from": a.from_})["msg"])


def cmd_recut(a):
    op = {"op": "recut", "parent": a.parent, "handle": a.handle, "body": read_body(a) or "", "ids": a.ids,
          "type": a.type, "keep": a.keep}
    print(finish(op)["msg"])


def cmd_flag(a):
    changes = {}
    for item in a.flags:
        key, _, value = item.partition("=")
        try:
            changes[key] = json.loads(value) if value else None
        except ValueError:
            changes[key] = value
    print(finish({"op": "flag", "id": a.id, "set": changes})["msg"])


def cmd_rm(a):
    print(finish({"op": "rm", "id": a.id})["msg"])


def cmd_draft(a):
    g, v = context()
    from .graph import OkgError

    def describe(d, errors):
        op = d["op"]
        what = {"create": f"new {op.get('type')} \"{(op.get('handle') or '')[:60]}\"",
                "report": f"report \"{(op.get('handle') or '')[:60]}\"",
                "batch": f"batch of {len(op.get('items') or [])} nodes",
                "edit": f"edit of node {op.get('id')}"}.get(op["op"], op["op"] + " " + json.dumps(op)[:120])
        state = "ready to land" if not errors else f"{len(errors)} limit problem(s)"
        return f"draft {d['id']}: {what} (by {d['agent']}): {state}"

    if a.action == "list":
        drafts = g.q("select id from drafts order by id")
        for row in drafts:
            try:
                print(describe(*g.draft_check(row["id"])))
            except OkgError as e:
                print(f"draft {row['id']}: can no longer apply ({e}). Drop it.")
        if not drafts:
            print("no drafts")
        return
    if a.id is None:
        raise OkgError(f"okg draft {a.action} needs a draft id")
    if a.action == "drop":
        g.draft(a.id)
        g.q("delete from drafts where id = ?", a.id)
        print(f"dropped draft {a.id}")
    elif a.action == "edit":
        changes = {"handle": a.handle, "body": read_body(a), "parents": a.into}
        g.draft_edit(a.id, {k: val for k, val in changes.items() if val is not None})
        d, errors = g.draft_check(a.id)
        print(describe(d, errors) + "".join("\n  - " + e["msg"] for e in errors))
    elif a.action == "show":
        d, errors = g.draft_check(a.id)
        print(describe(d, errors) + "".join("\n  - " + e["msg"] for e in errors))
        print(json.dumps({k: val for k, val in d["op"].items() if k not in ("body", "items")}))
        if d["op"].get("body"):
            print(f"body: {len(d['op']['body']):,} characters (kept in the draft)")
    elif a.action == "land":
        result, errors = g.draft_land(a.id)
        if errors:
            print(f"draft {a.id} still does not fit the graph as it is now:" + "".join("\n  - " + e["msg"] for e in errors))
            STATE["outcome"] = "still a draft"
            sys.exit(2)
        print(f"landed draft {a.id}: {result['msg']}")


def cmd_dirty(a):
    g, v = context()
    rows = g.dirty()
    nodes = {n["id"]: n for n in g.nodes({r["src"] for r in rows})}
    for r in rows:
        n = nodes[r["src"]]
        print(f"{n['id']} [{n['type']}] {n['handle']}\n    {r['type']} {r['dst']}, which went from v{r['synced']} to "
              f"v{r['version']}: okg diff {r['dst']} {r['synced']} {r['version']}")
    print(f"{len(rows)} to look at. After bringing a node up to date: okg edit ID … --clean" if rows else "nothing is dirty")


def cmd_history(a):
    g, v = context()
    from .graph import OkgError

    rows = g.q("select version, handle, body, flags, deleted, at, agent from history where id = ? order by version", a.id)
    if not rows:
        raise OkgError(f"node {a.id} has never existed")
    prev = None
    for r in rows:
        if r["deleted"]:
            what = "deleted"
        elif prev is None:
            what = "created"
        else:
            what = ", ".join(k for k in ("handle", "body", "flags") if r[k] != prev[k]) + " changed"
        print(f"{a.id}:{r['version']}  {r['at']}  {r['agent']}  {what}")
        prev = r
    print(f"See one with `okg show {a.id}:VERSION`, compare two with `okg diff {a.id} V1 V2`.")


def cmd_diff(a):
    g, v = context()
    from .graph import OkgError

    last = g.q("select max(version) m from history where id = ?", a.id)[0]["m"]
    if last is None:
        raise OkgError(f"node {a.id} has never existed")
    new = a.new or last
    old = a.old or new - 1
    rows = {r["version"]: r for r in g.q("select version, handle, body from history where id = ? and version in (?,?)", a.id, old, new)}
    if old not in rows or new not in rows:
        raise OkgError(f"node {a.id} has versions 1 to {last}")
    text = lambda r: [f"handle: {r['handle']}", *r["body"].split("\n")]
    lines = list(difflib.unified_diff(text(rows[old]), text(rows[new]), f"{a.id}:{old}", f"{a.id}:{new}", lineterm="", n=1))
    print("\n".join(lines) if lines else f"no difference in handle or body between {a.id}:{old} and {a.id}:{new}")


def cmd_log(a):
    g, v = context()
    where, args = ("where agent = ?", [a.log_agent]) if a.log_agent else ("", [])
    rows = g.q(f"select at, agent, kind, detail from log {where} order by at desc limit ?", *args, a.limit)
    for r in reversed(rows):
        print(f"{r['at']}  {r['agent']}  {r['detail']}")


def cmd_forget(a):
    g, v = context()
    print(f"forgot {v.forget(a.id)} view record(s) for agent {g.agent}; those parts will be shown again")


def cmd_projects(a):
    g, v = context()
    current, roots = g.project(), g.roots()
    from .db import ins

    rows = g.q(f"select id, type, handle from nodes where type in {ins(roots)} order by id", *roots)
    for r in rows:
        print(f"{r['id']} [{r['type']}] {r['handle']}" + ("   <- this session" if r["id"] == current else ""))
    if not rows:
        print('no projects yet. Make one: okg new project "Name", then okg use ID')


def cmd_use(a):
    g, v = context()
    g.use(a.id)
    print(f"linked to project {a.id}; wrote {pathlib.Path.cwd() / '.okg'} so sessions started in this folder link to it too\n")
    emit(v.show(a.id))


def cmd_type(a):
    g, v = context()
    if a.action == "add":
        import yaml
        from .db import load_types
        from .graph import OkgError

        if not a.file:
            raise OkgError("okg type add needs a YAML file")
        print("loaded: " + ", ".join(load_types(g.s, yaml.safe_load(pathlib.Path(a.file).read_text()))))
        return
    print("default limits: " + json.dumps(g.defaults))
    for kind, types in (("node", g.ntypes), ("edge", g.etypes)):
        for name, spec in sorted(types.items()):
            extra = {k: val for k, val in spec.items() if k != "description"}
            print(f"{kind} {name}: {spec.get('description', '')}" + (f"  {json.dumps(extra)}" if extra else ""))


def cmd_config(a):
    from . import db

    cfg = db.config()
    if a.key == "db" and a.value:
        if a.value in ("embedded", "sqlite", "local"):
            cfg.pop("database_url", None)
        else:
            cfg["database_url"] = a.value
        db.save_config(cfg)
    where = db.database_url()
    print("graph lives in: " + (re.sub(r":[^:@/]+@", ":***@", where) if where else f"{db.HOME / 'graph.db'} (SQLite)"))


def cmd_status(a):
    cmd_config(argparse.Namespace(key=None, value=None))
    g, v = context()
    c = g.q("select (select count(*) from nodes) nodes, (select count(*) from edges) edges, "
            "(select count(*) from history) versions, (select count(*) from drafts) drafts")[0]
    p = g.project()
    print(f"{c['nodes']} nodes ({c['versions']} versions), {c['edges']} edges, {c['drafts']} drafts")
    print(f"this session: agent {g.agent}" + (f", role {g.role}" if g.role else "") + ", "
          + (f"project {p} \"{g.node(p)['handle']}\"" if p else "no project linked"))


def cmd_export(a):
    from .db import connect, export

    print(export(connect()))


def cmd_import(a):
    from .db import connect, import_

    print("imported %d nodes, %d edges" % import_(connect(), pathlib.Path(a.file).read_text()))


# ---- Claude Code hooks ----------------------------------------------------------

OKG_CALL = re.compile(r"(^|[;&|(]\s*|\b(?:then|do|else)\s+)okg(?=\s)")


def hook():
    data = json.load(sys.stdin)
    event = data.get("hook_event_name")
    if event == "PreToolUse":
        # Subagents share the session's environment, so tell okg which one is calling.
        # The command still starts with `okg`, so permission rules such as Bash(okg:*) keep matching.
        command, agent = (data.get("tool_input") or {}).get("command", ""), data.get("agent_id")
        if agent and OKG_CALL.search(command):
            who = "--agent " + shlex.quote(agent)
            if "ontologist" in (data.get("agent_type") or ""):
                who += " --role ontologist"
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": dict(data["tool_input"], command=OKG_CALL.sub(lambda m: f"{m.group(1)}okg {who}", command))}}))
    elif event == "SubagentStop":
        if data.get("agent_id"):
            from .db import connect, now

            connect().q("update agents set ended_at = ? where agent = ?", now(), data["agent_id"])
    elif event == "SessionStart":
        from .db import ago

        session = data["session_id"]
        if os.environ.get("CLAUDE_ENV_FILE"):
            with open(os.environ["CLAUDE_ENV_FILE"], "a") as f:
                f.write(f"export OKG_SESSION_ID={shlex.quote(session)}\nexport OKG_AGENT_ID={shlex.quote(session)}\n"
                        'export PATH="$HOME/.okg/bin:$PATH"\n')
        if data.get("cwd"):
            os.chdir(data["cwd"])
        os.environ["OKG_SESSION_ID"] = os.environ["OKG_AGENT_ID"] = session
        g, v = context()
        # Tidy up view records nobody will need: subagents that ended a week ago, anyone idle for a month.
        for cond, arg in (("ended_at < ?", ago(7)), ("last_at < ?", ago(30))):
            g.q(f"delete from views where agent in (select agent from agents where {cond})", arg)
            g.q(f"delete from agents where {cond}", arg)
        if data.get("source") in ("compact", "clear"):
            v.forget()  # the agent lost what it had seen, so show it again
        project = g.project()
        if project is None:
            print("OKG knowledge graph: no project is linked to this folder, so nothing was loaded. "
                  "If this work should use shared memory: `okg projects`, then `okg use ID`.")
            return
        g.use(project, write_marker=False)
        drafts = g.q("select count(*) c from drafts")[0]["c"]
        print(f"OKG knowledge graph: this session is linked to project {project}. It is the shared, long-term "
              "memory for this work. Use the okg skill to search it and to record what you learn.\n")
        emit(v.show(project))
        if drafts:
            print(f"\n{drafts} draft(s) are waiting to fit into the graph: okg draft list")


# ---- argument parsing -----------------------------------------------------------

BATCH_HELP = """create several nodes in one step. They can cite each other before they exist.

The file (or - for stdin) is a YAML list:

  - name: osler            # optional; lets other nodes in the batch say [[@osler]]
    type: node             # default: node
    handle: Osler 2000 finds published FX support levels predicted intraday reversals
    body: Follow-up to [[@chang]]. See also [[12]].
    in: 15                 # parent id, a list of ids, or @name of a region in this batch
  - name: chang
    handle: ...
    in: 15
"""

Q_HELP = """Graph query in a small Cypher-shaped language.

  (1)-[:contains*]->(n:node ~"token expiry")    nodes anywhere under 1 that match the words
  (12)<-[:tracks]-(n)                           what tracks node 12
  (a:region)-[:contains]->(:directive) RETURN a regions that carry a directive

Node: (ID) or (name:type ~"words"), each piece optional.
Edge: -[:type]->  <-[:type]-  -->  --   with * for one or more hops and *3 for at most three.
~ is keyword match. Add LIMIT N at the end. Quote the whole query in single quotes.
"""


def parser():
    p = argparse.ArgumentParser(prog="okg", description="An ontological knowledge graph for agents.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--agent", help=argparse.SUPPRESS)  # set by the plugin for subagents
    p.add_argument("--role", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")
    raw = argparse.RawDescriptionHelpFormatter

    def add(name, fn, help, **kw):
        s = sub.add_parser(name, help=help, description=kw.pop("description", help), **kw)
        s.set_defaults(fn=fn)
        return s

    def body_args(s):
        s.add_argument("--body", help="body text")
        s.add_argument("--file", help="read the body from this file (- for stdin)")

    s = add("new", cmd_new, "create a node: okg new TYPE \"handle\" [--body …] --in ID")
    s.add_argument("type", help="region, project, node, directive, constraint, … (see `okg type`)")
    s.add_argument("handle", help="one line, at most 280 characters, that tells an agent whether to open it")
    body_args(s)
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID", help="parent region/project (repeatable)")
    s.add_argument("--link", action="append", metavar="TYPE:ID", help="typed edge from the new node, e.g. tracks:12")

    s = add("batch", cmd_batch, "create several nodes at once from a YAML list", description=BATCH_HELP, formatter_class=raw)
    s.add_argument("file", help="YAML file, or - for stdin")

    s = add("report", cmd_report, "store a report file as a node and get its id back")
    s.add_argument("path", help="file, or - for stdin")
    s.add_argument("--handle", help="default: the first line of the file")
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID", help="default: this session's project")

    s = add("show", cmd_show, "show nodes; only what you have not already seen. ID:VERSION shows an old version")
    s.add_argument("ids", nargs="+", metavar="ID")
    s.add_argument("--part", help="comma list of: handle,flags,rules,body,parents,children,links")

    s = add("ls", cmd_ls, "list the children of nodes (default: this session's project)")
    s.add_argument("ids", type=node_id, nargs="*", metavar="ID")

    for name, fn, help in (("find", cmd_find, "the nodes that best match some words, and where each lives"),
                           ("route", cmd_route, "the regions most worth opening for some words: where to look or to file")):
        s = add(name, fn, help)
        s.add_argument("words", nargs="+")
        s.add_argument("--in", dest="into", type=node_id, metavar="ID", help="only inside this region/project")
        s.add_argument("--all", action="store_true", help="the whole graph")
        s.add_argument("--limit", type=int, default=15 if name == "find" else 8)
        if name == "find":
            s.add_argument("--type")

    s = add("q", cmd_q, "graph query, e.g. okg q '(1)-[:contains*]->(n:node ~\"token expiry\")'",
            description=Q_HELP, formatter_class=raw)
    s.add_argument("query", nargs="+")

    s = add("edit", cmd_edit, "change a node's handle or body (you must have read it as it is now)")
    s.add_argument("id", type=node_id)
    s.add_argument("--handle")
    body_args(s)
    s.add_argument("--replace", nargs=2, metavar=("OLD", "NEW"), help="replace one exact piece of the body")
    s.add_argument("--clean", action="store_true", help="mark the node as up to date with everything it tracks")
    s.add_argument("--force", action="store_true", help="edit even if you have not read the current version")

    for name, help in (("link", "add a typed edge: okg link SRC TYPE DST"), ("unlink", "remove a typed edge")):
        s = add(name, cmd_link, help)
        s.add_argument("src", type=node_id)
        s.add_argument("type", help="contains, ref, tracks, depends_on, …")
        s.add_argument("dst", type=node_id)

    s = add("mv", cmd_mv, "put nodes into a region/project: okg mv ID… --to ID [--from ID]")
    s.add_argument("ids", type=node_id, nargs="+")
    s.add_argument("--to", type=node_id, required=True)
    s.add_argument("--from", dest="from_", type=node_id, help="also take them out of this parent; default: keep all parents")

    s = add("recut", cmd_recut, "in one step, make a new region inside PARENT and move some of its children into it")
    s.add_argument("parent", type=node_id)
    s.add_argument("handle", help="handle of the new region")
    s.add_argument("ids", type=node_id, nargs="+", metavar="CHILD")
    body_args(s)
    s.add_argument("--type", default="region")
    s.add_argument("--keep", action="store_true", help="leave the children in PARENT as well")

    s = add("flag", cmd_flag, "set flags: okg flag ID key=value …  (key= removes it)")
    s.add_argument("id", type=node_id)
    s.add_argument("flags", nargs="+", metavar="KEY=VALUE")

    s = add("rm", cmd_rm, "delete a node (its versions stay in history)")
    s.add_argument("id", type=node_id)

    s = add("draft", cmd_draft, "changes that were rejected for size: list, show, edit, land, drop")
    s.add_argument("action", nargs="?", default="list", choices=["list", "show", "edit", "land", "drop"])
    s.add_argument("id", type=int, nargs="?")
    s.add_argument("--handle")
    body_args(s)
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID")

    add("dirty", cmd_dirty, "nodes that track something which has changed since")
    s = add("history", cmd_history, "every version of a node: when, by whom, what changed")
    s.add_argument("id", type=node_id)
    s = add("diff", cmd_diff, "what changed between two versions: okg diff ID [OLD [NEW]]")
    s.add_argument("id", type=node_id)
    s.add_argument("old", type=int, nargs="?")
    s.add_argument("new", type=int, nargs="?")
    s = add("log", cmd_log, "recent okg commands, by agent")
    s.add_argument("--agent", dest="log_agent")
    s.add_argument("--limit", type=int, default=50)
    s = add("forget", cmd_forget, "reset what this agent has seen (all nodes, or one)")
    s.add_argument("id", type=node_id, nargs="?")
    add("projects", cmd_projects, "list projects")
    s = add("use", cmd_use, "link this session, and this folder, to a project")
    s.add_argument("id", type=node_id)
    s = add("type", cmd_type, "list node and edge types, or add your own from YAML")
    s.add_argument("action", nargs="?", default="list", choices=["list", "add"])
    s.add_argument("file", nargs="?")
    s = add("config", cmd_config, "where the graph lives: okg config db postgresql://… | sqlite")
    s.add_argument("key", nargs="?", choices=["db"])
    s.add_argument("value", nargs="?")
    add("status", cmd_status, "where the graph lives and what is in it")
    add("export", cmd_export, "print the whole graph as JSON")
    s = add("import", cmd_import, "load an export into an empty graph")
    s.add_argument("file")
    return p


def record(argv):
    """Keep a line per command, so behaviour can be reviewed later (`okg log`)."""
    if "g" in STATE and argv and argv[0] not in ("log", "status", "export"):
        from .db import now

        detail = " ".join(a if len(a) < 80 else a[:77] + "…" for a in argv)[:400]
        try:
            STATE["g"].q("insert into log values (?,?,?,?)", now(), STATE["g"].agent, argv[0],
                         f"okg {detail}  => {STATE.get('outcome', 'ok')}")
        except Exception:
            pass


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["hook"]:
        try:
            hook()
        except Exception as e:  # a memory tool must never break a session
            print(f"okg hook: {e}", file=sys.stderr)
        return
    p = parser()
    args = p.parse_args(argv)
    if not args.cmd:
        p.print_help()
        return
    shown = list(argv)
    for opt, env in (("agent", "OKG_AGENT_ID"), ("role", "OKG_ROLE")):
        if getattr(args, opt):
            os.environ[env] = getattr(args, opt)
            if "--" + opt in shown:
                i = shown.index("--" + opt)
                del shown[i:i + 2]
    from .graph import OkgError

    try:
        args.fn(args)
    except OkgError as e:
        STATE["outcome"] = f"error: {e}"[:200]
        record(shown)
        sys.exit(f"okg: {e}")
    except FileNotFoundError as e:
        sys.exit(f"okg: no such file: {e.filename}")
    except SystemExit:
        record(shown)
        raise
    record(shown)


if __name__ == "__main__":
    main()
