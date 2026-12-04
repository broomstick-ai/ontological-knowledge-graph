"""okg: an ontological knowledge graph for agents. Run `okg --help`."""
import argparse
import json
import os
import pathlib
import re
import shlex
import sys

from . import __version__


def node_id(text):
    return int(text.lstrip("#n"))


def context():
    from .db import connect
    from .graph import Graph
    from .view import Viewer

    session = os.environ.get("OKG_SESSION_ID")
    g = Graph(connect(), agent=os.environ.get("OKG_AGENT_ID") or session or "default",
              session=session, role=os.environ.get("OKG_ROLE"))
    return g, Viewer(g)


def read_body(args):
    if getattr(args, "file", None):
        return sys.stdin.read() if args.file == "-" else pathlib.Path(args.file).expanduser().read_text()
    return getattr(args, "body", None)


def finish(g, v, op):
    """Submit an op and report: landed, or rejected into a draft."""
    result, errors, draft = g.submit(op)
    if errors:
        print(rejected(errors, draft))
        sys.exit(2)
    if result.get("id"):  # the author already knows what they wrote; don't show it back later
        n = g.node(result["id"])
        v.seen(n["id"], "handle", n["handle"])
        v.unseen_lines(n)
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
    g, v = context()
    links = []
    for item in a.link or []:
        etype, _, dst = item.rpartition(":")
        links.append([etype or "ref", node_id(dst)])
    op = {"op": "create", "type": a.type, "handle": a.handle, "body": read_body(a) or "",
          "parents": a.into or [], "links": links}
    print(finish(g, v, op)["msg"])


def cmd_report(a):
    g, v = context()
    from .graph import NO_PROJECT, OkgError

    body = pathlib.Path(a.path).expanduser().read_text()
    handle = a.handle or next((l.strip("# ").strip() for l in body.splitlines() if l.strip("# ").strip()), a.path)[:200]
    parents = a.into or [g.project()]
    if parents == [None]:
        raise OkgError(NO_PROJECT + " (Or say where the report goes with --in ID.)")
    r = finish(g, v, {"op": "create", "type": "report", "handle": handle, "body": body, "parents": parents})
    print(f"report stored as node {r['id']} (in {', '.join(map(str, parents))}). Refer to it as [[{r['id']}]]; "
          f"read it with `okg show {r['id']}`. The file is no longer needed.")


def cmd_show(a):
    g, v = context()
    from .graph import OkgError
    from .view import PARTS

    parts = a.part.split(",") if a.part else None
    if parts and set(parts) - set(PARTS):
        raise OkgError(f"--part takes: {', '.join(PARTS)}")
    first = last = None
    if a.lines:
        first, _, last = a.lines.partition("-")
        first, last = int(first or 1), int(last) if last else None
    print("\n\n".join(v.show(id, parts, first, last) for id in a.ids))


def cmd_ls(a):
    g, v = context()
    from .graph import NO_PROJECT, OkgError

    id = a.id or g.project()
    if id is None:
        raise OkgError(NO_PROJECT)
    print(v.show(id, ["handle", "children"]))


def cmd_search(a):
    g, v = context()
    print(v.search(" ".join(a.query), within=a.into, everything=a.all, type=a.type, limit=a.limit))


def cmd_edit(a):
    g, v = context()
    op = {"op": "edit", "id": a.id, "handle": a.handle, "body": read_body(a), "replace": a.replace, "clean": a.clean}
    print(finish(g, v, op)["msg"])


def cmd_link(a):
    g, v = context()
    print(finish(g, v, {"op": a.cmd, "src": a.src, "type": a.type, "dst": a.dst})["msg"])


def cmd_mv(a):
    g, v = context()
    print(finish(g, v, {"op": "mv", "ids": a.ids, "to": a.to, "from": a.from_})["msg"])


def cmd_flag(a):
    g, v = context()
    changes = {}
    for item in a.flags:
        key, _, value = item.partition("=")
        try:
            changes[key] = json.loads(value) if value else None
        except ValueError:
            changes[key] = value
    print(finish(g, v, {"op": "flag", "id": a.id, "set": changes})["msg"])


def cmd_rm(a):
    g, v = context()
    print(finish(g, v, {"op": "rm", "id": a.id})["msg"])


def cmd_draft(a):
    g, v = context()
    from .graph import OkgError

    def describe(d, errors):
        op = d["op"]
        what = {"create": f"new {op.get('type')} \"{(op.get('handle') or '')[:60]}\"",
                "edit": f"edit of node {op.get('id')}"}.get(op["op"], op["op"] + " " + json.dumps(op))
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
        g.conn.execute("delete from drafts where id = %s", (a.id,))
        print(f"dropped draft {a.id}")
    elif a.action == "edit":
        changes = {"handle": a.handle, "body": read_body(a), "parents": a.into}
        g.draft_edit(a.id, {k: val for k, val in changes.items() if val is not None})
        d, errors = g.draft_check(a.id)
        print(describe(d, errors) + "".join("\n  - " + e["msg"] for e in errors))
    elif a.action == "show":
        d, errors = g.draft_check(a.id)
        print(describe(d, errors) + "".join("\n  - " + e["msg"] for e in errors))
        print(json.dumps({k: val for k, val in d["op"].items() if k != "body"}))
        if d["op"].get("body"):
            print(f"body: {len(d['op']['body']):,} characters (kept in the draft)")
    elif a.action == "land":
        result, errors = g.draft_land(a.id)
        if errors:
            print(f"draft {a.id} still does not fit the graph as it is now:" + "".join("\n  - " + e["msg"] for e in errors))
            sys.exit(2)
        print(f"landed draft {a.id}: {result['msg']}")


