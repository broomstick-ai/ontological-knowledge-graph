# OKG: ontological knowledge graph

A knowledge graph for AI agents, built for drilling down.

All knowledge lives in one graph. Projects and regions sit on top of it as a way in: an agent opens a project, sees the one-line handles of what is inside, opens a region, and so on, reading only what it needs. There are no embeddings; finding things is done by structure and keywords.

It is one command, `okg`, a small plugin for Claude Code, and one SQLite file.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/broomstick-ai/ontological-knowledge-graph/main/install.sh | sh
```

You need Python 3.9 or newer, which Macs and most Linux machines already have. This installs once for the whole computer, into `~/.okg`, and adds the Claude Code plugin if Claude Code is installed. Run it again to upgrade.

Then open Claude Code in any project folder and say:

> set up okg for this project

From then on, every session in that folder starts with the project's knowledge in view, and your agents search it and add to it as they work. You can ask things like "what do we know about the billing bug?" or "remember that we deploy on Fridays".

## How it works

**Nodes.** Each piece of knowledge is a node with three parts: a *handle* (one line, tweet-sized, saying what it is), a *body* (the full text), and *flags* (small markers that change how the tool treats it).

**Regions and projects.** A region is a node that holds other nodes, like a folder that things can be in more than once. A project is the entry point: each session is linked to one. Opening a project or region shows the handles of what is inside, so an agent can decide what to open without reading any of it. Regions can overlap, and a project can hold other projects or share regions with them.

**One graph underneath.** Regions are only for finding your way. Underneath, every node sits in one graph and any node can link to any other. Writing `[[12]]` in a body links to node 12.

**Size limits keep it readable.** A handle, a body, and the contents of one region each have a size limit. When a region fills up, the next addition is not written. It is held as a *draft* until there is room, and a dedicated *ontologist* agent reorganises the region into smaller ones.

**Nothing is shown twice.** OKG records which parts of which nodes each agent has seen, and never repeats them unless they changed. When Claude Code compacts a long conversation, the record resets, because the agent has lost what it saw.

**Every change is a version.** Node 12 at its third change is `12:3`. Old versions are kept with the time and the agent that wrote them, so you can see what changed, when, and by whom.

**Notes that keep themselves honest.** If node A *tracks* node B, then when B gets a new version A is listed as out of date, with the exact difference to read.

**Rules.** Directives ("always do this") and constraints ("never do that") are short nodes you set on a project or region. Every agent working anywhere beneath it is shown them.

**Reports go in the graph.** Instead of leaving report files around, agents run `okg report file.md` and pass on the node id they get back.

**Two agents, one node.** An agent can only edit a node it has read in its current state. If someone else changed it in the meantime, the edit is refused until the agent reads it again.

## Commands

Your agents run these for you, but they are plain enough to use by hand. Ids are numbers.

| | |
|---|---|
| `okg new project "Name"` then `okg use ID` | start a project and link this folder to it |
| `okg ls [ID]` | what is inside the project, or a region |
| `okg show ID` | read a node |
| `okg route words` | which regions to open for these words |
| `okg find words` | which nodes match, and where they live |
| `okg q '(1)-[:contains*]->(n ~"words")'` | graph query (see `okg q --help`) |
| `okg new node "handle" --body "text" --in ID` | add knowledge to a region or project |
| `okg batch file.yaml` | add several nodes at once, citing each other |
| `okg new directive "rule" --body "text" --in ID` | add a rule (or `constraint`) |
| `okg report file.md` | store a report, get a node id |
| `okg edit ID --handle … / --body … / --replace OLD NEW` | change a node |
| `okg link A tracks B`, `okg link A depends_on B` | typed links |
| `okg mv ID --to REGION` | put a node in another region as well |
| `okg recut PARENT "new region" CHILD…` | split a full region in one step |
| `okg draft` | changes waiting for room |
| `okg dirty` | nodes that are out of date with what they track |
| `okg history ID`, `okg diff ID`, `okg show ID:2` | versions |
| `okg log` | what each agent has been doing |
| `okg status` | where the graph lives and how big it is |

`okg --help` lists the rest.

## Limits

Sizes are in characters. These are the defaults.

| Limit | Default |
|---|---|
| one handle | 280 |
| one body | 10,000 (directives and constraints: 4,000) |
| all handles inside one region or project | 16,000 |
| all bodies inside one region or project | 400,000 |
| number of nodes inside one region or project | no limit |
| the listing shown when you open a region or project | 16,000 |
| what one command prints before holding the rest for the next | 24,000 |

Change them for a whole type in a YAML file (below), or for one node: `okg flag 12 limit.children_count=50`.

## Sharing and closing projects

There is one graph, so projects can share: put the same region in two projects, or link from a node in one to a node in another.

Two flags on a project control its boundary. Both are on by default.

| | |
|---|---|
| `okg flag ID egress_open=false` | nothing outside may link to, contain, or see what is inside |
| `okg flag ID ingress_open=false` | nothing inside may link to, or contain, anything outside |

"Inside" means everything the project contains, at any depth. A private project that builds on shared knowledge is `egress_open=false` with ingress left open.

## Where the graph lives

By default it is one file on your machine: `~/.okg/graph.db` (SQLite). There is nothing to run and nothing to set up.

To share one graph between machines or teammates, point OKG at any Postgres database:

```sh
okg export > graph.json                          # optional: take your graph with you
okg config db postgresql://user:password@host/dbname
okg import graph.json
```

`okg config db sqlite` switches back. In Postgres, OKG keeps its tables in their own `okg2` schema.

## Your own types

Out of the box there are two kinds of container (`region`, `project`), four kinds of node (`node`, `report`, `directive`, `constraint`) and four kinds of link (`contains`, `ref`, `tracks`, `depends_on`). Add more only when your work needs them to behave differently, for example a `client` container:

```yaml
# my-types.yaml
nodes:
  client:
    ontological: true            # it contains other nodes
    description: A customer and everything we know about them
    limits: {children_count: 200}
  decision:
    description: A decision and why it was made
    body_in_children: true       # show the body when listing the parent
    shown_to_descendants: true   # and to agents working anywhere beneath the parent
    limits: {body_chars: 2000}
edges:
  supersedes:
    acyclic: true                # refuse loops
  summarises:
    on_target_change: summary_is_stale   # the source is out of date when the target changes
```

```sh
okg type add my-types.yaml
```

The built-in types are defined the same way, in [okg/types.yaml](okg/types.yaml).

## Good to know

- Finding things uses keywords only. That is on purpose: the structure is meant to do the work.
- Do not pipe `okg` output through `head` or `grep`. OKG assumes that what it printed was read.
- The ontologist agent can only reorganise regions and projects. It cannot rewrite your knowledge.
- Everything must be reachable from a project, so nothing gets lost in a corner of the graph.
- To remove OKG: `claude plugin uninstall okg@okg`, then delete `~/.okg` and `~/.local/bin/okg`.

## Development

```sh
git clone https://github.com/broomstick-ai/ontological-knowledge-graph && cd ontological-knowledge-graph
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover tests
```

The whole tool is four small files in [okg/](okg): `db.py` (storage), `graph.py` (rules, versions, limits, drafts), `view.py` (what each agent has seen, find, route, queries), `cli.py` (commands and hooks). The Claude Code plugin is in [plugin/](plugin).

MIT licence.
