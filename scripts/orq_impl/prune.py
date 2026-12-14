"""Prune and sweep.

Extracted from orq.py (batch B). Cross-module names are read via the
defining module (paths./registry.) at call time; same-module helpers
stay bare, including idle_candidates' globals()["idle_hours"] idiom (R8).
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from . import paths, registry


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


def _slug_family(value, *, name_form: bool) -> str:
    """Family slug for ``value`` (D3: one normalisation, two entry points).

    Name form (agent names): strip one leading ``<role>-`` for role in
    paths.ROLES, then trailing ``-\\d+$``. Bare-slug form (registry/record
    slugs, already-normalised families): trailing ``-\\d+$`` only -- never
    strip a role word, so bare ``worker-held`` stays ``worker-held`` and is
    not conflated with family ``held``.
    """
    if not isinstance(value, str):
        return ""
    if name_form:
        for role in paths.ROLES:
            if value.startswith(f"{role}-"):
                value = value[len(role) + 1:]
                break
    return re.sub(r"-\d+$", "", value)


def _family_slug(name: str) -> str:
    return _slug_family(name, name_form=True)


def _bare_slug(value) -> str:
    return _slug_family(value, name_form=False)


def _pending_slugs() -> set[str]:
    """Family slugs named in any persisted watcher state's pending list.

    Tolerant scan (status_doctor.py:105-124 precedent): TMP+LEGACY
    herdr-watch-state.*.json, unreadable files ignored, a name may be a
    bare string or a dict entry's ``name`` (pending persists as a list of
    dicts; the in-memory dict form is tolerated too).
    """
    slugs: set[str] = set()
    seen: set = set()
    candidates = []
    for root in (paths.TMP, paths.LEGACY):
        try:
            candidates.extend(root.glob("herdr-watch-state.*.json"))
        except OSError:
            continue
    for path in sorted(set(candidates), key=lambda p: str(p)):
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        try:
            payload = json.loads(path.read_text(errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        pending = payload.get("pending")
        if isinstance(pending, dict):
            entries: list = [*pending.keys(), *pending.values()]
        elif isinstance(pending, list):
            entries = pending
        else:
            continue
        for entry in entries:
            if isinstance(entry, str):
                name = entry
            elif isinstance(entry, dict):
                name = entry.get("name")
            else:
                continue
            if isinstance(name, str):
                slug = _family_slug(name) if any(name.startswith(f"{r}-") for r in paths.ROLES) else ""
                if slug:
                    slugs.add(slug)
    return slugs


# New in P0-6: the idle-orphan computation cmd_prune used to inline, extracted
# so manual prune and the watcher sweep (via cmd_prune) share one definition.
def idle_candidates(rows: list[dict], ws: str, sessions: dict[str, dict], idle_hours: float,
                    stages=None, pending_slugs=None):
    """(orphans, untouched) for rows in ws; ws="" means every workspace.

    orphans: slug -> rows neither working/blocked nor with a busy sibling in
    scope, idle at least idle_hours. untouched: slugs dropped only for a
    recent touch or a lease (live foreman owner row, registry stage
    planning/review, or a watcher-state pending mention; stages and
    pending_slugs default to no such protection). The idle_hours parameter
    shadows the idle_hours() helper above, so that helper is reached via
    globals().
    """
    scoped = [row for row in rows if not ws or row.get("workspace_id") == ws]
    busy = {
        _family_slug(row["name"])
        for row in scoped
        if row.get("agent_status") in ("working", "blocked")
    }
    # Field-free lease (C-lease): a live foreman owner row at ANY status,
    # a held registry stage, or a pending watcher mention protects the
    # whole family. Busy siblings above already exclude their slug.
    leased = {
        _family_slug(row["name"])
        for row in scoped
        if isinstance(row.get("name"), str) and row["name"].startswith("foreman-")
    }
    # stages keys and pending_slugs are bare families already: bare form
    # only (trailing digits), never a second role-word strip (D3).
    leased |= {_bare_slug(slug) for slug, stage in (stages or {}).items()
               if stage in ("planning", "review")}
    leased |= {_bare_slug(slug) for slug in (pending_slugs or ())}
    leased.discard("")
    orphans: dict[str, list[dict]] = {}
    for row in scoped:
        if row.get("agent_status") in ("working", "blocked"):
            continue  # busy is not orphaned, whatever the registry says
        slug = _family_slug(row["name"])
        if slug not in busy:
            orphans.setdefault(slug, []).append(row)
    untouched = [slug for slug, rows_ in orphans.items()
                 if slug in leased
                 or globals()["idle_hours"](rows_, sessions) < idle_hours]
    for slug in untouched:
        orphans.pop(slug)
    return orphans, untouched


def _watch_list_files() -> list[Path]:
    return sorted({*paths.TMP.glob("herdr-watch-panes.*"), *paths.LEGACY.glob("herdr-watch-panes.*")})


def _live_pane_set(fallback: set) -> set:
    try:
        return {agent["pane_id"] for agent in paths.snapshot_agents()}
    except (paths.OrqError, KeyError, TypeError):
        return fallback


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

    live_panes = _live_pane_set(set())
    stale_entries = 0
    for path in _watch_list_files():
        try:
            lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        kept = [line for line in lines if line in live_panes]
        stale_entries += len(lines) - len(kept)
    for path in paths.tree_map_files():
        data = paths.read_tree_map_file(path)
        if data is None:
            continue
        declared = paths.declared_root(data, path)
        if declared and declared not in live_panes and declared != paths.self_pane():
            stale_entries += len(data["panes"])
        else:
            stale_entries += sum(1 for pid in data["panes"] if pid not in live_panes and pid != declared)

    try:
        reg = registry.load_registry()
    except paths.OrqError:
        reg = {}
    live_agents = {row["name"] for row in paths.agent_rows()}
    agents = paths.agent_rows(prune_ws or None)
    # Lease inputs, computed once for both the orphan and ghost decisions:
    # registry stage keyed by family slug, plus pending watcher mentions.
    stages = {_bare_slug(slug): (record.get("stage") if isinstance(record, dict) else None)
              for slug, record in reg.items()}
    pending_slugs = _pending_slugs()
    orphans, untouched = idle_candidates(agents, prune_ws, sessions, args.idle_hours,
                                          stages=stages, pending_slugs=pending_slugs)
    lingering = [
        slug for slug, record in reg.items()
        if paths.lingering(record, live_agents)
    ]
    ghosts: list[str] = []
    now_ms = time.time() * 1000
    for slug in lingering:
        record = reg.get(slug) or {}
        family = _bare_slug(slug)
        stage = stages.get(family)
        if stage is None and isinstance(record, dict):
            stage = record.get("stage")
        if stage in ("planning", "review") or family in pending_slugs or slug in pending_slugs:
            continue  # leased: held stage or a pending watcher mention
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
        print(f"families leased or touched in the last {args.idle_hours:g}h, left alone: "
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
    now_live = _live_pane_set(live_panes)
    pruned = 0
    for path in _watch_list_files():
        try:
            lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        own = path.stem.removeprefix("herdr-watch-panes.").replace("-", ":", 1)
        kept = [line for line in lines if line in now_live or line == own]
        if len(kept) != len(lines):
            pruned += len(lines) - len(kept)
            path.write_text("".join(f"{line}\n" for line in kept))

    tree_ids: set[str] = set()
    for path in paths.tree_map_files():
        data = paths.read_tree_map_file(path)
        if data is None:
            continue
        declared = paths.declared_root(data, path)
        dead = {pid for pid in data["panes"] if pid not in now_live and pid != declared}
        dead_root = declared if declared and declared not in now_live and declared != paths.self_pane() else ""
        if dead_root:
            pruned += len(data["panes"])
            tree_ids.add(dead_root)
            tree_ids.update(dead)
        else:
            pruned += len(dead)
            tree_ids.update(dead)
    if tree_ids:
        for root in paths.remove_tree_panes(list(tree_ids)):
            paths.stop_watcher(root)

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
