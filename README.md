# Ordo

Ordo is a Herdr orchestration procedure for coding agents. Angel orchestrates;
a foreman runs one task family with planner, worker, reviewer and scout panes
under it. Children are real Herdr panes with registry records, not in-session
subagents. Research work is the scout role; there is no separate "researcher".

## One family

```mermaid
graph TD
    A[Angel] --> F["foreman-<slug>"]
    F --> P[planner]
    F --> W2["worker (slice -2)"]
    F --> W3["worker (slice -3)"]
    F --> R[reviewer]
    F --> S[scout]
    P -.-> S
    W2 -.-> S
    W3 -.-> S
    R -.-> S
```

An Angel tree can hold several families at once. Workers are parallel slices
of one task, each with its own brief; the scout does read-only research for
any of them.

## Quick start

Run from the repo root.

```sh
# spawn a foreman for one task family in its own tab
# (a foreman needs a scope, or --no-scope "<reason>")
python3 scripts/orq.py spawn foreman my-task --no-scope "single-slice task"

# read or update the family's registry record (locked)
python3 scripts/orq.py registry get my-task

# write a brief file and print the dispatch line (body on stdin)
python3 scripts/orq.py brief foreman my-task < brief.md

# prompt the live agent, and prove it started
python3 scripts/orq.py dispatch foreman my-task

# ensure this tree's event watcher is running (daemon)
python3 scripts/orq.py watch --restart

# run acceptance in the record's worktree (pre-land); prints exit/head/tree/worktree
python3 scripts/orq.py verify my-task

# land a commit on green (verified, staged, retired), or init green
python3 scripts/orq.py land my-task --commit <ref>
```

## Where to read more

- `SKILL.md` - core procedure for every role.
- `ORCHESTRATION.md` - the orchestrator half (Angel and foreman).
- `agents/` - role profiles: angel, foreman, planner, reviewer, scout, worker.