def cmd_dirty(a):
    g, v = context()
    flags = [s["on_target_change"] for s in g.etypes.values() if s.get("on_target_change")]
    rows = g.q("select id, type, handle, flags from nodes where flags ?| %s order by id", flags)
    for r in rows:
        why = "; ".join(f"{f} because {r['flags'][f]} changed" for f in flags if f in r["flags"])
        print(f"{r['id']} [{r['type']}] {r['handle']}  ({why})")
    print(f"{len(rows)} node(s) need a look. After updating one: okg edit ID … --clean" if rows else "nothing is dirty")


def cmd_forget(a):
    g, v = context()
    print(f"forgot {v.forget(a.id)} view record(s) for agent {g.agent}; those parts will be shown again")


def cmd_projects(a):
    g, v = context()
    current = g.project()
    rows = g.q("select id, type, handle from nodes where type = any(%s) order by id", g.roots())
    for r in rows:
        print(f"{r['id']} [{r['type']}] {r['handle']}" + ("   <- this session" if r["id"] == current else ""))
    if not rows:
        print('no projects yet. Make one: okg new project "Name", then okg use ID')


def cmd_use(a):
    g, v = context()
    g.use(a.id)
    print(f"linked to project {a.id}; wrote {pathlib.Path.cwd() / '.okg'} so sessions started in this folder link to it too\n")
    print(v.show(a.id))


def cmd_type(a):
    g, v = context()
    if a.action == "add":
        import yaml
        from .db import load_types
        from .graph import OkgError

        if not a.file:
            raise OkgError("okg type add needs a YAML file")
        print("loaded: " + ", ".join(load_types(g.conn, yaml.safe_load(pathlib.Path(a.file).read_text()))))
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
        if a.value == "embedded":
            cfg.pop("database_url", None)
        else:
            cfg["database_url"] = a.value
        db.save_config(cfg)
    where = os.environ.get("OKG_DATABASE_URL") or cfg.get("database_url")
    print("graph lives in: " + (re.sub(r":[^:@/]+@", ":***@", where) if where else f"embedded Postgres at {db.HOME / 'pgdata'}"))


def cmd_status(a):
    cmd_config(argparse.Namespace(key=None, value=None))
    g, v = context()
    c = g.q("select (select count(*) from nodes) nodes, (select count(*) from edges) edges, "
            "(select count(*) from drafts) drafts")[0]
    p = g.project()
    print(f"{c['nodes']} nodes, {c['edges']} edges, {c['drafts']} drafts")
    print(f"this session: agent {g.agent}, " + (f"project {p} \"{g.node(p)['handle']}\"" if p else "no project linked"))


def cmd_stop(a):
    from . import db

    if os.environ.get("OKG_DATABASE_URL") or db.config().get("database_url"):
        print("the graph lives in an external database; nothing to stop")
        return
    import pgserver

    pgserver.get_server(db.HOME / "pgdata", cleanup_mode="stop").cleanup()
    print("embedded Postgres stopped; it starts again the next time okg runs")


def cmd_export(a):
    from .db import connect, export

    print(export(connect()))


def cmd_import(a):
    from .db import connect, import_

    print("imported %d nodes, %d edges" % import_(connect(), pathlib.Path(a.file).read_text()))


# ---- Claude Code hooks ----------------------------------------------------------

def hook():
    data = json.load(sys.stdin)
    event = data.get("hook_event_name")
    if event == "PreToolUse":
        # Subagents share the session's environment, so give each its own viewer id.
        command, agent = (data.get("tool_input") or {}).get("command", ""), data.get("agent_id")
        if agent and re.search(r"(^|[\s;&|(])okg\s", command):
            env = "export OKG_AGENT_ID=" + shlex.quote(agent)
            if "ontologist" in (data.get("agent_type") or ""):
                env += " OKG_ROLE=ontologist"
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": dict(data["tool_input"], command=f"{env}; {command}")}}))
    elif event == "SessionStart":
        session = data["session_id"]
        if os.environ.get("CLAUDE_ENV_FILE"):
            with open(os.environ["CLAUDE_ENV_FILE"], "a") as f:
                f.write(f"export OKG_SESSION_ID={shlex.quote(session)}\nexport OKG_AGENT_ID={shlex.quote(session)}\n"
                        'export PATH="$HOME/.okg/bin:$PATH"\n')
        if data.get("cwd"):
            os.chdir(data["cwd"])
        os.environ["OKG_SESSION_ID"] = os.environ["OKG_AGENT_ID"] = session
        g, v = context()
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
        print(v.show(project))
        if drafts:
            print(f"\n{drafts} draft(s) are waiting to fit into the graph: okg draft list")


