---
name: okg
description: Shared long-term memory for this project, kept in a knowledge graph (the `okg` command). Use it before researching something the project may already know, when you learn something worth keeping, when you would otherwise write notes or an intermediate report to a file, and when the user says "remember", "what do we know about", or asks to set up okg.
---

# OKG: the project's knowledge graph

`okg` is a command you run in Bash. It holds one graph of knowledge shared by every agent and session. Your session is linked to a **project**, and the project's contents were shown to you when the session started.

Run okg commands plainly. Do not pipe their output through `head`, `tail` or `grep`: okg remembers what it has shown you, so anything you cut off is lost to you.

## What is in the graph

- A **node** has a *handle* (one line, at most 280 characters, that lets a reader decide whether to open it), a *body* (prose, at most 10,000 characters) and *flags*.
- **Regions** and **projects** are nodes that contain other nodes. They exist for navigation: open a region to see its children's handles, then open only what you need. A node can sit in several regions, and regions may overlap.
- A body can mention other nodes as `[[12]]`. Each mention becomes a link. `[[tracks:12]]` and `[[depends_on:12]]` make typed links.
- **Directives** and **constraints** are short rules set on a project or region. They are shown to you once when you view anything beneath them. Follow them.
- Every change makes a new **version** of the node (`12:3` is version 3 of node 12). Nothing is lost.

Ids are plain numbers. Lines look like `12 [region] Auth: login, tokens, sessions`.

## Reading

```
okg ls                 # children of your project
okg ls 12 14           # children of regions 12 and 14
okg show 15            # everything about node 15 that you have not already seen
okg route token expiry # which regions are most worth opening for these words
okg find token expiry  # which nodes match best, and where each lives
```

Drill down instead of reading widely: project, then region, then node. Use `route` when you do not know where something lives or where a new node belongs, and `find` when you want the node itself. `--in 12` limits either to one region; `--all` covers the whole graph.

okg never shows you the same thing twice. A `·` in place of a handle, or a line saying a part was "already shown to you", means it is unchanged and already earlier in your context. If output ends with "page full", run the same command again for the rest. If you really need something again, `okg forget 12` and show it.

For questions about structure there is a small query language (`okg q --help`):

```
okg q '(1)-[:contains*]->(n:node ~"token expiry")'   # nodes anywhere under 1 matching the words
okg q '(12)<-[:tracks]-(n)'                          # what tracks node 12
```

## Writing

Record what a future agent would otherwise have to rediscover: decisions and their reasons, how something works, where things are, what failed and why.

```
okg new node "JWT keys rotate nightly at 02:00 via cron" --in 12 --file - <<'EOF'
Body text here. Mention related nodes as [[15]].
EOF
okg new region "Auth: login, tokens, sessions" --in 1
okg edit 15 --replace "old text" "new text"      # or --handle, --body, --file
okg link 15 tracks 9        # 15 must be revisited when 9 changes
okg link 15 depends_on 9    # 15 needs 9 first (never a cycle)
okg mv 15 --to 14           # also put 15 in region 14 (add --from 12 to take it out of 12)
```

To create several nodes at once, especially nodes that cite each other, use one batch instead of many commands. Inside a batch, `[[@name]]` refers to another node of the same batch:

```
okg batch - <<'EOF'
- name: rot
  handle: JWT keys rotate nightly at 02:00 via cron
  body: The cache follows this, see [[@ttl]].
  in: 12
- name: ttl
  handle: Token cache TTL equals the key rotation period
  body: Must match [[tracks:@rot]].
  in: 12
EOF
```

- **Look before creating** (`okg find`), and update an existing node instead of adding a near copy.
- **You can only edit what you have read as it is now.** If okg says a node changed since you read it, `okg show` it and edit again. This is how two agents avoid overwriting each other.
- **Handles** are the most read text in the graph. Make each one specific and self-contained: state the fact, not the topic ("Refunds are capped at 90 days", not "Refund notes").
- **Put a node where a reader would look for it** with `--in` (`okg route` suggests where). A node may also hang off another node by a link or a `[[mention]]` alone, but every node must be reachable from a project.
- **Link freely.** Mention related nodes in the body with `[[id]]`.
- Use `tracks` when a node restates or depends on another node's content. When the other one gets a new version, yours shows as dirty (`okg dirty` lists them with the diff to read). Bring it up to date, then `okg edit ID … --clean`.

## Reports go in the graph, not in files

When you produce an intermediate report or findings, store it with:

```
okg report findings.md --in 12        # or: okg report - --handle "…" --in 12 <<'EOF' … EOF
```

It returns a node id. Pass that id on (to the user, a parent agent, or other nodes as `[[id]]`) instead of a file path. A long report is split into linked parts automatically. Without `--in` it lands in the project.

## Directives and constraints

```
okg new directive "Run the migration check before any schema change" --body "…" --in 1
okg new constraint "Never log raw tokens" --body "…" --in 12
```

They are capped at 4,000 characters and shown in full to every agent working anywhere beneath the node they are set on. Keep them to the rule itself and link to other nodes for the background: `Why: [[15]]`. Create them when the user states a rule; do not invent rules.

## When a change is rejected (drafts)

Everything has a size limit: a handle, a body, and what one region or project may hold. A change that breaks a limit is **not written**. It is kept as a draft, and the message says exactly which limit and by how much.

```
okg draft                     # list drafts, checked against the graph as it is now
okg draft edit 3 --handle "shorter" | --file smaller.md | --in 14
okg draft land 3
```

- Too long: shorten it, or split it into several nodes that mention each other.
- A region or project is full: put your node in a more specific region (`--in`). If none fits, hand the job to the `okg:ontologist` agent, saying which node is full and which draft is waiting. It reorganises regions; then land your draft.
- Do not delete other knowledge to make room.

## History

```
okg history 15         # every version: when, by which agent, what changed
okg diff 15            # last change (or: okg diff 15 2 5)
okg show 15:2          # an old version
```

## Setting up a project (when the session is not linked)

```
okg projects                              # what exists
okg new project "Acme API: billing backend" --body "what this project is"
okg use 1                                 # links this session and this folder
```

A project can contain other projects and can share regions and nodes with them (`okg mv 7 --to 1`). Two flags on a project control its boundary, both true by default: `okg flag 1 egress_open=false` stops anything outside from linking to or seeing what is inside; `ingress_open=false` stops what is inside from linking to the outside.

`okg type` lists the node and edge types that exist here. `okg --help` lists every command.
