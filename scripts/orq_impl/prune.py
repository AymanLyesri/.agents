"""Prune, sweep, retire, fresh, reviewpack.

Extracted from orq.py (batch B). Cross-module names are read via the
defining module (paths./spawn./registry.) at call time; same-module helpers
stay bare, including idle_candidates' globals()["idle_hours"] idiom (R8).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import paths, registry, spawn


def live_session_ids() -> set[str]:
    ids: set[str] = set()
    for row in paths.agent_rows():
        sid = (row.get("agent_session") or {}).get("value")
        if sid:
            ids.add(sid)
    return ids


def session_roots() -> list[Path]:
    """Sessions are stored per project directory, so the sweep needs every root."""
    roots = {Path.home(), paths.SKILL.parent}
    try:
        for record in registry.load_registry().values():
            if record.get("worktree"):
                roots.add(Path(record["worktree"]))
    except paths.OrqError:
        pass
    for row in paths.agent_rows():
        if row.get("cwd"):
            roots.add(Path(row["cwd"]))
    return sorted(root for root in roots if root.is_dir())


def list_sessions(root: Path) -> list[dict]:
    try:
        proc = paths.run(["opencode", "session", "list", "--format", "json", "-n", "100000"],
                   timeout=120, cwd=root)
    except subprocess.SubprocessError as error:
        paths.log(f"session list failed in {root}: {error}", paths.self_pane())
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


AGENT_SESSION = re.compile(r"^(foreman|planner|worker|reviewer|scout)-[a-z0-9]+(-\d+)?$")


def idle_hours(rows_: list[dict], sessions: dict[str, dict]) -> float:
    """Hours since anything in this family last did a thing."""
    newest = max(
        ((sessions.get((row.get("agent_session") or {}).get("value")) or {})
         .get("updated") or 0)
        for row in rows_
    )
    # A family with no transcript left has nothing to lose; age is not the guard.
    return (time.time() * 1000 - newest) / 3_600_000 if newest else float("inf")


# New in P0-6: the idle-orphan computation cmd_prune used to inline, extracted
# so manual prune and the watcher sweep (via cmd_prune) share one definition.
def idle_candidates(rows: list[dict], ws: str, sessions: dict[str, dict], idle_hours: float):
    """(orphans, untouched) for rows in ws; ws="" means every workspace.

    orphans: slug -> rows neither working/blocked nor with a busy sibling in
    scope, idle at least idle_hours. untouched: slugs dropped only for a
    recent touch. The idle_hours parameter shadows the idle_hours() helper
    above, so that helper is reached via globals().
    """
    scoped = [row for row in rows if not ws or row.get("workspace_id") == ws]
    busy = {
        re.sub(r"-\d+$", "", re.sub(r"^(foreman|planner|worker|reviewer|scout)-", "", row["name"]))
        for row in scoped
        if row.get("agent_status") in ("working", "blocked")
    }
    orphans: dict[str, list[dict]] = {}
    for row in scoped:
        if row.get("agent_status") in ("working", "blocked"):
            continue  # busy is not orphaned, whatever the registry says
        slug = re.sub(r"^(foreman|planner|worker|reviewer|scout)-", "", row["name"])
        slug = re.sub(r"-\d+$", "", slug)
        if slug not in busy:
            orphans.setdefault(slug, []).append(row)
    untouched = [slug for slug, rows_ in orphans.items()
                 if globals()["idle_hours"](rows_, sessions) < idle_hours]
    for slug in untouched:
        orphans.pop(slug)
    return orphans, untouched


def cmd_prune(args) -> int:
    """Close the gap between what is alive and what is still on disk.

    Three leaks: pane ids in watch lists for panes that no longer exist, agent
    sessions whose pane is gone, and registry records still marked live with no
    agent behind them. Reports by default; `--apply` acts on the first two.
    """
    paths.refuse_leaf("prune the family")
    # P0-6 scope. The watcher sweep passes `workspace` explicitly in its
    # Namespace ("" = global, as today) and sets `all_workspaces` there too;
    # that explicit setting is the primary mechanism, and the getattr
    # defaults below only keep other fake Namespaces (e.g. in the selftest)
    # from breaking. Manual prune defaults to the caller's workspace;
    # --all-workspaces overrides; undeterminable with no flag refuses (2).
    sweep_ws = getattr(args, "workspace", None)
    if sweep_ws is not None:
        prune_ws = sweep_ws or ""
    elif getattr(args, "all_workspaces", False):
        prune_ws = ""
    else:
        prune_ws = paths.self_ws()
        if not prune_ws:
            print("prune: workspace undeterminable (HERDR_WORKSPACE_ID unset); "
                  "pass --all-workspaces to prune every workspace", file=sys.stderr)
            return 2
    cutoff = (time.time() - args.older_than * 3600) * 1000
    live = live_session_ids()

    sessions: dict[str, dict] = {}
    for root in session_roots():
        for session in list_sessions(root):
            if session.get("id") and session["id"] not in sessions:
                sessions[session["id"]] = session
    dead_sessions = [
        session for session in sessions.values()
        if AGENT_SESSION.match(session.get("title") or "")
        and session["id"] not in live
        and (session.get("created") or 0) < cutoff
    ]
    dead_sessions.sort(key=lambda item: item.get("created") or 0)

    try:
        live_panes = {
            agent["pane_id"]
            for agent in paths.herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        }
    except (paths.OrqError, KeyError, TypeError):
        live_panes = set()
    stale_entries = 0
    for path in sorted({*paths.TMP.glob("herdr-watch-panes.*"), *paths.LEGACY.glob("herdr-watch-panes.*")}):
        try:
            lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        kept = [line for line in lines if line in live_panes]
        stale_entries += len(lines) - len(kept)

    try:
        reg = registry.load_registry()
    except paths.OrqError:
        reg = {}
    live_agents = {row["name"] for row in paths.agent_rows()}
    agents = paths.agent_rows(prune_ws or None)
    orphans, untouched = idle_candidates(agents, prune_ws, sessions, args.idle_hours)
    lingering = [
        slug for slug, record in reg.items()
        if record.get("stage") in ("planning", "working", "review")
        and not any(name in live_agents for name in (record.get("agents") or {}))
    ]
    ghosts: list[str] = []
    now_ms = time.time() * 1000
    for slug in lingering:
        record = reg.get(slug) or {}
        agents_map = record.get("agents") or {} if isinstance(record, dict) else {}
        pattern = re.compile(rf"^(foreman|planner|worker|reviewer|scout)-{re.escape(slug)}(-\d+)?$")
        recent = False
        for session in sessions.values():
            title = session.get("title") or ""
            if not (pattern.match(title) or title in agents_map):
                continue
            try:
                updated = float(session.get("updated") or 0)
            except (TypeError, ValueError):
                updated = 0
            if now_ms - updated <= args.idle_hours * 3600 * 1000:
                recent = True
                break
        if not recent:
            ghosts.append(slug)

    print(f"agent sessions: {len(sessions)} scanned, {len(live)} live, "
          f"{len(dead_sessions)} dead and older than {args.older_than:g}h")
    if dead_sessions:
        oldest = (time.time() * 1000 - (dead_sessions[0].get("created") or 0)) / 3_600_000
        newest = (time.time() * 1000 - (dead_sessions[-1].get("created") or 0)) / 3_600_000
        print(f"  age range: {newest:.1f}h .. {oldest:.0f}h")
        for session in dead_sessions[:8]:
            print(f"  - {session['id']}  {(session.get('title') or ''):<26} {session.get('directory') or ''}")
        if len(dead_sessions) > 8:
            print(f"  ... and {len(dead_sessions) - 8} more")
    print(f"watch-list entries for dead panes: {stale_entries}")
    if orphans:
        print(f"orphan families (idle, no live registry record): {len(orphans)}")
        for slug, rows_ in sorted(orphans.items(), key=lambda item: -len(item[1])):
            names = sorted(row["name"] for row in rows_)
            print(f"  {slug:<18} {len(rows_)} pane(s): {', '.join(names[:3])}"
                  f"{', ...' if len(names) > 3 else ''}")
        print("  --apply closes them; or be targeted: orq retire <slug>")
    if untouched:
        print(f"families touched in the last {args.idle_hours:g}h, left alone: "
              f"{', '.join(sorted(untouched))}")
    if lingering:
        print(f"registry records still marked live with no agent: {', '.join(lingering)}")
    print(f"registry ghosts (no live agent, no session touch in {args.idle_hours}h) "
          f"--apply retires: {', '.join(ghosts) or 'none'}")

    if not args.apply:
        print("\ndry run: nothing changed. `--apply` deletes old sessions and prunes the"
              " pane lists; add `--close-orphans` to close the panes above.")
        return 0

    deleted = 0
    for session in dead_sessions:
        if paths.delete_session(session):
            deleted += 1
        else:
            print(f"  could not delete {session['id']}")

    closed = 0
    retire_plan: list[str] = []
    orphan_sessions: list[dict] = []
    for slug, rows_ in (orphans.items() if args.close_orphans else []):
        closed_any = False
        for row in rows_:
            if row["pane_id"] == paths.self_pane():
                continue
            # The candidate snapshot is minutes stale: re-fetch this agent's
            # status immediately before closing, and never close blind.
            try:
                fresh = next((r for r in paths.agent_rows() if r.get("name") == row["name"]), None)
            except (paths.OrqError, KeyError, TypeError):
                print(f"  skip close {row['name']}: recheck failed")
                continue
            fresh_status = fresh.get("agent_status") if fresh else None
            if fresh_status in ("working", "blocked"):
                print(f"  skip close {row['name']}: now {fresh_status}")
                continue
            if paths.run(["herdr", "pane", "close", row["pane_id"]], timeout=30).returncode == 0:
                closed += 1
                closed_any = True
                sid = (row.get("agent_session") or {}).get("value")
                if sid:
                    orphan_sessions.append({"id": sid, "directory": row.get("cwd")})
        if closed_any:  # B-4: all skipped/failed rows must not retire the slug
            retire_plan.append(slug)
    retire_plan.extend(ghosts)

    def apply_plan(data):
        changed = []
        for slug in retire_plan:
            rec = data.get(slug)
            if not isinstance(rec, dict):
                continue
            if rec.get("stage") == "retired":
                continue
            rec["stage"] = "retired"
            rec["retired"] = paths.iso()
            changed.append(slug)
        return changed

    retired: list[str] = registry.registry_update(apply_plan) if retire_plan else []
    still_live = live_session_ids()
    swept = sum(
        1 for session in orphan_sessions
        if session["id"] not in still_live and paths.delete_session(session)
    )

    # Re-snapshot so the pane lists lose the panes just closed.
    try:
        now_live = {
            agent["pane_id"]
            for agent in paths.herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        }
    except (paths.OrqError, KeyError, TypeError):
        now_live = live_panes
    pruned = 0
    for path in sorted({*paths.TMP.glob("herdr-watch-panes.*"), *paths.LEGACY.glob("herdr-watch-panes.*")}):
        try:
            lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        own = path.stem.removeprefix("herdr-watch-panes.").replace("-", ":", 1)
        kept = [line for line in lines if line in now_live or line == own]
        if len(kept) != len(lines):
            pruned += len(lines) - len(kept)
            path.write_text("".join(f"{line}\n" for line in kept))

    print(f"\ndeleted {deleted}/{len(dead_sessions)} old session(s), closed {closed} orphan pane(s), "
          f"swept {swept} orphan session(s), retired {len(retired)} record(s), pruned {pruned} pane id(s)")
    remaining = [slug for slug in lingering if slug not in retired]
    if remaining:
        print("registry: run `orq retire <slug>` for the records above once you are done with them")
    return 0


def sweep_idle(ws: str = "") -> str:
    """Retire families nobody is using, from inside the watcher.

    The same path as `orq prune --apply --close-orphans`, so an automatic sweep
    and a manual prune can never disagree about what is loose. ws is the
    watcher's workspace threaded from run_timers; "" means global, as before.
    Both new cmd_prune attributes are set explicitly on this Namespace.
    """
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        cmd_prune(argparse.Namespace(apply=True, close_orphans=True,
                                     older_than=24.0, idle_hours=paths.IDLE,
                                     all_workspaces=not ws, workspace=ws))
    lines = [line for line in buffer.getvalue().splitlines() if line.startswith("deleted ")]
    return lines[-1] if lines else ""


def cmd_fresh(args) -> int:
    paths.refuse_leaf("reset an agent")
    role, slug = args.role, args.slug
    name = f"{role}-{slug}"
    rows = {row["name"]: row for row in paths.agent_rows()}
    row = rows.get(name)
    if not row:
        raise paths.OrqError(f"no such agent: {name} (spawn it instead)")
    if row.get("agent_status") in ("working", "blocked"):
        raise paths.OrqError(f"refusing: {name} is {row.get('agent_status')}; reset it between slices, not during one")
    model = spawn.role_model(role)
    old_sid = (row.get("agent_session") or {}).get("value")
    proc = paths.run(
        ["opencode", "run", "--agent", role, "--model", model, "--title", name, "--format", "json",
         "Acknowledge and wait."],
        timeout=300,
    )
    sid = ""
    for line in proc.stdout.splitlines():
        try:
            sid = json.loads(line).get("sessionID") or sid
        except json.JSONDecodeError:
            continue
    if not sid:
        raise paths.OrqError(f"session create failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    paths.herdr_json("agent", "start", name, "--kind", "opencode", "--pane", row["pane_id"],
               "--timeout", "60000", "--", "--session", sid)
    print(f"reset {name} -> new session, pane {row['pane_id']}")

    # A reset that leaves the old transcript behind leaks a session per slice,
    # and the whole point of the reset is that the old context stops being paid.
    if old_sid and old_sid != sid and not args.keep_old:
        if paths.delete_session({"id": old_sid, "directory": row.get("cwd")}):
            print(f"old session deleted: {old_sid}")
        else:
            print(f"old session kept (delete failed): {old_sid} (--keep-old to silence)")

    print(spawn.ensure_watcher(paths.require_pane()))
    return 0


def cmd_retire(args) -> int:
    paths.refuse_leaf("retire agents")
    target = args.target
    if any(target.startswith(role + "-") for role in paths.ROLES):
        pattern = re.compile(rf"^{re.escape(target)}$")
        slug = target.split("-", 1)[1]
    else:
        pattern = re.compile(rf"^(foreman|planner|worker|reviewer|scout)-{re.escape(target)}(-\d+)?$")
        slug = target
    # Retiring `worker-universe-2` must not write the family's ledger: the
    # family is `universe`, and a child being closed says nothing about it. The
    # old path recorded `universe-2` as retired (a stray the family gate can
    # never match) and, on the no-agent path, could retire the family under the
    # child's name - which is how a worker being sent home swallowed its
    # foreman's settle an hour later.
    # A child is decided by its role, not by an `-N` suffix: `worker-pricing` has
    # no suffix and still must not retire the `pricing` family. On 2026-12-04 the
    # foreman retired its one worker, the family was marked retired, and its own
    # settle was dropped as "family retired, not delivered" a minute later.
    family = re.sub(r"-\d+$", "", slug)
    child = target.split("-", 1)[0] in paths.LEAF_ROLES
    rows = [row for row in paths.agent_rows(paths.self_ws() or None) if pattern.match(row["name"])]
    if not rows:
        # A thread whose panes are already gone still needs closing in the record.
        def mutate_no_live(registry):
            if child:
                return False
            if slug in registry and isinstance(registry[slug], dict) and registry[slug].get("stage") != "retired":
                registry[slug]["stage"] = "retired"
                registry[slug]["retired"] = paths.iso()
                return True
            return False

        try:
            changed = registry.registry_update(mutate_no_live)
        except paths.OrqError:
            changed = False
        if child:
            print(f"no live agents; {slug} is a child, the family stays as it is")
            return 0
        if changed:
            print(f"no live agents; registry: {slug} -> retired")
            return 0
        print(f"no agents match {pattern.pattern}")
        return 1
    busy = [row for row in rows if row.get("agent_status") in ("working", "blocked")]
    if busy and not args.force:
        print("refusing: still working or blocked (re-run with --force if you mean it):")
        for row in busy:
            print(f"  {row['name']} {row['pane_id']}")
        return 1

    pane = paths.self_pane()
    allow = paths.read_allow(pane) if pane else []
    failed: list[tuple[str, str, int, str]] = []
    for row in rows:
        if row["pane_id"] == pane:
            continue
        closed = paths.run(["herdr", "pane", "close", row["pane_id"]], timeout=30)
        if closed.returncode == 0:
            print(f"closed {row['name']} ({row['pane_id']})")
            if row["pane_id"] in allow:
                allow.remove(row["pane_id"])
        else:
            failed.append((row["name"], row["pane_id"], closed.returncode,
                           (closed.stderr or closed.stdout or "").strip()))
    if pane:
        paths.list_file(pane).write_text("".join(f"{item}\n" for item in allow))
    if failed:
        print("failed to close:")
        for name, pane_id, rc, error in failed:
            print(f"  {name} {pane_id} rc={rc} {error}".rstrip())

    # Session deletion below keeps its existing behaviour for failed closes:
    # still_live re-lists live agents, so a still-live pane's session is
    # skipped; only a session herdr no longer lists would be deleted.
    if not args.keep_sessions:
        still_live = live_session_ids()
        gone = 0
        for row in rows:
            sid = (row.get("agent_session") or {}).get("value")
            if not sid or sid in still_live:
                continue
            if paths.delete_session({"id": sid, "directory": row.get("cwd")}):
                gone += 1
        if gone:
            print(f"sessions deleted: {gone} (keep them next time with --keep-sessions)")

    def mutate_live(registry):
        if child or failed:  # B-3: a failed close must not mark the record retired
            return False
        if slug in registry and isinstance(registry[slug], dict):
            registry[slug]["stage"] = "retired"
            registry[slug]["retired"] = paths.iso()
            return True
        return False

    try:
        changed = registry.registry_update(mutate_live)
    except paths.OrqError as error:
        print(f"registry: {error}")
        if child:
            print(f"registry: {slug} closed; the family {family} stays as it is")
    else:
        if child:
            print(f"registry: {slug} closed; the family {family} stays as it is")
        elif changed:
            print(f"registry: {slug} -> retired")
    return 1 if failed else 0


def cmd_reviewpack(args) -> int:
    registry.validate_slug(args.slug)
    repo = Path(args.repo).resolve()
    probe = paths.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], timeout=30)
    if probe.returncode != 0:
        raise paths.OrqError(f"not a git repo: {repo} ({probe.stderr.strip()})")
    repo = Path(probe.stdout.strip())
    paths.REVIEWS.mkdir(parents=True, exist_ok=True)
    out = paths.REVIEWS / f"{args.slug}.md"
    base = args.rev

    def git(*git_args: str, timeout: float = 120) -> str:
        proc = paths.run(["git", *git_args], timeout=timeout, cwd=repo)
        return proc.stdout if proc.returncode == 0 else f"(git {' '.join(git_args)} failed: {proc.stderr.strip()})"

    branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
    head = git("rev-parse", "--short", "HEAD").strip()
    subject = git("log", "-1", "--format=%s").strip()
    # One exclusion list drives stat, diff, and the untracked listing, so a
    # path excluded in one section never appears in another.
    excluded_roots = ("web/node_modules", "target", ".codegraph")
    excludes = [f":(exclude){root}" for root in excluded_roots]
    diff = git("diff", base, "--", ".", *excludes)
    stat = git("diff", "--stat", base, "--", ".", *excludes)
    untracked = [
        path for path in (
            line[3:].strip('"')
            for line in git("status", "--porcelain", "--untracked-files=all").splitlines()
            if line.startswith("??")
        )
        if not any(path == root or path.startswith(root + "/") for root in excluded_roots)
    ]
    cap = 50 * 1024

    def untracked_block(rel: str) -> str:
        path = repo / rel
        lines = [f"### {rel}"]
        try:
            total = path.stat().st_size
            with path.open("rb") as handle:
                data = handle.read(cap + 1)  # sample checked for binary: first cap+1 bytes
        except OSError as error:
            return "\n".join(lines + [f"(unreadable: {error})", ""])
        if b"\x00" in data:
            return "\n".join(lines + [
                f"(binary file skipped: NUL byte in first {len(data)} bytes read; {total} bytes total)", ""])
        block = lines + ["```text", data[:cap].decode("utf-8", errors="replace").rstrip("\n")]
        if total > cap:
            block.append(f"... [truncated: showing first {cap} of {total} bytes]")
        return "\n".join(block + ["```", ""])

    pack = "\n".join(
        [
            f"# Review pack: {args.slug}",
            "",
            f"Repo: {repo}",
            f"Diff: {base}..working tree   Branch: {branch}",
            f"HEAD: {head} {subject}",
            "",
            "This file IS the change. Read it and judge it; do not survey the tree, do",
            "not read dependency source (node_modules, vendored crates), and do not run",
            "git commands of your own. If a fact you need is not here, say exactly what",
            "is missing and stop.",
            "",
            "## Files touched",
            "```",
            stat.rstrip(),
            "```",
            "",
            "## Untracked files (new; text contents capped at 50 KiB each below)",
            "```",
            "\n".join(untracked),
            "```",
            "",
            *(untracked_block(rel) for rel in untracked),
            "## Diff",
            "```diff",
            diff.rstrip(),
            "```",
            "",
        ]
    )
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    tmp.write_text(pack)
    tmp.replace(out)
    changed = len(re.findall(r"^[+-][^+-]", diff, re.MULTILINE))
    size = out.stat().st_size
    print(f"pack: {out}  ({size // 1024} KiB)")
    if changed < 5:
        print(f"WARNING: almost no changed lines against {base}. The tree may already be")
        print("         committed: pass the base revision (e.g. the commit before the work).")
    if size > 400_000:
        print("WARNING: over 400 KiB. Split the review by directory, or send --stat only")
        print("         and the hunks that matter; a diff this size is a slice too big.")
    return 0
