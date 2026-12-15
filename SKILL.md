# Ordo

Core procedure shared by every role. Orchestrator-only procedure — the Angel contract, task families and registry, routing, decomposition, spawn/dispatch and the watcher, model pins, landing, review gate, exception taxonomy, red flags — is in `ORCHESTRATION.md` beside this file: Angel and foreman read both; leaf roles (planner, worker, reviewer, scout) read this file only.

**Skill precedence.** Ordo stages (intake, planning, working, review, verify-at-landing) win over another skill's step order. Read another skill only for domain work no stage covers (Pi: read its `SKILL.md`, or `/skill:<name>` if Pi lists it).

## Shared role rules (every role)

Read this section and Token budget before your first tool call. Role profiles hold only what is role-specific.

1. **Shell reads.** Prefix with `rtk` (inside the ssh command on a remote host); no bare `ls`/`cat`/`rg`/`grep`/`git`/`cargo`. Proof (hashes, tests, exit codes) uses `rtk bypass <cmd>`; a compressed summary is never proof. The `read` tool is unfiltered: ranges only, never edit from a compressed view. Run `git status` before settling; a shell write outside your report path is a finding.
2. **Silent execution.** No prose between tool calls. Allowed text: tool calls, the report file, a brief-named progress file, and one final message of at most 3 lines. Prompting the parent pane and waiting for blocked/working status is a block signal, not narration (Pi has no question tool; only Angel has one).
3. **Report once.** Write the deliverable once, at close, to the report path the brief names, in one shell redirect (`cat` is denied; use `tee <path> <<'EOF'`). Mid-task commentary goes to `<name>.progress.md`, never the report path (a first file there reads as done). Header, first lines of every report:
   ```
   status: <role values>
   summary: <one line>
   head: <rtk bypass git rev-parse --short HEAD>
   worktree: <pwd>
   blocker: <none | one line, narrowed to one choice>
   ```
   A role may add fields (reviewer: `verdict:` after `status:`).
4. **Reads.** Start from the brief; its dossier is measured fact. Range-first (`offset`/`limit`), batch greps with alternation. Skip `node_modules`, vendor, `target`, `dist`, build output, lockfiles, generated code, other families' plans, and "understand the codebase" greps unless the brief names them. Where code and brief disagree, the code wins and the wrong fact is the briefer's.
5. **Facts.** Mark each fact `measured@<hash>` or `recalled`. A recalled fact that matters gets measured.
6. **Tool truth.** Deny-edit roles (foreman, planner, reviewer, scout) have `edit`/`write` off, but Pi has no shell deny and no per-action permission table: shell writes (`rm`/`mv`/`sed -i`/`tee`/`>`, herdr typed through `bash`) stay instruction-enforced. The only shell write allowed is the brief/report redirect (worker: its owned files plus the report).
7. **Spawn rights** come from the profile `subagents:` line (Angel: `foreman,planner`; foreman: `planner,reviewer,worker,scout`; worker/planner/reviewer: `scout`; scout: none). `orq.py spawn` refuses anything else, and a named caller spawns only inside its own family. A leaf may brief and dispatch itself only.
8. **Model.** Pins and overrides: `ORCHESTRATION.md` Model precedence. **Ponytail:** read its `SKILL.md` (or `/skill:ponytail` if listed) before work that changes code: the smallest change that fully solves it.
9. **Budgets.** Every artifact obeys Token budget.

## Token budget

POLICY, unmeasured, enforced by instruction. Caps are ceilings, not targets. Estimate tokens as bytes / 4.

| Item                                                                 | Cap (tokens) | About                |
| -------------------------------------------------------------------- | ------------ | -------------------- |
| One tool output entering context                                     | 2,000        | 8 KB, 200 lines      |
| Leaf final chat message                                              | 100          | 3 lines              |
| Angel work message (intake batch, dispatch notice, blocked question) | 400          | 1.6 KB               |
| Brief: scout / reviewer                                              | 500          | 2 KB                 |
| Brief: foreman (from Angel)                                          | 1,000        | 4 KB                 |
| Brief: worker / planner                                              | 1,500        | 6 KB                 |
| Settled-so-far paragraph                                             | 600          | 2.4 KB               |
| Report: scout                                                        | 1,500        | 6 KB, about 60 lines |
| Report: worker / foreman                                             | 2,000        | 8 KB                 |
| Report: reviewer                                                     | 2,500        | 10 KB                |
| Report: planner                                                      | 3,000        | 12 KB                |
| Angel consolidated report                                            | 800          | 3.2 KB               |
| Tool calls per turn, scout/planner/reviewer                          | 15 calls     |                      |
| Session context before `fresh`                                       | 60,000       | or 2 slices          |

Rules:

