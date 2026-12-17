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
        sid = registry.agent_sid(row.get("name") or "", row)
        if sid:
            ids.add(sid)
    return ids


def session_roots() -> list[Path]:
    """Pi sessions live in one place: {TMP}/pi-sessions."""
    root = paths.pi_sessions_dir()
    return [root] if root.is_dir() else []


_SID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32}")


def _ts_ms(value) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value * 1000) if value < 10_000_000_000 else int(value)
    if isinstance(value, str) and value:
        try:
            return _ts_ms(float(value))
        except ValueError:
            pass
        try:
            import datetime
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return int(parsed.timestamp() * 1000)
        except ValueError:
            return None
    return None


def _registry_sid_names() -> dict[str, str]:
    """sid -> agent name from the registry (agent_sid's inverse mapping)."""
    try:
        reg = registry.load_registry()
    except paths.OrqError:
        return {}
    names: dict[str, str] = {}
    for record in reg.values():
        if not isinstance(record, dict) or not isinstance(record.get("agents"), dict):
            continue
        for name, entry in record["agents"].items():
            if not isinstance(entry, dict):
                continue
            for key in ("sid", "session_id", "session", "id"):
                value = entry.get(key)
                if isinstance(value, str) and value:
                    names.setdefault(value, name)
                    break
    return names


def _parse_pi_session(path: Path, sid_to_name: dict[str, str] | None = None) -> dict | None:
    # Title/name come only from the first-line JSON header (name/title) or
    # the registry sid->name mapping; never scan the prompt body (its role
    # examples would be mistaken for this session's agent name).
    try:
        with path.open("rb") as handle:
            first = handle.readline(65536).decode(errors="replace").strip()
        stat = path.stat()
    except OSError as error:
        paths.log(f"prune: skipping unreadable pi session {path}: {error}", paths.self_pane())
        return None
    data = {}
    try:
        parsed = json.loads(first) if first else None
        if isinstance(parsed, dict):
            data = parsed
    except ValueError:
        data = {}
    sid = None
    for key in ("id", "sessionId", "session_id", "sessionID"):
        if isinstance(data.get(key), str) and data[key]:
            sid = data[key]
            break
    if not sid:
        token = path.name[: -len(".jsonl")] if path.name.endswith(".jsonl") else path.name
        token = token.rsplit("_", 1)[-1]
        sid = token if _SID_RE.fullmatch(token) else None
    if not sid:
        paths.log(f"prune: skipping unparseable pi session {path}", paths.self_pane())
        return None
    cwd = next((data[k] for k in ("cwd", "directory", "workdir") if isinstance(data.get(k), str)), "")
    title = next((data[k] for k in ("name", "title") if isinstance(data.get(k), str) and data[k]), "")
    if not title:
        if sid_to_name is None:
            sid_to_name = _registry_sid_names()
        title = sid_to_name.get(sid, "")
    created = _ts_ms(data.get("timestamp") or data.get("created")) or int(stat.st_mtime * 1000)
    return {"id": sid, "title": title, "directory": cwd, "cwd": cwd,
            "created": created, "updated": int(stat.st_mtime * 1000), "path": str(path)}


def list_sessions(root: Path) -> list[dict]:
    """Scan {TMP}/pi-sessions (root kept for caller compatibility)."""
    sid_to_name = _registry_sid_names()
    sessions = []
    for path in paths.pi_session_files():
        parsed = _parse_pi_session(path, sid_to_name)
        if parsed is not None:
            sessions.append(parsed)
    return sessions


AGENT_SESSION = re.compile(rf"^(?:{'|'.join(paths.ROLES)})-[a-z0-9]+(-\d+)?$")


