# Ordo reference — historical measurements and incidents

Moved from `SKILL.md` at HEAD 93fcc92. Dates and `(n=1)` qualifiers preserved verbatim; source line refs are to that HEAD.

## Cost measurements (historical)

Source: SKILL.md:499-508

| role / session | input tokens | cached tokens (whole session) |
|---|---|---|
| planner, three plans carried in one session (n=1) | 403,856 | 2.52M |
| planner given a scout dossier (n=1) | 49,372 | 574k |
| reviewer, allowed to read dependency source (n=1) | 281,420 | 2.41M |
| reviewer given the diff and five questions (n=1) | 168,996 | 1.36M |

Cached figures are session totals, not a subset of the input column.

Same job class: planner ~8x apart (403,856 vs 49,372), reviewer ~1.7x apart (281,420 vs 168,996).

## rtk and shell measurements

Source: SKILL.md:528-533 (including plugin narrative :530-533) and SKILL.md:537-539

Shell output is the other half of the bill. `rtk` filters the noisy commands
before the model reads them: measured here `rtk grep` 3.8 KB -> 1.1 KB, `rtk log`
154 KB -> 216 B, `rtk ls` 451 B -> 98 B. The plugin is installed and covers
`build`/`plan`. It cannot cover a family agent: rtk refuses to rewrite a command
when it cannot resolve the agent's permission rules, and it does not parse the
V2 `permissions:` list - `rtk hook opencode --agent foreman ls` answers `{}`.

Agent definitions are read when a
session starts: a long-lived service keeps the old ones until restart or
`/reload`.

## Concurrent spawn trial

Source: SKILL.md:676-682

Spawns in a fan-out may start concurrently (`&` ... `wait` in the fan-out loop in SKILL.md Dispatch),
then brief and dispatch each worker. Scope is honest and narrow:
one bounded trial by a foreman spawner with own-family slices (n=1), at
most three spawns, 6.058s wall for three, all rc=0, panes distinct,
retired at once. No serial comparison was run, so serial per-spawn cost
is unmeasured — do not invent a number.

## Snapshot incident 2026-12-05

Source: SKILL.md:744-746

The snapshot rules in SKILL.md (Do not rely on a pipe that does not exist - arm a watcher) exist because the opposite logic
lost a scout settle on 2026-12-05: list rewrite without the own pane, a
subset snapshot, then a restart.

## Incident log

Source: SKILL.md:1047-1050

- Provider-capacity deaths: a free-tier session can die mid-turn — pane goes idle, turn unfinished; a capacity death surfaces as GONE or STALLED; no classifier distinguishes it. Respawn the same session via your agent manager (with its session id) and re-dispatch the brief; do not write a fresh brief.
- Build-profile respawn trap: a hand-run direct spawn without a session id from an `opencode run --agent <role> --model <model>` spawn starts a default Build session with no model or brief. Create sessions through `orq spawn` (transient `opencode serve` mints an empty session via `POST /api/session` with agent/model/title, then attach `--session`).

## Caps and thresholds history

Source: SKILL.md:305-307; SKILL.md:684-688

- The cap is five (raised from three at user
  direction; no measurement backs it). Any Tier W/R numbers are POLICY
  labels, not exact targets.
- **Stop signals** (POLICY labels, pending measurement — no measurement backs
  these numbers yet): provider-capacity deaths (GONE/STALLED panes); reviewer B
  findings from cross-slice contradictions; slowest-to-median slice time above
  about 2.5x; reviewpack above 400 KiB.

## Foreman heuristics note

Source: SKILL.md:258-259 (frozen-counters context)

In SKILL.md's Foreman section there is one window and one rule instead of a ladder of
heuristics, each of which lied once.
