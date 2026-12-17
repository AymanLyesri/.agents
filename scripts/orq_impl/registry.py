"""Registry storage: locked load/save/update, slug/stage checks, registry cmds.

Extracted from orq.py (batch A). _timeout_ok/_shipped_refusal live here (moved
down from verify) so cmd_registry_set needs no verify import; verify imports
them from here, giving a one-way edge.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys

from . import paths


# Canonical stages, ORCHESTRATION.md "Task families": planning -> working -> review ->
# shipped | abandoned | retired. Warn-on-write only; reads never warn/refuse.
STAGES = ("planning", "working", "review", "shipped", "abandoned", "retired")


def load_registry() -> dict:
    try:
        data = json.loads(paths.STATE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        raise paths.OrqError(f"registry unreadable: {paths.STATE}: {error}") from error
    if not isinstance(data, dict):
        raise paths.OrqError(f"registry unreadable: {paths.STATE}: top-level JSON is not an object ({type(data).__name__})")
    # `agents` is keyed by agent name; the legacy form was role -> name.
    # Migration is in-memory only; the next locked registry_update persists it.
    for record in data.values():
        agents = record.get("agents") if isinstance(record, dict) else None
        if not isinstance(agents, dict):
            continue
        for key, value in list(agents.items()):
            if key in paths.ROLES and isinstance(value, str):
                agents[value] = agents.get(value) or {"role": key}
                del agents[key]
    return data


def agent_sid(name: str, row: dict | None = None) -> str | None:
    """Pi sid for an agent: herdr row fallback first, then registry record."""
    if isinstance(row, dict):
        sid = (row.get("agent_session") or {}).get("value")
        if sid:
            return sid
    try:
        reg = load_registry()
    except paths.OrqError:
        return None
    for record in reg.values():
        if not isinstance(record, dict):
            continue
        entry = (record.get("agents") or {}).get(name) if isinstance(record.get("agents"), dict) else None
        if isinstance(entry, dict):
            for key in ("sid", "session_id", "session", "id"):
                if entry.get(key):
                    return entry[key]
    return None


def agent_entry(data: dict, name: str) -> dict | None:
    """The registry `agents[name]` entry for `name`, or None when absent."""
    for record in data.values():
        if not isinstance(record, dict):
            continue
        agents = record.get("agents")
        if isinstance(agents, dict) and isinstance(agents.get(name), dict):
            return agents[name]
    return None


def save_registry(data: dict) -> None:
    tmp = paths.STATE.with_name(f"{paths.STATE.name}.{os.getpid()}.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    paths.atomic_write(tmp, paths.STATE, json.dumps(data, indent=2) + "\n")


@contextlib.contextmanager
def registry_lock():
    # Writer path only (registry_update): lock failure raises, never warn-yields
    # and proceeds unlocked. Readers (load_registry/get/status) take no lock, so
    # their tolerance ({}/paths.OrqError from load_registry) is unchanged.
    lock_path = paths.TMP / "registry.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a")
    except OSError as error:
        raise paths.OrqError(f"registry lock unavailable ({lock_path}: {error})") from error
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as error:
            raise paths.OrqError(f"registry lock unavailable ({lock_path}: {error})") from error
        yield


def registry_update(mutate):
    """Run mutate(data) under the registry lock; save only if mutate returns. Returns mutate's result."""
    with registry_lock():
        data = load_registry()
        before = {slug: (rec.get("stage") if isinstance(rec, dict) else None)
                  for slug, rec in data.items()}
        result = mutate(data)
        try:
            save_registry(data)
        except OSError as error:
            raise paths.OrqError(f"registry unwritable: {paths.STATE}: {error}") from error
        for slug, rec in data.items():
            stage = rec.get("stage") if isinstance(rec, dict) else None
            if isinstance(rec, dict) and stage not in STAGES and stage != before.get(slug):
                print(f"orq: warning: stage {stage!r} for {slug} is not a canonical stage "
                      f"{STAGES}; written anyway (warn-on-write only)", file=sys.stderr)
        return result


def validate_slug(slug: str) -> None:
    if not paths.SLUG_RE.match(slug):
        raise paths.OrqError(f"refusing: invalid slug {slug!r}: must match ^[a-z0-9]{{4,16}}(v\\d+)?(-\\d+)?$")


