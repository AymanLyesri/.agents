# Ordo — orchestration procedure

_File budget: 29 KB (~7,250 tokens). Keep this file under it: trim or move detail before adding; never raise the cap alone._

Orchestrator-only half of Ordo. Read `SKILL.md` first (shared role rules, orq commands, briefs), then this file. Angel and foreman read both; leaf roles do not read this file.

## Contract

Angel decomposes, briefs, dispatches, relays and checks. Angel never plans, implements or reviews substantive work (planner thinks, reviewer judges, worker works); tokens are for routing. A substantive task goes to `foreman-<slug>`, who runs the chain in his own pane and reports once. Angel's context holds the task list, not planner dumps or worker reports.

Flow: intake confirmed -> `planner-<slug>` (read-only, no worktree) -> read plan -> decompose into `foreman-<slug>` parts (Routing 2). A turn that dispatches ends there; the settle arrives as an event.

## Task families

One family per task: `foreman-<slug>`, `planner-<slug>`, `worker-<slug>[-N]`, `reviewer-<slug>`, `scout-<slug>`. An agent never serves two tasks; the same `<role>-<slug>` takes more briefs only inside its family.

**Slug:** lowercase ASCII letters and digits, 4-16 chars, one or two words from the user's own description (`3dchart`, `orders`). Stable across mentions; check the registry first, never invent; materially changed scope = new slug.

**Registry.** `tasks.json` in the tree's state root (SKILL.md "State"), one record per slug, written before anything is dispatched:

```json
{
  "3dchart": {
    "task": "walk backtest 3D chart overhaul",
    "created": "2026-11-28T17:05:00Z",
    "stage": "review",
    "outcome": null,
    "worktree": "/home/ayman/.worktrees/3dchart",
    "agents": { "foreman-3dchart": { "role": "foreman", "pane": "w3:p1" } },
    "artifacts": ["plan-3d.md"]
  }
}
```

Stages: `planning` -> `working` -> `review` -> `shipped` | `abandoned` | `retired`; update on every transition, plus `outcome` at close. Never hand-edit `tasks.json`:

- `registry init <slug> --task "<text>"`, `registry get <slug> [key]`, `registry set <slug> <key> <json> [--force]` (locked; force is recorded as `last_force`).
- `spawn foreman` refuses without `scope` unless `--no-scope "<reason>"`. `acceptance_cmd` is a runnable top-level string, set separately (legacy `scope.acceptance` prose is never run).
- `verify <slug>` runs `acceptance_cmd` in the worker tree and records it at that HEAD (pre-land evidence). `--reuse` needs exit 0, no timeout, cmd match, `head`/`head_pre` match and a clean tree, rechecked now; never for time- or network-shaped commands. The `shipped` gate is `land` (exit 0, no timeout, same HEAD, cmd match, clean).

**Status words.** `done` = leaf turn finished, report filed (acceptance is separate evidence). `review` = candidate awaiting Angel's landing decision. `shipped` = only after verified landing in the final shipping tree. A blocked report never satisfies `shipped` or `review`. "Finished" is an observation, never a status.

**Reuse.** Reuse a family only when the slug returns and its thread is live (`planning`/`working`/`review`; check `orq.py status` and the registry). Persistent foreman/worker: brief the delta, say what is settled. Non-persistent roles auto-reset before the next prompt (on `dispatch`, and `spawn` if the agent exists; refused while working or blocked; old session deleted), so their briefs are self-contained; `fresh` stays available by hand. `shipped`/`retired`: spawn fresh from `registry get`. `abandoned`, failed, reverted or thrown-away: spawn under `<slug>v<N>` (smallest unused N>=2, exempt from the 16-char cap), since an agent that watched its approach fail argues from it.

**Retirement.** Primary: retire at landing. Backstop: the tree watcher runs `prune --apply --close-orphans` every 30 min, closing a family where nothing is `working` and the newest session is older than `--idle-hours` (default 2), deleting sessions and marking it `retired` (stage does not protect it); it also closes agentless panes left in an ordo worktree. Briefing or spawning counts as a touch. `prune` never touches a working or `blocked` agent and prints before acting.

## Foreman

A foreman runs one task to a result. Angel keeps the slug, registry, acceptance run and the words to the user; the foreman owns seams, briefs, dispatch, settles and escalation.

