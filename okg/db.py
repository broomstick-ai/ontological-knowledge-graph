"""Where the graph lives: config, connection, schema, type templates, export/import."""
import json
import os
import pathlib

import psycopg
import yaml
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

HOME = pathlib.Path(os.environ.get("OKG_HOME", "~/.okg")).expanduser()
CONFIG = HOME / "config.yaml"
BUILTIN_TYPES = pathlib.Path(__file__).with_name("types.yaml")

SCHEMA = """
create schema if not exists okg;
set search_path to okg;
create table if not exists types (
  kind text not null, name text not null, spec jsonb not null, primary key (kind, name));
create table if not exists nodes (
  id bigserial primary key,
  type text not null,
  handle text not null,
  body text not null default '',
  flags jsonb not null default '{}',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  tsv tsvector generated always as (to_tsvector('english', handle || ' ' || body)) stored);
create index if not exists nodes_tsv on nodes using gin (tsv);
create table if not exists edges (
  src bigint not null references nodes on delete cascade,
  dst bigint not null references nodes on delete cascade,
  type text not null,
  origin text not null default 'manual',   -- 'manual' or 'body' (extracted from [[refs]])
  primary key (src, dst, type, origin));
create index if not exists edges_dst on edges (dst);
create table if not exists views (
  agent text not null,
  node bigint not null references nodes on delete cascade,
  part text not null, hash text not null, spans jsonb,
  primary key (agent, node, part));
create table if not exists sessions (
  session text primary key,
  project bigint not null references nodes on delete cascade,
  updated_at timestamptz not null default now());
create table if not exists drafts (
  id bigserial primary key, agent text, op jsonb not null, errors jsonb not null,
  created_at timestamptz not null default now());
"""


def config():
    return (yaml.safe_load(CONFIG.read_text()) or {}) if CONFIG.exists() else {}


def save_config(cfg):
    HOME.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(yaml.safe_dump(cfg))


def database_url():
    """A Postgres URL from the environment or config, else the embedded server."""
    url = os.environ.get("OKG_DATABASE_URL") or config().get("database_url")
    if url:
        return url
    import pgserver  # bundled Postgres: starts for this command, stops when the last okg command using it exits

    HOME.mkdir(parents=True, exist_ok=True)
    global _server  # keep the handle alive until this process exits
    _server = pgserver.get_server(HOME / "pgdata")
    return _server.get_uri()


def connect():
    conn = psycopg.connect(database_url(), row_factory=dict_row, autocommit=True)
    if conn.execute("select to_regclass('okg.drafts') r").fetchone()["r"] is None:
        conn.execute(SCHEMA)
        conn.execute("set search_path to okg")
        load_types(conn, yaml.safe_load(BUILTIN_TYPES.read_text()))
    conn.execute("set search_path to okg")
    return conn


def load_types(conn, doc):
    """Upsert a types template (same shape as types.yaml). Returns what was loaded."""
    loaded = []
    rows = [("limits", "default", doc.get("limits"))]
    rows += [("node", k, v or {}) for k, v in (doc.get("nodes") or {}).items()]
    rows += [("edge", k, v or {}) for k, v in (doc.get("edges") or {}).items()]
    for kind, name, spec in rows:
        if spec is None:
            continue
        conn.execute(
            "insert into types values (%s,%s,%s) on conflict (kind,name) do update "
            "set spec = case when excluded.kind = 'limits' then types.spec || excluded.spec else excluded.spec end",
            (kind, name, Jsonb(spec)),
        )
        loaded.append(f"{kind} {name}")
    return loaded


def export(conn):
    q = lambda sql: conn.execute(sql).fetchall()
    return json.dumps(
        {
            "types": q("select kind, name, spec from types"),
            "nodes": q("select id, type, handle, body, flags from nodes order by id"),
            "edges": q("select src, dst, type, origin from edges"),
        },
        indent=1,
    )


def import_(conn, text):
    data = json.loads(text)
    with conn.transaction():
        if conn.execute("select 1 from nodes limit 1").fetchone():
            raise SystemExit("okg: import needs an empty graph (this one already has nodes)")
        for t in data["types"]:
            conn.execute(
                "insert into types values (%s,%s,%s) on conflict (kind,name) do update set spec = excluded.spec",
                (t["kind"], t["name"], Jsonb(t["spec"])),
            )
        for n in data["nodes"]:
            conn.execute(
                "insert into nodes (id,type,handle,body,flags) values (%s,%s,%s,%s,%s)",
                (n["id"], n["type"], n["handle"], n["body"], Jsonb(n["flags"])),
            )
        for e in data["edges"]:
            conn.execute("insert into edges values (%s,%s,%s,%s)", (e["src"], e["dst"], e["type"], e["origin"]))
        conn.execute("select setval('nodes_id_seq', (select coalesce(max(id), 1) from nodes))")
    return len(data["nodes"]), len(data["edges"])