def idle_hours(rows_: list[dict], sessions: dict[str, dict]) -> float:
    """Hours since anything in this family last did a thing."""
    newest = max(
        ((sessions.get(registry.agent_sid(row.get("name") or "", row)) or {})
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


# A tab label spawn sets is `<role>-<slug>`; the boundary guards keep
# `worker-websearch-2` or a path segment from being read as a bare match.
_LABEL_RE = re.compile(
    "(?:^|[^a-z0-9_-])(?:" + "|".join(paths.ROLES)
    + r")-[a-z0-9]{4,16}(?:v\d+)?(?:-\d+)?(?![a-z0-9_-])"
)


def _pane_cwd(pane: dict) -> str:
    cwd = pane.get("cwd") or pane.get("foreground_cwd") or ""
    if not isinstance(cwd, str):
        return ""
    return cwd.removesuffix(" (deleted)")


def _pane_label(pane: dict) -> str:
    tokens = pane.get("tokens")
    tree = tokens.get("tree") if isinstance(tokens, dict) else None
    return tree if isinstance(tree, str) else ""


def _under(path: str, root: str) -> bool:
    if not path or not root:
        return False
    child, base = Path(path), Path(root)
    return child == base or base in child.parents


def _stale_pending() -> dict[str, dict]:
    """pane_id -> pending record old enough that its spawn cannot be active.

    A record without a usable ts is treated as stale: our writer always
    stamps one, so it is a leftover, not a live spawn.
    """
    now = time.time()
    stale: dict[str, dict] = {}
    for row in paths.pending_pane_rows():
        try:
            ts = float(row.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if now - ts >= paths.PENDING_GRACE:
            stale[row["pane_id"]] = row
    return stale


def _listed_panes() -> set[str]:
    """Every pane some tree map or watch list already knows about."""
    listed: set[str] = set()
    for path in paths.tree_map_files():
        data = paths.read_tree_map_file(path)
        if data is None:
            continue
        listed.update(data["panes"])
        listed.add(paths.declared_root(data, path))
    for path in _watch_list_files():
        try:
            listed.update(line.strip() for line in path.read_text().splitlines() if line.strip())
        except OSError:
            continue
    return listed


def _declared_roots() -> set[str]:
    roots: set[str] = set()
    for path in paths.tree_map_files():
        data = paths.read_tree_map_file(path)
        if data is not None:
            roots.add(paths.declared_root(data, path))
    return roots


def _worktree_roots(panes: list[dict], reg: dict) -> set[str]:
    """Ordo worktree bases: $HOME/.worktrees, registry worktrees + parents,
    and the cwd of declared root panes seen in this snapshot."""
    roots = {str(Path.home() / ".worktrees")}
    for record in reg.values():
        if not isinstance(record, dict) or not record.get("worktree"):
            continue
        worktree = Path(str(record["worktree"]))
        roots.add(str(worktree))
        roots.add(str(worktree.parent))
    live = {p.get("pane_id"): p for p in panes if isinstance(p, dict)}
    for root in _declared_roots():
        cwd = _pane_cwd(live.get(root) or {})
        if cwd:
            roots.add(cwd)
    return roots


def agentless_orphans(panes: list[dict], *, live_agent_panes: set[str], listed: set[str],
                      roots: set[str], self_pane: str, pending: dict[str, dict],
                      worktree_roots: set[str], ws: str = "") -> list[tuple[dict, str]]:
    """(pane, reason) for unlisted agentless panes that look like ordo leftovers.

    Pure: every live fact is passed in. reason is the first evidence that
    matches: pending (a stale spawn record), label (a role-slug tab label),
    cwd (inside an ordo worktree root). A listed pane, a root, a live agent,
    the focused pane and this pane are never candidates.
    """
    found: list[tuple[dict, str]] = []
    for pane in panes:
        pane_id = pane.get("pane_id")
        if not isinstance(pane_id, str) or not pane_id:
            continue
        if ws and pane.get("workspace_id") != ws:
            continue
        if pane_id == self_pane or pane_id in roots or pane_id in listed or pane_id in live_agent_panes:
            continue
        if pane.get("focused") or pane.get("agent"):
            continue
        if pane.get("agent_status") not in (None, "", "unknown"):
            continue
        cwd = _pane_cwd(pane)
        label = _pane_label(pane)
        if pane_id in pending:
            reason = "pending"
        elif _LABEL_RE.search(label):
            reason = "label"
        elif any(_under(cwd, root) for root in worktree_roots):
            reason = "cwd"
        else:
            continue
        found.append((pane, reason))
    found.sort(key=lambda item: item[0]["pane_id"])
    return found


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
    all_agent_rows = paths.agent_rows()
    live_agents = {row["name"] for row in all_agent_rows}
    live_agent_panes = {row["pane_id"] for row in all_agent_rows if row.get("pane_id")}
    agents = paths.agent_rows(prune_ws or None)
    # Lease inputs, computed once for both the orphan and ghost decisions:
    # registry stage keyed by family slug, plus pending watcher mentions.
    stages = {_bare_slug(slug): (record.get("stage") if isinstance(record, dict) else None)
              for slug, record in reg.items()}
    pending_slugs = _pending_slugs()
    # Agentless-pane evidence: the pane snapshot is the one live read; the
    # stale-pending map, tree/watch-list ids and declared roots are file facts.
    pane_snapshot = paths.pane_rows(prune_ws or None)
    stale_pending = _stale_pending()
    listed_panes = _listed_panes()
    declared_roots = _declared_roots()
    orphan_panes = agentless_orphans(
        pane_snapshot, live_agent_panes=live_agent_panes, listed=listed_panes,
        roots=declared_roots, self_pane=paths.self_pane(), pending=stale_pending,
        worktree_roots=_worktree_roots(pane_snapshot, reg), ws=prune_ws)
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
        pattern = re.compile(rf"^(?:{'|'.join(paths.ROLES)})-{re.escape(slug)}(-\d+)?$")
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
    print(f"orphan panes (unlisted, agentless): {len(orphan_panes)}")
    for pane, reason in orphan_panes:
        pane_id = pane["pane_id"]
        label = stale_pending.get(pane_id, {}).get("name") or _pane_label(pane) or "-"
        print(f"  - {pane_id}  {reason}  {label}  cwd={_pane_cwd(pane)}")
    if orphan_panes:
        print("  --apply --close-orphans closes them")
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
                sid = registry.agent_sid(row["name"], row)
                if sid:
                    orphan_sessions.append({"id": sid, "directory": row.get("cwd")})
        if closed_any:  # B-4: all skipped/failed rows must not retire the slug
            retire_plan.append(slug)
    if args.close_orphans:
        # Pending records whose pane is gone are pure leftovers; only apply
        # removes files, and only for panes absent from the initial snapshot.
        present = {pane.get("pane_id") for pane in pane_snapshot}
        for row in paths.pending_pane_rows():
            if row.get("pane_id") not in present:
                paths.clear_pending_pane(row["pane_id"])
        for pane, _reason in orphan_panes:
            pane_id = pane["pane_id"]
            # Same rule as the named-agent loop: the snapshot is stale, so
            # re-fetch this pane immediately before closing, never blindly.
            try:
                fresh = next((r for r in paths.pane_rows() if r.get("pane_id") == pane_id), None)
            except (paths.OrqError, KeyError, TypeError):
                print(f"  skip close {pane_id}: recheck failed")
                continue
            if fresh is None:
                print(f"  skip close {pane_id}: gone")
                continue
            if fresh.get("focused"):
                print(f"  skip close {pane_id}: now focused")
                continue
            if fresh.get("agent") or fresh.get("agent_status") not in (None, "", "unknown"):
                print(f"  skip close {pane_id}: now agent")
                continue
            if paths.run(["herdr", "pane", "close", pane_id], timeout=30).returncode == 0:
                closed += 1
                paths.clear_pending_pane(pane_id)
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