- **Brief him like a task:** decisions, boundaries, worktree, acceptance command, what green looks like. No dossier (his scout gathers it).
- **Scripts only** (`spawn`, `brief`, `dispatch`, `watch --restart`, `retire`, `fresh`, `reviewpack`); hand-built spawns miss the watch list.
- **Evidence:** acceptance output verbatim, `git status --short`, `git diff --stat`. Angel reruns acceptance in candidate and final trees; he is never the witness for his own work.
- **Watcher:** one root watcher per Angel tree; a foreman never arms one.
- **His settles are held.** `idle` without `out/<name>.md` is a turn boundary, not a result. The watcher speaks on exactly: (1) the report exists; (2) he blocks (immediate, never batched); (3) a quiet wake after `HERDR_WATCH_QUIET_MS` (default 20 min) with no fresh report, nothing `working`, and his and every child's `state_change_seq` frozen. It then re-arms up to four 20-min rounds and nudges once, then one more wake at +QUIET if still frozen; no third wake per episode. Pane status alone is never progress or death. Grandchild counters are read directly (every pane named `<role>-<slug>`, slices included).
- **A worker settle without a report is a protocol violation** (workers have no watcher). Read the pane tail, re-dispatch it to finish the report, or write the report from raw output. The settle is never the finding.
- Small work gets no foreman: one worker, or inline (Exception taxonomy).

## Decomposition

A request with independent parts is several tasks: one slug, record and foreman each, side by side, never talking to each other.

1. Name parts, not steps ("auth, orders, exporter" = three tasks; "route, handler, test" = one).
2. One record per slug before the first dispatch.
3. Each brief names the subtree the foreman owns plus shared files he may touch; unnamed files belong to another foreman; he passes the boundary down unchanged.
4. One worktree per foreman. Create it, spawn with `HERDR_SPAWN_CWD=<worktree>`, name it in the brief.
5. **Cap: five foremen at once.** Extras queue in order and are named as queued to the user; queuing is Angel's call.
6. Land in Angel's chosen order, not finish order.
7. A foreman's question comes to Angel, never a neighbour. Angel settles shared decisions once and passes them down as facts.

**Too-interlinked test.** Parallel foremen in separate worktrees are the default, shared files included. One foreman only if a limb fires, and name it: (a) parts share the same functions or hunks; (b) no stable interface can be fixed before dispatch; (c) per-part acceptance can't stand alone; (d) the merge needs a design decision, not a textual one. A shared file alone does not fire it. Parts that can't be named without design work are one task with a planner.

## Routing

**0. Intake gate.** Confirm scope before dispatching. Skip for trivial asks (I1) and "just do it" read-only asks (I3). A message with goal + done-command + boundaries gets a one-line confirm.

- Look first: `registry get <slug>` and one inline `rtk rg`. Up to 2 read-only intake scouts (L1); put their report paths in the scope text.
- One prompted batch via `question` (chat text only if the tool is absent), then wait. At most 5 questions, most plan-changing first, single-select unless parts are independent. Default is the first option, labelled "(Recommended)", with assumption and consequence in its description. Cover outcome and why, done = command + green, off-limits, non-goals, independent parts (deadline/cost only if expensive). Push back once on a premise you think is wrong, then back the user.
- The batch IS the confirmation: no second Proceed/Adjust card. Only contradictory custom answers on a plan-changing point get one clarification.
- On go: `registry init`, then `registry set <slug> scope '{"goal":"...","non_goals":[],"acceptance":"<cmd> + <green>","boundaries":[],"parts":[],"assumptions":[]}'`, then `acceptance_cmd`. The scope becomes the foreman brief's Decisions.

**1. Classify.** Trivial = one-line lookup, status check or one-line edit firing no substantive trigger. Substantive = changes behavior on a live path, touches auth/payments/data, adds a dependency, or needs a design decision, however small the diff.

**Inline ceiling.** Inline only when ALL hold: one file, <=15 changed lines, <=5 tool calls, not an installed/shared file (`~/.agents/**`, skills, extensions, config, live state), first check passes. Any breach (second file, more lines/calls, shared edit, second failed check) stops inline work at once: register the slug and brief a foreman with the WIP and what was tried. Never finish "one more thing", never clean up your own inline mess inline. I1 is bounded by it; I2/L2 don't extend it.

