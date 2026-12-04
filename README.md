# OKG: ontological knowledge graph

A memory for your AI agents that stays small enough to read.

Agents forget everything between sessions, and the usual fix (a growing pile of notes files) ends with the agent reading far too much or missing the one note that mattered. OKG keeps what your agents learn in one graph and lets them **drill down** to the part they need: project, then region, then node. They read a few short lines at each step instead of the whole pile.

It is one command, `okg`, one small plugin for Claude Code, and a database that runs by itself on your machine.

## Install

```sh
curl -fsSL https://raw.githubusercontent.com/broomstick-ai/ontological-knowledge-graph/main/install.sh | sh
```

You need Python 3.9 or newer, which Macs and most Linux machines already have. This installs once for the whole computer, into `~/.okg`, and adds the Claude Code plugin if Claude Code is installed.

Then open Claude Code in any project folder and say:

> set up okg for this project

That is the whole setup. From then on, every session in that folder starts with the project's memory in view, and your agents search it and add to it as they work. You can ask things like "what do we know about the billing bug?" or "remember that we deploy on Fridays".

## How it works

**Nodes.** Each piece of knowledge is a node with three parts: a *handle* (one line saying what it is), a *body* (the full text), and *flags* (small markers the tool uses, such as "needs updating").

**Regions and projects.** A region is a node that holds other nodes, like a folder that things can be in more than once. A project is the entry point: each session is linked to one. Opening a project or region shows the handles of what is inside, so an agent can decide what to open without reading any of it. Regions can overlap, and a project can hold other projects or share regions with them, which is how knowledge is shared between projects.

**One graph underneath.** Regions are only for finding your way. Underneath, every node sits in one graph and any node can link to any other. Writing `[[12]]` in a body links to node 12.

**Size limits keep it readable.** A handle, a body, and the contents of one region each have a size limit. When a region fills up, the next addition is not written. It is held as a *draft* until there is room, and a dedicated *ontologist* agent can reorganise the region into smaller ones. This is what stops the memory turning back into a pile.

**Nothing is shown twice.** OKG records which parts of which nodes each agent has seen, and never repeats them unless they changed. When Claude Code compacts a long conversation, the record resets, because the agent has lost what it saw.

**Notes that keep themselves honest.** If node A says "A tracks B", then whenever B changes, A is flagged as possibly out of date.

**Reports go in the graph.** Instead of leaving report files around, agents run `okg report file.md` and pass on the node id they get back.

**Rules.** Directives ("always do this") and constraints ("never do that") are short nodes you attach to a project or region. Every agent working there is shown them in full.

## Commands

Your agents run these for you, but they are plain enough to use by hand. Ids are numbers.

| | |
|---|---|
| `okg new project "Name"` then `okg use ID` | start a project and link this folder to it |
| `okg ls [ID]` | what is inside the project, or a region |
| `okg show ID` | read a node |
| `okg search words` | find nodes under the project |
| `okg new node "handle" --body "text" --in ID` | add knowledge to a region or project |
| `okg new region "handle" --in ID` | add a region |
| `okg new directive "rule" --body "text" --in ID` | add a rule (or `constraint`) |
| `okg report file.md` | store a report, get a node id |
| `okg edit ID --handle … / --body … / --file …` | change a node |
| `okg link A tracks B`, `okg link A depends_on B` | typed links |
| `okg mv ID --to REGION` | move a node |
| `okg draft` | changes waiting for room |
| `okg dirty` | nodes flagged as possibly out of date |
| `okg status` | where the graph lives and how big it is |

`okg --help` lists the rest.

## Limits

Sizes are in tokens (about 4 characters each). These are the defaults.

| Limit | Default |
|---|---|
| one handle | 256 |
| one body | 10,000 (directives and constraints: 1,000) |
| all handles inside one region or project | 4,000 |
| all bodies inside one region or project | 100,000 |
| number of nodes inside one region or project | no limit |
| the listing shown when you open a region or project | 10,000 |

Change them for a whole type in a YAML file (below), or for one node: `okg flag 12 limit.children_count=50`.

## Where the graph lives

By default it lives on your machine, in a Postgres database that OKG starts and manages itself (`~/.okg/pgdata`). There is nothing to set up.

To share one graph between machines or teammates, point OKG at any Postgres database:

```sh
okg export > graph.json                          # optional: take your graph with you
okg config db postgresql://user:password@host/dbname
okg import graph.json
```

`okg config db embedded` switches back. OKG keeps its tables in their own `okg` schema.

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
    limits: {body_tokens: 500}
edges:
  supersedes:
    acyclic: true                # refuse loops
  summarises:
    on_target_change: summary_is_stale   # flag the source when the target changes
```

```sh
okg type add my-types.yaml
```

The built-in types are defined the same way, in [okg/types.yaml](okg/types.yaml).

## Good to know

- Token counts are estimates (characters divided by 4).
- The built-in database keeps running in the background so that `okg` answers quickly. `okg stop` stops it; it starts again on the next use.
- The ontologist agent can only reorganise regions and projects. It cannot rewrite your knowledge.
- Everything must be reachable from a project, so nothing gets lost in a corner of the graph.
- To remove OKG: `claude plugin uninstall okg@okg`, `okg stop`, then delete `~/.okg` and `~/.local/bin/okg`.

## Development

```sh
git clone https://github.com/broomstick-ai/ontological-knowledge-graph && cd ontological-knowledge-graph
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover tests
```

The whole tool is four small files in [okg/](okg): `db.py` (storage), `graph.py` (rules, limits, drafts), `view.py` (what each agent has seen), `cli.py` (commands and hooks). The Claude Code plugin is in [plugin/](plugin).

MIT licence.
