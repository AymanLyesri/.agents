"""Fresh and retire commands, split from prune.py (refactor3).

Cross-module names are read via the defining module (paths./registry./spawn.)
at call time; live_session_ids stays bare, imported from prune.
"""
from __future__ import annotations

import re
import sys

from . import paths, registry, spawn
from .prune import live_session_ids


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
    spawn.role_model(role)  # bare preflight: fails before old-session deletion
    old_sid = registry.agent_sid(name, row)
    sid = spawn.new_sid()
    argv = spawn.pi_argv(role, name, row["pane_id"], None, sid)
    try:
        paths.herdr_json(*argv[1:])
    except Exception:
        try:
            paths.delete_session({"id": sid, "directory": row.get("cwd")})
        except Exception:
            print(f"warning: failed to delete new session {sid} after attach failure", file=sys.stderr)
        raise
    print(f"reset {name} -> new session, pane {row['pane_id']}")

    def _record_sid(registry_data):
        changed = False
        for record in registry_data.values():
            if isinstance(record, dict) and isinstance(record.get("agents"), dict) \
                    and name in record["agents"] and isinstance(record["agents"][name], dict):
                record["agents"][name]["sid"] = sid
                changed = True
        return changed

    try:
        registry.registry_update(_record_sid)
    except paths.OrqError as error:
        print(f"warning: registry sid update failed for {name}: {error}", file=sys.stderr)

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
    allow = paths.legacy_allow(pane) if pane else []
    failed: list[tuple[str, str, int, str]] = []
    closed_ids: list[str] = []
    for row in rows:
        if row["pane_id"] == pane:
            continue
        closed = paths.run(["herdr", "pane", "close", row["pane_id"]], timeout=30)
        if closed.returncode == 0:
            print(f"closed {row['name']} ({row['pane_id']})")
            closed_ids.append(row["pane_id"])
            if row["pane_id"] in allow:
                allow.remove(row["pane_id"])
        else:
            failed.append((row["name"], row["pane_id"], closed.returncode,
                           (closed.stderr or closed.stdout or "").strip()))
    if pane:
        paths.list_file(pane).write_text("".join(f"{item}\n" for item in allow))
    for r in paths.remove_tree_panes(closed_ids):
        if paths.stop_watcher(r):
            print(f"stopped watcher for retired root {r}")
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
            sid = registry.agent_sid(row["name"], row)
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