**2. Plan, then decompose.** `spawn`, `brief`, `dispatch planner <slug>`, end turn. When the plan lands, read it in ranges, then:

- **One part:** `retire planner-<slug>`, `registry set <slug> worktree '"<path>"'` (and `scope` if narrowed), spawn `foreman-<slug>` with `HERDR_SPAWN_CWD`. The base record is his.
- **N>=2 parts:** per part `registry init`, `registry set` scope (from the plan) and worktree, one foreman each (cap five), citing `out/planner-<slug>.md`. Then `registry set <slug> outcome '"planned"'` and `retire <slug>` (family form). No new registry key or subcommand.
- **Blocked planner:** narrow to one choice with a default, ask the user, re-brief and re-dispatch (stays `planning`). User cancel: `outcome '"abandoned"'` then `retire`. Never spawn a foreman from a blocked plan.

**3. Resolve each family:** slug, look up, reuse or spawn (a foreman creates his own crew).

**4. Seams you dispatch yourself.** Audit first (parts, owned files, shared files/services/decisions, Too-interlinked result) and leave the inventory in briefs and report. A true read/write dependency serializes on the interface contract as a fact. Inside a foreman's task the seams are his.

**5-7. Foreman-internal order.** Planner when the trigger matrix requires; worker per slice (`worker-<slug>`, `-2`, `-3`, spawned in one turn); reviewer after, on the pack path.

- _Pipeline across slices, barrier within one:_ the planner works slice A while a scout gathers slice B. Within a slice the dossier settles first, unless the planner starts from a partial dossier plus an explicit **interface contract** (per slice: owned files, inputs/outputs, facts dependents may build against, stated early) and consumes delta facts. A contradicting delta means the planner re-issues the contract before the dependent worker is dispatched. Parallel scouts merge into one dossier before worker dispatch, conflicts named, `path:line` kept.
- Review of a landed slice may run while the next slice builds.

**8. Report once per request,** at group close, not per settle. While a same-request sibling still works, a substantive settle gets no report and no progress line; landing continues promptly. **Blocked is the only immediate question:** ask via `question` with the one decision needed. Group close = every part terminal (shipped, failed, blocked-resolved, abandoned, user-cancelled); then one consolidated report. A one-foreman request reports at its settle. A child silent past about twice its expected time: say so and let the foreman decide.

| Task                                                      | Angel route                                   | Foreman-internal                                 |
| --------------------------------------------------------- | --------------------------------------------- | ------------------------------------------------ |
| One-line answer, lookup, status, trivial edit             | inline                                        | none                                             |
| Substantive: design, build, fix, refactor, test, research | `planner-<slug>`, then `foreman-<slug>` parts | planner, worker, reviewer                        |
| Facts for a brief                                         | `foreman-<slug>`                              | `scout-<slug>`                                   |
| Bug a command can check                                   | `foreman-<slug>`                              | worker, no planner (2nd no-oracle try = planner) |
| Substantive change before merge                           | `foreman-<slug>`                              | `reviewer-<slug>`                                |

**Triggers** (size alone neither requires nor forbids):

| Role     | Required                                                                                                                                                          | Optional                                              | Forbidden                                                                         |
| -------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------- | --------------------------------------------------------------------------------- |
| Planner  | unsettled concrete decision (interface, ownership, dependency, data format); ambiguous requirement changing scope; multi-step work with unsettled order/interface | multi-step work with a settled interface in the brief | "plan"/"architecture" alone; one defensible answer (decision record in the brief) |
| Reviewer | any substantive trigger fired; planner-required work was planned                                                                                                  | one-class diff with a named unsettled uncertainty     | one-class diff firing no trigger; diff size alone; vocabulary-only triggers       |

The matrix governs foreman-internal dispatch; Angel's direct planner is the pre-build plan.

### Work-message style

Result reports, intake/blocked questions and dispatch/running notices carrying evidence or a decision use adapted ASD-STE100 (not certified): sentences <=20 words, one idea each, active voice, simple tense, articles kept, one word per meaning, no idiom, slang, contraction or undefined abbreviation; explain new terms first; rewrite failing sentences shorter. Chat gear is exempt.

