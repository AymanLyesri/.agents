---
name: ordo-orchestration
description: Core procedure shared by every ordo role running under Herdr (HERDR_ENV=1), covering role rules, orq commands, briefs, report convention and role profiles. Orchestrator routing, decomposition, task families, dispatch and watcher, model pins, landing and review gate live in ORCHESTRATION.md beside this file. Use when a task arrives in ordo.
---

# Ordo

_File budget: 14 KB (~3,500 tokens). Keep this file under it: trim or move detail before adding; never raise the cap alone._

Core procedure for every role. Angel and foreman also read `ORCHESTRATION.md` (contract, families, routing, decomposition, dispatch, watcher, model pins, landing, review gate, exceptions, red flags); leaf roles (planner, worker, reviewer, scout, researcher) read this file only.

**Skill precedence.** Ordo stages win over another skill's step order, and Ordo's Wait rule wins over another skill's wait guidance. Read another skill only for domain work no stage covers (Pi: its `SKILL.md`, or `/skill:<name>`).

## Shared role rules (every role)

Read before your first tool call. Profiles hold only what is role-specific.

1. **Shell reads.** Prefix with `rtk` (inside the ssh command on a remote host); no bare `ls`/`cat`/`rg`/`grep`/`git`/`cargo`. Proof (hashes, tests, exit codes) uses `rtk bypass <cmd>`; a compressed summary is never proof. The `read` tool is unfiltered: ranges only, never edit from a compressed view. Run `git status` before settling; a shell write outside your report path is a finding.
2. **Silent execution.** No prose between tool calls. Allowed text: tool calls, the report file, a brief-named progress file, and one final message of at most 3 lines. Prompting the parent pane and waiting for blocked/working status is a block signal, not narration (Pi has no question tool; only Angel has one).
3. **Report once,** at close, to the path the brief names, in one redirect (`cat` is denied; use `tee <path> <<'EOF'`). Mid-task notes go to `<name>.progress.md`, never the report path (a first file there reads as done). Header, first lines of every report:
   ```
   status: <role values>
   summary: <one line>
   head: <rtk bypass git rev-parse --short HEAD>
   worktree: <pwd>
   blocker: <none | one line, narrowed to one choice>
   ```
   Roles may add fields (reviewer: `verdict:` after `status:`). Command output in a report is the last 100 lines, failures first; the full log goes to the brief's scratch dir, cited by path.
4. **Reads.** Start from the brief; its dossier is measured fact. Range-first (`offset`/`limit`), batched greps with alternation. Skip `node_modules`, vendor, `target`, `dist`, build output, lockfiles, generated code, other families' plans and "understand the codebase" greps unless the brief names them. Code beats brief; the wrong fact is the briefer's.
5. **Facts** are `measured@<hash>` or `recalled`; a recalled fact that matters gets measured.
6. **Tool truth.** Deny-edit roles (foreman, planner, researcher, reviewer, scout) have `edit`/`write` off via the profile `tools:` line, but Pi has no shell deny: shell writes (`rm`/`mv`/`sed -i`/`tee`/`>`, herdr typed through `bash`) are instruction-enforced. The only shell write allowed is the brief/report redirect (worker: its owned files plus the report).
7. **Spawn rights** come from the profile `subagents:` line; `orq.py spawn` refuses anything else, and a caller spawns only inside its own family. A leaf may brief and dispatch itself only. Never wait on a child: no `herdr agent wait`, `prompt --wait`, sleep or poll; dispatch, end the turn, and the watcher wake brings the settle.
8. **Model.** Pins and overrides: ORCHESTRATION.md "Model precedence".

## Steps are the bill

Every tool call re-sends the whole role context, so:

1. Facts from scout, judgement from planner. A brief with `file:line` makes planning a few steps; "look around" makes it twenty. No dossier: scout first.
2. Reviewer gets the pack path and exact questions, never diff text or the tree.
3. Reset and reuse rules: ORCHESTRATION.md "Reuse".
4. Don't spend a role on a decision you can defend (one answer, three lines of config, five greps = a brief; a one-class diff = a worker pass).

## Vocabulary

