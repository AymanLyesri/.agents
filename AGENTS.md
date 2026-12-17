# AGENTS.md

Ordo is a role-based orchestration layer for Pi coding agents running under Herdr: markdown role profiles, a Python orchestration CLI and two Pi extensions.

## Layout

- `agents/` - role profiles, one `.md` per role (`angel`, `foreman`, `planner`, `reviewer`, `scout`, `worker`).
- `extensions/` - Pi extensions: `profile.ts` (loads a role profile), `question.ts` (interactive TUI questions).
- `scripts/` - `orq.py` shim plus the `orq_impl/` Python package (stdlib only, nothing to install).
- `tests/` - `bun:test` TypeScript tests for the extensions.

## Commands

Run from the repo root. There is no package manager manifest; Python needs only the stdlib, and the tests need `bun` on PATH.

- `python3 scripts/orq.py ...` - orchestration CLI; `--help` lists the subcommands.
- `bun test tests` - runs the extension tests. Not a green gate: 1 test fails at `feac8e9` in this environment.
- `python3 scripts/orq.py watch --selftest` - watcher self-check without a model. Expect exit 0, `FAIL = 0`, `PASS >= 300`.
- `python3 scripts/orq.py doctor` - environment and profile sanity check; run it before blaming an agent.

## Conventions

- `agents/*.md` are the single source for model, subagents, persistent, tools and skills: change a pin in the profile, not in code or docs.
- Extensions load two ways: spawn/fresh/dispatch pass `-e <SKILL>/extensions/profile.ts --profile <role>`; plain `pi` auto-discovers `~/.pi/agent/extensions/ordo-profile.ts` (a symlink to the installed skill's `extensions/profile.ts`) and applies the default angel profile; when both load in one session the discovered copy yields to the explicit `-e` copy (identical realpaths are deduped by pi).
- Prefix shell reads with `rtk`; use `rtk bypass <cmd>` for proof (hashes, tests, exit codes) - a compressed summary is never proof.
- Keep the file budgets in each file's header: `SKILL.md` 16 KB, `ORCHESTRATION.md` 36 KB, each profile in `agents/` its own (4-7 KB). Trim or move detail before adding; never raise a cap alone.
- The "Shell reads" block in `SKILL.md` is hash-checked by `doctor`: do not reformat it.

## Pointers

- `SKILL.md` - shared procedure for every role.
- `ORCHESTRATION.md` - orchestrator-only: routing, task families, watcher, landing, review gate.