- **Self-check.** Run `rtk wc -c` on a brief before dispatch and a report before settle; bytes / 4 must not exceed the cap. `brief` prints sizes but never blocks.
- **Over cap.** (1) Replace payload with pointer `path:start-end`. (2) Cut narration and adjectives. (3) Still over: the slice is too big. Planner or foreman splits it; a worker or leaf reports `blocked` with the proposed cut. Never raise a cap inside a brief.
- **Never cut:** the header, acceptance output tail, Unknowns, Deferred. Command output in a report is the last 100 lines, failures first; the full log goes to the brief's scratch dir and is cited by path.
- **Call cap reached** (read-only roles): write the report with open items under Unknowns, or `status: blocked`.
- **Steps are the bill.** Every tool call re-sends the whole role context. So:
  1. Facts from scout, judgement from planner: a brief with `file:line` makes planning a few steps; "look around" makes it twenty. No dossier: scout first.
  2. Reviewer gets the pack path and exact questions, never diff text or the tree.
  3. A role that carried two or more slices gets `orq.py fresh <role> <slug>` plus a settled-so-far paragraph.
  4. Do not spend a role on a decision you can defend (one answer, three lines of config, five greps = a brief; a one-class diff = a worker pass).

## Vocabulary discipline

- plan = decision record unless planner dispatch is meant; bare "plan" never routes.
- verify = exactly three labelled senses: observe / run acceptance in the named tree / verify-at-landing.
- safe/safety: name the protected asset and failure, or delete the word.
- live: qualify the asset every time (live path / data / pane-thread).
- architecture: use the concrete noun (interface, ownership, dependency, data format).
- shipped = final shipping tree after Angel verified landing only.
- watch = watcher process/pane observation.
- chain = dependency chain XOR wake batch, never both in one sentence.
- tree = worker tree / candidate tree / final shipping tree only.

## Pi runtime (this temp copy)

- **State isolation.** State lives under `ORDO_PI_TMP`, default `/tmp/opencode/ordopi-state`; unset never means live state (`~/.local/state/angel`). Temp code never reads `ORQ_TMP` and refuses at import if `ORDO_PI_TMP` resolves to the live path. Sessions: `$ORDO_PI_TMP/pi-sessions`; prompts: `$ORDO_PI_TMP/prompts`. `HERDR_SOCKET_PATH` stays the live socket (comms, not state).
- **Skills.** Pi has no skill tool: it lists each skill's name, description and path, and the model reads `SKILL.md` on a match or `/skill:<name>`. Spawn passes `--skill skills/ordo/SKILL.md` explicitly.
- **No in-session subagents** (no evidence in base Pi). Children are real herdr panes via `python3 skills/ordo/scripts/orq.py spawn`, each with a registry record, watcher coverage and gate. Uninstalled example extensions are not used.
- **Status tiers.** Tier 1: herdr's `{working, idle, done, blocked}` verbatim (confirmed for Pi). Tier 2: anything else is internal `unknown` plus a log line, never faked as `working`; delivery sequence prefers herdr `state_change_seq` when an int, else the Pi session-file size (0 if absent, `None` when the sid is unknown and no int seq). No tier 3. The `[herdr event]` literal is a load-bearing matcher.
- **Doctor/selftest.** Doctor checks `HERDR_ENV`/pane/herdr/socket/python/rtk, the shared shell-rule hash in SKILL.md, `pi` on PATH plus version, the temp-entry print, six readable role files with colon-form `model:` lines, and the profile extension; it warns that the herdr pi integration is not installed. Selftest expectation: exit 0, FAIL = 0, PASS >= 300 (live baseline 350/0, no exact-count lock).

## Orq commands

One program does the mechanical work (`python3 skills/ordo/scripts/orq.py`, shim over `orq_impl/`, stdlib). Always the explicit temp path, never a bare global or symlink; run from the repo/worktree root containing `skills/ordo/` (spawn and `--skill` derive an absolute path from `__file__`). It acts on conditions a command can see, never judgement. Landing note: root `.gitignore` `/skills/*` hides this directory until the integrator whitelists or force-adds it.

```
spawn <role> <slug> [--model p/m] [--dry-run]   own tab, honours $HERDR_SPAWN_CWD, idempotent ("exists", exit 0); foreman needs scope or --no-scope "<reason>"
registry init|get|set ...      verify <slug> [--reuse]      brief <role> <slug>   (body on stdin; prints path, appends report convention, meters)
dispatch <role> <slug>         0 only on observed transition to working; 3 delivered, not yet working; 4 already working (not prompted)
fresh <role> <slug>            new session, same pane, old deleted (unless --keep-old or delete fails)
reviewpack <slug> [rev]        diff as one file: stat, untracked contents capped 50 KiB (binary skipped), hunks
land <slug> --commit <ref>     candidate-tree acceptance, then merge (see ORCHESTRATION.md Landing)
retire <slug|agent>            close panes, delete sessions, mark record (see ORCHESTRATION.md Landing)
prune [--apply] [--close-orphans]     status [<slug>]     doctor     watch --restart | --selftest
```