- **plan** = decision record unless planner dispatch is meant. **verify** = observe / run acceptance in the named tree / verify-at-landing (always labelled). **shipped** = final shipping tree, after Angel verified landing only.
- **safe/safety**: name the protected asset and failure, or delete the word. **live**: qualify the asset (path / data / pane-thread). **architecture**: use the concrete noun (interface, ownership, dependency, data format).
- **watch** = watcher process/pane observation. **chain** = dependency chain XOR wake batch, never both in one sentence. **tree** = worker tree / candidate tree / final shipping tree only.

## Pi runtime (this temp copy)

- **State.** Each tree (herdr workspace) owns one state root: `$ORDO_PI_TMP` if set, else `/tmp/opencode/ordopi-state/trees/<workspace>` (from `HERDR_WORKSPACE_ID`, pane-id prefix fallback, then `unscoped`). It holds `tasks.json`, `briefs/`, `out/`, `review/`, `pi-sessions/`, `prompts/`, watcher files and locks. Unset never means live state (`~/.local/state/angel`); code never reads `ORQ_TMP` and refuses an `ORDO_PI_TMP` resolving to the live path. `orq migrate-state` splits a flat legacy root. `HERDR_SOCKET_PATH` stays the live socket (comms, not state).
- **Skills.** Pi has no skill tool; spawn passes `--skill skills/ordo-orchestration/SKILL.md`. The profile extension loads each `skills:` name (frontmatter stripped, body after the profile body; lookup `$ORQ_SKILLS_DIR`, `<cwd>/.agents/skills`, `~/.agents/skills`).
- **No in-session subagents.** Children are real herdr panes via `orq.py spawn`, each with a registry record, watcher coverage and gate.
- **Status.** Herdr's `{working, idle, done, blocked}` verbatim; anything else is internal `unknown` plus a log line, never faked `working`. Delivery sequence: herdr `state_change_seq` if an int, else Pi session-file size (0 if absent, `None` if sid unknown). The `[herdr event]` literal is a load-bearing matcher.
- **Doctor/selftest.** Doctor checks env, pane, herdr, socket, python, rtk, the shared shell-rule hash (rule 1 above), `pi` version, seven readable role files with colon-form `model:` lines, and the profile/question/web-search extensions. Selftest: exit 0, FAIL = 0, PASS >= 300.

## Orq commands

`python3 skills/ordo-orchestration/scripts/orq.py` (stdlib shim over `orq_impl/`): always the explicit temp path, run from the repo/worktree root holding `skills/ordo-orchestration/`. It acts on conditions a command can see, never judgement. Root `.gitignore` `/skills/*` hides this directory until the integrator whitelists or force-adds it.

```
spawn <role> <slug> [--model p/m] [--dry-run]   own tab, honours $HERDR_SPAWN_CWD, idempotent; foreman needs scope or --no-scope "<reason>"
registry init|get|set ...     verify <slug> [--reuse]     brief <role> <slug>   (stdin body; prints path, appends report convention, meters)
dispatch <role> <slug>        0 observed working; 3 delivered, not yet working; 4 already working (not prompted)
fresh <role> <slug>           new session, same pane, old deleted (unless --keep-old or delete fails)
reviewpack <slug> [rev]       diff as one file: stat, untracked contents capped 50 KiB (binary skipped), hunks
land <slug> --commit <ref>    candidate-tree acceptance, then merge     retire <slug|agent>   close panes, delete sessions, mark record
prune [--apply] [--close-orphans]   status [<slug>]   doctor   migrate-state   watch --restart | --selftest
```

`brief`'s meter prints refs, quoted spans and bytes and never blocks; whether a brief is good is judgement. `doctor` is for silence before blaming an agent (watcher check: FAIL for angel/foreman, WARN for a leaf). Anything no command sees ("scout before planner") stays prose on purpose.

## Briefs

A brief is a file (ORCHESTRATION.md "Dispatch"): `lands:` and `seam-owner:` headers first (Angel owns seams across foremen, the foreman within his family), then:

