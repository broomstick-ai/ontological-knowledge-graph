"""Where the graph lives.

By default: one SQLite file, ~/.okg/graph.db. Nothing to run, nothing to set up.
To share a graph: any Postgres database (`okg config db postgresql://...`).
Both are driven through the small Store class below, using SQL that both understand.
"""
import contextlib
import datetime
import json
import os
import pathlib
import sqlite3

import yaml

HOME = pathlib.Path(os.environ.get("OKG_HOME", "~/.okg")).expanduser()
CONFIG = HOME / "config.yaml"
BUILTIN_TYPES = pathlib.Path(__file__).with_name("types.yaml")
TABLES = ("types", "nodes", "history", "edges", "drafts")  # what export/import carries

SCHEMA = """
create table if not exists types (kind text not null, name text not null, spec text not null, primary key (kind, name));
create table if not exists nodes (
  id bigint primary key, version bigint not null, type text not null, handle text not null,
  body text not null, flags text not null, at text not null, agent text);
create table if not exists history (
  id bigint not null, version bigint not null, type text, handle text, body text, flags text,
  deleted integer not null default 0, at text not null, agent text, primary key (id, version));
create table if not exists edges (
  src bigint not null, dst bigint not null, type text not null, origin text not null,
  synced bigint, primary key (src, dst, type, origin));
create index if not exists edges_dst on edges (dst);
create table if not exists views (agent text not null, node bigint not null, part text not null, hash text not null,
  primary key (agent, node, part));
create table if not exists agents (agent text primary key, session text, last_at text, ended_at text);
create table if not exists sessions (session text primary key, project bigint not null, at text);
create table if not exists drafts (id bigint primary key, agent text, op text not null, errors text not null, at text);
create table if not exists log (at text not null, agent text, kind text, detail text);
"""


def now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(days):
    then = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    return then.strftime("%Y-%m-%dT%H:%M:%SZ")


def ins(ids):
    """SQL for `in (...)` with one placeholder per id."""
    return "(" + ",".join("?" * len(ids)) + ")" if ids else "(NULL)"


def chunks(ids, size=500):
    ids = list(ids)
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def config():
    return (yaml.safe_load(CONFIG.read_text()) or {}) if CONFIG.exists() else {}


def save_config(cfg):
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(yaml.safe_dump(cfg))


def database_url():
    return os.environ.get("OKG_DATABASE_URL") or config().get("database_url")


class Abort(Exception):
    """Raised inside a transaction to roll it back on purpose."""


class Store:
    def __init__(self, url=None):
        self.pg = bool(url)
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            self.conn = psycopg.connect(url, row_factory=dict_row, autocommit=True)
            self.conn.execute("create schema if not exists okg2")
            self.conn.execute("set search_path to okg2")
            self.conflicts = (psycopg.errors.DeadlockDetected, psycopg.errors.UniqueViolation)
            if self.q("select to_regclass('okg2.log') r")[0]["r"] is None:
                self.conn.execute(SCHEMA + "create sequence if not exists node_ids;")
                self._seed()
        else:
            HOME.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(str(HOME / "graph.db"), isolation_level=None, timeout=60)
            self.conn.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
            self.conn.execute("pragma journal_mode = wal")
            self.conflicts = ()
            if not self.q("select 1 from sqlite_master where name = 'log'"):
                self.conn.executescript(SCHEMA)
                self._seed()

    def _seed(self):
        if not self.q("select 1 from types limit 1"):
            load_types(self, yaml.safe_load(BUILTIN_TYPES.read_text()))

    def q(self, sql, *args):
        cur = self.conn.execute(sql.replace("?", "%s") if self.pg else sql, args)
        return cur.fetchall() if cur.description else []

    @contextlib.contextmanager
    def tx(self):
        # SQLite lets one writer in at a time for the whole file, so `begin immediate` is the only lock needed.
        self.conn.execute("begin" if self.pg else "begin immediate")
        try:
            yield
        except BaseException:
            self.conn.execute("rollback")
            raise
        self.conn.execute("commit")

    def lock(self, keys=(), everything=False):
        """Postgres only. Writers share the graph and lock just the nodes they change;
        a change that could break a graph-wide rule takes the whole graph instead."""
        if not self.pg:
            return
        if everything:
            self.q("select pg_advisory_xact_lock(7411, 0)")
            return
        self.q("select pg_advisory_xact_lock_shared(7411, 0)")
        for key in sorted(set(keys)):
            self.q("select pg_advisory_xact_lock(7412, ?)", int(key) % 2147483647)

    def new_node_id(self):
        if self.pg:  # a sequence never blocks; a rejected change leaves a gap in the numbers
            return self.q("select nextval('node_ids') id")[0]["id"]
        return (self.q("select max(id) m from history")[0]["m"] or 0) + 1


