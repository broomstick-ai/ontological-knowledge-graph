---
name: okg
description: Shared long-term memory for this project, kept in a knowledge graph (the `okg` command). Use it before researching something the project may already know, when you learn something worth keeping, when you would otherwise write notes or an intermediate report to a file, and when the user says "remember", "what do we know about", or asks to set up okg.
---

# OKG: the project's knowledge graph

`okg` is a command you run in Bash. It holds one graph of knowledge shared by every agent and session. Your session is linked to a **project**, and the project's contents were shown to you when the session started.

## What is in the graph

- A **node** has a *handle* (one line saying what it is, so a reader can decide whether to open it), a *body* (prose), and *flags*.
- **Regions** and **projects** are nodes that contain other nodes. They exist for navigation: open a region to see its children's handles, then open only what you need. A node can sit in several regions, and regions may overlap.
- A body can mention other nodes as `[[12]]`. Each mention becomes a link. `[[tracks:12]]` and `[[depends_on:12]]` make typed links.
- **Directives** and **constraints** are short rules attached to a project or region. If one is shown to you, follow it.

Ids are plain numbers. Lines look like `12 [region] Auth: login, tokens, sessions`.

## Reading

```
okg ls                 # children of your project
okg ls 12              # children of region 12
okg show 12 15         # everything about nodes 12 and 15
okg show 15 --part body --lines 40-90
okg search token rotation        # under your project (add --in 12, --type report, or --all)
```

okg never shows you the same thing twice. A `·` in place of a handle, or a line saying a part was "already shown to you", means it is unchanged and already earlier in your context. If you really need it again, `okg forget 12` and show it again.

Drill down instead of reading widely: project, then region, then node. Search when you do not know where something lives.

## Writing

Record what a future agent would otherwise have to rediscover: decisions and their reasons, how something works, where things are, what failed and why.

```
okg new node "JWT keys rotate nightly at 02:00 via cron" --file notes.md --in 12
okg new region "Auth: login, tokens, sessions" --in 1
okg edit 15 --replace "old text" "new text"      # or --handle, --body, --file
okg link 15 tracks 9        # 15 must be revisited when 9 changes
okg link 15 depends_on 9    # 15 needs 9 first (never a cycle)
okg mv 15 --to 14           # move into another region (add --from 12 to keep other parents)
```

- **Search before creating**, and update an existing node instead of adding a near copy.
- **Handles** are the most read text in the graph. Make each one specific and self-contained: say the fact, not the topic ("Refunds are capped at 90 days", not "Refund notes").
- **Put a node where a reader would look for it** with `--in`. A node may also hang off another node by a link or a `[[mention]]` alone, but every node must be reachable from a project.
- **Link freely.** Mention related nodes in the body with `[[id]]`.
- Use `tracks` when a node restates or depends on another node's content. When the other one changes, yours is flagged `tracked_is_dirty` (see `okg dirty`). Bring it up to date, then `okg edit ID … --clean`.

## Reports go in the graph, not in files

When you produce an intermediate report or findings, write it to a file in your scratch space and run:

```
okg report findings.md --in 12
```

It returns a node id. Pass that id on (to the user, a parent agent, or other nodes as `[[id]]`) instead of a file path. Without `--in` it lands in the project.

## Directives and constraints

```
okg new directive "Run the migration check before any schema change" --body "…" --in 1
okg new constraint "Never log raw tokens" --body "…" --in 12
```

They are capped at about 1,000 tokens and are shown in full to every agent that views the parent. Keep them to the rule itself and link to other nodes for the background: `Why: [[15]]`. Create them when the user states a rule; do not invent rules.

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

## Setting up a project (when the session is not linked)

```
okg projects                              # what exists
okg new project "Acme API: billing backend" --body "what this project is"
okg use 1                                 # links this session and this folder
```

A project can contain other projects and can share regions and nodes with them: `okg link 1 contains 7`.

`okg type` lists the node and edge types that exist here. `okg --help` lists every command.