`brief`'s meter only prints numbers (refs, quoted spans, bytes) and never blocks: whether a brief is good is judgement. `doctor` is for silence before blaming an agent; its watcher check is role-aware (FAIL for angel/foreman, WARN for a leaf) and resolves the caller's pane to its tree root and `pid_file(root)`. Everything not seen by a command ("scout before planner", "do not spend a role on a decision you can defend") stays in prose on purpose.

## Briefs

A brief is a file (see `ORCHESTRATION.md` Dispatch). Three parts, with `lands:` and `seam-owner:` headers first (what lands; who owns the seam: Angel across foremen, the foreman within his family):

1. **Decisions:** what to build and not, the trade-off, what green looks like. For planning: the exact question and output shape.
2. **Dossier:** `file:line` per hook, types verbatim, existing commands, test idiom, acceptance command and output, table/column names, units. Facts, not summaries, each marked measured or recalled. Required for planner/worker briefs; Angel's brief to a foreman is exempt.
3. **Boundaries:** files primarily owned, shared files it may touch, files it must not touch, services not to restart, scratch dir; live data read-only. Long jobs: block on them in the same turn or hand back the command line.

Zero `path:line` refs and zero quoted spans means rescout first (the meter warns, never blocks). If a plan disagrees with the code, correct it and name each correction. If the decisions no longer fit one page, split the slice.

A reused agent already holds the thread: brief the delta only, never replay a plan to its author. Settled so far (within the cap; no tool output or logs): _Decisions taken_; _Facts_ (one `path:line` each); _Acceptance status_ (command, last result); _Open risks and unknowns_; _Tried and failed_.

## Scout

The cheap read-only role: one factual question, fixed output shape (answer, `path:line` facts with verbatim quotes, commands, unknowns). Cheaper only via a narrow brief, not a cheaper model. Route to it: "where is X", "what does this do", "which command runs the tests", "quote the type/field". Not decisions, trade-offs or recommendations (that is the planner). A one-grep lookup stays inline.

```bash
python3 skills/ordo/scripts/orq.py brief scout 3dchart <<'EOF'
Where does the board get its widget specs and what clamps minW? Quote the types and clamp functions verbatim.
EOF
python3 skills/ordo/scripts/orq.py dispatch scout 3dchart
```

Treat output as evidence with a coverage note; where it says `recalled`, go measure. Several scouts may run in parallel (one per subtree or question); slices for one worker slice merge into one dossier, stamped with the scout header's head as `measured@<hash>`, carrying dirty/clean state and open questions.

## Ownership and depth

Name shared files explicitly instead of forbidding overlap: agents in separate worktrees may write the same file when the brief names it shared, and the landing parent merges (see `ORCHESTRATION.md` Landing). A child returns a branch, diff or evidence, never an unverified merge. **A busy worker does not queue work:** a new task is a different family; within a family, split separable slices as `worker-<slug>-2`, `-3`, never duplicating a running slice.

## Completion is an artefact

No acceptance output, no completion; "written" without a handle is unevidenced.

- Foreman: run acceptance in the worker tree (cite the tree line); check `git status --short` and `git diff` there and attribute hunks by diff, not by a child's message; confirm any claimed change exists on disk.
- Angel: reruns in candidate and final shipping trees (see `ORCHESTRATION.md` Landing).
- A child stuck past twice its expected time with nothing committed reports the blocker. If an iteration cap lands mid-commit, the foreman lands the tail in the worker tree.

## Role profiles and tools

Profiles are the single source in `skills/ordo/agents/`: `planner.md`, `reviewer.md`, `worker.md`, `scout.md`, `foreman.md`, and `angel.md` (orchestrator persona, not a worker role). No symlink install: the profile extension (`-e <SKILL>/extensions/profile.ts --profile <role>`, loaded on every spawn/fresh) reads `agents/<role>.md`, parses `model:` and `tools:`, appends the body after the closing `---` to the system prompt each turn (`before_agent_start`), and applies tools with `setActiveTools`. Python spawn reads `model:` only as a pre-pane validation preflight when there is no `--model` override. A `tools:` frontmatter line (only angel.md has one) overrides the defaults below (comma-separated, declared order, filtered to Pi's active tools).

| Role                              | Tools                                        |
| --------------------------------- | -------------------------------------------- |
| foreman, planner, reviewer, scout | active tools minus `edit`, `write`           |
| worker                            | `read,bash,edit,write,grep,find,ls`          |
| angel                             | `read,bash,edit,write,grep,find,ls,question` |

Roles are what an agent _is_; the slug is what a family _works on_. Read-only and lane discipline hold by instruction, not enforcement (see Shared role rules, 6).