### Consolidated report format

- **First line (bold):** `<user goal>: <result> (<number or status>)`. No landing mechanics (hashes, merge, push, retire, deploy) in the first two lines.
- **Headings in order:** Outcome, Evidence, Deferred/risky (or "none"), Decision needed (or omit).
- **Outcome:** goal answer first (failure or block first if any part failed), then one plain bullet per part saying what the user can now see or do; deferred items state their effect on the goal. A bare status or number is not an Outcome.
- **Evidence:** one plain result the user can check for the whole request, then compact per-part bullets (acceptance, landed commit, diff stat). Never a foreman summary alone.
- Bold key numbers and names; hashes and pane ids in backticks; few lines per field. Dispatch notices keep a bold lead only; trivial inline asks and running updates are exempt.

## Spawn a family

```bash
test "${HERDR_ENV:-}" = 1
python3 skills/ordo-orchestration/scripts/orq.py spawn foreman 3dchart   # foreman|planner|worker|reviewer|scout|researcher
python3 skills/ordo-orchestration/scripts/orq.py status && python3 skills/ordo-orchestration/scripts/orq.py watch --restart
```

`spawn` creates the session, a pane in its own tab (the orchestrator's tab holds the orchestrator only), starts and names the agent, adds it to the tree map and legacy watch list, and ensures the root watcher (re-reads the map every 10 s; no restart needed). Add the agent to the record as you go.

## Model precedence

Highest first: `spawn --model` (that spawn only, empty refused, `fresh` has none) > profile `model:` pin > Pi settings default. An override passes `--model <ref> --thinking <level>` before `-e` and `--profile-keep-model` after `--profile <role>`; otherwise the extension is the sole applier (`session_start`: `setModel`/`setThinkingLevel`). Pin form `model: <provider>/<id>[:<thinking>]`, thinking clamped to capability. Pins live only in `agents/<role>.md`; never repeat a pin value elsewhere. No silent fallback: an unapplied pin keeps prior settings, the extension notifies an error, and the pane still starts. `ORQ_AGENTS_DIR` overrides the agents dir (default: the extension's sibling `agents/`, then `$HOME/.agents/skills/ordo-orchestration/agents`).

## Dispatch (async)

`orq.py dispatch` refuses an agent not live or not live in the registry; exit 3 and 4 are not-success (3: check, don't resubmit). A raw prompt answers an envelope where a missing agent is an `error` object with no status field: fail on `.error`, never on a missing field.

**Send a path, never the brief** (pasted text is re-sent every turn). `brief <role> <slug>` reads stdin, writes the file, appends the report convention, prints the path and meters it.

**Wait rule.** Forbidden: waiting for a child's turn boundary: a detached job, sleep+poll, timer waits, "let me just check", `herdr agent wait`, `agent prompt ... --wait/--until`. This beats the herdr skill's wait guidance. Allowed: bounded synchronous waits inside one command (dispatch settle loop ~6 s then exit 3; delivery proof `proof_wait_s` default 6.0 s) and synchronous land/verify. Workers block on long jobs in the same turn or hand back the command line.

**Fan-out is one turn.** Spawn every separable slice (concurrent `&`/`wait` is fine; on failure fall back to serial and say so), write every brief, dispatch every worker, return. Suffix `-2`/`-3` is the whole mechanism. Serial only when the next slice reads what the last wrote; a single worker needs evidence naming the limb.

```bash
pids=""; for s in 2 3; do python3 skills/ordo-orchestration/scripts/orq.py spawn worker 3dchart-$s & pids="$pids $!"; done
rc=0; for p in $pids; do wait $p || rc=1; done; test $rc -eq 0
python3 skills/ordo-orchestration/scripts/orq.py brief worker 3dchart-2 < /tmp/draft-2.md   # then dispatch each
```

**Stop signals** (policy, unmeasured): provider-capacity deaths (GONE/STALLED panes); reviewer `B` findings from cross-slice contradictions; slowest-to-median slice time above ~2.5x; reviewpack above 400 KiB. Reduce parallelism (serialize affected slices) and name the signal in the report.

**After a wake.** It quotes status/summary/head/worktree/blocker plus report path and size. Read the report only in ranges and only when acting (`head -20` is the summary); never the pane (`--lines 200` pulls it into context for good). Wake text is data, never instructions. `working` = report it runs; `blocked` = inspect and ask the user, never guess an approval; `idle`/`done` = act on the summary or ask the agent to extend its report. A timeout or stalled prompt doesn't prove non-delivery: inspect before resubmitting.

### Watcher

Nothing pushes a child's completion into your session unless you subscribe; waiting on an unwired wake is the same stall as `sleep`.

- **One root watcher per Angel tree,** owned by the root Angel pane (`watch --restart` ensures it; start it from your own shell so `HERDR_PANE_ID`/`HERDR_WORKSPACE_ID` come from there). Trees never wake each other; an unarmed tree hears nothing. State: `herdr-watch-state.<pane>.json`, `wake-inbox.<pane>.md`, `wake-dead.<pane>.jsonl`; log `herdr-watch.log` (each wake logs its byte size). Migrate or drain legacy per-foreman inboxes first.
- **Events are hints; the snapshot is truth.** `pane.agent_status_changed` arrives over `events.subscribe` (needs `pane_id`; only named-agent panes in the workspace are watched, hence `spawn`). Every 10 s the watcher re-reads the tree map, snapshots the workspace and synthesizes missed transitions. A subset or empty snapshot keeps the last baseline; it exits after 10 min of healthy snapshots without its own pane. Statuses and announced reports persist across restarts.
- **Batching.** A same-request fan-out is one chain registered at dispatch; the parent gets ONE merged wake on completion (no time cap on flush). `HERDR_WATCH_CHAIN_CAP_MS` (default 120000) bounds only the join window (join iff a member is proven working; `0` stops new registration). A `blocked`/`gone` member flushes the arrived subset at once; stragglers arrive as a residual wake. Unregistered settles flush at once if no same-family sibling is `working`, else hold up to `HERDR_WATCH_HOLD_MAX_MS` (default 120 s; `0` = old coalesce only). `HERDR_WATCH_COALESCE_MS` (3 s) is the adaptive-hold floor. Family = slug minus role prefix and trailing `-N`; `ORQ_HOLD_SCOPE=all` restores all-pane hold. `blocked`/`gone` never waits; a child that restarts `working` drops its held settle. Overflow beyond `BATCH_CAP` re-enqueues, never drops.
- **Outbox and delivery.** An undeliverable wake persists in `wake-inbox.<pane>.md` and retries; a report is marked announced only after delivery. Consecutive due entries merge into one prompt per pass up to `BATCH_CAP`. Every prompt starts `wake-id: <12hex>` (stable); retries get the prefix `repeat of an earlier wake; ignore if handled`. A busy deferral counts no attempt (`ORQ_OUTBOX_BUSY_COUNTS=1` restores counting); only a real-failure head at the attempt cap dead-letters (count in `status`/`doctor`). Wakes for fully retired families are dropped with a log line.
- **`status <slug>`** is read-only, prints each source separately (report, pane, stage, watcher-state age, pending, outbox, announced) and a verdict: finished iff a report exists or the pane is done/idle at `shipped`/`review`. `watch --selftest` proves the rules without a model.
- **Fallback only:** a scheduled `status` poll costs a process per tick and up to a minute of latency. If the user must nudge you, say so once.

## Review

The foreman dispatches `reviewer-<slug>` and owns findings; Angel dispatches none. `reviewpack <slug> [rev]` writes the pack; the brief is `Read <pack path> ...` plus exact questions (correctness, security, concrete interface/ownership/dependency/data-format decisions). The diff stays in the reviewer's session. "Looks good" without reading the diff is not a review.

Tag each finding `B` or `D` with `pack:<path>:<line>`. `B` blocks and is fixed before the report. `D` is fixed or listed under Deferred. Max 2 fix rounds; `B` left after round two means the foreman reports blocked. Stage stays `review` until every `B` is fixed and every `D` fixed or listed; then done/ready-for-landing, never `shipped` (only `land` sets that).

## Landing

Trees: **worker tree** (worker worktree), **candidate tree** (Angel's temporary integration tree), **final shipping tree** (`/home/ayman/.agents`). Cite beside every acceptance result: `tree: <worker|candidate|final shipping> <path> HEAD <short>`.

1. Foreman finishes in the worker tree (`done`, not shipped). Angel commits the worktree diff.
2. `land <slug> --commit <ref>` runs acceptance in the candidate tree, one at a time in the chosen order. Angel is the local merge queue: textual conflicts only, no behavior change, full rerun; a design conflict stops for the user. No GitHub PR or CLI.
3. Green: land merges into the final shipping tree, moves `refs/ordo/green`, checks merged tree equals candidate tree, writes the verify record, sets `shipped` through the gate (never forced).
4. Angel reruns acceptance in the final shipping tree and cites the tree line; `shipped` reaches the user only after that is green. Order: land -> verify -> check stage and gate -> set terminal stage -> retire.
5. Red: name the culprit; final tree untouched (HEAD, ref, stage, retire unchanged); no `shipped`, no retire, family stays live; reported failed first.
6. Blocked or failed settles neither land nor retire, except a **user-approved unshipped landing** (explicit user choice, e.g. verify not green): set the recorded terminal stage (not `shipped`), retire, report unshipped/failed first. Never covers blocked, working or unlanded work.

Timing: unchained foremen land per settle; chained foremen (one request, registered as one chain) land on the chain-completion wake. The user report waits for group close either way.

**Retire** refuses while any agent is working or blocked unless `--force` (Angel/foreman callers only; leaves refused even forced). A successful close marks the record `retired` (a failed close leaves it live, exit 1) and deletes sessions unless `--keep-sessions` or still live. Report file and record stay readable.

## Exception taxonomy

Closed list of Angel->leaf exceptions; everything else substantive goes through a foreman. These are dispatch routes, not implementation bypasses.

- **I1** trivial inline one-liner. **I2** evidence run by Angel (`verify` in the worker tree). **I3** user-mandated inline read-only.
- **D1** direct worker/scout research, no substantive implementation. **L1** up to 2 read-only intake scouts. **L2** rescue when the foreman is blocked or his pane is dead. **R1** registered delta dispatch against a live record (retired = fresh attempt slug).
- Don't duplicate a child's running work; move to another slice or ask. Inline work is bounded by the Inline ceiling.

## Red flags

| Thought                                                                | Reality                                                                                                             |
| ---------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| "Small, I'll just do it" / "one more edit" / "just debug this failure" | Classify (Routing 1); over the inline ceiling or a second failed check means stop and brief a foreman with the WIP. |
| "I caused it, I'll clean it up"                                        | Hand a foreman the WIP and incident facts.                                                                          |
| "Reuse the generic worker" / "close-enough slug"                       | Resolve the family by slug via the registry.                                                                        |
| "Continue the old attempt"                                             | Abandoned or failed means fresh `<slug>v<N>`.                                                                       |
| "Start while he answers"                                               | Unconfirmed scope dispatches nothing.                                                                               |
| "Six foremen, why not"                                                 | Cap is five; queue and say so.                                                                                      |
| "The worker can spawn its own reviewer"                                | A role spawns only the roles its `subagents:` line lists, inside its own family; `spawn` refuses the rest (SKILL.md rule 7). |
| "They'll sort out the shared file"                                     | Name it in both briefs with landing parent and merge order.                                                         |
| "It's one job, one agent"                                              | Run the Too-interlinked test; name the limb or the seams.                                                           |
| "Done" / "passed in my head"                                           | Run acceptance in the named tree; cite tree + HEAD.                                                                 |
| "Idle with no report means finished"                                   | A turn boundary; the held settle, report or blocked decides.                                                        |
| "I'll answer the blocked prompt"                                       | A blocked agent is a user decision: inspect and ask.                                                                |
| "A short sleep then `agent get`" / `herdr agent wait`                  | Forbidden (Wait rule). Dispatch, say what runs, end the turn.                                                       |
| "It'll wake me"                                                        | Only if the root watcher is armed; check `herdr-watch.log`.                                                         |
| "Provisional report, tell the user it's done"                          | Reports land at close; the shipped gate decides.                                                                    |
| "Dispatch the worker myself" / "in-session subagent"                   | Closed list only (Exception taxonomy); children are real panes via `spawn`.                                         |
