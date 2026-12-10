"""Spawn: role models, caller identity, ownership gate, watcher ensure, cmd_spawn.

Extracted from orq.py (batch A). refuse_leaf/caller_name/caller_role stay here
(not cli.py) so registry/verify/prune/watcher need no cli import.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from . import paths, registry

def role_model(role: str) -> str:
    try:
        text = (paths.AGENTS / f"{role}.md").read_text()
    except OSError as error:
        raise paths.OrqError(f"no role profile for {role}: {error}") from error
    found = re.search(r"^model:\s*(.+)$", text, re.MULTILINE)
    if not found:
        raise paths.OrqError(f"no model: line in {paths.AGENTS / f'{role}.md'}")
    return found.group(1).strip()


def agent_rows(ws: str | None = None) -> list[dict]:
    agents = paths.herdr_json("agent", "list").get("result", {}).get("agents", [])
    rows = []
    for agent in agents:
        if not agent.get("name"):
            continue
        if ws and agent.get("workspace_id") != ws:
            continue
        rows.append(agent)
    return rows


def caller_name() -> str | None:
    """This pane's full agent name (e.g. `foreman-<slug>`), or None when unnamed.

    New alongside `caller_role()`: the role alone discards the slug, and the
    spawn ownership gate needs the family the caller belongs to. Same pane
    lookup idiom as `caller_role()`; None is not refused (see there).
    """
    pane = paths.self_pane()
    if not pane:
        return None
    for row in agent_rows():
        if row.get("pane_id") == pane:
            return row.get("name") or None
    return None


def caller_role() -> str | None:
    """The role in this pane's agent name, or None when it carries none.

    `orq spawn` names every agent `<role>-<slug>`, so the prefix before the
    first dash is the role. The orchestrator's own pane has no agent name and
    a hand-started one may be named anything: None is not refused, because a
    guard that cannot see the caller is not a reason to block it.
    """
    name = caller_name()
    if not name:
        return None
    return name.split("-", 1)[0] or None


def refuse_leaf(action: str) -> None:
    """The mutators are not for leaves: a leaf has no family to manage."""
    caller = caller_role()
    if caller in paths.LEAF_ROLES:
        raise paths.OrqError(
            f"refusing: {caller} is a leaf role and cannot {action}. "
            f"Only {' and '.join(paths.SPAWNERS)} manage agents; report the need upward."
        )
    if caller is not None and caller not in ("angel", "foreman"):
        raise paths.OrqError(
            f"refusing: unknown caller role {caller!r} cannot {action}. "
            f"Only {' and '.join(paths.SPAWNERS)} manage agents; report the need upward."
        )


def check_spawn_ownership(caller_name: str | None, target_role: str, target_slug: str) -> None:
    """Family gate for `cmd_spawn`, pure in its arguments (see selftest matrix).

    None/angel may spawn anything (the orchestrator's pane is unnamed);
    a foreman may spawn leaves only inside its own family, where family
    strips a trailing `-N` slice suffix, so `foreman-<slug>` may spawn
    `worker-<slug>-2` and vice versa. A foreman never spawns a foreman,
    and a leaf never spawns. Unknown named roles are left to
    `refuse_leaf`, which `cmd_spawn` runs first.
    """
    if not caller_name:
        return
    caller = caller_name.split("-", 1)[0]
    if caller == "angel" or caller not in ("foreman", *paths.LEAF_ROLES):
        return
    if caller in paths.LEAF_ROLES:
        raise paths.OrqError(
            f"refusing: {caller} is a leaf role and cannot spawn agents. "
            f"Only {' and '.join(paths.SPAWNERS)} manage agents; report the need upward."
        )
    if target_role == "foreman":
        raise paths.OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    caller_slug = caller_name.split("-", 1)[1] if "-" in caller_name else ""

    def family_of(value: str) -> str:
        return re.sub(r"-\d+$", "", value)

    if family_of(caller_slug) != family_of(target_slug):
        raise paths.OrqError(
            f"refusing: {caller_name} (family {family_of(caller_slug)!r}) cannot spawn "
            f"{target_role}-{target_slug} (family {family_of(target_slug)!r}); "
            f"a foreman spawns only its own family"
        )


def ensure_watcher(pane: str) -> str:
    lock_path = paths.TMP / "orq.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    started_pid: int | None = None
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pid = paths.read_pid(pane)
        if pid and paths.pid_alive(pid) and paths._pid_is_our_watcher(pid, pane):
            return f"watcher running (pid {pid})"
        with paths.watcher_log_file(pane).open("a") as log_handle:
            paths.dead_file(pane).unlink(missing_ok=True)
            child = subprocess.Popen(
                [sys.executable, str(paths.ENTRY), "watch", "--pane", pane, "--workspace", paths.self_ws()],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=True,
                close_fds=True,
            )
        paths.pid_file(pane).write_text(str(child.pid))
        started_pid = child.pid
    # Survival sleep outside the flock: the lock is released (with-block exit)
    # before sleeping, so other ensure_watcher callers are not blocked on it.
    time.sleep(0.6)
    return f"watcher started (pid {started_pid})"


def cmd_spawn(args) -> int:
    role, slug = args.role, args.slug
    if role not in paths.ROLES:
        raise paths.OrqError(f"role must be one of {', '.join(paths.ROLES)}")
    # Placement: here, before the dry-run return and any session creation,
    # so a dry-run validates --model "" too.
    if getattr(args, "model", None) == "":
        raise paths.OrqError('refusing: --model "" is empty; pass a provider/model or omit --model')
    caller = caller_role()
    refuse_leaf("spawn agents")
    if role == "foreman" and caller == "foreman":
        raise paths.OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    registry.validate_slug(slug)
    if role == "foreman":
        try:
            record = registry.load_registry().get(slug)
        except paths.OrqError:
            record = None
        if record is None:
            raise paths.OrqError(
                f"refusing: no registry record for {slug}; create it first: "
                f"orq registry init {slug} --task \"<text>\""
            )
        if (
            isinstance(record, dict)
            and not record.get("scope")
            and not getattr(args, "no_scope", None)
            and not record.get("no_scope_reason")
        ):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
        if not isinstance(record, dict) and not getattr(args, "no_scope", None):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
    name = f"{role}-{slug}"
    if any(row["name"] == name for row in agent_rows()):
        print(f"exists: {name}")
        return 0
    model = getattr(args, "model", None) or role_model(role)
    workdir = Path(os.environ.get("HERDR_SPAWN_CWD") or os.getcwd()).resolve()

    if args.dry_run:
        print(f"workdir: {workdir}")
        print(f"session: opencode run --agent {role} --model {model} --title {name} --format json")
        print("pane:    herdr pane split --current --direction down --new-tab")
        print(f"agent:   herdr agent start {name} --kind opencode")
        return 0

    # Gate-first: pane + ownership before any session/pane creation; the
    # dry-run above stays pane-less on purpose.
    paths.require_pane()
    check_spawn_ownership(caller_name(), role, slug)

    proc = paths.run(
        ["opencode", "run", "--agent", role, "--model", model, "--title", name, "--format", "json",
         "Acknowledge and wait."],
        timeout=300,
        cwd=workdir,
    )
    sid = ""
    for line in proc.stdout.splitlines():
        try:
            sid = json.loads(line).get("sessionID") or sid
        except json.JSONDecodeError:
            continue
    if not sid:
        raise paths.OrqError(f"session create failed: {(proc.stderr or proc.stdout).strip()[:200]}")

    pane_id = None
    try:
        pane = paths.herdr_json("pane", "split", "--current", "--direction", "down", "--cwd", str(workdir), "--no-focus")
        pane_id = pane.get("result", {}).get("pane", {}).get("pane_id")
        moved = paths.herdr_json("pane", "move", pane_id, "--new-tab", "--label", name, "--no-focus")
        pane_id = moved.get("result", {}).get("move_result", {}).get("pane_id") or pane_id

        last = ""
        for _ in range(5):
            started = paths.run(
                ["herdr", "agent", "start", name, "--kind", "opencode", "--pane", pane_id,
                 "--timeout", "60000", "--", "--session", sid],
                timeout=120,
            )
            last = (started.stderr or started.stdout).strip()
            try:
                if json.loads(started.stdout).get("result", {}).get("agent"):
                    break
            except json.JSONDecodeError:
                pass
            time.sleep(1)
        else:
            raise paths.OrqError(f"start failed: {last[:300]}")

        existing = paths.read_allow(paths.require_pane())
        if pane_id not in existing:
            with paths.list_file(paths.require_pane()).open("a") as handle:
                handle.write(f"{pane_id}\n")
        # The watcher drops a settle only when a record exists whose stage is
        # not live (`record is not None` in retired_family); spawn writes
        # stage=working so this family is explicitly live, not merely no-record.
        # A slice (`3dchart-2`) is the same family: its record is the family's,
        # and its agent lives in that record's agents map under the full name.
        family = re.sub(r"-\d+$", "", slug)

        def mutate(registry):
            record = registry.setdefault(family, {"task": "", "created": paths.iso()})
            record["stage"] = "working"
            record.setdefault("agents", {})[name] = {"role": role}
            if role == "foreman" and getattr(args, "no_scope", None):
                record["no_scope_reason"] = args.no_scope
                if slug != family and isinstance(registry.get(slug), dict):
                    registry[slug]["no_scope_reason"] = args.no_scope

        registry.registry_update(mutate)
    except Exception:
        try:
            if pane_id:
                paths.run(["herdr", "pane", "close", pane_id], timeout=30)
        except Exception:
            pass
        try:
            if sid:
                paths.delete_session({"id": sid, "directory": str(workdir)})
        except Exception:
            pass
        try:
            if pane_id:
                remaining = [p for p in paths.read_allow(paths.require_pane()) if p != pane_id]
                paths.list_file(paths.require_pane()).write_text("".join(f"{p}\n" for p in remaining))
        except Exception:
            pass
        raise
    print(f"spawned {name} pane={pane_id}")
    print(ensure_watcher(paths.require_pane()))
    tab = os.environ.get("HERDR_TAB_ID")
    if tab:
        paths.run(["herdr", "tab", "focus", tab], timeout=10)
    return 0