1. **Decisions:** what to build and not, the trade-off, what green looks like. For planning: the exact question and output shape.
2. **Dossier:** `file:line` per hook, verbatim types, commands, test idiom, acceptance command and output, table/column names, units; each fact measured or recalled. Required for planner/worker briefs; Angel's brief to a foreman is exempt.
3. **Boundaries:** owned files, shared files it may touch, off-limits files, services not to restart, scratch dir; live data read-only. Long jobs: block in the same turn or hand back the command line.

No `path:line` refs and no quoted spans: rescout first. If a plan disagrees with the code, correct it and name each correction. If decisions outgrow one page, split the slice.

**Persistent roles** (foreman, worker) hold the thread: brief the delta only, never replay a plan to its author, plus a settled-so-far paragraph (_Decisions taken_, _Facts_ one `path:line` each, _Acceptance status_, _Open risks_, _Tried and failed_; no logs). **Non-persistent roles** are reset before their prompt: the brief must be self-contained.

## Scout

Cheap read-only role: one factual question, fixed output (answer, `path:line` facts with verbatim quotes, commands, unknowns); cheap through a narrow brief, not a cheaper model. Route "where is X", "what does this do", "which command runs the tests", "quote the type". Not decisions or recommendations (planner). A one-grep lookup stays inline.

```bash
python3 skills/ordo-orchestration/scripts/orq.py brief scout 3dchart <<'EOF'
Where does the board get its widget specs and what clamps minW? Quote the types and clamp functions verbatim.
EOF
python3 skills/ordo-orchestration/scripts/orq.py dispatch scout 3dchart
```

Output is evidence with a coverage note; where it says `recalled`, measure. Scouts run in parallel (one per subtree or question); a worker slice's scouts merge into one dossier stamped `measured@<scout head>`, with dirty/clean state and open questions.

## Ownership and completion

- Name shared files instead of forbidding overlap: separate worktrees may write the same file when both briefs name it shared and the landing parent merges (ORCHESTRATION.md "Landing"). A child returns a branch, diff or evidence, never an unverified merge.
- **A busy worker does not queue work.** A new task is a new family; within a family, split separable slices as `worker-<slug>-2`, `-3`, never duplicating a running slice.
- **No acceptance output, no completion.** Foreman: run acceptance in the worker tree (cite the tree line), check `git status --short` and `git diff` there, attribute hunks by diff not by a child's message. Angel: reruns in candidate and final shipping trees.
- A child stuck past twice its expected time with nothing committed reports the blocker. If an iteration cap lands mid-commit, the foreman lands the tail in the worker tree.

## Role profiles

Single source: `skills/ordo-orchestration/agents/<role>.md` (`angel` is the orchestrator persona, not a worker role). **Every profile file stays under 4 KB.** Roles are what an agent _is_; the slug is what a family _works on_. Read-only and lane discipline hold by instruction, not enforcement (rule 6).

The profile extension loads via `-e <SKILL>/extensions/profile.ts --profile <role>` on every spawn/fresh, and by discovery in plain `pi` through `~/.pi/agent/extensions/ordo-profile.ts` (default angel; the explicit `-e` copy wins when both load). It parses `model:`, `tools:`, `skills:`, appends the body to the system prompt each turn (`before_agent_start`) and applies tools via `setActiveTools`. Spawn reads `model:` only as a preflight when there is no `--model`; `paths.persistent_of` reads `persistent:` strictly (missing or bad is an error) to drive resets. A missing, empty or all-unknown `tools:` line, or a bad `skills:` name, is a load error that applies nothing. `web-search` (DuckDuckGo HTML, search-only) exists only on researcher.

| Role              | Tools                                        | Subagents                                  | Persistent |
| ----------------- | -------------------------------------------- | ------------------------------------------ | ---------- |
| angel             | `read,bash,edit,write,grep,find,ls,question` | `foreman,planner,researcher`               | false      |
| foreman           | `read,bash,grep,find,ls`                     | `planner,reviewer,worker,scout,researcher` | true       |
| planner, reviewer | `read,bash,grep,find,ls`                     | `scout`                                    | false      |
| scout             | `read,bash,grep,find,ls`                     | none                                       | false      |
| worker            | `read,bash,edit,write,grep,find,ls`          | `scout`                                    | true       |
| researcher        | `read,bash,grep,find,ls,web-search`          | `scout`                                    | false      |

All roles load `skills: ponytail`.