def connect():
    return Store(database_url())


def load_types(store, doc):
    """Add or replace types from a template (same shape as types.yaml). Returns what was loaded."""
    loaded = []
    if doc.get("limits"):
        old = store.q("select spec from types where kind = 'limits'")
        doc = dict(doc, limits=dict(json.loads(old[0]["spec"]) if old else {}, **doc["limits"]))
    rows = [("limits", "default", doc.get("limits"))]
    rows += [("node", k, v or {}) for k, v in (doc.get("nodes") or {}).items()]
    rows += [("edge", k, v or {}) for k, v in (doc.get("edges") or {}).items()]
    for kind, name, spec in rows:
        if spec is None:
            continue
        store.q("insert into types values (?,?,?) on conflict (kind, name) do update set spec = excluded.spec",
                kind, name, json.dumps(spec))
        loaded.append(f"{kind} {name}")
    return loaded


def export(store):
    return json.dumps({"format": 2, **{t: store.q(f"select * from {t}") for t in TABLES}}, indent=1)


def import_(store, text):
    """Load an export into an empty graph. Also reads exports from okg 0.1."""
    data = json.loads(text)
    if store.q("select 1 from history limit 1"):
        raise SystemExit("okg: import needs an empty graph (this one already has nodes)")
    stamp = now()
    with store.tx():
        if data.get("format") == 2:
            for table in TABLES:
                if table == "types":
                    store.q("delete from types")
                for row in data.get(table, []):
                    store.q(f"insert into {table} ({','.join(row)}) values {ins(row)}", *row.values())
        else:  # 0.1: limits were in tokens (4 characters each); built-in types are replaced by the current ones
            chars = lambda d: {k.replace("_tokens", "_chars"): v * 4 if k.endswith("_tokens") and v else v for k, v in d.items()}
            have = {(r["kind"], r["name"]) for r in store.q("select kind, name from types")}
            for t in data.get("types", []):
                if t["kind"] in ("node", "edge") and (t["kind"], t["name"]) not in have:
                    spec = dict(t["spec"], **({"limits": chars(t["spec"]["limits"])} if t["spec"].get("limits") else {}))
                    store.q("insert into types values (?,?,?)", t["kind"], t["name"], json.dumps(spec))
            for n in data["nodes"]:
                flags = chars({k: v for k, v in (n.get("flags") or {}).items() if k != "tracked_is_dirty"})
                row = (n["id"], 1, n["type"], n["handle"], n["body"], json.dumps(flags))
                store.q("insert into nodes values (?,?,?,?,?,?,?,?)", *row, stamp, "import")
                store.q("insert into history values (?,?,?,?,?,?,0,?,?)", *row, stamp, "import")
            for e in data["edges"]:
                store.q("insert into edges values (?,?,?,?,1)", e["src"], e["dst"], e["type"], e["origin"])
        if store.pg:
            store.q("select setval('node_ids', (select coalesce(max(id), 1) from history))")
    return len(data["nodes"]), len(data["edges"])