def _git_proc(worktree, *git_args: str) -> subprocess.CompletedProcess | None:
    if not worktree:
        return None
    try:
        return paths.run(["git", "-C", str(worktree), *git_args], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def git_head(worktree) -> str | None:
    proc = _git_proc(worktree, "rev-parse", "HEAD")
    if proc is None:
        return None
    head = (proc.stdout or "").strip()
    return head or None if proc.returncode == 0 else None


def git_tree(worktree) -> str | None:
    proc = _git_proc(worktree, "rev-parse", "HEAD^{tree}")
    if proc is None:
        return None
    tree = (proc.stdout or "").strip()
    return tree or None if proc.returncode == 0 else None


def git_dirty(worktree) -> bool:
    proc = _git_proc(worktree, "status", "--porcelain")
    if proc is None:
        return False
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


def cmd_registry_init(args) -> int:
    paths.refuse_leaf("create a registry record")
    validate_slug(args.slug)

    def mutate(data):
        if args.slug in data:
            raise paths.OrqError(f"refusing: registry record already exists: {args.slug}")
        data[args.slug] = {"task": args.task, "stage": "planning", "created": paths.iso(), "agents": {}}

    registry_update(mutate)
    print(f"init {args.slug}")
    return 0


def cmd_registry_get(args) -> int:
    validate_slug(args.slug)
    data = load_registry()
    if args.slug not in data:
        raise paths.OrqError(f"no such slug: {args.slug}")
    record = data[args.slug]
    if args.key is None:
        value = record
    elif not isinstance(record, dict) or args.key not in record:
        raise paths.OrqError(f"no such key: {args.slug}.{args.key}")
    else:
        value = record[args.key]
    print(json.dumps(value, indent=2))
    return 0


VERIFY_MAX_TIMEOUT_S = 3600


def _timeout_ok(value) -> bool:
    return type(value) is int and 1 <= value <= VERIFY_MAX_TIMEOUT_S


def _shipped_refusal(record: dict, cur_head, cur_dirty, cur_tree=None) -> str | None:
    """None iff shipped is allowed; cur_head/cur_dirty/cur_tree must be rechecked at gate time."""
    # acceptance_cmd is checked here, at shipped mutate -- never at load, so
    # legacy records with an empty/missing acceptance_cmd still load/get fine.
    cmd = record.get("acceptance_cmd")
    if not isinstance(cmd, str) or not cmd:
        return "acceptance_cmd missing/empty; set acceptance_cmd and re-run orq verify"
    ver = record.get("verify") if isinstance(record.get("verify"), dict) else {}
    if ver.get("exit") != 0:
        return f"verify exit={ver.get('exit')!r}"
    if "timed_out" not in ver:
        return "verify timed_out missing; re-run orq verify"
    if ver.get("timed_out"):
        return f"verify timed out after {ver.get('timeout_s')!r}s"
    if ver.get("cmd") != cmd:
        return "verify cmd missing or != acceptance_cmd; re-run orq verify"
    if ver.get("dirty") or cur_dirty:
        return f"dirty tree (verify dirty={ver.get('dirty')!r} now={cur_dirty!r})"
    if not ver.get("head") or not cur_head or ver.get("head") != cur_head:
        return f"verify head={ver.get('head')!r} current={cur_head!r}"
    if "head_pre" not in ver:
        return "verify head_pre missing; re-run orq verify"
    # verify.tree equality SUPERSEDES head_pre==head: a land record has
    # head_pre=old green != head=new merge commit, so tree equality is the
    # proof the checked content did not move under verify. Tree must be
    # present and equal the current HEAD tree of the checked tree; missing
    # tree = invalid for new ships (legacy records still load, and the
    # transition-only gate spares already-shipped records). Named exception:
    # `orq registry set <slug> stage shipped --force` bypasses this gate by
    # explicit recorded choice (last_force); the tree rule binds every
    # non-force ship, and land's _mark_shipped never forces.
    if not ver.get("tree") or cur_tree is None or ver.get("tree") != cur_tree:
        return f"verify tree missing/mismatched (verify={ver.get('tree')!r} current={cur_tree!r}); re-run orq verify"
    return None


def cmd_registry_set(args) -> int:
    validate_slug(args.slug)
    paths.refuse_leaf("set a registry field")
    try:
        value = json.loads(args.value)
    except json.JSONDecodeError as error:
        raise paths.OrqError(f"invalid JSON value: {error}") from error
    if args.key == "acceptance_timeout" and not _timeout_ok(value):
        raise paths.OrqError(
            f"refusing: acceptance_timeout must be a JSON integer in 1..{VERIFY_MAX_TIMEOUT_S}, got {value!r}")
    if args.key == "verify":
        # Forged-verify hardening: verify is written only by cmd_verify/land
        # through verify.write_verify_record, never through this CLI -- even --force.
        raise paths.OrqError(
            "refusing: the verify key is written only by orq verify / orq land; "
            "refusing to set it with orq registry set")
    force = getattr(args, "force", False)

    def mutate(data):
        if args.slug not in data:
            raise paths.OrqError(f"no such slug: {args.slug}")
        record = data[args.slug]
        if not isinstance(record, dict):
            raise paths.OrqError(f"registry record is not an object: {args.slug}")
        # Transition only: a record already shipped is never re-gated.
        if args.key == "stage" and value == "shipped" and not force and record.get("stage") != "shipped":
            # Gate-time recheck under the registry flock; never trust stored pre-run
            # dirty/head alone. The flock does not lock the worktree, so a TOCTOU
            # window to the save remains (noted, not eliminated).
            cur = git_head(record.get("worktree"))
            dirty_now = git_dirty(record.get("worktree"))
            reason = _shipped_refusal(record, cur, dirty_now, git_tree(record.get("worktree")))
            if reason:
                raise paths.OrqError(
                    f"refusing: {args.slug} stage shipped requires a passing verify at current HEAD "
                    f"({reason}); run orq verify {args.slug} or pass --force "
                    f"(--force bypasses this gate by explicit recorded choice in last_force; "
                    f"the tree rule binds every non-force ship)"
                )
        record[args.key] = value
        if force:
            record["last_force"] = {"key": args.key, "value": value, "ts": paths.iso()}

    registry_update(mutate)
    print(f"set {args.slug}.{args.key}")
    return 0