# ---- argument parsing -----------------------------------------------------------

def parser():
    p = argparse.ArgumentParser(prog="okg", description="An ontological knowledge graph for agents.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", metavar="COMMAND")

    def add(name, fn, help, **kw):
        s = sub.add_parser(name, help=help, description=help, **kw)
        s.set_defaults(fn=fn)
        return s

    def body_args(s):
        s.add_argument("--body", help="body text")
        s.add_argument("--file", help="read the body from this file (- for stdin)")

    s = add("new", cmd_new, "create a node: okg new TYPE \"handle\" [--body …] --in ID")
    s.add_argument("type", help="region, project, node, directive, constraint, … (see `okg type`)")
    s.add_argument("handle", help="the shortest description that tells an agent whether to open it")
    body_args(s)
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID", help="parent region/project (repeatable)")
    s.add_argument("--link", action="append", metavar="TYPE:ID", help="typed edge from the new node, e.g. tracks:12")

    s = add("report", cmd_report, "store a report file as a node and get its id back")
    s.add_argument("path")
    s.add_argument("--handle", help="default: the first line of the file")
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID", help="default: this session's project")

    s = add("show", cmd_show, "show nodes; only what you have not already seen")
    s.add_argument("ids", type=node_id, nargs="+")
    s.add_argument("--part", help="comma list of: handle,flags,body,parents,children,links")
    s.add_argument("--lines", metavar="A-B", help="only these body lines")

    s = add("ls", cmd_ls, "list the children of a node (default: this session's project)")
    s.add_argument("id", type=node_id, nargs="?")

    s = add("search", cmd_search, "search handles and bodies under this session's project")
    s.add_argument("query", nargs="+")
    s.add_argument("--in", dest="into", type=node_id, metavar="ID", help="only inside this region/project")
    s.add_argument("--all", action="store_true", help="the whole graph")
    s.add_argument("--type")
    s.add_argument("--limit", type=int, default=20)

    s = add("edit", cmd_edit, "change a node's handle or body")
    s.add_argument("id", type=node_id)
    s.add_argument("--handle")
    body_args(s)
    s.add_argument("--replace", nargs=2, metavar=("OLD", "NEW"), help="replace one exact piece of the body")
    s.add_argument("--clean", action="store_true", help="clear tracked_is_dirty after bringing the node up to date")

    for name, help in (("link", "add a typed edge: okg link SRC TYPE DST"), ("unlink", "remove a typed edge")):
        s = add(name, cmd_link, help)
        s.add_argument("src", type=node_id)
        s.add_argument("type", help="contains, ref, tracks, depends_on, …")
        s.add_argument("dst", type=node_id)

    s = add("mv", cmd_mv, "move nodes into a region/project: okg mv ID… --to ID [--from ID]")
    s.add_argument("ids", type=node_id, nargs="+")
    s.add_argument("--to", type=node_id, required=True)
    s.add_argument("--from", dest="from_", type=node_id, help="leave other parents alone; default: replace all parents")

    s = add("flag", cmd_flag, "set flags: okg flag ID key=value …  (key= removes it)")
    s.add_argument("id", type=node_id)
    s.add_argument("flags", nargs="+", metavar="KEY=VALUE")

    s = add("rm", cmd_rm, "delete a node")
    s.add_argument("id", type=node_id)

    s = add("draft", cmd_draft, "changes that were rejected for size: list, show, edit, land, drop")
    s.add_argument("action", nargs="?", default="list", choices=["list", "show", "edit", "land", "drop"])
    s.add_argument("id", type=int, nargs="?")
    s.add_argument("--handle")
    body_args(s)
    s.add_argument("--in", dest="into", type=node_id, action="append", metavar="ID")

    add("dirty", cmd_dirty, "nodes whose tracked sources changed")
    s = add("forget", cmd_forget, "reset what this agent has seen (all nodes, or one)")
    s.add_argument("id", type=node_id, nargs="?")
    add("projects", cmd_projects, "list projects")
    s = add("use", cmd_use, "link this session, and this folder, to a project")
    s.add_argument("id", type=node_id)
    s = add("type", cmd_type, "list node and edge types, or add your own from YAML")
    s.add_argument("action", nargs="?", default="list", choices=["list", "add"])
    s.add_argument("file", nargs="?")
    s = add("config", cmd_config, "where the graph lives: okg config db postgresql://… | embedded")
    s.add_argument("key", nargs="?", choices=["db"])
    s.add_argument("value", nargs="?")
    add("status", cmd_status, "where the graph lives and what is in it")
    add("stop", cmd_stop, "stop the embedded Postgres server (it restarts on next use)")
    add("export", cmd_export, "print the whole graph as JSON")
    s = add("import", cmd_import, "load an export into an empty graph")
    s.add_argument("file")
    return p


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
    from .graph import OkgError

    try:
        args.fn(args)
    except OkgError as e:
        sys.exit(f"okg: {e}")
    except FileNotFoundError as e:
        sys.exit(f"okg: no such file: {e.filename}")


if __name__ == "__main__":
    main()
