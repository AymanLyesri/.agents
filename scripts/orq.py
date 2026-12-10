#!/usr/bin/env python3
"""orq - the ordo runtime.

One program for the whole layer: spawning family agents, packaging briefs and
review packs, retiring panes, and the event watcher that wakes an orchestrator
when a child settles. Python 3.9+, stdlib only, no build step: the file you read
is the thing that runs.

    orq spawn worker 3dchart
    orq brief worker 3dchart < draft.md
    orq fresh planner 3dchart
    orq retire 3dchart [--force]
    orq reviewpack 3dchart [rev]
    orq watch [--restart|--stop|--selftest]
    orq status
    orq doctor

Everything is one-shot except `watch`, which is the long-lived daemon: one per
orchestrator pane, subscribing to that pane's children over Herdr's socket.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import math
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
AGENTS = SKILL / "agents"
# The control plane lives on durable storage; only the watcher log stays in
# /tmp. LEGACY is the fallback root for files written before the move, so the
# watcher running now keeps working until it restarts.
TMP = Path(os.environ.get("ORQ_TMP") or Path.home() / ".local/state/angel")
LEGACY = Path("/tmp/opencode")
LOG = LEGACY / "herdr-watch.log"
OUT = TMP / "out"
BRIEFS = TMP / "briefs"
REVIEWS = TMP / "review"
STATE = TMP / "tasks.json"
SOCKET_PATH = Path(os.environ.get("HERDR_SOCKET_PATH") or Path.home() / ".config/herdr/herdr.sock")
ROLES = ("foreman", "planner", "worker", "reviewer", "scout")
# The family is two levels: Angel -> foreman -> {planner, worker, reviewer, scout}.
# A leaf that spawns is how a worker grows its own chain and a pane nobody
# briefed appears. `orq spawn` refuses it; the agent name carries the role.
SPAWNERS = ("angel", "foreman")
LEAF_ROLES = ("planner", "worker", "reviewer", "scout")
SLUG_RE = re.compile(r"^[a-z0-9]{4,16}(v\d+)?(-\d+)?$")

def _envnum(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _hold_max_s() -> float:
    # policy: sibling-working settle hold cap, default 120s; env
    # HERDR_WATCH_HOLD_MAX_MS int ms >=0 (0 = kill-switch: coalesce only);
    # invalid/negative -> default, via the _envnum idiom.
    try:
        ms = _envnum("HERDR_WATCH_HOLD_MAX_MS", 120000)
    except ValueError:
        return 120.0
    if not math.isfinite(ms) or ms < 0 or ms != int(ms):
        return 120.0
    return ms / 1000


HOLD_MAX = _hold_max_s()
COALESCE = float(os.environ.get("HERDR_WATCH_COALESCE_MS", 3000)) / 1000
QUIET = float(os.environ.get("HERDR_WATCH_QUIET_MS", 1_200_000)) / 1000
QUIET_ROUNDS = 4
MAX_PENDING = 6
STATE_MAX_AGE_S = 6 * 3600  # policy: v2 persisted keys older than this are ignored on load
LOG_ROTATE_BYTES = 10 * 1024 * 1024  # policy: rotate LOG past 10MB to a single .1 backup
BATCH_CAP = 1800
OUTBOX_BACKOFF_BASE_S = 5.0  # policy: first outbox retry delay, doubles per failed attempt
OUTBOX_BACKOFF_CAP_S = 60.0  # policy: outbox retry delay cap
OUTBOX_MAX_ATTEMPTS = 5  # policy: drop the outbox head after this many failed deliveries
TICK = _envnum("ORQ_TICK_S", 10.0)
# Own-pane absence in a snapshot is not death: snapshots arrive as subsets
# (2026-12-05 10:57Z and 11:00Z dropped whole panes and both watchers in the
# workspace exited on it). Only a long run of healthy snapshots with no sign
# of the own pane means the pane really was retired under us.
PANE_MISSING_GRACE = float(os.environ.get("HERDR_WATCH_PANE_MISSING_S", 600))
ABSENT_TICKS = 60  # healthy ticks a missing pane is retained in the baseline
SWEEP = _envnum("ORQ_SWEEP_S", 1800.0)  # how often the watcher looks for families nobody is using
IDLE = 2.0      # hours untouched before such a family is retired
HOLD = "hold"


class OrqError(RuntimeError):
    pass


# --- plumbing ---------------------------------------------------------------


def now() -> float:
    return time.monotonic()


def log(line: str, pane: str | None = None) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        try:
            if LOG.stat().st_size > LOG_ROTATE_BYTES:  # policy: >10MB, single .1
                LOG.replace(Path(str(LOG) + ".1"))
        except OSError:
            pass  # rotation failure dropped silently; append below unaffected
        with LOG.open("a") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime())}.000Z [{pane or '-'}] {line}\n")
    except OSError:
        pass


def _tail_lines(path: Path, count: int = 200) -> list[str]:
    """Last `count` lines via seek-end block reads; never a full-file read
    unless the file itself is within the final block(s). OSError propagates."""
    if count <= 0:
        return []
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        pos = handle.tell()
        data = b""
        while pos > 0 and data.count(b"\n") <= count:
            step = min(65536, pos)
            pos -= step
            handle.seek(pos)
            data = handle.read(step) + data
    return data.decode(errors="replace").splitlines()[-count:]


def run(cmd: list[str], timeout: float = 60, cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, cwd=str(cwd) if cwd else None
    )


def herdr_json(*args: str, timeout: float = 60) -> dict:
    proc = run(["herdr", *args], timeout=timeout)
    if proc.returncode != 0:
        raise OrqError(f"herdr {' '.join(args)}: {(proc.stderr or proc.stdout).strip()}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as error:
        raise OrqError(f"herdr {' '.join(args)}: not JSON ({error})") from error


def self_pane() -> str:
    return os.environ.get("HERDR_PANE_ID", "")


def self_ws() -> str:
    return os.environ.get("HERDR_WORKSPACE_ID", "")


def require_pane() -> str:
    pane = self_pane()
    if not pane:
        raise OrqError("HERDR_PANE_ID unset: run this from the orchestrator's pane, not a detached shell")
    return pane


def pane_slug(pane: str) -> str:
    return pane.replace(":", "-")


def control_file(name: str) -> Path:
    """A per-pane control file: the legacy one while it exists, else the new root.

    The watcher running now holds the old paths in memory until it restarts, so
    reads and writes stay on the legacy file it knows. Nothing migrates it away:
    `watch --restart` only unlinks the pid file, as it always did.
    """
    legacy = LEGACY / name
    return legacy if legacy.exists() else TMP / name


def input_file(root: Path, name: str) -> Path:
    """A file written under the new root, read from the legacy copy if absent."""
    path = root / name
    legacy = LEGACY / root.name / name
    return legacy if not path.exists() and legacy.exists() else path


def list_file(pane: str) -> Path:
    return control_file(f"herdr-watch-panes.{pane_slug(pane)}")


def pid_file(pane: str) -> Path:
    return control_file(f"herdr-watch.{pane_slug(pane)}.pid")


def inbox_file(pane: str) -> Path:
    return control_file(f"wake-inbox.{pane_slug(pane)}.md")


def state_file(pane: str) -> Path:
    return control_file(f"herdr-watch-state.{pane_slug(pane)}.json")


def watcher_log_file(pane: str) -> Path:
    return control_file(f"herdr-watch.{pane_slug(pane)}.log")


def dead_file(pane: str) -> Path:
    return control_file(f"watch-{pane_slug(pane)}.dead")


def meter_file() -> Path:
    return control_file("meter.jsonl")


def read_allow(pane: str) -> list[str]:
    try:
        lines = list_file(pane).read_text().splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines if line.strip()]


def child_re(slug: str) -> re.Pattern:
    return re.compile(rf"^(worker|planner|reviewer|scout)-{re.escape(slug)}(-\d+)?$")


def iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(pane: str) -> int | None:
    try:
        return int(pid_file(pane).read_text().strip())
    except (OSError, ValueError):
        return None


def _pid_is_our_watcher(pid: int, pane: str) -> bool:
    """True only if /proc/<pid>/cmdline shows a watch invocation for pane.
    Unreadable /proc (dead, permission) is treated as not-ours: B-5."""
    try:
        parts = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    argv = [part.decode(errors="replace") for part in parts if part]
    return "watch" in argv and pane in argv


def watcher_dead(pane: str) -> str | None:
    # shortcut: display-only pid-alive check (a recycled pid reads as alive
    # here); the signalling paths verify _pid_is_our_watcher before acting.
    pid = read_pid(pane)
    if pid and pid_alive(pid):
        return None
    try:
        text = dead_file(pane).read_text().splitlines()[0]
    except (OSError, IndexError):
        return None
    wall, _, error = text.partition(" ")
    return f"watcher dead since {wall or 'unknown'}: {error or 'unknown error'}"


# --- registry ---------------------------------------------------------------

# Canonical stages, SKILL.md:86-87: planning -> working -> review ->
# shipped | abandoned | retired. Warn-on-write only; reads never warn/refuse.
STAGES = ("planning", "working", "review", "shipped", "abandoned", "retired")


def load_registry() -> dict:
    try:
        data = json.loads(STATE.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as error:
        raise OrqError(f"registry unreadable: {STATE}: {error}") from error
    # `agents` is keyed by agent name; the legacy form was role -> name.
    # Migration is in-memory only; the next locked registry_update persists it.
    for record in data.values():
        agents = record.get("agents") if isinstance(record, dict) else None
        if not isinstance(agents, dict):
            continue
        for key, value in list(agents.items()):
            if key in ROLES and isinstance(value, str):
                agents[value] = agents.get(value) or {"role": key}
                del agents[key]
    return data


def save_registry(data: dict) -> None:
    tmp = STATE.with_name(f"{STATE.name}.{os.getpid()}.tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(STATE)


@contextlib.contextmanager
def registry_lock():
    # Writer path only (registry_update): lock failure raises, never warn-yields
    # and proceeds unlocked. Readers (load_registry/get/status) take no lock, so
    # their tolerance ({}/OrqError from load_registry) is unchanged.
    lock_path = TMP / "registry.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = lock_path.open("a")
    except OSError as error:
        raise OrqError(f"registry lock unavailable ({lock_path}: {error})") from error
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as error:
            raise OrqError(f"registry lock unavailable ({lock_path}: {error})") from error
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
            raise OrqError(f"registry unwritable: {STATE}: {error}") from error
        for slug, rec in data.items():
            stage = rec.get("stage") if isinstance(rec, dict) else None
            if isinstance(rec, dict) and stage not in STAGES and stage != before.get(slug):
                print(f"orq: warning: stage {stage!r} for {slug} is not a canonical stage "
                      f"{STAGES}; written anyway (warn-on-write only)", file=sys.stderr)
        return result


def validate_slug(slug: str) -> None:
    if not SLUG_RE.match(slug):
        raise OrqError(f"refusing: invalid slug {slug!r}: must match ^[a-z0-9]{{4,16}}(v\\d+)?(-\\d+)?$")


def git_head(worktree) -> str | None:
    if not worktree:
        return None
    try:
        proc = run(["git", "-C", str(worktree), "rev-parse", "HEAD"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    head = (proc.stdout or "").strip()
    return head or None if proc.returncode == 0 else None


def git_dirty(worktree) -> bool:
    if not worktree:
        return False
    try:
        proc = run(["git", "-C", str(worktree), "status", "--porcelain"], timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


def cmd_registry_init(args) -> int:
    refuse_leaf("create a registry record")
    validate_slug(args.slug)

    def mutate(data):
        if args.slug in data:
            raise OrqError(f"refusing: registry record already exists: {args.slug}")
        data[args.slug] = {"task": args.task, "stage": "planning", "created": iso(), "agents": {}}

    registry_update(mutate)
    print(f"init {args.slug}")
    return 0


def cmd_registry_get(args) -> int:
    validate_slug(args.slug)
    data = load_registry()
    if args.slug not in data:
        raise OrqError(f"no such slug: {args.slug}")
    record = data[args.slug]
    if args.key is None:
        value = record
    elif not isinstance(record, dict) or args.key not in record:
        raise OrqError(f"no such key: {args.slug}.{args.key}")
    else:
        value = record[args.key]
    print(json.dumps(value, indent=2))
    return 0


VERIFY_DEFAULT_TIMEOUT_S = 600
VERIFY_MAX_TIMEOUT_S = 3600
VERIFY_KILL_GRACE_S = 2  # SIGTERM to the verify process group, then SIGKILL after this grace


# Heuristic guard, not proof: time/network-shaped commands are never reused.
REUSE_DENY_RE = re.compile(r"\b(sleep|date|curl|wget|nc|ping|timestamp)\b")


def _reuse_refusal(record, wt) -> str | None:
    """None iff stored verify may be reused; every condition rechecked NOW."""
    ver = record.get("verify") if isinstance(record.get("verify"), dict) else {}
    if REUSE_DENY_RE.search(record.get("acceptance_cmd") or ""):
        return "time/network-shaped acceptance_cmd (heuristic denylist)"
    if ver.get("exit") != 0:
        return f"verify exit={ver.get('exit')!r}"
    if "timed_out" not in ver:
        return "verify timed_out missing"
    if ver.get("timed_out"):
        return "verify timed_out"
    if ver.get("cmd") != record.get("acceptance_cmd"):
        return "verify cmd != acceptance_cmd"
    if "head_pre" not in ver or ver.get("head_pre") != ver.get("head"):
        return "verify head_pre missing or != head"
    if not ver.get("head"):
        return "verify head missing"
    if git_dirty(wt):
        return "tree dirty now"
    cur_head = git_head(wt)
    if cur_head != ver.get("head"):
        return f"HEAD moved now (current={cur_head!r} verify={ver.get('head')!r})"
    return None


def _timeout_ok(value) -> bool:
    return type(value) is int and 1 <= value <= VERIFY_MAX_TIMEOUT_S


def _timeout_arg(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    if not _timeout_ok(value):
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    return value


def _shipped_refusal(record: dict, cur_head, cur_dirty) -> str | None:
    """None iff shipped is allowed; cur_head/cur_dirty must be rechecked at gate time."""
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
    if ver.get("head_pre") != ver.get("head"):
        return f"HEAD moved during verify (head_pre={ver.get('head_pre')!r} head={ver.get('head')!r})"
    return None


def cmd_registry_set(args) -> int:
    validate_slug(args.slug)
    refuse_leaf("set a registry field")
    try:
        value = json.loads(args.value)
    except json.JSONDecodeError as error:
        raise OrqError(f"invalid JSON value: {error}") from error
    if args.key == "acceptance_timeout" and not _timeout_ok(value):
        raise OrqError(
            f"refusing: acceptance_timeout must be a JSON integer in 1..{VERIFY_MAX_TIMEOUT_S}, got {value!r}")
    force = getattr(args, "force", False)

    def mutate(data):
        if args.slug not in data:
            raise OrqError(f"no such slug: {args.slug}")
        record = data[args.slug]
        if not isinstance(record, dict):
            raise OrqError(f"registry record is not an object: {args.slug}")
        # Transition only: a record already shipped is never re-gated.
        if args.key == "stage" and value == "shipped" and not force and record.get("stage") != "shipped":
            # Gate-time recheck under the registry flock; never trust stored pre-run
            # dirty/head alone. The flock does not lock the worktree, so a TOCTOU
            # window to the save remains (noted, not eliminated).
            cur = git_head(record.get("worktree"))
            dirty_now = git_dirty(record.get("worktree"))
            reason = _shipped_refusal(record, cur, dirty_now)
            if reason:
                raise OrqError(
                    f"refusing: {args.slug} stage shipped requires a passing verify at current HEAD "
                    f"({reason}); run orq verify {args.slug} or pass --force"
                )
        record[args.key] = value
        if force:
            record["last_force"] = {"key": args.key, "value": value, "ts": iso()}

    registry_update(mutate)
    print(f"set {args.slug}.{args.key}")
    return 0


def cmd_verify(args) -> int:
    refuse_leaf("run verify")
    validate_slug(args.slug)
    data = load_registry()
    if args.slug not in data:
        raise OrqError(f"no such slug: {args.slug}")
    record = data[args.slug]
    if not isinstance(record, dict):
        raise OrqError(f"registry record is not an object: {args.slug}")
    cmd = record.get("acceptance_cmd")
    if not isinstance(cmd, str) or not cmd:
        message = (
            f"refusing: {args.slug} has no acceptance_cmd; set it with: "
            f"orq registry set {args.slug} acceptance_cmd '\"<command>\"'"
        )
        scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
        if scope.get("acceptance"):
            message += " (scope.acceptance is prose, not runnable)"
        raise OrqError(message)
    wt = record.get("worktree")
    if not wt:
        raise OrqError(f"refusing: {args.slug} has no worktree in registry; verify needs one")
    if not Path(wt).is_dir():
        raise OrqError(f"refusing: worktree for {args.slug} does not exist: {wt}")
    if getattr(args, "reuse", False):
        reason = _reuse_refusal(record, wt)
        if reason is None:
            print(f"verify {args.slug}: reuse (stored verify rechecked clean at current HEAD now; not re-run)")
            return 0
        print(f"verify {args.slug}: reuse refused: {reason}; running")
    cli_timeout = getattr(args, "timeout", None)
    if cli_timeout is not None:
        if not _timeout_ok(cli_timeout):
            raise OrqError(f"refusing: --timeout must be an integer in 1..{VERIFY_MAX_TIMEOUT_S}, got {cli_timeout!r}")
        timeout_s = cli_timeout
    elif "acceptance_timeout" in record:
        if not _timeout_ok(record.get("acceptance_timeout")):
            raise OrqError(
                f"refusing: {args.slug} acceptance_timeout must be a JSON integer in "
                f"1..{VERIFY_MAX_TIMEOUT_S}, got {record.get('acceptance_timeout')!r}")
        timeout_s = record["acceptance_timeout"]
    else:
        timeout_s = VERIFY_DEFAULT_TIMEOUT_S
    head_pre = git_head(wt)
    dirty_pre = git_dirty(wt)
    proc = subprocess.Popen(
        ["/bin/sh", "-c", cmd], cwd=Path(wt),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            stdout, stderr = proc.communicate(timeout=VERIFY_KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            stdout, stderr = proc.communicate()
    output = (stdout or "") + (stderr or "")
    OUT.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    ts = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{int(time.time() * 1000) % 1000:03d}"
    (OUT / f"{args.slug}.verify-{pid}-{ts}.log").write_text(output)
    # Latest copy under the exact old name: the only exact-name reader is the
    # selftest gate check, so base name is kept alongside the per-run copy.
    (OUT / f"{args.slug}.verify.log").write_text(output)
    digest = hashlib.sha256(output.encode()).hexdigest()
    exit_code = 124 if timed_out else proc.returncode
    head = git_head(wt)
    dirty = dirty_pre or git_dirty(wt)

    def mutate(data):
        if args.slug not in data:
            raise OrqError(f"no such slug: {args.slug}")
        data[args.slug]["verify"] = {
            "cmd": cmd,
            "exit": exit_code,
            "head": head,
            "head_pre": head_pre,
            "dirty": dirty,
            "timed_out": timed_out,
            "timeout_s": timeout_s,
            "sha256": digest,
            "ts": iso(),
        }

    registry_update(mutate)
    print(f"verify {args.slug}: exit {exit_code}")
    for line in output.splitlines()[-5:]:
        print(line)
    return exit_code


# --- one-shot commands ------------------------------------------------------


def role_model(role: str) -> str:
    try:
        text = (AGENTS / f"{role}.md").read_text()
    except OSError as error:
        raise OrqError(f"no role profile for {role}: {error}") from error
    found = re.search(r"^model:\s*(.+)$", text, re.MULTILINE)
    if not found:
        raise OrqError(f"no model: line in {AGENTS / f'{role}.md'}")
    return found.group(1).strip()


def agent_rows(ws: str | None = None) -> list[dict]:
    agents = herdr_json("agent", "list").get("result", {}).get("agents", [])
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
    pane = self_pane()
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
    if caller in LEAF_ROLES:
        raise OrqError(
            f"refusing: {caller} is a leaf role and cannot {action}. "
            f"Only {' and '.join(SPAWNERS)} manage agents; report the need upward."
        )
    if caller is not None and caller not in ("angel", "foreman"):
        raise OrqError(
            f"refusing: unknown caller role {caller!r} cannot {action}. "
            f"Only {' and '.join(SPAWNERS)} manage agents; report the need upward."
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
    if caller == "angel" or caller not in ("foreman", *LEAF_ROLES):
        return
    if caller in LEAF_ROLES:
        raise OrqError(
            f"refusing: {caller} is a leaf role and cannot spawn agents. "
            f"Only {' and '.join(SPAWNERS)} manage agents; report the need upward."
        )
    if target_role == "foreman":
        raise OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    caller_slug = caller_name.split("-", 1)[1] if "-" in caller_name else ""

    def family_of(value: str) -> str:
        return re.sub(r"-\d+$", "", value)

    if family_of(caller_slug) != family_of(target_slug):
        raise OrqError(
            f"refusing: {caller_name} (family {family_of(caller_slug)!r}) cannot spawn "
            f"{target_role}-{target_slug} (family {family_of(target_slug)!r}); "
            f"a foreman spawns only its own family"
        )


def ensure_watcher(pane: str) -> str:
    lock_path = TMP / "orq.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    started_pid: int | None = None
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pid = read_pid(pane)
        if pid and pid_alive(pid) and _pid_is_our_watcher(pid, pane):
            return f"watcher running (pid {pid})"
        with watcher_log_file(pane).open("a") as log_handle:
            dead_file(pane).unlink(missing_ok=True)
            child = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "watch", "--pane", pane, "--workspace", self_ws()],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=True,
                close_fds=True,
            )
        pid_file(pane).write_text(str(child.pid))
        started_pid = child.pid
    # Survival sleep outside the flock: the lock is released (with-block exit)
    # before sleeping, so other ensure_watcher callers are not blocked on it.
    time.sleep(0.6)
    return f"watcher started (pid {started_pid})"


def cmd_spawn(args) -> int:
    role, slug = args.role, args.slug
    if role not in ROLES:
        raise OrqError(f"role must be one of {', '.join(ROLES)}")
    # Placement: here, before the dry-run return and any session creation,
    # so a dry-run validates --model "" too.
    if getattr(args, "model", None) == "":
        raise OrqError('refusing: --model "" is empty; pass a provider/model or omit --model')
    caller = caller_role()
    refuse_leaf("spawn agents")
    if role == "foreman" and caller == "foreman":
        raise OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    validate_slug(slug)
    if role == "foreman":
        try:
            record = load_registry().get(slug)
        except OrqError:
            record = None
        if record is None:
            raise OrqError(
                f"refusing: no registry record for {slug}; create it first: "
                f"orq registry init {slug} --task \"<text>\""
            )
        if (
            isinstance(record, dict)
            and not record.get("scope")
            and not getattr(args, "no_scope", None)
            and not record.get("no_scope_reason")
        ):
            raise OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
        if not isinstance(record, dict) and not getattr(args, "no_scope", None):
            raise OrqError(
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
    require_pane()
    check_spawn_ownership(caller_name(), role, slug)

    proc = run(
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
        raise OrqError(f"session create failed: {(proc.stderr or proc.stdout).strip()[:200]}")

    pane_id = None
    try:
        pane = herdr_json("pane", "split", "--current", "--direction", "down", "--cwd", str(workdir), "--no-focus")
        pane_id = pane.get("result", {}).get("pane", {}).get("pane_id")
        moved = herdr_json("pane", "move", pane_id, "--new-tab", "--label", name, "--no-focus")
        pane_id = moved.get("result", {}).get("move_result", {}).get("pane_id") or pane_id

        last = ""
        for _ in range(5):
            started = run(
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
            raise OrqError(f"start failed: {last[:300]}")

        existing = read_allow(require_pane())
        if pane_id not in existing:
            with list_file(require_pane()).open("a") as handle:
                handle.write(f"{pane_id}\n")
        # The watcher drops a settle only when a record exists whose stage is
        # not live (`record is not None` in retired_family); spawn writes
        # stage=working so this family is explicitly live, not merely no-record.
        # A slice (`3dchart-2`) is the same family: its record is the family's,
        # and its agent lives in that record's agents map under the full name.
        family = re.sub(r"-\d+$", "", slug)

        def mutate(registry):
            record = registry.setdefault(family, {"task": "", "created": iso()})
            record["stage"] = "working"
            record.setdefault("agents", {})[name] = {"role": role}
            if role == "foreman" and getattr(args, "no_scope", None):
                record["no_scope_reason"] = args.no_scope
                if slug != family and isinstance(registry.get(slug), dict):
                    registry[slug]["no_scope_reason"] = args.no_scope

        registry_update(mutate)
    except Exception:
        try:
            if pane_id:
                run(["herdr", "pane", "close", pane_id], timeout=30)
        except Exception:
            pass
        try:
            if sid:
                delete_session({"id": sid, "directory": str(workdir)})
        except Exception:
            pass
        try:
            if pane_id:
                remaining = [p for p in read_allow(require_pane()) if p != pane_id]
                list_file(require_pane()).write_text("".join(f"{p}\n" for p in remaining))
        except Exception:
            pass
        raise
    print(f"spawned {name} pane={pane_id}")
    print(ensure_watcher(require_pane()))
    tab = os.environ.get("HERDR_TAB_ID")
    if tab:
        run(["herdr", "tab", "focus", tab], timeout=10)
    return 0


def report_convention(report: Path) -> str:
    return (
        "\n## Report\n"
        f"When the work is done or blocked, write your report to {report}:\n"
        "its first 20 lines are the summary (status, what changed, the\n"
        "acceptance command and its output, blockers), then the detail.\n"
        "The file is the deliverable; do not paste the report into chat.\n"
    )


SHELL_RULE = """

## Shell

Every shell command starts with `rtk`: the bare `ls`, `cat`, `rg`, `grep`, `git`
and `cargo` are denied by this profile's permissions. `rtk ls`, `rtk rg <pat>`,
`rtk git status`, `rtk cargo test`, `rtk read <file>`. Exact
bytes - a `test result:` line, a hash, an exit code - come from
`rtk bypass <cmd>`; never paste a compressed summary as proof. A file you will
edit is read with the `read` tool and a range, never compressed.
"""


def cmd_brief(args) -> int:
    role, slug = args.role, args.slug
    try:
        validate_slug(slug)
    except OrqError as error:
        print(f"orq: {error}", file=sys.stderr)
        return 2
    name = f"{role}-{slug}"
    caller = caller_role()
    if caller is not None and caller not in ("angel", "foreman") and caller not in LEAF_ROLES:
        print(f"refusing: unknown caller role {caller!r} does not brief agents.")
        return 1
    if caller in LEAF_ROLES:
        own = next((row.get("name") for row in agent_rows() if row.get("pane_id") == self_pane()), "")
        if name != own:
            print(f"refusing: {caller} is a leaf and does not brief another agent. "
                  f"Only {' and '.join(SPAWNERS)} brief; report the need upward.")
            return 1
    if sys.stdin.isatty():
        print(f"body on stdin: orq brief {role} {slug} < draft.md")
        return 2

    body = sys.stdin.read()
    if not body.strip():
        print("refusing: empty brief body on stdin; nothing written")
        return 2
    brief = BRIEFS / f"{name}.md"
    report = OUT / f"{name}.md"
    brief.parent.mkdir(parents=True, exist_ok=True)
    report.parent.mkdir(parents=True, exist_ok=True)
    meter(body, role)
    # Every role, scout included: the wake reads the report file, and a scout
    # briefed without the convention settles in-pane with nothing to read
    # (scout-stablepairs, 2026-12-05).
    body += report_convention(report)
    body += SHELL_RULE
    if report.exists():
        report.replace(report.with_suffix(".prev.md"))
    tmp = brief.with_name(f"{brief.name}.{os.getpid()}.tmp")
    tmp.write_text(body)
    tmp.replace(brief)

    print(f"brief:  {brief} ({len(body)} B)")
    print(f"report: {report}")
    print("dispatch:")
    print(f"  orq dispatch {role} {slug}")
    print()
    return 0


def cmd_dispatch(args) -> int:
    """Prompt a live agent, and prove it started.

    `herdr agent prompt` answers an envelope. A missing agent is an `error`
    object with no status field, so a caller that reads the status prints its own
    default and believes it dispatched - that is how a brief goes to an agent the
    auto-retire sweep closed an hour ago. This checks the registry, the live
    agent list and the envelope, then waits for `working`; any disagreement is a
    non-zero exit, not a sentence. Exit 0 needs a transition to `working`
    observed after the pre-prompt snapshot; exit 3 is prompt delivered but not
    yet working; exit 4 is already working at the snapshot, so no transition
    is attributable to this call (and it does not prompt).
    """
    name = f"{args.role}-{args.slug}"

    def checked(rows):
        for row in rows:
            if not isinstance(row, dict):
                raise OrqError(f"agent list returned a non-object row for {name}: {row!r}")
        return rows

    def target_row():
        return next((row for row in checked(agent_rows(self_ws() or None))
                     if row.get("name") == name), None)

    caller = caller_role()
    if caller is not None and caller not in ("angel", "foreman") and caller not in LEAF_ROLES:
        print(f"refusing: unknown caller role {caller!r} does not dispatch. "
              f"Only angel and foreman dispatch; report the need upward.")
        return 1
    if caller in LEAF_ROLES:
        own = next((row.get("name")
                    for row in checked(agent_rows(self_ws() or None))
                    if row.get("pane_id") == self_pane()), "")
        if name != own:
            print(f"refusing: {caller} is a leaf and does not drive another agent. "
                  f"Only {' and '.join(SPAWNERS)} dispatch; report the need upward.")
            return 1
    brief = input_file(BRIEFS, f"{name}.md")
    if not brief.exists():
        print(f"no brief: {brief}\n  write it first: orq brief {args.role} {args.slug}")
        return 2
    try:
        registry = load_registry()
    except OrqError:
        record = None
    else:
        # A slice (`3dchart-2`) keys on its family record, as `family_record` does.
        record = registry.get(args.slug)
        if record is None:
            record = registry.get(re.sub(r"-\d+$", "", args.slug))
    if record is None:
        print(f"refusing: no registry record for {args.slug}; spawn it first:\n"
              f"  orq spawn {args.role} {args.slug}")
        return 1
    if record.get("stage") not in ("planning", "working", "review", "shipped"):
        print(f"refusing: {args.slug} is {record.get('stage')!r} in the registry; "
              f"spawn it first:\n  orq spawn {args.role} {args.slug}")
        return 1
    before = target_row()
    if before is None:
        print(f"refusing: no live agent named {name} in this workspace:\n"
              f"  orq spawn {args.role} {args.slug}")
        return 1
    if before.get("agent_status") == "working":
        print(f"refusing: {name} is already working; no transition observed, "
              f"so this dispatch did not prompt it (exit 4)")
        return 4
    proc = run(["herdr", "agent", "prompt", name, f"Read {brief} and execute it."], timeout=120)
    try:
        answer = json.loads(proc.stdout)
    except json.JSONDecodeError:
        answer = {}
    if proc.returncode != 0 or answer.get("error"):
        reason = (answer.get("error") or {}).get("message") or (proc.stderr or proc.stdout).strip()[:200]
        print(f"prompt failed: {reason}")
        return 1
    for _ in range(12):
        time.sleep(0.5)
        row = target_row()
        if row and row.get("agent_status") == "working":
            print(f"dispatched {name} ({row.get('pane_id')}) working")
            return 0
    print(f"prompt returned but {name} is not working")
    print("delivered, not yet working — check herdr agent get, do not resubmit (exit 3)")
    return 3


def meter(body: str, role: str) -> None:
    refs = len(re.findall(r"[A-Za-z0-9_./-]+\.(?:rs|ts|tsx|js|md|json|sh|py):[0-9]+", body))
    quoted = len(re.findall(r"`[^`]+`", body))
    measured = len(re.findall(r"\bmeasured\b", body, re.IGNORECASE))
    bad = [
        line for line in body.splitlines()
        if re.search(r"look around|explore the (code|repo)|survey the|understand the codebase|"
                     r"figure out where|read the relevant files", line, re.IGNORECASE)
    ]
    assigned = [
        line for line in body.splitlines()
        if re.search(r"\b(check|verify|confirm|measure|inspect|trace|find|locate|read)\b.*"
                     r"(\b(file|line|code|tree|repo|function|type|route|test|spec)\b"
                     r"|[A-Za-z0-9_./-]+\.(?:rs|ts|tsx|md|json|sh|py):?[0-9]*)", line, re.IGNORECASE)
    ]
    print(f"meter: refs {refs}  quoted {quoted}  measured {measured}  chores {len(assigned)}")
    if bad:
        print("  PROBLEM: the brief asks the model to explore:")
        for line in bad[:5]:
            print(f"    {line.strip()}")
    if refs < 3:
        print("  PROBLEM: fewer than 3 file:line facts. A planner turn without a dossier is")
        print("           the 8x case: send scout-<slug> first and put its facts in the brief.")
    if len(assigned) > 2:
        print(f"  WARN: {len(assigned)} lines assign verification work; each is a tool call:")
        for line in assigned[:5]:
            print(f"    {line.strip()}")
        print("        Turn these into facts with scout, or you are paying for discovery.")


def live_session_ids() -> set[str]:
    ids: set[str] = set()
    for row in agent_rows():
        sid = (row.get("agent_session") or {}).get("value")
        if sid:
            ids.add(sid)
    return ids


def session_roots() -> list[Path]:
    """Sessions are stored per project directory, so the sweep needs every root."""
    roots = {Path.home(), SKILL.parent}
    try:
        for record in load_registry().values():
            if record.get("worktree"):
                roots.add(Path(record["worktree"]))
    except OrqError:
        pass
    for row in agent_rows():
        if row.get("cwd"):
            roots.add(Path(row["cwd"]))
    return sorted(root for root in roots if root.is_dir())


def list_sessions(root: Path) -> list[dict]:
    try:
        proc = run(["opencode", "session", "list", "--format", "json", "-n", "100000"],
                   timeout=120, cwd=root)
    except subprocess.SubprocessError as error:
        log(f"session list failed in {root}: {error}", self_pane())
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return []
    return data if isinstance(data, list) else []


AGENT_SESSION = re.compile(r"^(foreman|planner|worker|reviewer|scout)-[a-z0-9]+(-\d+)?$")


def delete_session(session: dict) -> bool:
    directory = session.get("directory")
    cwd = Path(directory) if directory and Path(directory).is_dir() else None
    proc = run(["opencode", "session", "delete", session["id"]], timeout=120, cwd=cwd)
    return proc.returncode == 0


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
    refuse_leaf("prune the family")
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
        prune_ws = self_ws()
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
            for agent in herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        }
    except (OrqError, KeyError, TypeError):
        live_panes = set()
    stale_entries = 0
    for path in sorted({*TMP.glob("herdr-watch-panes.*"), *LEGACY.glob("herdr-watch-panes.*")}):
        try:
            lines = [line.strip() for line in path.read_text().splitlines() if line.strip()]
        except OSError:
            continue
        kept = [line for line in lines if line in live_panes]
        stale_entries += len(lines) - len(kept)

    try:
        registry = load_registry()
    except OrqError:
        registry = {}
    live_agents = {row["name"] for row in agent_rows()}
    agents = agent_rows(prune_ws or None)
    orphans, untouched = idle_candidates(agents, prune_ws, sessions, args.idle_hours)
    lingering = [
        slug for slug, record in registry.items()
        if record.get("stage") in ("planning", "working", "review")
        and not any(name in live_agents for name in (record.get("agents") or {}))
    ]
    ghosts: list[str] = []
    now_ms = time.time() * 1000
    for slug in lingering:
        record = registry.get(slug) or {}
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
        if delete_session(session):
            deleted += 1
        else:
            print(f"  could not delete {session['id']}")

    closed = 0
    retire_plan: list[str] = []
    orphan_sessions: list[dict] = []
    for slug, rows_ in (orphans.items() if args.close_orphans else []):
        closed_any = False
        for row in rows_:
            if row["pane_id"] == self_pane():
                continue
            # The candidate snapshot is minutes stale: re-fetch this agent's
            # status immediately before closing, and never close blind.
            try:
                fresh = next((r for r in agent_rows() if r.get("name") == row["name"]), None)
            except (OrqError, KeyError, TypeError):
                print(f"  skip close {row['name']}: recheck failed")
                continue
            fresh_status = fresh.get("agent_status") if fresh else None
            if fresh_status in ("working", "blocked"):
                print(f"  skip close {row['name']}: now {fresh_status}")
                continue
            if run(["herdr", "pane", "close", row["pane_id"]], timeout=30).returncode == 0:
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
            rec["retired"] = iso()
            changed.append(slug)
        return changed

    retired: list[str] = registry_update(apply_plan) if retire_plan else []
    still_live = live_session_ids()
    swept = sum(
        1 for session in orphan_sessions
        if session["id"] not in still_live and delete_session(session)
    )

    # Re-snapshot so the pane lists lose the panes just closed.
    try:
        now_live = {
            agent["pane_id"]
            for agent in herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        }
    except (OrqError, KeyError, TypeError):
        now_live = live_panes
    pruned = 0
    for path in sorted({*TMP.glob("herdr-watch-panes.*"), *LEGACY.glob("herdr-watch-panes.*")}):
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
                                     older_than=24.0, idle_hours=IDLE,
                                     all_workspaces=not ws, workspace=ws))
    lines = [line for line in buffer.getvalue().splitlines() if line.startswith("deleted ")]
    return lines[-1] if lines else ""


def cmd_fresh(args) -> int:
    refuse_leaf("reset an agent")
    role, slug = args.role, args.slug
    name = f"{role}-{slug}"
    rows = {row["name"]: row for row in agent_rows()}
    row = rows.get(name)
    if not row:
        raise OrqError(f"no such agent: {name} (spawn it instead)")
    if row.get("agent_status") in ("working", "blocked"):
        raise OrqError(f"refusing: {name} is {row.get('agent_status')}; reset it between slices, not during one")
    model = role_model(role)
    old_sid = (row.get("agent_session") or {}).get("value")
    proc = run(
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
        raise OrqError(f"session create failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    herdr_json("agent", "start", name, "--kind", "opencode", "--pane", row["pane_id"],
               "--timeout", "60000", "--", "--session", sid)
    print(f"reset {name} -> new session, pane {row['pane_id']}")

    # A reset that leaves the old transcript behind leaks a session per slice,
    # and the whole point of the reset is that the old context stops being paid.
    if old_sid and old_sid != sid and not args.keep_old:
        if delete_session({"id": old_sid, "directory": row.get("cwd")}):
            print(f"old session deleted: {old_sid}")
        else:
            print(f"old session kept (delete failed): {old_sid} (--keep-old to silence)")

    print(ensure_watcher(require_pane()))
    return 0


def cmd_retire(args) -> int:
    refuse_leaf("retire agents")
    target = args.target
    if any(target.startswith(role + "-") for role in ROLES):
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
    child = target.split("-", 1)[0] in LEAF_ROLES
    rows = [row for row in agent_rows(self_ws() or None) if pattern.match(row["name"])]
    if not rows:
        # A thread whose panes are already gone still needs closing in the record.
        def mutate_no_live(registry):
            if child:
                return False
            if slug in registry and isinstance(registry[slug], dict) and registry[slug].get("stage") != "retired":
                registry[slug]["stage"] = "retired"
                registry[slug]["retired"] = iso()
                return True
            return False

        try:
            changed = registry_update(mutate_no_live)
        except OrqError:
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

    pane = self_pane()
    allow = read_allow(pane) if pane else []
    failed: list[tuple[str, str, int, str]] = []
    for row in rows:
        if row["pane_id"] == pane:
            continue
        closed = run(["herdr", "pane", "close", row["pane_id"]], timeout=30)
        if closed.returncode == 0:
            print(f"closed {row['name']} ({row['pane_id']})")
            if row["pane_id"] in allow:
                allow.remove(row["pane_id"])
        else:
            failed.append((row["name"], row["pane_id"], closed.returncode,
                           (closed.stderr or closed.stdout or "").strip()))
    if pane:
        list_file(pane).write_text("".join(f"{item}\n" for item in allow))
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
            if delete_session({"id": sid, "directory": row.get("cwd")}):
                gone += 1
        if gone:
            print(f"sessions deleted: {gone} (keep them next time with --keep-sessions)")

    def mutate_live(registry):
        if child or failed:  # B-3: a failed close must not mark the record retired
            return False
        if slug in registry and isinstance(registry[slug], dict):
            registry[slug]["stage"] = "retired"
            registry[slug]["retired"] = iso()
            return True
        return False

    try:
        changed = registry_update(mutate_live)
    except OrqError as error:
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
    validate_slug(args.slug)
    repo = Path(args.repo).resolve()
    probe = run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], timeout=30)
    if probe.returncode != 0:
        raise OrqError(f"not a git repo: {repo} ({probe.stderr.strip()})")
    repo = Path(probe.stdout.strip())
    REVIEWS.mkdir(parents=True, exist_ok=True)
    out = REVIEWS / f"{args.slug}.md"
    base = args.rev

    def git(*git_args: str, timeout: float = 120) -> str:
        proc = run(["git", *git_args], timeout=timeout, cwd=repo)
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


# --- the watcher ------------------------------------------------------------


class Watcher:
    """One orchestrator's event stream. Events are hints; the snapshot is truth."""

    def __init__(self, pane: str, ws: str = "", allow: list[str] | None = None):
        self.pane = pane
        self.ws = ws
        self.coalesce = COALESCE
        # policy/env sibling-working hold cap (120s default; 0 = kill-switch).
        self.hold_max = HOLD_MAX
        # Settle-gap samples (flush ts - enq_wall), seeded from the meter tail
        # at start and appended in-memory as settles flush (P1-13 rows).
        self.hold_samples: list[float] = []
        self.quiet_ms = QUIET
        # Bounded turn-proof poll after a clean prompt (dispatch working-wait scale).
        self.proof_wait_s = 6.0
        self.panes: dict[str, dict] = {}
        self.allow = allow if allow is not None else read_allow(pane)
        self.sock: socket.socket | None = None
        self.sel = selectors.DefaultSelector()
        self.buf = ""
        self.subscribed: list[str] = []
        # name -> {name,status,enq_wall,fire_wall,seq}; persisted as a list.
        self.pending: dict[str, dict] = {}
        # Wakes the pane could not accept (blocked on a question, prompt
        # failed). They keep retrying from here; the inbox file is the durable
        # copy and is reloaded by loop() after a restart.
        self.outbox: list[dict] = []
        self.pane_missing_grace = PANE_MISSING_GRACE
        self.own_seen_at = now()
        self.last_snapshot_count = 1  # unknown yet; 0 means the snapshot was empty
        self.absent: dict[str, int] = {}
        self.state_path = state_file(pane)
        self.meter_path = meter_file()
        self._seed_hold_samples()
        self.flush_at: float | None = None
        # Loaded v2 pending, validated against the first refresh snapshot
        # before joining self.pending (see _validate_restored_pending).
        self._restored_pending: list[dict] = []
        self._restored_flush_wall: float | None = None
        self.stalls: dict[str, list] = {}
        # name -> pane_id whose disappearance already woke GONE once;
        # cleared when the pane reappears in a snapshot.
        self.gone: dict[str, str] = {}
        self.family_at_hold: dict[str, dict] = {}
        self.report_at_work: dict[str, int | None] = {}
        self.announced: dict[str, int] = {}
        self.inbox_path = inbox_file(pane)
        self.next_tick_at = now()
        self.sweep_at = now() + SWEEP
        self.reconnect_at = 0.0
        self.stop = False
        # seams for the selftest
        self.deliver = self._deliver
        self.read_seq = self._state_seq
        self.live_family = self._live_family
        self.refresh = self._refresh
        self.fails = 0
        self._sleep = time.sleep

    # -- external facts ------------------------------------------------------

    def _state_seq(self, name: str) -> int | None:
        try:
            agent = herdr_json("agent", "get", name).get("result", {}).get("agent", {})
        except (OrqError, KeyError):
            return None
        seq = agent.get("state_change_seq")
        return seq if isinstance(seq, int) else None

    def _live_family(self, slug: str) -> list[dict]:
        """A foreman's children are in HIS pane list, not this subscription.

        Ask Herdr live by name: a grandchild is visible without being watched.
        """
        try:
            agents = herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        except (OrqError, KeyError, TypeError) as error:
            log(f"family snapshot failed: {error}", self.pane)
            return []
        pattern = child_re(slug)
        return [
            {"name": agent["name"], "status": agent.get("agent_status")}
            for agent in agents
            if (not self.ws or agent.get("workspace_id") == self.ws)
            and isinstance(agent.get("name"), str)
            and pattern.match(agent["name"])
        ]

    def _refresh(self) -> None:
        agents = herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        self.last_snapshot_count = len(
            [a for a in agents if not self.ws or a.get("workspace_id") == self.ws])
        present: dict[str, dict] = {}
        for agent in agents:
            if self.ws and agent.get("workspace_id") != self.ws:
                continue
            pane_id = agent.get("pane_id")
            if not pane_id:
                continue
            if pane_id == self.pane:
                self.own_seen_at = now()
            # The own pane is never in the allow list by construction: spawn
            # appends children to the list of the spawner, never the spawner
            # itself. Filtering it out here made tick() read its permanent
            # absence as death and exit ~60s after any list rewrite.
            # Empty allow admits nobody but self: an emptied list file must
            # not widen this watcher to every named workspace pane.
            if pane_id not in self.allow and pane_id != self.pane:
                continue
            name = agent.get("name") or ""
            present[pane_id] = {
                "name": name or (agent.get("terminal_title") or "").split("|")[-1].strip(),
                "status": agent.get("agent_status"),
                "named": bool(name),
            }
        # Merge, do not replace: a snapshot that returns a subset must not
        # wipe the baseline the next transition is diffed against (a pane
        # seen working before the subset, idle after it, is a settle - with
        # replace semantics it reappeared as never-seen and was dropped).
        # Absent panes keep their last status for ABSENT_TICKS healthy
        # snapshots, then drop. A pane removed from the allow list (retire)
        # drops at once: membership is the list file to give.
        merged: dict[str, dict] = {}
        for pid, entry in self.panes.items():
            if pid in present:
                continue  # present wins below
            if pid not in self.allow and pid != self.pane:
                continue
            self.absent[pid] = self.absent.get(pid, 0) + 1
            if self.absent[pid] <= ABSENT_TICKS:
                merged[pid] = entry
        for pid in present:
            self.absent.pop(pid, None)
        merged.update(present)
        self.panes = merged
        self._validate_restored_pending()

    def _save_state(self) -> None:
        # Persist the baseline so a restart reconciles, not resets. Without
        # this, a restarted watcher re-baselines every child at its current
        # status on the first tick: a settle that landed while we were down
        # has no working->idle edge left to announce. The persisted status
        # is that edge.
        try:
            offset = time.time() - now()  # monotonic -> wall, once per save
            pending_by_name = {entry["name"]: dict(entry) for entry in self._restored_pending
                               if isinstance(entry, dict) and entry.get("name")}
            pending_by_name.update(
                {name: dict(entry) if isinstance(entry, dict) else
                 {"name": name, "status": entry, "enq_wall": time.time(),
                  "fire_wall": time.time(), "seq": None}
                 for name, entry in self.pending.items()})
            flush_wall = self._restored_flush_wall if self.flush_at is None else self.flush_at + offset
            stalls = {}
            for name, timer in self.stalls.items():
                if not timer or not isinstance(timer[0], (int, float)):
                    continue
                wakes = timer[3] if len(timer) > 3 else 0  # delivered quiet wakes this episode
                stalls[name] = [timer[0] + offset,
                                timer[1] if len(timer) > 1 else 0,
                                timer[2] if len(timer) > 2 else None,
                                wakes]
            payload = {
                "v": 2,
                "saved_wall": time.time(),
                "panes": {pid: {"name": entry["name"], "status": entry["status"],
                                "named": entry["named"]}
                          for pid, entry in self.panes.items()},
                "announced": self.announced,
                "pending": list(pending_by_name.values()),
                "flush_wall": flush_wall,
                "stalls": stalls,
                "gone": self.gone,
                "family_at_hold": self.family_at_hold,
                # mtimes are already wall clock: serialise AS-IS, do not convert.
                "report_at_work": self.report_at_work,
            }
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.state_path)
        except (OSError, TypeError, ValueError) as error:
            log(f"WARN state save failed: {error}", self.pane)  # log() swallows its own OSError

    def _load_state(self) -> None:
        try:
            payload = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return  # first start: no state yet, not a failure
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as error:
            log(f"WARN state load failed: {error}", self.pane)
            return  # defaults stand (existing tolerance)
        if not isinstance(payload, dict):
            return
        panes = payload.get("panes")
        if isinstance(panes, dict):
            self.panes = {
                pid: {"name": str(entry.get("name") or ""), "status": entry.get("status"),
                      "named": bool(entry.get("named"))}
                for pid, entry in panes.items() if isinstance(entry, dict)
            }
        announced = payload.get("announced")
        if isinstance(announced, dict):
            self.announced = {name: int(mtime) for name, mtime in announced.items()
                              if isinstance(mtime, (int, float))}
        # v2 keys are optional: absent = v1 behaviour (empty).
        if not any(key in payload for key in
                   ("pending", "flush_wall", "stalls", "gone", "family_at_hold", "report_at_work")):
            return
        saved_wall = payload.get("saved_wall")
        if not isinstance(saved_wall, (int, float)) or time.time() - saved_wall > STATE_MAX_AGE_S:
            log("state v2 keys ignored (saved_wall older than STATE_MAX_AGE_S)", self.pane)
            self._restored_pending = []
            self._restored_flush_wall = None
            return
        offset = time.time() - now()  # wall -> monotonic: mono = wall - offset
        restored: list[dict] = []
        pending = payload.get("pending")
        if isinstance(pending, list):
            for entry in pending:
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) \
                        or not isinstance(entry.get("status"), str):
                    continue
                seq = entry.get("seq")
                restored.append({
                    "name": entry["name"],
                    "status": entry["status"],
                    "enq_wall": entry.get("enq_wall") if isinstance(entry.get("enq_wall"), (int, float)) else 0.0,
                    "fire_wall": entry.get("fire_wall") if isinstance(entry.get("fire_wall"), (int, float)) else None,
                    "seq": seq if isinstance(seq, int) else None,
                })
        self._restored_pending = restored
        flush_wall = payload.get("flush_wall")
        self._restored_flush_wall = flush_wall if isinstance(flush_wall, (int, float)) else None
        stalls = payload.get("stalls")
        if isinstance(stalls, dict):
            loaded_stalls: dict[str, list] = {}
            for name, timer in stalls.items():
                if not isinstance(timer, list) or len(timer) < 1 or not isinstance(timer[0], (int, float)):
                    continue
                round_ = timer[1] if len(timer) > 1 and isinstance(timer[1], int) else 0
                armed = timer[2] if len(timer) > 2 and isinstance(timer[2], int) else None
                wakes = timer[3] if len(timer) > 3 and isinstance(timer[3], int) else 0
                loaded_stalls[name] = [timer[0] - offset, round_, armed, wakes]
            self.stalls = loaded_stalls
        family = payload.get("family_at_hold")
        if isinstance(family, dict):
            self.family_at_hold = {
                name: {child: seq if isinstance(seq, int) else None
                       for child, seq in children.items()}
                for name, children in family.items() if isinstance(children, dict)
            }
        report = payload.get("report_at_work")
        if isinstance(report, dict):
            # AS-IS wall mtimes: no conversion.
            self.report_at_work = {name: mtime for name, mtime in report.items()
                                   if mtime is None or isinstance(mtime, (int, float))}
        gone = payload.get("gone")
        if isinstance(gone, dict):
            self.gone = {name: marker for name, marker in gone.items()
                         if isinstance(name, str) and isinstance(marker, str)}

    def _validate_restored_pending(self) -> None:
        """First-refresh gate for loaded pending: keep only entries whose child
        is still settled at the seq stored at enqueue, capped at MAX_PENDING.
        Runs from _refresh and from reconcile (the selftest stubs refresh)."""
        if not self._restored_pending:
            self._restored_flush_wall = None
            return
        if self.last_snapshot_count == 0:
            return  # empty snapshot is a fault, not evidence: defer to the next healthy one
        entries = sorted(self._restored_pending, key=lambda entry: entry.get("enq_wall") or 0)
        flush_wall = self._restored_flush_wall
        self._restored_pending = []
        self._restored_flush_wall = None
        # Present in this snapshot only: a retained-absent baseline entry (pid in
        # self.absent) proves nothing about the child now.
        by_name = {entry["name"]: entry for pid, entry in self.panes.items()
                   if pid not in self.absent and entry.get("named") and entry.get("name")}
        # Baseline (merged) panes include absent-retained entries: a child
        # missing from this present snapshot but still in the baseline may
        # just be a subset snapshot, so defer rather than drop (B-2).
        baseline_names = {entry.get("name") for entry in self.panes.values()
                          if entry.get("named") and entry.get("name")}
        valid: list[dict] = []
        deferred: list[dict] = []
        for entry in entries:
            name = entry["name"]
            pane = by_name.get(name)
            if name in self.pending:
                continue
            if pane is None:
                if name in baseline_names:
                    deferred.append(entry)
                continue
            if pane.get("status") not in ("idle", "done", "blocked"):
                continue
            seq, current = entry.get("seq"), self.read_seq(name)
            if seq is not None and current is None:
                deferred.append(entry)  # B-6: seq unknown, not a positive match
                continue
            if seq is not None and current != seq:
                continue
            valid.append(entry)
        self._restored_pending = deferred
        if deferred:
            self._restored_flush_wall = flush_wall
        valid = valid[:MAX_PENDING]
        for entry in valid:
            self.pending[entry["name"]] = entry
        if valid:
            now_wall = time.time()
            candidates = [entry["fire_wall"] for entry in valid
                          if isinstance(entry.get("fire_wall"), (int, float))]
            if isinstance(flush_wall, (int, float)):
                candidates.append(flush_wall)
            target_wall = min(candidates) if candidates else now_wall
            self.flush_at = now() + (target_wall - now_wall)  # past = fire on next timers
        dropped = len(entries) - len(valid) - len(deferred)
        if dropped or deferred:
            log(f"restored pending: kept {len(valid)}, dropped {dropped}, "
                f"deferred {len(deferred)} (not settled at seq)", self.pane)
        self._save_state()

    def watched_ids(self) -> list[str]:
        # Re-check allow here too: panes admitted before the list emptied
        # must stop being subscribed even if _refresh has not dropped them.
        return sorted(pid for pid, entry in self.panes.items()
                      if entry["named"] and pid != self.pane and pid in self.allow)

    # -- report files --------------------------------------------------------

    def report_head(self, name: str) -> dict | None:
        path = input_file(OUT, f"{name}.md")
        try:
            stat = path.stat()
        except OSError:
            return None
        try:
            with path.open(errors="replace") as handle:
                # Bounded head window: 16 KiB / 40 lines, so a head:/worktree:
                # line after the opening lines is still found.
                text = handle.read(16384)
        except OSError:
            return {"path": path, "bytes": stat.st_size, "mtime": stat.st_mtime_ns, "head": ""}
        return {
            "path": path,
            "bytes": stat.st_size,
            "mtime": stat.st_mtime_ns,
            "head": "\n".join(text.split("\n")[:40]),
        }

    def fresh_report(self, name: str) -> dict | None:
        """This task's result, not the previous one and not one already announced.

        Identity, not time: a report unchanged since the pane last started working
        is the answer to the previous task. A report already announced once is the
        answer to this one, already delivered - a foreman who takes another step
        after writing it is working, not reporting.
        """
        report = self.report_head(name)
        if report is None:
            return None
        before = self.report_at_work.get(name)
        if before is not None and before == report["mtime"]:
            return None
        if self.announced.get(name) == report["mtime"]:
            return None
        return report

    @staticmethod
    def _flatten(text: str) -> str:
        return " ".join(text.split())

    # -- composition ---------------------------------------------------------

    def _lean_block(self, name: str, status: str, report) -> str:
        # Wake text is data, never instructions: lean fields only, extracted
        # from the bounded report head, never a body/pane dump.
        parts = status.split()
        raw = parts[0] if parts else "done"
        if raw.startswith(("quiet", "stalled")):
            token = "quiet"
        elif raw == "idle":
            token = "done"
        else:
            token = raw
        lines = report["head"].split("\n") if report else []
        status_value = ""
        status_at = -1
        for index, line in enumerate(lines):
            match = re.match(r"status\s*:\s*(.*)", line.lstrip(), re.I)
            if match:
                status_value = self._flatten(match.group(1))[:80]
                status_at = index
                break
        if not status_value:
            status_value = token
        summary = ""
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or index == status_at or stripped.startswith(("#", "|")):
                continue
            summary = self._flatten(line)
            if len(summary) > 240:
                summary = summary[:237] + "..."
            break
        commit_hash = ""
        worktree = ""
        for line in lines:  # whole bounded head, line-start forms only (status-parser idiom)
            if not commit_hash:
                match = re.match(r"(?:HEAD|commit)\b\s*(?:[:=\-]\s*)?([0-9a-fA-F]{7,40})(?![0-9A-Za-z])", line.lstrip(), re.I)
                if match:
                    commit_hash = match.group(1)
            if not worktree:
                match = re.match(r"worktree\w*\s*[:=\-]?\s*`?([^\s`,;]+)", line.lstrip(), re.I)
                if match and "/" in match.group(1):
                    worktree = match.group(1).rstrip(".,)")
            if commit_hash and worktree:
                break
        blocker = ""
        if token == "blocked" or status_value.lower().startswith("blocked"):
            for line in lines:
                match = re.match(r"blocker\w*\s*[:\-–—]?\s*(.*)", line.lstrip(), re.I)
                if match and self._flatten(match.group(1)):
                    blocker = self._flatten(match.group(1))[:240]
                    break
            if not blocker and status_at >= 0:
                remainder = re.sub(r"^blocked\b\s*[:\-–—]?\s*", "", status_value, flags=re.I)
                if remainder and remainder != status_value:
                    blocker = remainder[:240]
        path = report["path"] if report else OUT / f"{name}.md"
        size = f" ({max(1, round(report['bytes'] / 1024))} KiB)" if report else ""
        block = [f"[herdr event] {name} {token} - report {path}{size}",
                 f"status: {status_value}"]
        if summary:
            block.append(f"summary: {summary}")
        if commit_hash:
            block.append(f"head: {commit_hash}")
        if worktree:
            block.append(f"worktree: {worktree}")
        if blocker:
            block.append(f"blocker: {blocker}")
        return "\n".join(block)

    def compose_wake(self, name: str, status: str) -> tuple[str, list[tuple[str, int]]]:
        report = self.report_head(name)
        announced = [(name, report["mtime"])] if report else []
        return self._lean_block(name, status, report), announced

    def compose_batch(self, items: list[dict]) -> tuple[str, list[tuple[str, int]]]:
        order = {"blocked": 0, "done": 1, "idle": 2}
        items = sorted(items, key=lambda item: order.get(item["status"], 3))
        blocks: list[str] = []
        used = 0
        announced: list[tuple[str, int]] = []
        for item in items:
            report = self.report_head(item["name"])
            block = self._lean_block(item["name"], item["status"], report)
            extra = len(block) + (2 if blocks else 0)  # "\n\n" separator
            if used + extra > BATCH_CAP:
                continue
            blocks.append(block)
            used += extra
            if report:
                announced.append((item["name"], report["mtime"]))
        return "\n\n".join(blocks), announced

    # -- delivery ------------------------------------------------------------

    def _deliver(self, message: str) -> bool:
        # Deferral is delivery, not holding: a working own pane cannot take
        # this as a new turn yet, so return False and let flush/outbox retry
        # it when the pane next idles. Blocked settles still flush at once.
        # Fresh snapshot first: cached panes may be stale/absent, and the
        # gate + before-snapshots below must be taken after this refresh.
        try:
            self.refresh()
        except (OrqError, KeyError, TypeError) as error:
            log(f"delivery deferred: entry refresh failed: {error}", self.pane)
            return False
        own = self.panes.get(self.pane) or {}
        if not own.get("status"):
            log(f"delivery deferred: own pane {self.pane} status unknown", self.pane)
            return False
        if own.get("status") == "working":
            log(f"delivery deferred: own pane {self.pane} working", self.pane)
            return False
        before_status = own.get("status")
        own_name = own.get("name") or None
        try:
            before_seq = self.read_seq(own_name) if own_name else None
        except (OrqError, KeyError, TypeError):
            before_seq = None

        def turn_observed() -> bool:
            try:
                seq = self.read_seq(own_name) if own_name else None
            except (OrqError, KeyError, TypeError):
                seq = None
            if before_seq is not None and seq is not None and seq > before_seq:
                return True
            try:
                self.refresh()
            except (OrqError, KeyError, TypeError):
                pass
            status = (self.panes.get(self.pane) or {}).get("status")
            # Status proof needs a known before-status: observed "working"
            # with before unknown is a pre-existing turn, not proof. Only
            # the seq branch above may prove in that case (defence in depth;
            # the entry guard already defers unknown-before deliveries).
            if not status or not before_status:
                return False
            return status != before_status

        error = ""
        for attempt in (1, 2):
            try:
                proc = run(["herdr", "agent", "prompt", self.pane, message], timeout=120)
                try:
                    answer = json.loads(proc.stdout) if proc.stdout else {}
                except json.JSONDecodeError:
                    answer = {}
                if not isinstance(answer, dict):
                    answer = {}
                envelope_error = answer.get("error")
                if proc.returncode == 0 and not envelope_error:
                    deadline = time.monotonic() + self.proof_wait_s
                    while True:
                        if turn_observed():
                            log(f"prompted {self.pane} ({len(message)}B)", self.pane)
                            return True
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.5, remaining))
                    # Unproven: no second prompt here; the outbox retry may
                    # re-prompt later (at-least-once, see report).
                    log(f"prompt unproven: no turn observed for {self.pane}", self.pane)
                    return False
                detail = envelope_error.get("message") if isinstance(envelope_error, dict) else envelope_error
                error = str(detail or (proc.stderr or proc.stdout).strip())[:300]
            except (OrqError, subprocess.SubprocessError) as caught:
                error = str(caught)[:300]
            if attempt == 1:
                time.sleep(1)
        # Queueing is the caller's job (flush/drain_outbox persist the outbox);
        # this seam only reports the outcome.
        log(f"prompt failed: {error}", self.pane)
        return False

    @staticmethod
    def _backoff_delay(attempts: int) -> float:
        # Policy: OUTBOX_BACKOFF_BASE_S doubling per failed attempt, capped at
        # OUTBOX_BACKOFF_CAP_S (the cap is already reached at exponent 4).
        exponent = max(0, min(attempts - 1, 4))
        return min(OUTBOX_BACKOFF_CAP_S, OUTBOX_BACKOFF_BASE_S * 2 ** exponent)

    def _save_outbox(self) -> None:
        """Persist the outbox as JSON lines at inbox_path (same wake-inbox name
        via control_file, structured content): message, announced, attempts
        and next-retry wall time per entry, so a reload loses none of them."""
        try:
            offset = time.time() - now()  # monotonic -> wall, once per save
            lines = []
            for entry in self.outbox:
                if not isinstance(entry.get("message"), str):
                    continue
                attempts = entry.get("attempts")
                next_mono = entry.get("next")
                lines.append(json.dumps({
                    "message": entry["message"],
                    "announced": [[name, mtime] for name, mtime in entry.get("announced", [])],
                    "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                    "next_wall": next_mono + offset if isinstance(next_mono, (int, float))
                    else time.time(),
                }))
            if not lines:
                self.inbox_path.unlink(missing_ok=True)
                return
            tmp = self.inbox_path.with_name(self.inbox_path.name + ".tmp")
            tmp.write_text("\n".join(lines) + "\n")
            tmp.replace(self.inbox_path)
        except (OSError, TypeError, ValueError) as error:
            log(f"outbox persist failed: {error}", self.pane)

    def _load_outbox(self) -> None:
        """Reload wakes queued before a restart, so a block that cost us the
        prompt does not cost us the settle too (scout-exec-clmm, 2026-12-05:
        prompted while the orchestrator pane was blocked on a question, the
        wake landed in the inbox, and nothing ever re-sent it).

        Structured JSON-lines entries reload with attempts/backoff/announced
        intact. Legacy choice: a markdown inbox without that metadata loads
        as ONE entry holding the whole legacy content, attempts=0, due now
        (the old "\n---\n" split is ambiguous when a message contains it)."""
        self.outbox = []
        try:
            text = self.inbox_path.read_text(errors="replace")
        except OSError:
            return
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return
        structured: list[dict] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                structured = None  # type: ignore[assignment]
                break
            if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                structured = None  # type: ignore[assignment]
                break
            attempts = entry.get("attempts")
            announced = []
            for pair in entry.get("announced", []) if isinstance(entry.get("announced"), list) else []:
                if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                        and isinstance(pair[0], str) and isinstance(pair[1], (int, float)):
                    announced.append((pair[0], pair[1]))
            next_wall = entry.get("next_wall")
            due = now() + (next_wall - time.time()) if isinstance(next_wall, (int, float)) else now()
            structured.append({
                "message": entry["message"],
                "announced": announced,
                "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                "next": due,
            })
        if structured is None:
            message = text.strip("\n")
            if message.startswith("---\n"):
                message = message[4:]
            if message.strip():
                structured = [{"message": message, "announced": [], "attempts": 0, "next": now()}]
        self.outbox = structured or []
        if self.outbox:
            log(f"reloaded {len(self.outbox)} queued wake(s) from {self.inbox_path}", self.pane)

    def _announce_preexisting_blocked(self) -> None:
        """A pane blocked before this watcher first ran has no transition to
        reconcile: with no persisted baseline there is no previous status, so
        the tick never ingests it and a foreman sitting on a question is
        invisible until it happens to move. Announce it once at startup,
        unless the persisted baseline already recorded it blocked."""
        known = {pid: entry["status"] for pid, entry in self.panes.items()}
        try:
            self.refresh()
        except (OrqError, KeyError, TypeError) as error:
            log(f"startup blocked check failed: {error}", self.pane)
            return
        for pid, entry in list(self.panes.items()):
            if (entry["named"] and entry["status"] == "blocked"
                    and known.get(pid) != "blocked"):
                log(f"{entry['name']}: blocked before this watcher started (wake)", self.pane)
                self.enqueue(entry["name"], "blocked")

    def drain_outbox(self) -> None:
        while self.outbox and self.outbox[0]["next"] <= now():
            item = self.outbox.pop(0)
            if self.deliver(item["message"]) is not False:
                for name, mtime in item.get("announced", []):
                    self.announced[name] = mtime
                self._save_state()
                self._save_outbox()
                log(f"queued wake delivered on retry ({len(item['message'])}B)", self.pane)
            else:
                attempts = item.get("attempts")
                item["attempts"] = (attempts if isinstance(attempts, int) else 0) + 1
                if item["attempts"] >= OUTBOX_MAX_ATTEMPTS:
                    # Policy: skip-after-N — a poison head must not block the
                    # queue forever; entries behind it then proceed. Its
                    # settles stay unannounced, so they can be re-announced.
                    log(f"outbox head skipped after {item['attempts']} attempts: "
                        f"{item['message'][:80]!r}", self.pane)
                    self._save_outbox()
                    continue
                item["next"] = now() + self._backoff_delay(item["attempts"])
                self.outbox.insert(0, item)
                self._save_outbox()
                break

    # -- state machine -------------------------------------------------------

    def others_working(self) -> bool:
        return any(entry["named"] and entry["status"] == "working" for entry in self.panes.values())

    def _seed_hold_samples(self) -> None:
        # Bounded tail seed: last 64KiB of meter.jsonl, last 200 settle gaps
        # (gap = flush ts - enq_wall per P1-13 meter row).
        self.hold_samples = []
        try:
            with self.meter_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 65536))
                tail = handle.read().decode(errors="replace")
        except OSError:
            return
        for line in tail.splitlines()[-200:]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("ts"), (int, float)) \
                    and isinstance(row.get("enq_wall"), (int, float)):
                gap = row["ts"] - row["enq_wall"]
                if gap >= 0:
                    self.hold_samples.append(gap)
        self.hold_samples = self.hold_samples[-200:]

    @staticmethod
    def _p75(samples: list[float]) -> float:
        ordered = sorted(samples)
        n = len(ordered)
        idx = max(0, min(n - 1, (3 * n + 3) // 4 - 1))  # nearest-rank p75
        return ordered[idx]

    def _effective_hold(self) -> float:
        # policy: after >=10 samples, cap = min(env/policy cap,
        # max(coalesce, p75(samples))). Pre-P2-1 gaps are ~coalesce-sized,
        # so the clamp engaging near coalesce is the honest baseline.
        if len(self.hold_samples) >= 10:
            return min(self.hold_max, max(self.coalesce, self._p75(self.hold_samples)))
        return self.hold_max

    def meter_row(self, item: dict) -> None:
        # No token/step field exists in any herdr row payload this code reads
        # (agent_rows pass-through, snapshot agents, agent get): the only numeric
        # source is state_change_seq, logged as seq — never relabelled as steps.
        ts = time.time()
        row = {"ts": ts, "name": item["name"], "status": item["status"],
               "seq": item.get("seq"), "enq_wall": item.get("enq_wall")}
        enq_wall = item.get("enq_wall")
        if isinstance(enq_wall, (int, float)) and ts - enq_wall >= 0:
            self.hold_samples.append(ts - enq_wall)
            self.hold_samples = self.hold_samples[-200:]
        try:
            with self.meter_path.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
        except OSError as error:
            log(f"meter append failed for {item['name']}: {error}", self.pane)

    def flush(self) -> None:
        self.flush_at = None
        if not self.pending:
            return
        items = []
        for name, entry in self.pending.items():
            if isinstance(entry, dict):
                items.append({"name": entry["name"], "status": entry["status"],
                              "seq": entry.get("seq") if isinstance(entry.get("seq"), int) else None,
                              "enq_wall": entry.get("enq_wall")
                              if isinstance(entry.get("enq_wall"), (int, float)) else None})
            else:
                items.append({"name": name, "status": entry, "seq": None, "enq_wall": None})
        # Cleared before delivery, so metering here fires exactly once per settle:
        # immediate, held/coalesced, stall and restored pending all pass through.
        self.pending = {}
        for item in items:
            self.meter_row(item)
        if len(items) == 1:
            message, announced = self.compose_wake(items[0]["name"], items[0]["status"])
        else:
            message, announced = self.compose_batch(items)
        summary = ",".join(f"{item['name']}:{item['status']}" for item in items)
        log(f"flush {summary} ({len(message)}B)", self.pane)
        if self.deliver(message) is not False:
            for name, mtime in announced:
                self.announced[name] = mtime
            self._save_state()
        else:
            # Not delivered, not announced: marking it announced here is what
            # swallowed scout-exec-clmm - the settle was recorded as told, the
            # inbox copy was never re-sent, and reconciliation stayed silent.
            # attempts=1: the delivery that just failed in this flush counts.
            self.outbox.append({"message": message, "announced": announced, "attempts": 1,
                                "next": now() + self._backoff_delay(1)})
            self._save_outbox()
            self._save_state()  # pending/flush change persists even when delivery failed
            log(f"wake queued for retry ({summary})", self.pane)

    def enqueue(self, name: str, status: str) -> None:
        enq_wall = time.time()
        entry = {"name": name, "status": status, "enq_wall": enq_wall,
                 "fire_wall": enq_wall + self.coalesce, "seq": self.read_seq(name)}
        self.pending[name] = entry
        # Blocked and GONE bypass the hold (immediate); no sibling working is
        # immediate, as before. Sibling-working holds to the adaptive cap
        # (fire_wall = enq + cap); cap 0 is the kill-switch (coalesce only).
        if status in ("blocked", "gone") or not self.others_working() \
                or len(self.pending) > MAX_PENDING:
            self.flush()
            return
        delay = self.coalesce if self.hold_max <= 0 else self._effective_hold()
        entry["fire_wall"] = enq_wall + delay
        if self.flush_at is None:
            self.flush_at = now() + delay
            log(f"buffered {name}:{status} ({len(self.pending)} pending)", self.pane)
        self._save_state()

    def family_record(self, name: str, registry: dict | None = None) -> dict | None:
        """The registry record that owns this agent, most specific name first.

        `reviewer-stablepairs-2` is the second attempt at a family, and
        `stablepairs-2` can be a record of its own beside the retired
        `stablepairs`. Stripping the numeric suffix unconditionally landed on
        the retired parent and filed every settle of the live family as
        "family retired, not delivered" (2026-12-05T12:13Z, reviewer wake
        missed). A slice without its own record still falls back to the base
        slug, which is why both names are tried.
        """
        stem = re.sub(r"^(foreman|planner|worker|reviewer|scout)-", "", name)
        if registry is None:
            try:
                registry = load_registry()
            except OrqError:
                return None
        for slug in (stem, re.sub(r"-\d+$", "", stem)):
            record = registry.get(slug)
            if record is not None:
                return record
        return None

    def retired_family(self, name: str, registry: dict | None = None) -> bool:
        """The registry is the ledger: a family it no longer marks live is not news.

        A pane closed by `orq retire` does not end the run - the session keeps
        going in the background service and can spawn children and write reports
        long after the family was abandoned. Those settles are noise, and acting
        on one restarts work the owner already stopped. Only a record this
        session's own registry still marks live may reach the orchestrator.
        """
        record = self.family_record(name, registry)
        # `shipped` is how a family ends on its own: the foreman writes the
        # report, marks the ledger, then goes idle. Treating it as retired
        # swallowed the one settle that says the work is done - foreman-universe
        # was dropped as "not delivered" at 18:29 and the orchestrator only
        # found out when the owner asked why. Only a family taken away by hand
        # (`retired`, `abandoned`, `cancelled`) is not news.
        return record is not None and record.get("stage") not in (
            "planning",
            "working",
            "review",
            "shipped",
        )

    def shipped_family(self, name: str, registry: dict | None = None) -> bool:
        """The family closed itself: its report is the settle, not a step."""
        record = self.family_record(name, registry)
        return record is not None and record.get("stage") == "shipped"

    def should_speak(self, previous: str, status: str, name: str) -> bool | str:
        if previous == status:
            return False
        if status == "blocked":
            return True
        if not (status in ("idle", "done") and previous == "working"):
            return False
        if name.startswith("foreman-"):
            if self.shipped_family(name):
                # A family that closed itself is not "between steps". Deliver
                # its report once, then stay quiet: on 2026-12-04 a shipped
                # foreman flickered working -> done, was held for "no report",
                # and the stall woke the orchestrator 20 minutes later about
                # work it had already read.
                report = self.report_head(name)
                if report and report["mtime"] != self.report_at_work.get(name):
                    self.report_at_work[name] = report["mtime"]
                    return True
                return False
            if not self.fresh_report(name):
                return HOLD
        return True

    def clear_stall(self, name: str) -> None:
        self.stalls.pop(name, None)

    def family_working(self, slug: str) -> bool:
        return any(child["status"] == "working" for child in self.live_family(slug))

    def snapshot_family(self, name: str, slug: str) -> None:
        if name in self.family_at_hold:
            return
        self.family_at_hold[name] = {
            child["name"]: self.read_seq(child["name"]) for child in self.live_family(slug)
        }

    def family_moved(self, name: str) -> bool:
        seqs = self.family_at_hold.get(name)
        if not seqs:
            return False
        for child, was in seqs.items():
            current = self.read_seq(child)
            if current is not None and was is not None and current != was:
                return True
        return False

    def arm_stall(self, name: str, round_: int = 0, wakes: int = 0) -> None:
        if name in self.stalls:
            return
        armed_at = self.read_seq(name)
        self.snapshot_family(name, name.removeprefix("foreman-"))
        self.stalls[name] = [now() + self.quiet_ms, round_, armed_at, wakes]
        self._save_state()

    def handle_stall(self, name: str) -> None:
        if name not in self.stalls:
            return
        if self.retired_family(name):
            self.stalls.pop(name, None)
            self.family_at_hold.pop(name, None)
            self._save_state()
            log(f"{name}: quiet wake dropped (family retired)", self.pane)
            return
        timer = self.stalls.pop(name)
        round_, armed_at = timer[1], timer[2]
        # wakes = quiet wakes already delivered this episode, <=2. >0 here
        # means this deadline is the one second-wake deadline (first + QUIET).
        wakes = timer[3] if len(timer) > 3 and isinstance(timer[3], int) else 0
        if self.fresh_report(name):
            self.family_at_hold.pop(name, None)
            self._save_state()
            return
        entry = next((item for item in self.panes.values() if item["name"] == name), None)
        if not entry or entry["status"] not in ("idle", "done"):
            self.family_at_hold.pop(name, None)
            self._save_state()
            return
        slug = name.removeprefix("foreman-")
        waiting = self.family_working(slug)
        moved = self.read_seq(name) != armed_at
        child_moved = self.family_moved(name)
        minutes = max(1, round(self.quiet_ms / 60))
        status = f"quiet {minutes}m: no report, nothing working, no activity"
        if wakes >= 1:
            # Second wake, exactly once iff still frozen, no child
            # working/moved, and no fresh report (gated above). Else disarm:
            # no third wake this episode; a new episode re-arms via ingest.
            if wakes >= 2 or waiting or moved or child_moved:
                self.family_at_hold.pop(name, None)
                self._save_state()
                log(f"{name}: second quiet wake suppressed "
                    f"(waiting={waiting} moved={moved} child_moved={child_moved})", self.pane)
                return
            log(f"{name}: {status} (second wake)", self.pane)
            self.family_at_hold.pop(name, None)
            self.enqueue(name, status)
            return
        if round_ < QUIET_ROUNDS and (waiting or moved or child_moved):
            why = "a child is working" if waiting else ("a child is active" if child_moved else "he is active")
            log(f"{name}: quiet but {why} - re-arming", self.pane)
            self.family_at_hold.pop(name, None)
            self.arm_stall(name, round_ + 1, wakes)  # no wake delivered yet
            return
        log(f"{name}: {status} (wake)", self.pane)
        self.family_at_hold.pop(name, None)
        self.enqueue(name, status)
        # Arm the ONE second wake at first_wake + QUIET (quiet_ms == QUIET).
        self.arm_stall(name, QUIET_ROUNDS, wakes + 1)

    def ingest(self, pane_id: str | None, status: str | None, from_snapshot: bool = False) -> None:
        if not pane_id or not status or pane_id == self.pane:
            return
        known = self.panes.get(pane_id)
        if known is None:
            if not from_snapshot:
                self.refresh()
            known = self.panes.get(pane_id)
        if known is None or not known["named"]:
            log(f"{pane_id}: {status} outside this session's family (quiet)", self.pane)
            return
        name = known["name"]
        previous = known["status"] or "unknown"
        self.panes[pane_id] = {**known, "status": status}
        self._save_state()

        if self.retired_family(name):
            self.pending.pop(name, None)
            self.clear_stall(name)
            self._save_state()
            log(f"{name}: {status} (family retired, not delivered)", self.pane)
            return

        if status == "working":
            if name.startswith("foreman-"):
                report = self.report_head(name)
                self.report_at_work[name] = report["mtime"] if report else None
                self.family_at_hold.pop(name, None)
            self.clear_stall(name)
            if self.pending.pop(name, None) is not None:
                log(f"{name}: working again, dropped from the batch", self.pane)
            if not self.pending:
                self.flush_at = None
            self._save_state()
            return

        speak = self.should_speak(previous, status, name)
        if speak is True:
            self.enqueue(name, status)
        elif speak == HOLD:
            log(f"{name}: {previous} -> {status} (held: foreman between steps, no report)", self.pane)
            self.arm_stall(name)
        else:
            log(f"{name}: {previous} -> {status} (quiet)", self.pane)

    # -- loop ----------------------------------------------------------------

    def next_timeout(self) -> float:
        deadlines = [self.next_tick_at]
        if self.flush_at is not None:
            deadlines.append(self.flush_at)
        if self.outbox:
            deadlines.append(self.outbox[0]["next"])
        deadlines.extend(timer[0] for timer in self.stalls.values())
        return max(0.0, min(1.0, min(deadlines) - now()))

    def run_timers(self) -> None:
        self.drain_outbox()
        # Tick check in the loop path: a held settle flushes early once no
        # sibling remains working, else at cap expiry (flush_at).
        if self.pending and self.flush_at is not None and not self.others_working():
            self.flush()
        elif self.flush_at is not None and now() >= self.flush_at:
            self.flush()
        if self.sweep_at <= now():
            self.sweep_at = now() + SWEEP
            try:
                summary = sweep_idle(self.ws)
            except (OrqError, KeyError, TypeError) as error:
                log(f"sweep failed: {error}", self.pane)
            else:
                if summary:
                    log(summary, self.pane)
        for name in [name for name, timer in self.stalls.items() if timer[0] <= now()]:
            self.handle_stall(name)

    def reconcile(self) -> None:
        """Catch a transition that never arrived as an event.

        The socket is a latency optimisation, not a source of truth: panes that
        settled while we were reconnecting, or that were spawned after the last
        subscribe, are found here within one tick.
        """
        before = {pid: entry["status"] for pid, entry in self.panes.items()}
        kept = {pid: dict(entry) for pid, entry in self.panes.items()}
        try:
            self.refresh()
        except (OrqError, KeyError, TypeError) as error:
            log(f"snapshot failed: {error}", self.pane)
            return
        if self.last_snapshot_count == 0 and before:
            # An empty snapshot is a snapshot fault, not a mass retirement:
            # keep the baseline and report that nothing happened.
            self.panes = kept
            log(f"empty snapshot - keeping {len(kept)} known pane(s)", self.pane)
            return
        self._validate_restored_pending()
        for pid, entry in self.panes.items():
            previous = before.get(pid)
            current = entry["status"]
            if previous is not None and previous != current:
                entry["status"] = previous  # ingest reads prev, then sets it
                self.ingest(pid, current, from_snapshot=True)
        for pid in [item for item in before if item not in self.panes]:
            log(f"{pid}: gone from snapshot", self.pane)
            gone_entry = kept.get(pid) or {}
            gone_name = gone_entry.get("name") or ""
            # GONE only once ABSENT_TICKS retention has expired (a subset
            # snapshot or an allow-list drop never gets here), exactly once
            # per disappearance: the persisted marker blocks repeats until
            # the same pane reappears in a snapshot (cleared below).
            if (not gone_name or not gone_entry.get("named") or pid == self.pane
                    or self.absent.get(pid, 0) <= ABSENT_TICKS or gone_name in self.gone):
                continue
            self.gone[gone_name] = pid
            self.enqueue(gone_name, "gone")
        present_names = {entry["name"] for pid, entry in self.panes.items()
                         if pid not in self.absent and entry.get("named") and entry.get("name")}
        cleared_gone = [name for name in self.gone if name in present_names]
        for name in cleared_gone:
            del self.gone[name]
        if cleared_gone:
            self._save_state()

    def tick(self) -> None:
        allow = read_allow(self.pane)
        if allow != self.allow:
            self.allow = allow
        self.reconcile()
        if self.stop:
            return
        # A watcher whose own pane is gone (retired foreman) must not wander
        # on prompting a dead target forever - but absence from a snapshot
        # is not death. Snapshots arrive as subsets, prune rewrites the
        # lists from whatever snapshot it caught, and the own pane is
        # normally absent from the allow-filtered set altogether: the old
        # 6-tick rule exited a healthy watcher ~60s after any such rewrite
        # (foreman-stablepairs watcher, 2026-12-05 11:00Z - scout settle
        # missed). Exit only after a grace of healthy snapshots in which
        # the own pane never appeared. own_seen_at moves only in _refresh,
        # on a snapshot that actually contains the pane.
        if now() - self.own_seen_at > self.pane_missing_grace:
            log(f"own pane {self.pane} absent from snapshot for "
                f"{round(now() - self.own_seen_at)}s - watcher exiting", self.pane)
            self.stop = True
            return
        if self.watched_ids() != self.subscribed:
            self.subscribe()

    def subscribe(self) -> None:
        self.close_socket()
        ids = self.watched_ids()
        if not ids:
            self.subscribed = []
            return
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(str(SOCKET_PATH))
            sock.sendall(
                (
                    json.dumps(
                        {
                            "id": f"orchestrator-watch-{self.pane}",
                            "method": "events.subscribe",
                            "params": {
                                "subscriptions": [
                                    {"type": "pane.agent_status_changed", "pane_id": pid} for pid in ids
                                ]
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            sock.setblocking(True)
        except OSError as error:
            log(f"connect failed: {error}; retry on next tick", self.pane)
            self.subscribed = []
            return
        self.sock = sock
        self.sel.register(sock, selectors.EVENT_READ)
        self.subscribed = ids
        log(f"subscribed to {','.join(ids)} ws={self.ws or 'any'} (self {self.pane})", self.pane)

    def close_socket(self) -> None:
        if self.sock is not None:
            try:
                self.sel.unregister(self.sock)
            except (KeyError, ValueError):
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.buf = ""

    def read_socket(self) -> None:
        if self.sock is None:
            return
        try:
            chunk = self.sock.recv(65536)
        except OSError as error:
            log(f"read failed: {error}", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        if not chunk:
            log("connection closed; reconnecting on next tick", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        self.buf += chunk.decode(errors="replace")
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.handle_message(message)

    def handle_message(self, message: dict) -> None:
        if message.get("error", {}).get("code") == "events_lost":
            log("events_lost: reopening subscription", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        if message.get("result", {}).get("type") == "subscription_started":
            log("subscription_started", self.pane)
            return
        data = message.get("data") or message
        if (message.get("event") or data.get("event")) != "pane.agent_status_changed":
            return
        self.ingest(data.get("pane_id"), data.get("agent_status"))

    def _loop_once(self) -> None:
        try:
            events = self.sel.select(self.next_timeout())
        except OSError:
            events = []
        for key, _ in events:
            if key.fileobj is self.sock:
                self.read_socket()
        self.run_timers()
        if now() >= self.next_tick_at:
            self.tick()
            self.next_tick_at = now() + TICK

    def _write_dead(self, error: Exception) -> None:
        line = f"{iso()} {type(error).__name__}: {' '.join(str(error).split())}\n"
        for path in (dead_file(self.pane), TMP / dead_file(self.pane).name):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(line)
                return
            except OSError:
                continue
        # log() swallows OSError, so a marker that cannot be written must surface on stderr instead.
        print(f"watcher dead marker could not be written for {self.pane}: {line.strip()}", file=sys.stderr)

    def loop(self) -> int:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        pid_file(self.pane).write_text(str(os.getpid()))
        log(f"watcher start pid={os.getpid()}", self.pane)
        self._load_state()
        self._load_outbox()
        self._announce_preexisting_blocked()
        self.fails = 0
        while not self.stop:
            try:
                self._loop_once()
            except Exception as error:
                self.fails += 1
                log(f"watcher loop failed ({self.fails}/5):\n{traceback.format_exc()}", self.pane)
                if self.fails >= 5:
                    self._save_state()
                    self._write_dead(error)
                    self.close_socket()
                    return 3
                self._sleep(min(2 ** self.fails, 30))
            else:
                self.fails = 0
        self._save_state()  # loop-exit after _stop: pending/stalls/flush survive restart
        self.close_socket()
        log("watcher stop", self.pane)
        return 0

    def _stop(self, *_) -> None:
        self.stop = True


def _poll_pid_dead(pid: int, attempts: int) -> bool:
    for _ in range(attempts):
        if not pid_alive(pid):
            return True
        time.sleep(0.1)
    return not pid_alive(pid)


def _restart_watcher(pane: str) -> bool:
    """Stop the watcher for pane, unlinking its pid file only once the pid
    is confirmed dead. SIGTERM gets a 10s grace, then one SIGKILL and a
    brief re-poll. False means still alive: caller must not unlink and
    must not start a second watcher (ensure_watcher's pid-alive
    early-return is the backstop, but do not rely on asking it)."""
    pid = read_pid(pane)
    if pid and pid_alive(pid):
        if not _pid_is_our_watcher(pid, pane):
            # Recycled/foreign pid (or unreadable /proc): never signal it;
            # unlink the stale pid file and let the caller start fresh.
            pid_file(pane).unlink(missing_ok=True)
            return True
        os.kill(pid, signal.SIGTERM)
        if not _poll_pid_dead(pid, 100):  # 100 x 0.1s = 10s SIGTERM grace
            os.kill(pid, signal.SIGKILL)
            if not _poll_pid_dead(pid, 20):
                return False
    pid_file(pane).unlink(missing_ok=True)
    return True


def cmd_watch(args) -> int:
    if args.selftest:
        return selftest()
    refuse_leaf("run the watcher")
    if args.stop:
        pane = args.pane or require_pane()
        pid = read_pid(pane)
        if not pid or not pid_alive(pid):
            print(f"no watcher for {pane}")
            return 1
        if not _pid_is_our_watcher(pid, pane):
            # Recycled/foreign pid (or unreadable /proc): never signal it;
            # unlink the stale pid file (B-7, mirroring _restart_watcher).
            pid_file(pane).unlink(missing_ok=True)
            print(f"watcher pid {pid} for {pane} is not our watcher (stale pid file); cleared without signalling")
            return 0
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not pid_alive(pid):
                break
            time.sleep(0.1)
        pid_file(pane).unlink(missing_ok=True)
        print(f"stopped watcher {pid}")
        return 0
    if args.restart:
        pane = args.pane or require_pane()
        if _restart_watcher(pane):
            print(ensure_watcher(pane))
        else:
            print(f"watcher for {pane} still alive after SIGTERM+SIGKILL; "
                  "pid file kept, not restarted")
        try:
            print("\n".join(LOG.read_text().splitlines()[-4:]))
        except OSError:
            print("(no log yet)")
        return 0
    if args.print_wake:
        watcher = Watcher(args.pane or self_pane() or "w9:p1", args.workspace or self_ws())
        watcher.refresh()
        status = args.wake_status or args.print_wake_status or "idle"
        message, _ = watcher.compose_wake(args.print_wake, status)
        print(f"{len(message)}B\n---\n{message}")
        return 0
    pane = args.pane or require_pane()
    return Watcher(pane, args.workspace or self_ws()).loop()


# --- status and doctor ------------------------------------------------------


def cmd_status(_args) -> int:
    pane = self_pane()
    ws = self_ws()
    print(f"pane {pane or '-'}  workspace {ws or '-'}")
    pid = read_pid(pane) if pane else None
    dead_line = watcher_dead(pane) if pane else None
    if dead_line:
        print(f"FAIL {dead_line}")
    elif pid and pid_alive(pid):
        print(f"watcher pid {pid} (running)")
    else:
        print("watcher: not running  -> orq watch --restart")

    # Single snapshot: fetch once unscoped, partition locally by workspace.
    all_rows = [row for row in agent_rows() if isinstance(row, dict)]
    rows = [row for row in all_rows if not ws or row.get("workspace_id") == ws]
    others = [row for row in all_rows if ws and row.get("workspace_id") != ws]
    listed = set(read_allow(pane)) if pane else set()
    registry = load_registry()
    if not isinstance(registry, dict):
        print(f"warning: registry is not an object ({type(registry).__name__}); treating as empty")
        registry = {}
    stages = {}
    skipped = 0
    for slug, record in registry.items():
        if not isinstance(record, dict):
            skipped += 1
            continue
        agents = record.get("agents")
        if not isinstance(agents, dict):
            continue
        for name in agents:
            stages[name] = record.get("stage")
    if skipped:
        print(f"warning: skipped {skipped} non-dict registry record(s)")
    print("\nfamily:")
    for row in sorted(rows, key=lambda item: item.get("name") or ""):
        name = row.get("name") or "-"
        pane_id = row.get("pane_id") or "-"
        mark = "*" if pane_id in listed else " "
        print(f" {mark} {name:<28} {str(row.get('agent_status')):<8} "
              f"{pane_id:<8} {stages.get(name) or '-'}")
    if not rows:
        print("  (none in this workspace)")
    if others:
        print(f"\nelsewhere ({len(others)} agent(s) in other workspaces):")
        for row in sorted(others, key=lambda item: item.get("name") or ""):
            print(f"   {(row.get('name') or '-'):<28} {str(row.get('agent_status')):<8} "
                  f"{(row.get('pane_id') or '-'):<8} {row.get('workspace_id')}")
        print("  sweep them with: orq prune")
    dead = listed - {row["pane_id"] for row in rows if row.get("pane_id")}
    if dead:
        print(f"\nstale watch entries: {len(dead)} (orq retire <slug>, or they are ignored)")
    print(f"\nregistry: {len(registry)} record(s) in {STATE}")
    return 0


def _shell_block_span(text: str) -> str | None:
    """The `## Shell...` heading span to the next heading, trailing newlines
    stripped (normalisation for the doctor hash check)."""
    match = re.search(r"^## Shell.*$", text, re.MULTILINE)
    if not match:
        return None
    nxt = re.search(r"^## ", text[match.end():], re.MULTILINE)
    end = match.end() + nxt.start() if nxt else len(text)
    return text[match.start():end].rstrip("\n")


def _shell_block_state(root: Path) -> tuple[dict[str, str], list[str]]:
    """(sha256 per profile, divergent/missing profile names) over the six
    agent profiles in root; missing/unreadable/no-shell-block counts bad."""
    roles = (*ROLES, "angel")
    hashes: dict[str, str] = {}
    for role in roles:
        try:
            span = _shell_block_span((root / f"{role}.md").read_text())
        except OSError:
            span = None
        if span is not None:
            hashes[role] = hashlib.sha256(span.encode()).hexdigest()
    if not hashes:
        return hashes, list(roles)
    ref = next(hashes[role] for role in roles if role in hashes)
    bad = [role for role in roles if hashes.get(role) != ref]
    return hashes, bad


def cmd_doctor(_args) -> int:
    checks: list[tuple[bool, str]] = []
    warnings: list[str] = []

    def check(ok: bool, label: str) -> None:
        checks.append((ok, label))
        print(f"{'OK  ' if ok else 'FAIL'} {label}")

    def warn(ok: bool, label: str) -> None:
        if ok:
            print(f"OK   {label}")
        else:
            warnings.append(label)
            print(f"WARN {label}")

    pane = self_pane()
    ws = self_ws()
    check(os.environ.get("HERDR_ENV") == "1", f"HERDR_ENV=1 (got {os.environ.get('HERDR_ENV') or 'unset'})")
    check(bool(pane), f"HERDR_PANE_ID set (got {pane or 'unset'})")
    check(bool(shutil.which("herdr")), "herdr on PATH")
    found = shutil.which("orq")
    check(found is not None, "orq on PATH (ln -s this file into ~/.local/bin)")
    if found:
        warn(Path(found).resolve() == Path(__file__).resolve(), f"orq resolves here ({found})")
    check(SOCKET_PATH.exists(), f"socket {SOCKET_PATH}")
    check(sys.version_info >= (3, 9), f"python {sys.version.split()[0]}")
    rtk = shutil.which("rtk")
    check(rtk is not None, f"rtk on PATH ({rtk or 'missing'})")
    plugin = Path.home() / ".config/opencode/plugins" / "rtk.ts"
    check(plugin.exists(), f"rtk OpenCode plugin ({plugin})")
    DOCTOR_ROLES = (*ROLES, "angel")
    missing_rtk = []
    for role in DOCTOR_ROLES:
        try:
            text = (AGENTS / f"{role}.md").read_text()
        except OSError as error:
            check(False, f"{role}.md profile read ({error})")
            continue
        if "rtk " not in text:
            missing_rtk.append(role)
    warn(not missing_rtk, f"role profiles without an rtk rule: {', '.join(missing_rtk) or 'none'}")

    models: dict[str, str] = {}
    for role in DOCTOR_ROLES:
        link = Path.home() / ".config/opencode/agents" / f"{role}.md"
        target = link.resolve() if link.exists() else None
        check(
            target == (AGENTS / f"{role}.md").resolve(),
            f"agent profile {role}.md -> {AGENTS / f'{role}.md'}",
        )
        try:
            model = role_model(role)
            models[role] = model
            print(f"model {role}: {model}")
        except OrqError as error:
            check(False, f"{role}.md model line ({error})")
    warn(len(set(models.values())) <= 1, "all role models identical" if len(set(models.values())) <= 1 else "role models differ: " + ", ".join(f"{r}={models[r]}" for r in DOCTOR_ROLES if r in models))
    _shell_hashes, _shell_bad = _shell_block_state(AGENTS)
    warn(not _shell_bad, "shell-block sha256 identical across six profiles"
         + (f": {', '.join(_shell_bad)} divergent/missing" if _shell_bad
            else f" ({next(iter(_shell_hashes.values()))[:8]})"))

    try:
        registry = load_registry()
        check(True, f"registry parses ({len(registry)} records)")
        live = {row["name"] for row in agent_rows(ws or None)}
        lingering = [
            slug for slug, record in registry.items()
            if record.get("stage") in ("planning", "working", "review")
            and not any(name in live for name in (record.get("agents") or {}))
        ]
        warn(not lingering, f"live records with no live agent: {', '.join(lingering) or 'none'}")
    except (OrqError, subprocess.SubprocessError) as error:
        check(False, f"registry: {error}")

    if pane:
        pid = read_pid(pane)
        dead_line = watcher_dead(pane)
        if dead_line:
            watcher_ok, watcher_label = False, dead_line
        else:
            watcher_ok = bool(pid and pid_alive(pid))
            watcher_label = f"watcher pid for {pane} ({pid or 'none'}) -> orq watch --restart"
        try:
            caller = caller_role()
        except (OrqError, subprocess.SubprocessError) as error:
            warn(False, f"caller role lookup ({error})")
            caller = None
        # None/unnamed counts as check-required (detached/angel pane): FAIL
        # like angel/foreman; a leaf caller only WARNs on a missing watcher.
        if caller is None or caller in ("angel", "foreman"):
            check(watcher_ok, watcher_label)
        else:
            warn(watcher_ok, watcher_label)
        allow = read_allow(pane)
        try:
            live_panes = {row["pane_id"] for row in agent_rows()}
        except (OrqError, subprocess.SubprocessError) as error:
            warn(False, f"watch list live panes ({error})")
        else:
            dead = [item for item in allow if item not in live_panes]
            warn(not dead, f"watch list has {len(dead)} dead pane(s) (harmless, pruned by retire)")
        try:
            subscribed = any(f"[{pane}] subscribed to" in line for line in _tail_lines(LOG, 200))
        except OSError:
            subscribed = False
        warn(subscribed, f"watcher log has a subscription for {pane} ({LOG})")
    check(os.access(TMP, os.W_OK), f"{TMP} writable")

    failures = [label for ok, label in checks if not ok]
    print(f"\n{len(checks) - len(failures)}/{len(checks)} ok, {len(warnings)} warning(s)")
    return 1 if failures else 0


def shutil_which(name: str) -> str | None:
    return shutil.which(name)


# --- selftest ---------------------------------------------------------------


def selftest() -> int:
    """The rules, proved without a socket or a model turn.

    These are the contract: coalescing, the foreman hold, a stale report, the
    quiet net, the `-2` slice suffix, snapshot reconciliation, and one announce
    per report. Port them before changing the daemon.
    """
    OUT.mkdir(parents=True, exist_ok=True)
    for name in ("foreman-solo", "foreman-stall", "foreman-report", "foreman-stale",
                 "foreman-quiet", "foreman-busy", "foreman-sliced", "foreman-report2",
                 "worker-solo", "worker-a", "worker-b", "worker-c", "worker-d",
                 "worker-lean-shipped", "worker-lean-long", "worker-lean-gone",
                 "worker-lean-missing", "worker-lean-blocked",
                 "worker-lean-batch-a", "worker-lean-batch-b", "worker-lean-batch-c"):
        try:
            (OUT / f"{name}.md").unlink()
        except OSError:
            pass

    # The auto-retire guard: age is the session's last touch, not the pane's birth.
    aged = {"s": {"updated": (time.time() - 2 * 3600) * 1000},
            "t": {"updated": time.time() * 1000}}
    assert idle_hours([{"agent_session": {"value": "s"}}], aged) > 1.9
    assert idle_hours([{"agent_session": {"value": "t"}}], aged) < 0.1
    assert idle_hours([{}], {}) == float("inf")

    pane = os.environ.get("HERDR_PANE_ID") or "w9:p1"
    globals()["LOG"] = TMP / "herdr-watch.selftest.log"  # keep fake events out of the real log
    watcher = Watcher(pane, "", allow=[])
    watcher.state_path = TMP / "herdr-watch-state.selftest.json"
    watcher.state_path.unlink(missing_ok=True)
    watcher.coalesce = 0.3
    watcher.hold_max = 0.3  # fixture scale: legacy coalesce timings (P2-1 tests set their own)
    watcher.inbox_path = TMP / "wake-inbox.selftest.md"
    sent: list[str] = []
    watcher.deliver = lambda message: sent.append(message)
    seqs: dict[str, int] = {}

    def read_seq(name: str) -> int | None:
        return seqs.get(name)

    watcher.read_seq = read_seq
    watcher.refresh = lambda: None
    # A retired family's settle is not news: the session can outlive its pane.
    assert watcher.retired_family("worker-zz", {"zz": {"stage": "abandoned"}})
    assert watcher.retired_family("worker-zz", {"zz": {"stage": "retired"}})
    assert not watcher.retired_family("worker-zz", {"zz": {"stage": "working"}})
    # `shipped` is the family ending by itself: its settle must be delivered.
    assert not watcher.retired_family("worker-zz", {"zz": {"stage": "shipped"}})
    assert not watcher.retired_family("worker-zz", {})
    # A numbered family attempt is its own record: the retired parent must not
    # swallow its settles (reviewer-stablepairs-2, 2026-12-05T12:13Z).
    assert not watcher.retired_family(
        "reviewer-zz-2", {"zz": {"stage": "retired"}, "zz-2": {"stage": "working"}})
    assert watcher.retired_family(
        "reviewer-zz-2", {"zz-2": {"stage": "retired"}})
    assert watcher.retired_family(
        "worker-zz-2", {"zz": {"stage": "retired"}})
    assert watcher.shipped_family(
        "foreman-zz-2", {"zz": {"stage": "retired"}, "zz-2": {"stage": "shipped"}})
    assert not watcher.shipped_family(
        "foreman-zz-2", {"zz": {"stage": "shipped"}, "zz-2": {"stage": "working"}})
    family: dict[str, str] = {}
    watcher.live_family = lambda slug: [
        {"name": name, "status": status} for name, status in family.items()
        if child_re(slug).match(name)
    ]

    def seed(pane_id: str, name: str, status: str) -> None:
        watcher.panes[pane_id] = {"name": name, "status": status, "named": True}
        # Seeded panes are explicitly allowed: empty allow now admits nobody.
        if pane_id not in watcher.allow:
            watcher.allow.append(pane_id)

    def wait(seconds: float) -> None:
        time.sleep(seconds)
        watcher.run_timers()

    failures = 0

    def check(label: str, ok: bool, detail: str = "") -> None:
        nonlocal failures
        print(f"{'PASS' if ok else 'FAIL'} {label}{f' - {detail}' if detail else ''}")
        if not ok:
            failures += 1

    # 1. single chain: nobody else working -> one prompt, immediately.
    seed("w9:p2", "worker-solo", "working")
    watcher.ingest("w9:p2", "idle")
    check("single settle sends at once", len(sent) == 1, f"{len(sent)} prompt(s)")

    # 2. two children: the first settle is held, both ship as one message.
    seed("w9:p3", "worker-a", "working")
    seed("w9:p4", "worker-b", "working")
    watcher.ingest("w9:p3", "done")
    check("busy sibling buffers instead of sending", len(sent) == 1, f"{len(sent)} prompt(s) so far")
    watcher.ingest("w9:p4", "idle")
    wait(watcher.coalesce + 0.4)
    check("both settles ship as one", len(sent) == 2, f"{len(sent)} prompt(s) total")
    check("batch names both children",
          "worker-a" in (sent[1] if len(sent) > 1 else "") and "worker-b" in (sent[1] if len(sent) > 1 else ""),
          (sent[1] if len(sent) > 1 else "").split("\n")[0])

    # 3. a child that starts again drops its held settle.
    seed("w9:p5", "worker-c", "working")
    seed("w9:p6", "worker-d", "working")
    watcher.ingest("w9:p5", "done")
    watcher.ingest("w9:p5", "working")
    wait(watcher.coalesce + 0.4)
    check("re-entry cancels the stale settle", len(sent) == 2, f"{len(sent)} prompt(s) total")

    # 4. a block never waits behind the window.
    before = len(sent)
    started = time.monotonic()
    watcher.ingest("w9:p6", "blocked")
    elapsed_ms = (time.monotonic() - started) * 1000
    check("block flushes immediately", len(sent) == before + 1 and elapsed_ms < 500,
          f"{elapsed_ms:.0f}ms, {len(sent) - before} prompt(s)")

    # 5. an event for a pane outside the family (unknown/unnamed) is not a wake.
    quiet = len(sent)
    watcher.ingest("w9:p99", "done")
    check("outside-family pane stays quiet", len(sent) == quiet, f"{len(sent) - quiet} prompt(s)")

    # reset the fake family to quiet: check 3 deliberately left a child mid-flight.
    watcher.ingest("w9:p5", "done")
    watcher.ingest("w9:p6", "idle")
    wait(watcher.coalesce + 0.4)

    # 6. a foreman's between-steps settle is not news.
    held = len(sent)
    seed("w9:p7", "foreman-idle", "working")
    watcher.ingest("w9:p7", "idle")
    check("foreman idle without a report stays quiet", len(sent) == held, f"{len(sent) - held} prompt(s)")

    # 7. a report written during this turn is exactly the wake we want.
    seed("w9:pB", "foreman-report", "working")
    watcher.ingest("w9:pB", "working")
    (OUT / "foreman-report.md").write_text("# foreman-report\n\nfinished\n")
    watcher.ingest("w9:pB", "idle")
    check("foreman with a report wakes", len(sent) == held + 1, f"{len(sent) - held - 1} prompt(s)")
    (OUT / "foreman-report.md").unlink(missing_ok=True)

    # 8. a report left over from the previous task is stale, not this task's result.
    stale = len(sent)
    seed("w9:pC", "foreman-stale", "working")
    (OUT / "foreman-stale.md").write_text("# foreman-stale\n\nold task\n")
    watcher.ingest("w9:pC", "working")
    watcher.ingest("w9:pC", "done")
    check("a stale report is not this task's result", len(sent) == stale, f"{len(sent) - stale} prompt(s)")
    (OUT / "foreman-stale.md").unlink(missing_ok=True)

    # 9. ...and a stale report does not silence the net either.
    watcher.quiet_ms = 0.25
    seed("w9:pD", "foreman-quiet", "working")
    (OUT / "foreman-quiet.md").write_text("# foreman-quiet\n\nold task\n")
    watcher.ingest("w9:pD", "working")
    watcher.ingest("w9:pD", "done")
    before_quiet = len(sent)
    wait(0.8)
    check("a stale report does not silence the net",
          len(sent) == before_quiet + 1 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_quiet} prompt(s)")
    wait(0.4)
    check("the quiet wake fires its second at +QUIET and no third",
          len(sent) == before_quiet + 2 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_quiet} prompt(s)")
    wait(0.4)
    check("no third quiet wake this episode", len(sent) == before_quiet + 2, f"{len(sent) - before_quiet} prompt(s)")
    (OUT / "foreman-quiet.md").unlink(missing_ok=True)

    # 10. a foreman whose own worker is still running is between steps, not dead.
    seed("w9:pE", "foreman-busy", "working")
    family["worker-busy"] = "working"
    watcher.ingest("w9:pE", "done")
    between = len(sent)
    wait(0.9)
    check("a working child keeps the foreman quiet", len(sent) == between, f"{len(sent) - between} prompt(s)")
    watcher.clear_stall("foreman-busy")
    family["worker-busy"] = "idle"

    # 11. a sliced child, in the foreman's pane list and never subscribed here,
    #     still counts as work: `-2` must not read as a dead chain.
    watcher.quiet_ms = 2.0
    seed("w9:pG", "foreman-sliced", "working")
    family["worker-sliced-2"] = "working"
    watcher.ingest("w9:pG", "done")
    sliced = len(sent)
    wait(0.9)
    check("an unsubscribed -2 child keeps the foreman quiet",
          len(sent) == sliced, f"{len(sent) - sliced} prompt(s)")

    # 12. ...and once it finishes the chain really is dead, so the net fires.
    watcher.quiet_ms = 0.25
    watcher.ingest("w9:pG", "working")
    family["worker-sliced-2"] = "idle"
    watcher.ingest("w9:pG", "done")
    before_dead = len(sent)
    wait(0.8)
    check("a finished -2 child lets the quiet wake fire",
          len(sent) == before_dead + 1 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_dead} prompt(s)")
    wait(0.4)
    check("a finished -2 child lets the second quiet wake fire once",
          len(sent) == before_dead + 2 and "quiet" in (sent[-1] if sent else ""),
          f"{len(sent) - before_dead} prompt(s)")
    wait(0.4)
    check("no third quiet wake for the finished -2 child",
          len(sent) == before_dead + 2, f"{len(sent) - before_dead} prompt(s)")

    # 13. a transition that never arrived as an event is caught by the tick.
    seed("w9:pR", "worker-rec", "working")
    real_refresh = watcher.refresh

    def missed_event() -> None:
        watcher.panes["w9:pR"] = {"name": "worker-rec", "status": "idle", "named": True}

    watcher.refresh = missed_event
    before_rec = len(sent)
    watcher.reconcile()
    watcher.refresh = real_refresh
    check("reconciliation wakes on a missed settle", len(sent) == before_rec + 1,
          f"{len(sent) - before_rec} prompt(s)")

    # 14. a report is announced once, not on every later step.
    seed("w9:pS", "foreman-report2", "working")
    watcher.ingest("w9:pS", "working")
    (OUT / "foreman-report2.md").write_text("# foreman-report2\n\nfinished\n")
    watcher.ingest("w9:pS", "idle")
    first = len(sent)
    watcher.quiet_ms = 60.0
    watcher.ingest("w9:pS", "working")
    watcher.ingest("w9:pS", "idle")
    wait(0.3)
    check("an announced report is not announced twice", len(sent) == first, f"{len(sent) - first} prompt(s)")
    (OUT / "foreman-report2.md").unlink(missing_ok=True)

    # 14b. P1-F2: BATCH_CAP is 1800 chars; a settle dropped by the cap is not
    # announced, so a later compose can still deliver it.
    cap_names = [f"worker-cap{i:02d}" for i in range(10)]
    for cap_name in cap_names:
        (OUT / f"{cap_name}.md").write_text(f"{cap_name} " + "x" * 200 + "\n\nbody\n")
    cap_items = [{"name": cap_name, "status": "done"} for cap_name in cap_names]
    cap_msg, cap_announced = watcher.compose_batch(cap_items)
    cap_included = [n for n in cap_names if f"[herdr event] {n} " in cap_msg]
    cap_dropped = [n for n in cap_names if n not in cap_included]
    cap_chars = len(cap_msg)
    cap_retry_msg, cap_retry_announced = (
        watcher.compose_batch([{"name": cap_dropped[0], "status": "done"}])
        if cap_dropped else ("", []))
    cap_mtime = watcher.report_head(cap_dropped[0])["mtime"] if cap_dropped else None
    check("cap-dropped settle not in announced; BATCH_CAP chars not count",
          bool(cap_dropped) and len(cap_included) > 3 and cap_chars > 1200
          and cap_chars <= BATCH_CAP
          and [n for n, _ in cap_announced] == cap_included
          and all(n not in dict(cap_announced) for n in cap_dropped)
          and cap_retry_announced == [(cap_dropped[0], cap_mtime)]
          and f"[herdr event] {cap_dropped[0]} " in cap_retry_msg,
          f"included={len(cap_included)} dropped={cap_dropped} chars={cap_chars} "
          f"announced={[n for n, _ in cap_announced]} retry_announced={cap_retry_announced}")
    for cap_name in cap_names:
        (OUT / f"{cap_name}.md").unlink(missing_ok=True)

    # 14c. lean wake blocks: structured fields from a bounded report head,
    # never a first-20-lines body dump or pane tail.
    lean_names = ["worker-lean-shipped", "worker-lean-long", "worker-lean-gone",
                  "worker-lean-missing", "worker-lean-blocked",
                  "worker-lean-batch-a", "worker-lean-batch-b", "worker-lean-batch-c"]
    lean_hash = "0123456789abcdef0123456789abcdef01234567"
    (OUT / "worker-lean-shipped.md").write_text(
        "status: shipped\n"
        "# Ship report\n"
        "| a | b |\n"
        "Shipped the lean wake renderer.\n"
        f"HEAD: {lean_hash}\n"
        "worktree: /tmp/opencode/leanwake-fixture\n"
        "SECRET_BODY_MARKER beyond the head\n")
    lean_shipped_msg, lean_shipped_announced = watcher.compose_wake("worker-lean-shipped", "done")
    check("lean shipped wake renders status+summary+head+worktree",
          lean_shipped_msg.startswith(
              f"[herdr event] worker-lean-shipped done - report {OUT / 'worker-lean-shipped.md'} (")
          and "status: shipped" in lean_shipped_msg
          and "summary: Shipped the lean wake renderer." in lean_shipped_msg
          and f"head: {lean_hash}" in lean_shipped_msg
          and "worktree: /tmp/opencode/leanwake-fixture" in lean_shipped_msg
          and lean_shipped_announced == [("worker-lean-shipped",
                                          watcher.report_head("worker-lean-shipped")["mtime"])],
          lean_shipped_msg.split("\n")[0])
    check("lean wake leaks no table/heading/body dump",
          "| a | b |" not in lean_shipped_msg and "# Ship report" not in lean_shipped_msg
          and "SECRET_BODY_MARKER" not in lean_shipped_msg
          and "first 20 lines" not in lean_shipped_msg and "pane tail" not in lean_shipped_msg)
    (OUT / "worker-lean-falsehead.md").write_text(
        "status: done\n"
        "Headline: cafe1234 is not a hash.\n"
        "committed cafe123 for review.\n"
        "HEAD: xyz1234567 is not a hash.\n")
    lean_false_msg, _ = watcher.compose_wake("worker-lean-falsehead", "done")
    (OUT / "worker-lean-falsehead.md").unlink(missing_ok=True)
    (OUT / "worker-lean-commithead.md").write_text(
        "status: done\n"
        f"commit {lean_hash}\n")
    lean_commit_msg, _ = watcher.compose_wake("worker-lean-commithead", "done")
    (OUT / "worker-lean-commithead.md").unlink(missing_ok=True)
    check("head regex rejects headline/committed/xyz tokens, accepts HEAD/commit hashes",
          not any(line.startswith("head: ") for line in lean_false_msg.split("\n"))
          and f"head: {lean_hash}" in lean_shipped_msg
          and f"head: {lean_hash}" in lean_commit_msg,
          repr(lean_false_msg))
    (OUT / "worker-lean-long.md").write_text("status: done\n" + "y" * 300 + "\n")
    lean_long_msg, _ = watcher.compose_wake("worker-lean-long", "done")
    lean_summary_line = next(
        (line for line in lean_long_msg.split("\n") if line.startswith("summary: ")), "")
    check("lean long summary truncated at 240 with ellipsis",
          lean_summary_line == "summary: " + "y" * 237 + "...",
          f"len={len(lean_summary_line) - len('summary: ')}")
    (OUT / "worker-lean-gone.md").write_text("# worker-lean-gone\n\n| a | b |\n")
    lean_gone_msg, lean_gone_announced = watcher.compose_wake("worker-lean-gone", "gone")
    check("lean gone wake uses event-derived status, path-only fields",
          lean_gone_msg.split("\n") == [
              f"[herdr event] worker-lean-gone gone - report {OUT / 'worker-lean-gone.md'} "
              f"({max(1, round(watcher.report_head('worker-lean-gone')['bytes'] / 1024))} KiB)",
              "status: gone"]
          and lean_gone_announced == [("worker-lean-gone",
                                       watcher.report_head("worker-lean-gone")["mtime"])],
          repr(lean_gone_msg))
    (OUT / "worker-lean-missing.md").unlink(missing_ok=True)
    lean_missing_msg, lean_missing_announced = watcher.compose_wake("worker-lean-missing", "gone")
    check("lean missing-report wake renders without crashing, no invented fields",
          lean_missing_msg.split("\n") == [
              f"[herdr event] worker-lean-missing gone - report {OUT / 'worker-lean-missing.md'}",
              "status: gone"]
          and not lean_missing_announced, repr(lean_missing_msg))
    (OUT / "worker-lean-blocked.md").write_text(
        "status: blocked - waiting on the user\n"
        "Stopped at the credential step.\n"
        "blocker: API key not present in env\n")
    seed("w9:pLeanBlocked", "worker-lean-blocked", "working")
    lean_before = len(sent)
    lean_started = time.monotonic()
    watcher.ingest("w9:pLeanBlocked", "blocked")
    lean_blocked_msg = sent[-1] if len(sent) > lean_before else ""
    check("lean blocked wake renders blocker and stays immediate",
          len(sent) == lean_before + 1 and (time.monotonic() - lean_started) * 1000 < 500
          and "blocker: API key not present in env" in lean_blocked_msg
          and "status: blocked - waiting on the user" in lean_blocked_msg,
          f"{(time.monotonic() - lean_started) * 1000:.0f}ms")
    for lean_name in lean_names[5:]:
        (OUT / f"{lean_name}.md").write_text("status: done\nBatch item rendered lean.\n")
    lean_batch_msg, lean_batch_announced = watcher.compose_batch(
        [{"name": lean_name, "status": "done"} for lean_name in lean_names[5:]])
    check("lean batch of 3 renders 3 blocks under BATCH_CAP, announced intact",
          lean_batch_msg.count("[herdr event]") == 3 and len(lean_batch_msg) <= BATCH_CAP
          and lean_batch_msg.count("summary: Batch item rendered lean.") == 3
          and sorted(n for n, _ in lean_batch_announced) == lean_names[5:],
          f"blocks={lean_batch_msg.count('[herdr event]')} len={len(lean_batch_msg)}")
    for lean_name in lean_names:
        (OUT / f"{lean_name}.md").unlink(missing_ok=True)

    # 15. a wake that cannot be delivered is kept, not dropped.
    watcher.inbox_path.unlink(missing_ok=True)
    watcher.deliver = watcher._deliver
    real_run = globals()["run"]

    def broken_run(*_args, **_kwargs):
        return subprocess.CompletedProcess(args=["herdr"], returncode=1, stdout="", stderr="agent_blocked")

    globals()["run"] = broken_run
    watcher.pending = {"worker-a": {"name": "worker-a", "status": "done",
                                     "enq_wall": time.time(), "fire_wall": time.time(), "seq": None}}
    watcher.flush()
    globals()["run"] = real_run
    kept = watcher.inbox_path.exists() and "worker-a" in watcher.inbox_path.read_text()
    check("an undelivered wake lands in the inbox", kept, str(watcher.inbox_path))
    check("an undelivered wake stays queued for retry", len(watcher.outbox) == 1,
          f"{len(watcher.outbox)} queued")
    # 16. ...and it is actually re-sent once the pane can take a prompt, then
    # forgotten. This is the scout-exec-clmm hole: blocked pane, prompt
    # refused, wake in the inbox, silence forever.
    watcher.deliver = lambda message: sent.append(message)
    if watcher.outbox:
        watcher.outbox[0]["next"] = 0.0
    before_retry = len(sent)
    watcher.run_timers()
    check("a queued wake is delivered on retry",
          len(sent) == before_retry + 1 and "worker-a" in sent[-1],
          f"{len(sent) - before_retry} prompt(s)")
    check("a delivered retry leaves the outbox and the inbox",
          not watcher.outbox
          and not (watcher.inbox_path.exists() and "worker-a" in watcher.inbox_path.read_text()))
    watcher.inbox_path.unlink(missing_ok=True)

    # 17. a pane blocked before this watcher first ran is still announced:
    # no baseline, no transition, nothing to reconcile against.
    watcher.deliver = lambda message: sent.append(message)

    def refresh_preblocked() -> None:
        watcher.panes = {"w9:pZ": {"name": "foreman-preblocked", "status": "blocked",
                                   "named": True}}

    watcher.refresh = refresh_preblocked
    watcher.panes = {}
    before_pre = len(sent)
    watcher._announce_preexisting_blocked()
    check("a pre-existing block is announced at startup",
          len(sent) == before_pre + 1 and "foreman-preblocked" in sent[-1]
          and "blocked" in sent[-1], f"{len(sent) - before_pre} prompt(s)")
    watcher._announce_preexisting_blocked()
    check("a block already in the baseline is not re-announced",
          len(sent) == before_pre + 1, f"{len(sent) - before_pre} prompt(s)")

    # 17. own-pane absence is not death on the old 6-tick rule; only a grace
    # of healthy snapshots with no sign of the pane stops the watcher. The
    # own pane is absent from the allow-filtered set by construction (spawn
    # appends children, never self), so the old rule fired on healthy
    # watchers: foreman-stablepairs, 2026-12-05, scout settle missed.
    real_refresh2 = watcher.refresh
    watcher.refresh = lambda: None
    watcher.subscribed = watcher.watched_ids()
    watcher.own_seen_at = now()
    watcher.pane_missing_grace = 600.0
    for _ in range(10):
        watcher.tick()
    check("own pane absent under the grace keeps the watcher alive", not watcher.stop)
    watcher.own_seen_at = now() - watcher.pane_missing_grace - 1
    watcher.tick()
    check("own pane absent past the grace stops the watcher", watcher.stop)
    watcher.stop = False
    watcher.own_seen_at = now()
    watcher.refresh = real_refresh2

    # 18. a restart reconciles a settle that landed while down instead of
    # re-baselining it away: the persisted working status is the edge.
    watcher.state_path.unlink(missing_ok=True)
    seed("w9:pZ", "worker-restart", "working")
    watcher._save_state()
    restarted = Watcher(pane, "", allow=[])
    restarted.state_path = watcher.state_path
    restarted._load_state()
    restarted.coalesce = 0.3
    restarted.hold_max = 0.3
    restarted.inbox_path = TMP / "wake-inbox.selftest.md"
    sent2: list[str] = []
    restarted.deliver = lambda message: sent2.append(message)

    def landed() -> None:
        restarted.allow = ["w9:pZ"]  # explicitly allowed, not empty=all
        restarted.panes = {"w9:pZ": {"name": "worker-restart", "status": "idle", "named": True}}

    restarted.refresh = landed
    restarted.reconcile()
    check("restart announces a settle that landed while down",
          len(sent2) == 1 and "worker-restart" in sent2[0],
          f"{len(sent2)} prompt(s)")
    restarted.state_path.unlink(missing_ok=True)

    # 19. the loop survives tick failures: 2 injected failures do not kill it,
    # a success resets the consecutive-failure count, and 5 in a row write the
    # .dead marker and exit 3 instead of dying silently.
    loopy = Watcher("w9:loop", "", allow=[])
    loopy.state_path = TMP / "herdr-watch-state.selftest-loop.json"
    loopy.state_path.unlink(missing_ok=True)
    loopy.inbox_path = TMP / "wake-inbox.selftest-loop.md"
    loopy.inbox_path.unlink(missing_ok=True)
    loopy.refresh = lambda: None
    loopy.deliver = lambda message: True
    sleeps: list[float] = []
    loopy._sleep = lambda seconds: sleeps.append(seconds)
    seen_fails: list[int] = []
    calls = {"count": 0}

    def flaky() -> None:
        calls["count"] += 1
        seen_fails.append(loopy.fails)
        if calls["count"] <= 2:
            raise RuntimeError("injected tick failure")
        loopy.stop = True

    loopy.tick = flaky
    rc = loopy.loop()
    check("watcher loop survives 2 injected tick failures", rc == 0 and seen_fails == [0, 1, 2],
          f"rc={rc} seen={seen_fails} sleeps={sleeps}")
    check("watcher loop fails reset on success", loopy.fails == 0, f"fails={loopy.fails}")

    def doomed() -> None:
        raise RuntimeError("injected fatal failure")

    dead_file(loopy.pane).unlink(missing_ok=True)
    loopy.tick = doomed
    loopy.stop = False
    rc = loopy.loop()
    try:
        dead_text = dead_file(loopy.pane).read_text()
    except OSError:
        dead_text = ""
    check("5 consecutive loop failures write .dead and exit 3",
          rc == 3 and "injected fatal failure" in dead_text,
          f"rc={rc} dead={dead_text.strip()!r} sleeps={sleeps}")
    pid_file(loopy.pane).unlink(missing_ok=True)  # the watcher process is gone now
    dead_line = watcher_dead(loopy.pane) or ""
    check("dead marker renders the watcher-dead line for status/doctor",
          dead_line.startswith("watcher dead since ") and "injected fatal failure" in dead_line,
          dead_line)
    dead_file(loopy.pane).unlink(missing_ok=True)
    loopy.state_path.unlink(missing_ok=True)

    # 20. P0-3b: pending/stalls/flush persist as state v2 (wall clock) and a
    # restarted watcher fires restored pending exactly once, only if the child
    # is still settled at the seq stored at enqueue.
    def fake_watcher(label: str, seq_map: dict, snap_panes: dict, fresh: bool = True):
        # Snapshot panes are explicitly allowed: empty allow admits nobody.
        w = Watcher(pane, "", allow=list(snap_panes))
        w.state_path = TMP / f"herdr-watch-state.selftest-{label}.json"
        if fresh:
            w.state_path.unlink(missing_ok=True)
        w.inbox_path = TMP / f"wake-inbox.selftest-{label}.md"
        w.inbox_path.unlink(missing_ok=True)
        w.coalesce = 0.3
        w.hold_max = 0.3  # fixture scale, see main watcher above
        box: list[str] = []
        w.deliver = lambda message: box.append(message)
        w.read_seq = lambda name: seq_map.get(name)

        def snap() -> None:
            w.panes = {pid: dict(entry) for pid, entry in snap_panes.items()}

        w.refresh = snap
        return w, box

    rt_panes = {"w9:pA": {"name": "worker-rt", "status": "idle", "named": True},
                "w9:pB": {"name": "worker-busy2", "status": "working", "named": True}}
    rt_seqs = {"worker-rt": 11, "worker-busy2": 5, "foreman-rt": 7}
    src, _src_sent = fake_watcher("v2rt", rt_seqs, rt_panes)
    src.panes = {pid: dict(entry) for pid, entry in rt_panes.items()}
    src.quiet_ms = 600.0
    src.live_family = lambda slug: [{"name": "worker-rt", "status": "idle"}]
    src.enqueue("worker-rt", "idle")  # buffered behind the working sibling
    src.arm_stall("foreman-rt", round_=1, wakes=1)
    src.report_at_work["worker-rt"] = 123456789
    src._save_state()
    payload = json.loads(src.state_path.read_text())
    rt_entry = payload["pending"][0] if payload.get("pending") else {}
    rt_stall = payload.get("stalls", {}).get("foreman-rt", [])
    check("v2 round-trip (semantic): pending/flush_wall/stalls/family_at_hold/report_at_work",
          payload.get("v") == 2 and isinstance(payload.get("saved_wall"), (int, float))
          and rt_entry.get("name") == "worker-rt" and rt_entry.get("status") == "idle"
          and rt_entry.get("seq") == 11
          and isinstance(rt_entry.get("enq_wall"), (int, float))
          and isinstance(rt_entry.get("fire_wall"), (int, float))
          and abs(rt_entry["fire_wall"] - rt_entry["enq_wall"] - 0.3) < 2
          and isinstance(payload.get("flush_wall"), (int, float))
          and abs(payload["flush_wall"] - rt_entry["fire_wall"]) < 2
          and len(rt_stall) == 4 and rt_stall[1] == 1 and rt_stall[2] == 7 and rt_stall[3] == 1
          and time.time() - 5 < rt_stall[0] < time.time() + 605
          and payload.get("family_at_hold") == {"foreman-rt": {"worker-rt": 11}}
          and payload.get("report_at_work", {}).get("worker-rt") == 123456789,
          f"v={payload.get('v')} pending={payload.get('pending')} stalls={payload.get('stalls')}")

    (OUT / "worker-rt.md").write_text("# worker-rt\n\nrestarted result\n")
    dst, dst_sent = fake_watcher("v2rt", rt_seqs, rt_panes, fresh=False)
    dst._load_state()
    dst.reconcile()
    time.sleep(0.6)
    dst.run_timers()
    dst.run_timers()
    dst2, dst2_sent = fake_watcher("v2rt", rt_seqs, rt_panes, fresh=False)
    dst2._load_state()
    dst2.reconcile()
    dst2.run_timers()
    check("restart fires-once: restored pending delivered exactly once, not duplicated",
          len(dst_sent) == 1 and "worker-rt" in dst_sent[0] and len(dst2_sent) == 0,
          f"first={len(dst_sent)} second={len(dst2_sent)}")
    (OUT / "worker-rt.md").unlink(missing_ok=True)
    src.state_path.unlink(missing_ok=True)

    exp_now = time.time()
    (OUT / "worker-exp.md").write_text("# worker-exp\n\nexpired result\n")
    exp_panes = {"w9:pX": {"name": "worker-exp", "status": "idle", "named": True},
                 "w9:pY": {"name": "worker-busyx", "status": "working", "named": True}}
    expw, exp_sent = fake_watcher("v2exp", {"worker-exp": 21}, exp_panes)
    expw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": exp_now, "panes": exp_panes, "announced": {},
        "pending": [{"name": "worker-exp", "status": "idle", "enq_wall": exp_now - 20,
                     "fire_wall": exp_now - 10, "seq": 21}],
        "flush_wall": exp_now - 10, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    expw._load_state()
    expw.reconcile()
    expw.run_timers()
    expw.run_timers()
    check("expired-once: past fire_wall fires once on first tick",
          len(exp_sent) == 1 and "worker-exp" in exp_sent[0], f"{len(exp_sent)} prompt(s)")
    (OUT / "worker-exp.md").unlink(missing_ok=True)
    expw.state_path.unlink(missing_ok=True)

    drop_now = time.time()
    drop_live = {"w9:pD1": {"name": "worker-drop", "status": "idle", "named": True},
                 "w9:pD2": {"name": "worker-wrk", "status": "working", "named": True},
                 "w9:pD3": {"name": "worker-busy3", "status": "working", "named": True}}
    drop_base = {pid: dict(entry) for pid, entry in drop_live.items()}
    drop_base["w9:pD2"]["status"] = "idle"
    dw, dw_sent = fake_watcher("v2drop", {"worker-drop": 32, "worker-wrk": 41}, drop_live)
    dw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": drop_now, "panes": drop_base, "announced": {},
        "pending": [{"name": "worker-drop", "status": "idle", "enq_wall": drop_now - 5,
                     "fire_wall": drop_now - 1, "seq": 31},
                    {"name": "worker-wrk", "status": "idle", "enq_wall": drop_now - 5,
                     "fire_wall": drop_now - 1, "seq": 41}],
        "flush_wall": drop_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    dw._load_state()
    dw.reconcile()
    dw.run_timers()
    check("working-dropped: seq mismatch / no longer settled at first refresh -> no fire",
          len(dw_sent) == 0 and not dw.pending, f"{len(dw_sent)} prompt(s), pending={list(dw.pending)}")
    dw.state_path.unlink(missing_ok=True)

    # B-2: restored pending whose child is in baseline panes but absent from
    # the present (subset) snapshot defers (kept in _restored_pending, not
    # fired, not dropped) and fires when the child reappears present+settled.
    # Refresh stub mimics _refresh merged/absent bookkeeping for the subset.
    sub_now = time.time()
    sub_base_b2 = {"w9:pSubB1": {"name": "worker-subb2", "status": "idle", "named": True},
                   "w9:pSubB2": {"name": "worker-stayb2", "status": "idle", "named": True}}
    (OUT / "worker-subb2.md").write_text("# worker-subb2\n\nsubset result\n")
    subw_b2, sub_sent_b2 = fake_watcher("v2subb2", {"worker-subb2": 51}, sub_base_b2)
    sub_present = {"now": False}

    def sub_refresh_b2() -> None:
        subw_b2.panes = {pid: dict(entry) for pid, entry in sub_base_b2.items()}
        if sub_present["now"]:
            subw_b2.absent = {}
            subw_b2.last_snapshot_count = 2
        else:
            subw_b2.absent = {"w9:pSubB1": 1}
            subw_b2.last_snapshot_count = 1

    subw_b2.refresh = sub_refresh_b2
    subw_b2.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": sub_now, "panes": sub_base_b2, "announced": {},
        "pending": [{"name": "worker-subb2", "status": "idle", "enq_wall": sub_now - 5,
                     "fire_wall": sub_now - 1, "seq": 51}],
        "flush_wall": sub_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    subw_b2._load_state()
    subw_b2.reconcile()
    subw_b2.run_timers()
    _b2_deferred = bool(subw_b2._restored_pending) and not subw_b2.pending and not sub_sent_b2
    sub_present["now"] = True
    subw_b2.reconcile()
    subw_b2.run_timers()
    subw_b2.run_timers()
    check("restored-pending subset-deferred then fires on reappear (B-2)",
          _b2_deferred and len(sub_sent_b2) == 1 and "worker-subb2" in sub_sent_b2[0]
          and not subw_b2._restored_pending,
          f"deferred={_b2_deferred} sent={len(sub_sent_b2)} restored={bool(subw_b2._restored_pending)}")
    (OUT / "worker-subb2.md").unlink(missing_ok=True)
    subw_b2.state_path.unlink(missing_ok=True)

    # B-6: stored seq present but current seq unknown (read_seq None) defers;
    # fires only on a positive seq match.
    seq_now = time.time()
    seq_panes_b6 = {"w9:pSeqB6": {"name": "worker-seqb6", "status": "idle", "named": True}}
    seq_map_b6: dict = {}
    (OUT / "worker-seqb6.md").write_text("# worker-seqb6\n\nseq result\n")
    seqw_b6, seq_sent_b6 = fake_watcher("v2seqb6", seq_map_b6, seq_panes_b6)
    seqw_b6.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": seq_now, "panes": seq_panes_b6, "announced": {},
        "pending": [{"name": "worker-seqb6", "status": "idle", "enq_wall": seq_now - 5,
                     "fire_wall": seq_now - 1, "seq": 61}],
        "flush_wall": seq_now - 1, "stalls": {}, "family_at_hold": {}, "report_at_work": {}}))
    seqw_b6._load_state()
    seqw_b6.reconcile()
    seqw_b6.run_timers()
    _b6_deferred = bool(seqw_b6._restored_pending) and not seqw_b6.pending and not seq_sent_b6
    seq_map_b6["worker-seqb6"] = 61
    seqw_b6.reconcile()
    seqw_b6.run_timers()
    seqw_b6.run_timers()
    check("restored seq-unknown deferred then fires on known match (B-6)",
          _b6_deferred and len(seq_sent_b6) == 1 and "worker-seqb6" in seq_sent_b6[0]
          and not seqw_b6._restored_pending,
          f"deferred={_b6_deferred} sent={len(seq_sent_b6)} restored={bool(seqw_b6._restored_pending)}")
    (OUT / "worker-seqb6.md").unlink(missing_ok=True)
    seqw_b6.state_path.unlink(missing_ok=True)

    age_now = time.time()
    age_panes = {"w9:pAge": {"name": "worker-age", "status": "idle", "named": True}}
    aw, age_sent = fake_watcher("v2aged", {"worker-age": 1}, age_panes)
    aw.state_path.write_text(json.dumps({
        "v": 2, "saved_wall": age_now - STATE_MAX_AGE_S - 3600, "panes": age_panes,
        "announced": {"worker-age": 123},
        "pending": [{"name": "worker-age", "status": "idle", "enq_wall": age_now - 100,
                     "fire_wall": age_now - 90, "seq": 1}],
        "flush_wall": age_now - 90, "stalls": {"foreman-age": [age_now - 90, 2, 9, 2]},
        "family_at_hold": {"foreman-age": {"worker-age": 1}},
        "report_at_work": {"worker-age": 999}}))
    aw._load_state()
    aw.reconcile()
    aw.run_timers()
    check("aged-ignored: v2 keys older than STATE_MAX_AGE_S dropped, v1 panes/announced load",
          aw.announced == {"worker-age": 123}
          and any(entry["name"] == "worker-age" for entry in aw.panes.values())
          and not aw._restored_pending and not aw.pending and not aw.stalls
          and not aw.family_at_hold and not aw.report_at_work and aw.flush_at is None
          and len(age_sent) == 0, f"announced={aw.announced} sent={len(age_sent)}")
    aw.state_path.unlink(missing_ok=True)

    v1_panes = {"w9:pV1": {"name": "worker-v1", "status": "idle", "named": True}}
    vw, v1_sent = fake_watcher("v1", {}, v1_panes)
    vw.state_path.write_text(json.dumps({"panes": v1_panes, "announced": {"worker-v1": 456}}))
    vw._load_state()
    vw.reconcile()
    vw.run_timers()
    check("v1-empty: state without v2 keys loads as today",
          vw.announced == {"worker-v1": 456}
          and any(entry["name"] == "worker-v1" for entry in vw.panes.values())
          and not vw._restored_pending and not vw.pending and not vw.stalls and len(v1_sent) == 0,
          f"announced={vw.announced} sent={len(v1_sent)}")
    vw.state_path.unlink(missing_ok=True)

    # 20c. P1-F: outbox persists attempts/next_wall/announced; exponential
    # backoff (policy: 5s doubling, 60s cap) and skip-after-5 head policy.
    try:
        log_before = LOG.read_text(errors="replace")
    except OSError:
        log_before = ""
    poison_calls: list[str] = []

    def picky_deliver(message: str) -> bool:
        poison_calls.append(message)
        return "poison" not in message

    pw, _pw_sent = fake_watcher("fpoison", {}, {})
    pw.deliver = picky_deliver
    pw.outbox = [
        {"message": "poison wake worker-poison", "announced": [("worker-poison", 111)],
         "attempts": 0, "next": now()},
        {"message": "good wake worker-good", "announced": [("worker-good", 222)],
         "attempts": 0, "next": now()},
    ]
    pw._save_outbox()
    delays: list[float] = []
    for _ in range(6):
        if not pw.outbox:
            break
        pw.outbox[0]["next"] = 0.0
        attempt_at = now()
        pw.drain_outbox()
        if pw.outbox and "poison" in pw.outbox[0]["message"]:
            delays.append(pw.outbox[0]["next"] - attempt_at)
    poison_tried = poison_calls.count("poison wake worker-poison")
    good_tried = poison_calls.count("good wake worker-good")
    try:
        selftest_log = LOG.read_text(errors="replace")[len(log_before):]
    except OSError:
        selftest_log = ""

    # Reload mid-outbox: a new Watcher over the same state+outbox files keeps
    # entries/attempts/announced, and the already-delivered settle (persisted
    # announced) is not re-announced.
    bsrc, _bsrc_sent = fake_watcher("freload", {}, {})
    bdst, bdst_sent = fake_watcher("freload", {}, {}, fresh=False)
    bsrc.announced = {"worker-done": 999}
    bsrc.outbox = [{"message": "queued wake worker-queued",
                    "announced": [("worker-queued", 555)], "attempts": 2, "next": now() + 10}]
    bsrc._save_outbox()
    bsrc._save_state()
    bdst._load_state()
    bdst._load_outbox()
    reloaded = bdst.outbox[0] if bdst.outbox else {}
    remaining = reloaded.get("next", 0.0) - now() if reloaded else -1
    done_path = OUT / "worker-done.md"
    done_path.write_text("done result\n")
    os.utime(done_path, ns=(999, 999))
    no_duplicate = bdst.fresh_report("worker-done") is None
    done_path.unlink(missing_ok=True)
    if bdst.outbox:
        bdst.outbox[0]["next"] = 0.0
    bdst.drain_outbox()
    bdst.drain_outbox()
    check("announced survives reload (no duplicate); backoff grows, skip-after-N",
          len(delays) == 4
          and all(abs(d - expected) < 1.5 for d, expected in zip(delays, (5.0, 10.0, 20.0, 40.0)))
          and all(later > earlier for earlier, later in zip(delays, delays[1:]))
          and poison_tried == OUTBOX_MAX_ATTEMPTS and good_tried == 1
          and "outbox head skipped after 5 attempts" in selftest_log
          and "poison wake worker-poison" in selftest_log
          and pw.announced.get("worker-good") == 222
          and "worker-poison" not in pw.announced
          and not pw.outbox and not pw.inbox_path.exists()
          and bdst.announced.get("worker-done") == 999 and no_duplicate
          and reloaded.get("message") == "queued wake worker-queued"
          and reloaded.get("announced") == [("worker-queued", 555)]
          and reloaded.get("attempts") == 2 and 5 < remaining <= 10.5
          and bdst_sent == ["queued wake worker-queued"]
          and bdst.announced.get("worker-queued") == 555
          and not bdst.outbox and not bdst.inbox_path.exists(),
          f"delays={delays} poison={poison_tried} good={good_tried} "
          f"pw_announced={pw.announced} reloaded={reloaded} remaining={remaining:.2f} "
          f"bdst_announced={bdst.announced} sent={bdst_sent} no_dup={no_duplicate}")
    pw.state_path.unlink(missing_ok=True)
    pw.inbox_path.unlink(missing_ok=True)
    bdst.state_path.unlink(missing_ok=True)
    bdst.inbox_path.unlink(missing_ok=True)

    # Legacy markdown inbox (pre-structured format) loads as one entry.
    lw, _lw_sent = fake_watcher("flegacy", {}, {})
    lw.inbox_path.write_text("\n---\nlegacy wake worker-legacy\n---\nsecond legacy wake\n")
    lw._load_outbox()
    legacy = lw.outbox[0] if lw.outbox else {}
    check("legacy markdown inbox loads as one entry attempts=0 (whole-content choice)",
          len(lw.outbox) == 1 and legacy.get("attempts") == 0 and legacy.get("announced") == []
          and "legacy wake worker-legacy" in legacy.get("message", "")
          and "second legacy wake" in legacy.get("message", "")
          and legacy.get("next", 1e18) <= now(),
          f"legacy={legacy}")
    lw.inbox_path.unlink(missing_ok=True)

    # 21. P0-4: bounded verify + shipped gate against a real temp git repo and a
    #     selftest STATE file (globals rebound, restored in finally), so this
    #     never touches the live registry even without ORQ_TMP.
    gate_repo = TMP / "selftest-gate-repo"
    gate_state = TMP / "tasks.selftest-gate.json"
    real_state = globals()["STATE"]
    real_refuse = globals()["refuse_leaf"]
    try:
        globals()["STATE"] = gate_state
        globals()["refuse_leaf"] = lambda *_a, **_k: None
        gate_state.unlink(missing_ok=True)
        shutil.rmtree(gate_repo, ignore_errors=True)
        gate_repo.mkdir(parents=True)
        for _args in (["init", "-q"], ["config", "user.email", "selftest@example.invalid"],
                      ["config", "user.name", "selftest"]):
            run(["git", "-C", str(gate_repo), *_args], timeout=30)
        (gate_repo / "f.txt").write_text("x\n")
        run(["git", "-C", str(gate_repo), "add", "f.txt"], timeout=30)
        run(["git", "-C", str(gate_repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], timeout=30)
        gate_head = git_head(gate_repo)
        assert gate_head
        save_registry({"gatefix": {"task": "gate selftest", "stage": "working", "worktree": str(gate_repo),
                                   "acceptance_cmd": "echo partial-out; sleep 30", "verify": {}}})

        def set_field(key, raw):
            cmd_registry_set(argparse.Namespace(slug="gatefix", key=key, value=raw, force=False))

        def try_shipped():
            try:
                set_field("stage", '"shipped"')
                return None
            except OrqError as error:
                return str(error)

        def verify_now(timeout=5):
            return cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout))

        def vrec():
            return load_registry()["gatefix"]["verify"]

        def edit_verify(**updates):
            def mut(data):
                data["gatefix"]["verify"].update(updates)
                data["gatefix"]["stage"] = "working"
            registry_update(mut)

        _t0 = time.monotonic()
        rc = verify_now(timeout=1)
        elapsed = time.monotonic() - _t0
        vlog = (OUT / "gatefix.verify.log").read_text() if (OUT / "gatefix.verify.log").exists() else ""
        check("verify --timeout 1 on sleep kills group, exit 124, partial output, shipped refused",
              rc == 124 and elapsed <= 10 and vrec().get("timed_out") is True and vrec().get("timeout_s") == 1
              and vrec().get("exit") == 124 and "partial-out" in vlog and try_shipped() is not None,
              f"rc={rc} elapsed={elapsed:.1f} verify={vrec()}")
        set_field("acceptance_cmd", json.dumps("true"))
        rc = verify_now()
        check("verify true records head_pre==head==HEAD, not timed_out, clean",
              rc == 0 and vrec()["head_pre"] == gate_head and vrec()["head"] == gate_head
              and vrec()["timed_out"] is False and vrec()["dirty"] is False, f"verify={vrec()}")
        check("shipped allowed clean+same HEAD+cmd match",
              try_shipped() is None and load_registry()["gatefix"]["stage"] == "shipped")
        set_field("stage", '"working"')
        (gate_repo / "dirty.txt").write_text("d\n")
        rc = verify_now()
        check("verify on dirty tree records dirty and shipped refused",
              rc == 0 and vrec()["dirty"] is True and try_shipped() is not None, f"verify={vrec()}")
        (gate_repo / "dirty.txt").unlink()
        rc = verify_now()
        (gate_repo / "dirty.txt").write_text("d\n")  # dirtied after verify, same HEAD
        check("shipped refused when tree dirtied after verify (gate-time recheck)",
              vrec()["dirty"] is False and try_shipped() is not None, f"verify={vrec()}")
        (gate_repo / "dirty.txt").unlink()
        set_field("acceptance_cmd", json.dumps("false"))
        check("shipped refused on acceptance_cmd mismatch after verify", try_shipped() is not None)
        set_field("acceptance_cmd", json.dumps("true"))

        def drop_legacy(data):
            v = data["gatefix"]["verify"]
            for _k in ("cmd", "head_pre", "timed_out", "timeout_s"):
                v.pop(_k, None)
            data["gatefix"]["stage"] = "working"
        registry_update(drop_legacy)
        legacy_reason = try_shipped()
        check("shipped refused for legacy verify with no cmd (re-run message)",
              legacy_reason is not None and "re-run" in legacy_reason, legacy_reason or "")
        verify_now()

        def drop_gate_keys(*keys):
            def _mut(data):
                for _k in keys:
                    data["gatefix"]["verify"].pop(_k, None)
                data["gatefix"]["stage"] = "working"
            registry_update(_mut)

        drop_gate_keys("head_pre", "timed_out")  # cmd/exit/head only: legacy shape
        _r_both = try_shipped()
        edit_verify(timed_out=False)  # head_pre still absent
        _r_nopre = try_shipped()
        edit_verify(head_pre=gate_head)  # both present, equal: ... then drop timed_out alone
        drop_gate_keys("timed_out")
        _r_notout = try_shipped()
        check("legacy-verify-refused: no head_pre and/or no timed_out -> re-run orq verify",
              _r_both is not None and "re-run" in _r_both and _r_nopre is not None
              and "re-run" in _r_nopre and _r_notout is not None and "re-run" in _r_notout,
              f"both={_r_both!r} nopre={_r_nopre!r} notout={_r_notout!r}")
        verify_now()
        edit_verify(head_pre="0" * 40)
        check("shipped refused when head_pre != head", try_shipped() is not None)
        edit_verify(head_pre=gate_head, head="0" * 40)
        check("shipped refused when verify head != current HEAD", try_shipped() is not None)
        verify_now()
        edit_verify(timed_out=True, timeout_s=1)
        check("shipped refused when verify timed_out", try_shipped() is not None)
        verify_now()

        def set_timeout(raw):
            try:
                set_field("acceptance_timeout", raw)
                return None
            except OrqError as error:
                return str(error)
        check("registry set rejects non-int/out-of-range acceptance_timeout",
              all(set_timeout(raw) is not None for raw in ('"600"', "3601", "0", "true", "2.5")))
        check("registry set accepts acceptance_timeout int in range",
              set_timeout("600") is None and load_registry()["gatefix"]["acceptance_timeout"] == 600)
        rc = verify_now(timeout=None)
        check("verify uses record acceptance_timeout when no CLI --timeout",
              rc == 0 and vrec()["timeout_s"] == 600, f"verify={vrec()}")
        code = None
        with contextlib.redirect_stderr(io.StringIO()):
            try:
                main(["verify", "gatefix", "--timeout", "3601"])
            except SystemExit as error:
                code = error.code
        check("verify --timeout invalid exits 2 via argparse (not OrqError 1)", code == 2, f"code={code}")
        check("shipped allowed for already-shipped transition test", try_shipped() is None)
        (gate_repo / "dirty.txt").write_text("d\n")
        check("already-shipped record is not re-gated", try_shipped() is None)
        (gate_repo / "dirty.txt").unlink(missing_ok=True)

        # P2-5: --reuse. Marker lives OUTSIDE gate_repo so appends do not dirty it.
        reuse_marker = TMP / "selftest-reuse-marker.txt"
        reuse_marker.unlink(missing_ok=True)
        set_field("stage", '"working"')
        set_field("acceptance_cmd", json.dumps(f"echo run >> {reuse_marker}"))

        def marker_lines():
            return len(reuse_marker.read_text().splitlines()) if reuse_marker.exists() else 0

        def reuse_now(timeout=5, capture=False):
            if capture:
                _buf = io.StringIO()
                with contextlib.redirect_stdout(_buf):
                    _rc = cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout, reuse=True))
                return _rc, _buf.getvalue()
            return cmd_verify(argparse.Namespace(slug="gatefix", timeout=timeout, reuse=True)), ""

        _rc_run = verify_now()
        _n_after_run = marker_lines()
        _rc_reuse, _out_reuse = reuse_now(capture=True)
        _n_after_reuse = marker_lines()
        (gate_repo / "dirty.txt").write_text("d\n")
        _rc_dirty, _out_dirty = reuse_now(capture=True)
        _n_after_dirty = marker_lines()
        (gate_repo / "dirty.txt").unlink()
        _old_head = vrec().get("head")
        (gate_repo / "head2.txt").write_text("h2\n")
        run(["git", "-C", str(gate_repo), "add", "head2.txt"], timeout=30)
        run(["git", "-C", str(gate_repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "head2"], timeout=30)
        _new_head = git_head(gate_repo)
        _rc_moved, _out_moved = reuse_now(capture=True)
        _n_after_moved = marker_lines()
        _sleep_cmd = f"echo slept >> {reuse_marker}; sleep 30"
        set_field("acceptance_cmd", json.dumps(_sleep_cmd))
        edit_verify(cmd=_sleep_cmd, exit=0, timed_out=False, head=_new_head, head_pre=_new_head)
        _rc_sleep, _out_sleep = reuse_now(timeout=1, capture=True)
        _n_after_sleep = marker_lines()
        check("reuse refused on dirty-now/head-moved; allowed only all-conditions-now",
              _rc_run == 0 and _n_after_run == 1 and _rc_reuse == 0 and _n_after_reuse == 1
              and "reuse" in _out_reuse
              and _rc_dirty == 0 and _n_after_dirty == 2 and "reuse refused:" in _out_dirty and "; running" in _out_dirty
              and _new_head != _old_head and _rc_moved == 0 and _n_after_moved == 3 and "reuse refused:" in _out_moved
              and _rc_sleep == 124 and _n_after_sleep == 4 and "reuse refused:" in _out_sleep,
              f"run={_rc_run}/{_n_after_run} reuse={_rc_reuse}/{_n_after_reuse} dirty={_rc_dirty}/{_n_after_dirty} "
              f"moved={_rc_moved}/{_n_after_moved} sleep={_rc_sleep}/{_n_after_sleep} outs={_out_dirty.strip()!r} {_out_moved.strip()!r} {_out_sleep.strip()!r}")
        reuse_marker.unlink(missing_ok=True)
        set_field("acceptance_cmd", json.dumps("true"))
        verify_now()

        # P2-6 stage enum: warn-on-write only (canonical list at SKILL.md:86-87).
        _stage_warn = io.StringIO()
        with contextlib.redirect_stderr(_stage_warn):
            set_field("stage", json.dumps("dropped_unmeasurable"))
        _stage_after = load_registry()["gatefix"]["stage"]
        _legacy_data = load_registry()
        _legacy_data["gatefix"]["stage"] = "second-pass (coverage)"
        save_registry(_legacy_data)  # legacy on-disk record, bypasses write path
        _legacy_loaded = load_registry()["gatefix"]["stage"]
        _get_buf = io.StringIO()
        with contextlib.redirect_stdout(_get_buf):
            cmd_registry_get(argparse.Namespace(slug="gatefix", key="stage"))
        check("legacy off-enum record still loads; off-enum write warns but succeeds",
              _stage_after == "dropped_unmeasurable" and "warning" in _stage_warn.getvalue()
              and "dropped_unmeasurable" in _stage_warn.getvalue()
              and _legacy_loaded == "second-pass (coverage)"
              and "second-pass" in _get_buf.getvalue(),
              f"warn={_stage_warn.getvalue().strip()!r} after={_stage_after!r} legacy={_legacy_loaded!r}")
        set_field("stage", '"working"')

        # P2-6 acceptance_cmd: empty/missing refused at shipped mutate, loads fine.
        def _empty_acc(data):
            data["gatefix"]["acceptance_cmd"] = ""
            data["gatefix"]["stage"] = "working"
        registry_update(_empty_acc)
        _acc_loaded = load_registry()["gatefix"].get("acceptance_cmd")
        _acc_get_buf = io.StringIO()
        with contextlib.redirect_stdout(_acc_get_buf):
            cmd_registry_get(argparse.Namespace(slug="gatefix", key="acceptance_cmd"))
        _acc_reason = try_shipped()

        def _del_acc(data):
            data["gatefix"].pop("acceptance_cmd", None)
            data["gatefix"]["stage"] = "working"
        registry_update(_del_acc)
        _acc_missing_reason = try_shipped()
        check("empty acceptance_cmd refused at mutate, loads fine",
              _acc_loaded == "" and '""' in _acc_get_buf.getvalue()
              and _acc_reason is not None and "set acceptance_cmd" in _acc_reason and "re-run" in _acc_reason
              and _acc_missing_reason is not None and "set acceptance_cmd" in _acc_missing_reason
              and load_registry()["gatefix"]["stage"] != "shipped",
              f"loaded={_acc_loaded!r} reason={_acc_reason!r} missing_reason={_acc_missing_reason!r}")
        set_field("acceptance_cmd", json.dumps("true"))
        verify_now()
        _suffixed_logs = sorted(OUT.glob("gatefix.verify-*.log"))
        check("verify log pid+ts suffix copy written",
              bool(_suffixed_logs) and f"-{os.getpid()}-" in _suffixed_logs[-1].name
              and (OUT / "gatefix.verify.log").exists(),
              f"suffixed={[p.name for p in _suffixed_logs]}")
    finally:
        globals()["STATE"] = real_state
        globals()["refuse_leaf"] = real_refuse
        gate_state.unlink(missing_ok=True)
        shutil.rmtree(gate_repo, ignore_errors=True)
        (OUT / "gatefix.verify.log").unlink(missing_ok=True)
        for _suffixed_log in OUT.glob("gatefix.verify-*.log"):
            _suffixed_log.unlink(missing_ok=True)

    # 21b. P2-6 lock fallback: writer raises; reader (load_registry, no lock)
    #      proceeds. Stub contention: registry.lock as a directory.
    lock_tmp = TMP / "selftest-lock-tmp"
    _real_tmp_lock = globals()["TMP"]
    _real_state_lock = globals()["STATE"]
    try:
        shutil.rmtree(lock_tmp, ignore_errors=True)
        lock_tmp.mkdir(parents=True)
        (lock_tmp / "registry.lock").mkdir()
        globals()["TMP"] = lock_tmp
        globals()["STATE"] = lock_tmp / "tasks.json"
        save_registry({"lockfix": {"task": "lock selftest", "stage": "planning", "agents": {}}})
        _reader = load_registry()
        _writer_err = None
        try:
            registry_update(lambda data: data.__setitem__("lockfix2", {"stage": "planning"}))
        except OrqError as error:
            _writer_err = str(error)
        check("writer-raise/reader-warn-yield",
              _writer_err is not None and "lock" in _writer_err
              and _reader.get("lockfix", {}).get("stage") == "planning"
              and "lockfix2" not in load_registry(),
              f"writer={_writer_err!r} reader={_reader}")
    finally:
        globals()["TMP"] = _real_tmp_lock
        globals()["STATE"] = _real_state_lock
        shutil.rmtree(lock_tmp, ignore_errors=True)

    def _slug_err(fn):
        try:
            fn()
        except OrqError as error:
            return str(error)
        return None

    _get_slug_err = _slug_err(lambda: cmd_registry_get(argparse.Namespace(slug="BAD SLUG!", key=None)))
    _set_slug_err = _slug_err(lambda: cmd_registry_set(
        argparse.Namespace(slug="BAD SLUG!", key="stage", value='"working"', force=False)))
    check("invalid slug refused get+set",
          _get_slug_err is not None and "invalid slug" in _get_slug_err
          and _set_slug_err is not None and "invalid slug" in _set_slug_err,
          f"get={_get_slug_err!r} set={_set_slug_err!r} (OrqError -> main exit 1)")

    # 21c. P2-6 status: single snapshot + non-dict/missing-key records render.
    _status_real = {name: globals()[name] for name in ("self_pane", "self_ws", "agent_rows", "load_registry")}
    try:
        _status_calls: list = []
        _fake_rows = [
            {"name": "worker-aaa1", "pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle"},
            {"name": "foreman-bbb2", "pane_id": "w2:p2", "workspace_id": "w2", "agent_status": "working"},
            "junk-row",
            {"name": "scout-ccc3"},
        ]

        def _fake_agent_rows(ws_arg=None):
            _status_calls.append(ws_arg)
            return list(_fake_rows)

        globals()["self_pane"] = lambda: ""
        globals()["self_ws"] = lambda: "w1"
        globals()["agent_rows"] = _fake_agent_rows
        globals()["load_registry"] = lambda: {
            "aaa1": {"stage": "working", "agents": {"worker-aaa1": {"role": "worker"}}},
            "bbb2": {"stage": "planning", "agents": {"foreman-bbb2": {"role": "foreman"}}},
            "badstr": "not-a-dict",
            "badnum": 42,
            "missagents": {"stage": "legacy-x"},
            "emptyrec": {},
        }
        _status_buf = io.StringIO()
        with contextlib.redirect_stdout(_status_buf):
            _status_rc = cmd_status(argparse.Namespace())
        _status_out = _status_buf.getvalue()
        check("mixed records render",
              _status_rc == 0 and len(_status_calls) == 1
              and "worker-aaa1" in _status_out and "working" in _status_out
              and "foreman-bbb2" in _status_out and "scout-ccc3" in _status_out
              and "skipped 2 non-dict" in _status_out,
              f"rc={_status_rc} calls={_status_calls} out={_status_out!r}")
    finally:
        globals().update(_status_real)

    # 22. P0-5: spawn ownership matrix (pure) + gate-first stubs. The pure
    #     checks take the caller name as an argument, so no pane lookup is
    #     involved; the stubbed checks rebind globals and restore them.
    def spawn_refusal(caller_name_arg, target_role, target_slug):
        try:
            check_spawn_ownership(caller_name_arg, target_role, target_slug)
        except OrqError as error:
            return str(error)
        return None

    check("spawn ownership: None and angel may spawn any role/family",
          spawn_refusal(None, "foreman", "ordofix") is None
          and spawn_refusal(None, "worker", "otherfam") is None
          and spawn_refusal("angel", "foreman", "ordofix") is None
          and spawn_refusal("angel", "worker", "otherfam") is None)
    check("spawn ownership: foreman same-family allow incl slug-2 slice both ways",
          spawn_refusal("foreman-ordofix", "worker", "ordofix") is None
          and spawn_refusal("foreman-ordofix", "worker", "ordofix-2") is None
          and spawn_refusal("foreman-ordofix-2", "scout", "ordofix") is None
          and spawn_refusal("foreman-ordofix-2", "reviewer", "ordofix-2") is None)
    check("spawn ownership: foreman cross-family refused",
          spawn_refusal("foreman-ordofix", "worker", "otherfam") is not None
          and spawn_refusal("foreman-ordofix-2", "worker", "otherfam-2") is not None)
    check("spawn ownership: foreman spawning foreman refused",
          spawn_refusal("foreman-ordofix", "foreman", "ordofix") is not None)
    check("spawn ownership: leaf caller refused with refuse_leaf wording",
          all(spawn_refusal(f"{leaf}-ordofix", "worker", "ordofix") is not None
              and "is a leaf role and cannot spawn agents" in
              (spawn_refusal(f"{leaf}-ordofix", "worker", "ordofix") or "")
              for leaf in LEAF_ROLES))

    spawn_real_globals = {name: globals()[name] for name in
                          ("caller_name", "caller_role", "self_pane", "agent_rows",
                           "run", "herdr_json", "require_pane", "role_model")}
    try:
        globals()["self_pane"] = lambda: "w9:pOwn"
        globals()["agent_rows"] = lambda *a, **k: [
            {"pane_id": "w9:pOwn", "name": "foreman-ordofix"},
            {"pane_id": "w9:pOther", "name": "worker-otherfam"}]
        check("caller_name returns full foreman-<slug>; caller_role contract unchanged",
              caller_name() == "foreman-ordofix" and caller_role() == "foreman")

        creates: list = []

        def fake_run(cmd, timeout=60, cwd=None):
            creates.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout='{"sessionID": "stub"}', stderr="")

        def fake_herdr(*a, **k):
            creates.append(a)
            return {"result": {}}

        globals()["caller_name"] = lambda: "foreman-ordofix"
        globals()["caller_role"] = lambda: "foreman"
        globals()["agent_rows"] = lambda *a, **k: []
        globals()["run"] = fake_run
        globals()["herdr_json"] = fake_herdr
        globals()["require_pane"] = lambda: "w9:pOwn"
        refused = None
        try:
            cmd_spawn(argparse.Namespace(role="worker", slug="otherfam", dry_run=False, no_scope=None))
        except OrqError as error:
            refused = str(error)
        check("spawn gate-first: cross-family refusal makes zero create calls",
              refused is not None and creates == [], f"refused={refused!r} creates={creates}")

        require_calls: list = []

        def counting_require_pane():
            require_calls.append(1)
            raise OrqError("require_pane called")

        globals()["require_pane"] = counting_require_pane
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True, no_scope=None))
        check("spawn gate-first: dry-run returns before require_pane (pane-less dry-run preserved)",
              rc == 0 and require_calls == [] and "session:" in out.getvalue(),
              f"rc={rc} require_calls={len(require_calls)}")

        role_model_calls: list = []

        def stub_role_model(role):
            role_model_calls.append(role)
            return "stub/role-model"

        globals()["role_model"] = stub_role_model
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True,
                                         no_scope=None, model="test/model-x"))
        override_out = out.getvalue()
        override_calls = list(role_model_calls)
        role_model_calls.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True, no_scope=None))
        check("spawn --model override wins over role file; absent falls back to role_model",
              "--model test/model-x" in override_out and override_calls == []
              and "--model stub/role-model" in out.getvalue() and role_model_calls == ["worker"],
              f"override={override_out!r} override_calls={override_calls} "
              f"fallback={out.getvalue()!r} calls={role_model_calls}")
        empty_refused = None
        try:
            cmd_spawn(argparse.Namespace(role="worker", slug="ordofix", dry_run=True,
                                         no_scope=None, model=""))
        except OrqError as error:
            empty_refused = str(error)
        check('spawn --model "" refused before dry-run return',
              empty_refused is not None and "--model" in empty_refused,
              f"refused={empty_refused!r}")
    finally:
        globals().update(spawn_real_globals)

    # 23. P0-6: idle_candidates scoping (unit) + cmd_prune recheck / failed-close
    #     / manual-scope / sweep-Namespace, all on stubbed globals restored in
    #     finally. TMP/LEGACY are rebound to an empty selftest dir so the prune
    #     pane-list rewrite can never touch a live watch file.
    def prune_row(name, ws, pane_id, sid, status="idle"):
        return {"name": name, "workspace_id": ws, "pane_id": pane_id,
                "agent_status": status, "agent_session": {"value": sid}, "cwd": None}

    _old_ms = (time.time() - 10 * 3600) * 1000
    cand_sessions = {"sid-alpha": {"updated": _old_ms}, "sid-beta": {"updated": _old_ms},
                     "sid-delta": {"updated": time.time() * 1000},
                     "sid-gamma": {"updated": _old_ms}}
    cand_rows = [prune_row("worker-alpha", "ws-a", "w9:pA1", "sid-alpha"),
                 prune_row("worker-beta", "ws-b", "w9:pB1", "sid-beta"),
                 prune_row("worker-delta", "ws-a", "w9:pD1", "sid-delta"),
                 prune_row("worker-gamma", "ws-a", "w9:pG1", "sid-gamma", "working")]
    scoped_orphans, scoped_untouched = idle_candidates(cand_rows, "ws-a", cand_sessions, 2.0)
    global_orphans, _global_untouched = idle_candidates(cand_rows, "", cand_sessions, 2.0)
    check("idle_candidates (new): ws scoped returns only that workspace's idle; '' global",
          set(scoped_orphans) == {"alpha"} and scoped_untouched == ["delta"]
          and set(global_orphans) == {"alpha", "beta"},
          f"scoped={sorted(scoped_orphans)} untouched={scoped_untouched} global={sorted(global_orphans)}")

    prune_real = {name: globals()[name] for name in
                  ("refuse_leaf", "live_session_ids", "session_roots", "list_sessions",
                   "herdr_json", "load_registry", "registry_update", "agent_rows",
                   "self_pane", "self_ws", "run", "delete_session", "TMP", "LEGACY")}
    prune_tmp = TMP / "selftest-prune-tmp"
    prune_state: dict = {}

    def prune_rows(ws=None):
        prune_state["calls"] = prune_state.get("calls", 0) + 1
        rows = prune_state["snapshot"] if prune_state["calls"] <= 2 else prune_state["recheck"]
        return [dict(r) for r in rows if not ws or r.get("workspace_id") == ws]

    def prune_run(cmd, timeout=60, cwd=None):
        prune_state["close"].append(list(cmd))
        return subprocess.CompletedProcess(cmd, prune_state["close_rc"].get(cmd[-1], 0),
                                           stdout="", stderr="")

    def prune_delete(session):
        prune_state["delete"].append(session.get("id"))
        return True

    def prune_snapshot_agents(*_a, **_k):
        rows = prune_state.get("snapshot", []) + prune_state.get("recheck", [])
        return {"result": {"snapshot": {"agents": [{"pane_id": r["pane_id"]} for r in rows]}}}

    def prune_setup(snapshot, recheck, close_rc=None, ws_value="ws-a"):
        prune_state.clear()
        prune_state.update(snapshot=snapshot, recheck=recheck, close_rc=close_rc or {},
                           close=[], delete=[], calls=0, ws=ws_value)
        prune_tmp.mkdir(parents=True, exist_ok=True)
        globals().update({
            "refuse_leaf": lambda *_a, **_k: None,
            "live_session_ids": lambda: set(),
            "session_roots": lambda: [],
            "list_sessions": lambda *_a, **_k: [],
            "herdr_json": prune_snapshot_agents,
            "load_registry": lambda: {},
            "registry_update": lambda _mut: [],
            "agent_rows": prune_rows,
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: prune_state["ws"],
            "run": prune_run,
            "delete_session": prune_delete,
            "TMP": prune_tmp,
            "LEGACY": prune_tmp,
        })

    try:
        prune_setup(
            [prune_row("worker-flipa", "ws-a", "w9:pA", "sid-flipa"),
             prune_row("worker-flipb", "ws-a", "w9:pB", "sid-flipb")],
            [prune_row("worker-flipa", "ws-a", "w9:pA", "sid-flipa", "working"),
             prune_row("worker-flipb", "ws-a", "w9:pB", "sid-flipb", "blocked")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_a = cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                                idle_hours=2.0, all_workspaces=True))
        text_a = out.getvalue()
        check("prune recheck (new): re-fetched working/blocked -> no pane close, logged, no session swept",
              rc_a == 0 and prune_state["close"] == [] and prune_state["delete"] == []
              and "skip close worker-flipa: now working" in text_a
              and "skip close worker-flipb: now blocked" in text_a,
              f"close={prune_state['close']} delete={prune_state['delete']}")

        prune_setup(
            [prune_row("worker-failc", "ws-a", "w9:pC", "sid-failc"),
             prune_row("worker-okc", "ws-a", "w9:pD", "sid-okc")],
            [prune_row("worker-failc", "ws-a", "w9:pC", "sid-failc"),
             prune_row("worker-okc", "ws-a", "w9:pD", "sid-okc")],
            close_rc={"w9:pC": 1, "w9:pD": 0})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_b = cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                                idle_hours=2.0, all_workspaces=True))
        closed_panes = [cmd[-1] for cmd in prune_state["close"]]
        check("prune failed close (new): rc!=0 session not collected/deleted; rc==0 control is",
              rc_b == 0 and closed_panes == ["w9:pC", "w9:pD"]
              and prune_state["delete"] == ["sid-okc"],
              f"closed={closed_panes} deleted={prune_state['delete']}")

        # B-4: retire_plan appended only when >=1 row for the slug closed rc0.
        # registry_update stub runs real apply_plan on a fake registry, which
        # is the downstream consumption of retire_plan (cmd_prune apply_plan).
        _b4_reg_skip = {"flipa": {"stage": "working"}, "flipb": {"stage": "working"}}
        _b4_calls_skip: list = []
        prune_setup(
            [prune_row("worker-flipa", "ws-a", "w9:pA", "sid-flipa"),
             prune_row("worker-flipb", "ws-a", "w9:pB", "sid-flipb")],
            [prune_row("worker-flipa", "ws-a", "w9:pA", "sid-flipa", "working"),
             prune_row("worker-flipb", "ws-a", "w9:pB", "sid-flipb", "blocked")])

        def _b4_update_skip(mut):
            _b4_calls_skip.append(mut)
            return mut(_b4_reg_skip)

        globals()["registry_update"] = _b4_update_skip
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                         idle_hours=2.0, all_workspaces=True))
        _b4_skip_ok = not _b4_calls_skip and all(
            rec["stage"] == "working" for rec in _b4_reg_skip.values())
        _b4_reg = {"failc": {"stage": "working"}, "okc": {"stage": "working"}}
        prune_setup(
            [prune_row("worker-failc", "ws-a", "w9:pC", "sid-failc"),
             prune_row("worker-okc", "ws-a", "w9:pD", "sid-okc")],
            [prune_row("worker-failc", "ws-a", "w9:pC", "sid-failc"),
             prune_row("worker-okc", "ws-a", "w9:pD", "sid-okc")],
            close_rc={"w9:pC": 1, "w9:pD": 0})
        globals()["registry_update"] = lambda mut: mut(_b4_reg)
        with contextlib.redirect_stdout(io.StringIO()):
            cmd_prune(argparse.Namespace(apply=True, close_orphans=True, older_than=24.0,
                                         idle_hours=2.0, all_workspaces=True))
        check("prune retire_plan gated (B-4): all-skipped no append; failed no append; one rc0 appends",
              _b4_skip_ok and _b4_reg["okc"]["stage"] == "retired"
              and _b4_reg["failc"]["stage"] == "working",
              f"skip_ok={_b4_skip_ok} calls_skip={len(_b4_calls_skip)} reg={_b4_reg}")

        prune_setup([prune_row("worker-alpha", "ws-a", "w9:pA1", "sid-alpha"),
                     prune_row("worker-beta", "ws-b", "w9:pB1", "sid-beta")], [], ws_value="ws-a")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_c = cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                idle_hours=2.0, all_workspaces=False))
        check("manual prune default (new): self_ws() scopes candidates to caller's workspace",
              rc_c == 0 and "worker-alpha" in out.getvalue() and "worker-beta" not in out.getvalue(),
              out.getvalue().splitlines()[2] if len(out.getvalue().splitlines()) > 2 else "")

        prune_setup([], [], ws_value="")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc_refuse = cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                     idle_hours=2.0, all_workspaces=False))
            rc_all = cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                                  idle_hours=2.0, all_workspaces=True))
        check("manual prune undeterminable ws (new): no flag refuses exit 2; --all-workspaces bypasses",
              rc_refuse == 2 and "--all-workspaces" in err.getvalue() and rc_all == 0
              and prune_state["calls"] == 2,
              f"refuse={rc_refuse} all={rc_all} agent_rows_calls={prune_state['calls']} err={err.getvalue().strip()}")

        captured: list = []
        real_prune = globals()["cmd_prune"]

        def capturing_prune(ns):
            captured.append(ns)
            return 0

        globals()["cmd_prune"] = capturing_prune
        try:
            sweep_idle()
            sweep_idle("ws-a")
        finally:
            globals()["cmd_prune"] = real_prune
        check("sweep_idle Namespace (new, real sweep_idle + captured cmd_prune): sets workspace+all_workspaces, ''=global",
              len(captured) == 2 and captured[0].workspace == "" and captured[0].all_workspaces is True
              and captured[1].workspace == "ws-a" and captured[1].all_workspaces is False,
              f"{[(c.workspace, c.all_workspaces) for c in captured]}")
    finally:
        globals().update(prune_real)
        shutil.rmtree(prune_tmp, ignore_errors=True)

    # 24. P1-7: dispatch snapshot/transition + scoped poll + isinstance guard.
    dispatch_real = {name: globals()[name] for name in
                     ("caller_role", "self_pane", "self_ws", "agent_rows",
                      "load_registry", "run", "BRIEFS")}
    real_sleep = time.sleep
    dbriefs = TMP / "selftest-dispatch-briefs"
    dstate: dict = {}

    def d_rows(ws=None):
        dstate["ws_calls"].append(ws)
        if dstate.get("bad"):
            return ["not-a-row"]  # type: ignore[return-value]
        rows = [
            {"name": "worker-ordofix", "workspace_id": "ws-a",
             "pane_id": "w9:pT", "agent_status": dstate["status"]},
            {"name": "worker-ordofix", "workspace_id": "ws-b",
             "pane_id": "w9:pOther", "agent_status": "working"},
        ]
        return [dict(r) for r in rows if not ws or r.get("workspace_id") == ws]

    def d_run(cmd, timeout=60, cwd=None):
        dstate["prompts"].append(list(cmd))
        if dstate.get("flip"):
            dstate["status"] = "working"
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    def d_setup(status, flip=False, bad=False):
        dstate.clear()
        dstate.update(status=status, flip=flip, bad=bad, prompts=[], ws_calls=[])

    try:
        dbriefs.mkdir(parents=True, exist_ok=True)
        (dbriefs / "worker-ordofix.md").write_text("brief\n")
        globals().update({
            "caller_role": lambda: None,
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: "ws-a",
            "agent_rows": d_rows,
            "load_registry": lambda: {"ordofix": {"stage": "working"}},
            "run": d_run,
            "BRIEFS": dbriefs,
        })
        time.sleep = lambda *_a, **_k: None
        dns = argparse.Namespace(role="worker", slug="ordofix")

        d_setup("working")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc4 = cmd_dispatch(dns)
        check("dispatch already-working never returns 0; exit3 semantics match SKILL.md "
              "(already-working -> exit 4, no prompt, scoped poll)",
              rc4 == 4 and dstate["prompts"] == [] and "already working" in out.getvalue()
              and dstate["ws_calls"] and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc4} prompts={len(dstate['prompts'])} ws={dstate['ws_calls']}")

        d_setup("idle", flip=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc0 = cmd_dispatch(dns)
        check("dispatch transition idle->working returns 0 once, polls scoped to self_ws",
              rc0 == 0 and len(dstate["prompts"]) == 1
              and dstate["ws_calls"] and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc0} prompts={len(dstate['prompts'])} ws={dstate['ws_calls']}")

        d_setup("idle", flip=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc3 = cmd_dispatch(dns)
        check("dispatch prompt-delivered-not-yet-working returns 3, do not resubmit",
              rc3 == 3 and len(dstate["prompts"]) == 1
              and "delivered, not yet working" in out.getvalue()
              and all(c == "ws-a" for c in dstate["ws_calls"]),
              f"rc={rc3} prompts={len(dstate['prompts'])} ws_calls={len(dstate['ws_calls'])}")

        d_setup("idle", bad=True)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc_bad = main(["dispatch", "worker", "ordofix"])
        check("dispatch non-dict agent row -> clean OrqError exit 1 via main, no AttributeError",
              rc_bad == 1 and "non-object row" in err.getvalue()
              and "AttributeError" not in err.getvalue() and dstate["prompts"] == [],
              f"rc={rc_bad} err={err.getvalue().strip()}")
    finally:
        globals().update(dispatch_real)
        time.sleep = real_sleep
        shutil.rmtree(dbriefs, ignore_errors=True)

    # 25. P1-8: brief slug/empty exits pre-write, meter caller-only, tmp+replace
    #     overwrite with report-only rotation.
    brief_real = {name: globals()[name] for name in ("caller_role", "BRIEFS", "OUT", "meter")}
    real_stdin = sys.stdin
    bbriefs = TMP / "selftest-briefs-p18"
    bout = TMP / "selftest-out-p18"
    bname = "worker-ordofix"
    bbrief = bbriefs / f"{bname}.md"
    breport = bout / f"{bname}.md"
    bprev = bout / f"{bname}.prev.md"
    metered: list = []

    def b_setup(body_text):
        bbriefs.mkdir(parents=True, exist_ok=True)
        bout.mkdir(parents=True, exist_ok=True)
        bbrief.write_text("OLD BRIEF\n")
        breport.write_text("OLD REPORT\n")
        bprev.unlink(missing_ok=True)
        metered.clear()
        sys.stdin = io.StringIO(body_text)

    try:
        globals().update({
            "caller_role": lambda: None,
            "BRIEFS": bbriefs,
            "OUT": bout,
            "meter": lambda body, role: metered.append(body),
        })

        b_setup("  \n\t\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_empty = main(["brief", "worker", "ordofix"])
        check("empty brief exit2 pre-write; rewrite rotates report only (empty case: no write, no rotate)",
              rc_empty == 2 and bbrief.read_text() == "OLD BRIEF\n"
              and breport.read_text() == "OLD REPORT\n" and not bprev.exists()
              and metered == [] and list(bbriefs.glob("*.tmp")) == [],
              f"rc={rc_empty} metered={metered} out={out.getvalue().strip()!r}")

        caller_body = "CallerBodyMarker fact orq.py:123 `quoted` measured\n"
        b_setup(caller_body)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_ok = main(["brief", "worker", "ordofix"])
        stdout_text = out.getvalue()
        brief_text = bbrief.read_text() if bbrief.exists() else ""
        check("rewrite rotates report only; brief overwritten via tmp+replace, meter sees caller only",
              rc_ok == 0 and bprev.read_text() == "OLD REPORT\n" and not breport.exists()
              and brief_text.startswith(caller_body) and "OLD BRIEF" not in brief_text
              and "## Report" in brief_text and "Every shell command starts with `rtk`" in brief_text
              and list(bbriefs.glob("*.prev.md")) == [] and list(bbriefs.glob("*.tmp")) == []
              and metered == [caller_body],
              f"rc={rc_ok} prev={list(bbriefs.glob('*.prev.md'))} metered={metered!r}")
        check("brief stdout is 3-part (brief path, report path, dispatch line), body never on stdout",
              f"brief:  {bbrief}" in stdout_text and f"report: {breport}" in stdout_text
              and "dispatch:" in stdout_text and "orq dispatch worker ordofix" in stdout_text
              and "CallerBodyMarker" not in stdout_text,
              stdout_text.replace("\n", " | "))

        before_files = sorted(p.name for p in bbriefs.iterdir())
        b_setup("some body\n")
        bbrief.write_text("OLD BRIEF\n")
        breport.write_text("OLD REPORT\n")
        metered.clear()
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc_slug = main(["brief", "worker", "BAD!!"])
        check("brief invalid slug exit2 before any write",
              rc_slug == 2 and "invalid slug" in err.getvalue() and metered == []
              and bbrief.read_text() == "OLD BRIEF\n" and breport.read_text() == "OLD REPORT\n"
              and sorted(p.name for p in bbriefs.iterdir()) == before_files,
              f"rc={rc_slug} err={err.getvalue().strip()}")
    finally:
        globals().update(brief_real)
        sys.stdin = real_stdin
        shutil.rmtree(bbriefs, ignore_errors=True)
        shutil.rmtree(bout, ignore_errors=True)

    # 26. P1-9: registry-write failure inside spawn's cleanup try -> cleanup,
    #     OrqError exit 1 via main, no "spawned" print; success control.
    spawn9_real = {name: globals()[name] for name in
                   ("caller_role", "caller_name", "agent_rows", "role_model",
                    "require_pane", "run", "herdr_json", "delete_session",
                    "registry_update", "ensure_watcher", "TMP", "LEGACY")}
    s_tmp = TMP / "selftest-spawn-p19-tmp"
    sstate: dict = {}

    def s_run(cmd, timeout=60, cwd=None):
        sstate["run"].append(list(cmd))
        if cmd and cmd[0] == "opencode":
            return subprocess.CompletedProcess(cmd, 0, stdout='{"sessionID": "stub-sid"}', stderr="")
        if cmd[:3] == ["herdr", "agent", "start"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"result": {"agent": {"name": "x"}}}', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    def s_herdr(*a, **_k):
        sstate["herdr"].append(a)
        if a[:2] == ("pane", "split"):
            return {"result": {"pane": {"pane_id": "w9:pNew"}}}
        return {"result": {"move_result": {"pane_id": "w9:pNew"}}}

    def s_registry_fail(_mutate):
        sstate["registry_calls"] += 1
        raise OrqError("registry unwritable: stubbed")

    def s_registry_ok(mutate):
        sstate["registry_calls"] += 1
        data: dict = {}
        mutate(data)
        sstate["registry_data"] = data

    def s_setup(ok):
        shutil.rmtree(s_tmp, ignore_errors=True)
        s_tmp.mkdir(parents=True, exist_ok=True)
        sstate.clear()
        sstate.update(run=[], herdr=[], deleted=[], watched=[], registry_calls=0, registry_data=None)
        globals()["registry_update"] = s_registry_ok if ok else s_registry_fail

    try:
        globals().update({
            "caller_role": lambda: None,
            "caller_name": lambda: None,
            "agent_rows": lambda *a, **k: [],
            "role_model": lambda role: "stub-model",
            "require_pane": lambda: "w9:pOwn",
            "run": s_run,
            "herdr_json": s_herdr,
            "delete_session": lambda session: sstate["deleted"].append(session) or True,
            "ensure_watcher": lambda pane: sstate["watched"].append(pane) or "watcher stub",
            "TMP": s_tmp,
            "LEGACY": s_tmp,
        })

        s_setup(ok=False)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc_fail = main(["spawn", "worker", "ordofix"])
        closed = [c for c in sstate["run"] if c[:3] == ["herdr", "pane", "close"]]
        allow_left = read_allow("w9:pOwn")
        check("registry-write failure -> cleanup + exit1, no spawned-on-failure print",
              rc_fail == 1 and "spawned" not in out.getvalue()
              and "spawned" not in err.getvalue()
              and "registry unwritable: stubbed" in err.getvalue()
              and closed == [["herdr", "pane", "close", "w9:pNew"]]
              and [d.get("id") for d in sstate["deleted"]] == ["stub-sid"]
              and allow_left == [] and sstate["watched"] == []
              and sstate["registry_calls"] == 1,
              f"rc={rc_fail} out={out.getvalue()!r} err={err.getvalue().strip()!r} "
              f"closed={closed} deleted={sstate['deleted']} allow={allow_left}")

        s_setup(ok=True)
        list_file("w9:pSibling").write_text("w9:pStay\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_spawn_ok = main(["spawn", "worker", "ordofix"])
        reg = (sstate["registry_data"] or {}).get("ordofix", {})
        check("spawn success control: registry-ok prints spawned, watcher ensured, pane allowed",
              rc_spawn_ok == 0 and "spawned worker-ordofix pane=w9:pNew" in out.getvalue()
              and sstate["watched"] == ["w9:pOwn"] and read_allow("w9:pOwn") == ["w9:pNew"]
              and read_allow("w9:pSibling") == ["w9:pStay"]
              and reg.get("stage") == "working"
              and reg.get("agents", {}).get("worker-ordofix", {}).get("role") == "worker",
              f"rc={rc_spawn_ok} out={out.getvalue().strip()!r} reg={reg}")
    finally:
        globals().update(spawn9_real)
        shutil.rmtree(s_tmp, ignore_errors=True)

    # 27. P1-10: reviewpack untracked contents (real temp git repo fixture):
    #     text <=50KiB full, binary (NUL in first cap+1 bytes read) skipped,
    #     >50KiB truncated with total size, excluded roots in neither stat
    #     nor untracked, invalid slug refused before work.
    pack_repo = TMP / "selftest-reviewpack-repo"
    pack_out = TMP / "selftest-reviewpack-out"
    real_reviews = globals()["REVIEWS"]
    try:
        shutil.rmtree(pack_repo, ignore_errors=True)
        shutil.rmtree(pack_out, ignore_errors=True)
        pack_repo.mkdir(parents=True)
        for _args in (["init", "-q"], ["config", "user.email", "selftest@example.invalid"],
                      ["config", "user.name", "selftest"]):
            run(["git", "-C", str(pack_repo), *_args], timeout=30)
        (pack_repo / "f.txt").write_text("before\n")
        (pack_repo / "target").mkdir()
        (pack_repo / "target" / "tracked.txt").write_text("tracked before\n")
        run(["git", "-C", str(pack_repo), "add", "f.txt", "target/tracked.txt"], timeout=30)
        run(["git", "-C", str(pack_repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init"], timeout=30)
        (pack_repo / "f.txt").write_text("before\nafter\n")
        (pack_repo / "target" / "tracked.txt").write_text("tracked after\n")
        (pack_repo / "new.txt").write_text("hello new file\n")
        (pack_repo / "bin.dat").write_bytes(b"\x00\x01binary-secret")
        (pack_repo / "big.txt").write_text("y" * (50 * 1024 + 100))
        (pack_repo / "target" / "excluded.txt").write_text("excluded-secret\n")
        globals()["REVIEWS"] = pack_out
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_pack = cmd_reviewpack(argparse.Namespace(repo=str(pack_repo), slug="ordofix", rev="HEAD"))
        pack_text = (pack_out / "ordofix.md").read_text()
        check("reviewpack (new): untracked text present, binary skipped, >50KiB truncated marker",
              rc_pack == 0 and "hello new file" in pack_text
              and "### new.txt" in pack_text
              and "binary file skipped" in pack_text and "binary-secret" not in pack_text
              and "\x00" not in pack_text
              and f"... [truncated: showing first {50 * 1024} of {50 * 1024 + 100} bytes]" in pack_text
              and "y" * (50 * 1024 + 1) not in pack_text,
              f"rc={rc_pack}")
        check("reviewpack (new): excluded roots agree across stat/untracked/diff sections",
              "excluded.txt" not in pack_text and "excluded-secret" not in pack_text
              and "target/tracked.txt" not in pack_text and "tracked after" not in pack_text,
              "target paths leaked into pack")
        pack_slug_err = None
        try:
            cmd_reviewpack(argparse.Namespace(repo=str(pack_repo), slug="BAD SLUG!", rev="HEAD"))
        except OrqError as error:
            pack_slug_err = str(error)
        check("reviewpack (new): invalid slug refused by validate_slug before work",
              pack_slug_err is not None and "invalid slug" in pack_slug_err,
              pack_slug_err or "")
    finally:
        globals()["REVIEWS"] = real_reviews
        shutil.rmtree(pack_repo, ignore_errors=True)
        shutil.rmtree(pack_out, ignore_errors=True)

    # 28. P1-11: retire collects pane-close failures -> listing + exit 1
    #     (0 only when all close), failed-close session kept via still_live,
    #     busy/blocked refusal intact first; fresh refuses blocked too.
    #     All closes are stubbed `run` calls: zero real pane operations.
    retire_real = {name: globals()[name] for name in
                   ("refuse_leaf", "agent_rows", "self_pane", "self_ws", "list_file",
                    "run", "live_session_ids", "delete_session", "registry_update", "role_model")}
    retire_tmp = TMP / "selftest-retire-tmp"
    allow_path = retire_tmp / "allow.txt"
    rstate: dict = {}

    def retire_row(name, pane_id, sid, status="idle"):
        return {"name": name, "pane_id": pane_id, "agent_status": status,
                "agent_session": {"value": sid}, "cwd": None}

    def retire_run(cmd, timeout=60, cwd=None):
        rstate["close"].append(list(cmd))
        return subprocess.CompletedProcess(cmd, rstate["close_rc"].get(cmd[-1], 0),
                                           stdout="", stderr="stub close boom")

    def retire_setup(rows, close_rc=None, live=()):
        rstate.clear()
        rstate.update(rows=rows, close_rc=close_rc or {}, close=[], delete=[], live=set(live))
        retire_tmp.mkdir(parents=True, exist_ok=True)
        allow_path.write_text("".join(f"{r['pane_id']}\n" for r in rows))

    def retire_registry(mutate):
        return mutate({})

    try:
        globals().update({
            "refuse_leaf": lambda *_a, **_k: None,
            "agent_rows": lambda ws=None: [dict(r) for r in rstate["rows"]],
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: "ws-a",
            "list_file": lambda pane: allow_path,
            "run": retire_run,
            "live_session_ids": lambda: set(rstate["live"]),
            "delete_session": lambda s: rstate["delete"].append(s.get("id")) or True,
            "registry_update": retire_registry,
            "role_model": lambda role: "stub-model",
        })
        retire_args = argparse.Namespace(target="ordofix", force=False, keep_sessions=False)
        retire_setup([retire_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      retire_row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_retire = cmd_retire(retire_args)
        retire_text = out.getvalue()
        fresh_err = None
        retire_setup([retire_row("worker-ordofix", "w9:pBad", "sid-bad", "blocked")])
        rstate["close"] = []
        try:
            cmd_fresh(argparse.Namespace(role="worker", slug="ordofix", keep_old=False))
        except OrqError as error:
            fresh_err = str(error)
        check("retire exit1 on failed close; fresh refuses blocked",
              rc_retire == 1 and [c[-1] for c in rstate["close"]] == []
              and "failed to close:" in retire_text
              and "worker-ordofix w9:pBad rc=3 stub close boom" in retire_text
              and "closed worker-ordofix-2 (w9:pOk)" in retire_text
              and fresh_err is not None and "blocked" in fresh_err,
              f"rc={rc_retire} fresh={fresh_err!r} text={retire_text!r}")
        # Re-run the failed-close scenario to inspect session deletion: the
        # still-live failed pane's session is skipped, the closed one deleted.
        retire_setup([retire_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      retire_row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        with contextlib.redirect_stdout(io.StringIO()):
            rc_retire2 = cmd_retire(retire_args)
        check("retire failed close (new): all targets attempted, still-live session kept, closed session deleted",
              rc_retire2 == 1 and [c[-1] for c in rstate["close"]] == ["w9:pBad", "w9:pOk"]
              and rstate["delete"] == ["sid-ok"],
              f"close={rstate['close']} delete={rstate['delete']}")
        # B-3: failed pane stays in allow, record not marked retired.
        _b3_reg = {"ordofix": {"stage": "working"}}
        globals()["registry_update"] = lambda mutate: mutate(_b3_reg)
        retire_setup([retire_row("worker-ordofix", "w9:pBad", "sid-bad"),
                      retire_row("worker-ordofix-2", "w9:pOk", "sid-ok")],
                     close_rc={"w9:pBad": 3}, live={"sid-bad"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_b3 = cmd_retire(retire_args)
        globals()["registry_update"] = retire_registry
        _b3_allow = allow_path.read_text().splitlines()
        check("retire failed-close keeps allow+unretired (stubbed closes) (B-3)",
              rc_b3 == 1 and "w9:pBad" in _b3_allow and "w9:pOk" not in _b3_allow
              and _b3_reg["ordofix"]["stage"] == "working"
              and "failed to close:" in out.getvalue() and "-> retired" not in out.getvalue(),
              f"rc={rc_b3} allow={_b3_allow} reg={_b3_reg} out={out.getvalue()!r}")
        retire_setup([retire_row("worker-ordofix", "w9:pOk", "sid-ok")], live=set())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_retire_ok = cmd_retire(retire_args)
        check("retire all-close-ok control (new): exit 0, no failed listing",
              rc_retire_ok == 0 and "failed to close:" not in out.getvalue()
              and rstate["delete"] == ["sid-ok"],
              f"rc={rc_retire_ok} out={out.getvalue()!r}")
        retire_setup([retire_row("worker-ordofix", "w9:pBlocked", "sid-x", "blocked")])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_retire_busy = cmd_retire(retire_args)
        check("retire busy/blocked refusal intact first (new): exit 1, zero closes attempted",
              rc_retire_busy == 1 and rstate["close"] == []
              and "still working or blocked" in out.getvalue(),
              f"rc={rc_retire_busy} close={rstate['close']}")
    finally:
        globals().update(retire_real)
        shutil.rmtree(retire_tmp, ignore_errors=True)

    # 29. P1-12: doctor role-aware watcher check (leaf WARN / foreman+None
    #     FAIL on the same missing-pid fixture; fail counts differ by one)
    #     and per-profile OSError -> FAIL line, doctor completes (stubbed
    #     caller_role/read_pid/agent_rows/AGENTS, restored in finally).
    doctor_real = {name: globals()[name] for name in
                   ("caller_role", "self_pane", "self_ws", "read_pid", "watcher_dead",
                    "pid_alive", "agent_rows", "load_registry", "read_allow", "AGENTS")}
    dstate2: dict = {}

    def doctor_run_among(role_value):
        out = io.StringIO()
        globals()["caller_role"] = lambda: role_value
        with contextlib.redirect_stdout(out):
            rc = cmd_doctor(None)
        text = out.getvalue()
        match = re.search(r"\n(\d+)/(\d+) ok, (\d+) warning", text)
        ok_n, total_n = (int(match.group(1)), int(match.group(2))) if match else (-1, -1)
        return rc, text, total_n - ok_n

    try:
        globals().update({
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: "",
            "read_pid": lambda pane: None,
            "watcher_dead": lambda pane: None,
            "pid_alive": lambda pid: False,
            "agent_rows": lambda *a, **k: [],
            "load_registry": lambda: {},
            "read_allow": lambda pane: [],
        })
        _rc_leaf, leaf_text, leaf_fails = doctor_run_among("worker")
        _rc_fore, fore_text, fore_fails = doctor_run_among("foreman")
        _rc_none, none_text, none_fails = doctor_run_among(None)
        check("doctor role-aware (new): leaf WARN vs foreman FAIL on missing watcher pid; None counts check-required FAIL",
              "WARN watcher pid for w9:pSelf (none)" in leaf_text
              and "FAIL watcher pid for w9:pSelf (none)" in fore_text
              and "FAIL watcher pid for w9:pSelf (none)" in none_text
              and fore_fails == leaf_fails + 1 and none_fails == fore_fails,
              f"leaf_fails={leaf_fails} fore_fails={fore_fails} none_fails={none_fails}")
        agents_tmp = TMP / "selftest-doctor-agents"
        shutil.rmtree(agents_tmp, ignore_errors=True)
        agents_tmp.mkdir(parents=True)
        for _role in (*ROLES, "angel"):
            if _role != "worker":
                (agents_tmp / f"{_role}.md").write_text("rtk rule\nmodel: stub-model\n")
        globals()["AGENTS"] = agents_tmp
        globals()["caller_role"] = lambda: "foreman"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc_doc = cmd_doctor(None)
        doc_text = out.getvalue()
        check("doctor profile OSError (new): FAIL line for unreadable profile, no traceback, models check still runs",
              "FAIL worker.md profile read" in doc_text
              and "all role models identical" in doc_text
              and "model scout:" in doc_text
              and isinstance(rc_doc, int),
              f"rc={rc_doc}")
    finally:
        globals().update(doctor_real)
        shutil.rmtree(TMP / "selftest-doctor-agents", ignore_errors=True)

    # P1-13: per-settle meter.jsonl. One row per flush (pending cleared first);
    # no token/step field exists in herdr rows, so rows carry state_change_seq.
    meter_path = meter_file()

    def meter_rows() -> list[dict]:
        try:
            return [json.loads(line) for line in meter_path.read_text().splitlines() if line.strip()]
        except (OSError, json.JSONDecodeError):
            return []

    watcher.meter_path = meter_path
    watcher.panes = {}
    seqs["worker-meter"] = 4242
    seed("w9:p70", "worker-meter", "working")
    before_rows, before_sent = len(meter_rows()), len(sent)
    watcher.ingest("w9:p70", "idle")
    rows = meter_rows()
    last = rows[-1] if rows else {}
    check("meter.jsonl (new): settle appends exactly one parseable row (ts/name/status/seq)",
          len(rows) == before_rows + 1 and len(sent) == before_sent + 1
          and last.get("name") == "worker-meter" and last.get("status") == "idle"
          and last.get("seq") == 4242 and isinstance(last.get("ts"), (int, float)),
          f"rows {before_rows}->{len(rows)} last={last}")
    watcher.ingest("w9:p70", "idle")  # same status: quiet, never re-enqueued
    watcher.flush()  # pending already cleared by the first flush
    check("meter.jsonl (new): duplicate settle/flush at same seq appends no second row",
          len(meter_rows()) == before_rows + 1, f"rows={len(meter_rows())} (want {before_rows + 1})")
    meter_dir = TMP / "meter.selftest-dir"
    meter_dir.mkdir(exist_ok=True)
    watcher.meter_path = meter_dir
    seqs["worker-meter2"] = 777
    seed("w9:p71", "worker-meter2", "working")
    before_sent = len(sent)
    try:
        log_before = LOG.read_text(errors="replace")
    except OSError:
        log_before = ""
    watcher.ingest("w9:p71", "idle")
    try:
        log_after = LOG.read_text(errors="replace")
    except OSError:
        log_after = ""
    watcher.meter_path = meter_path
    meter_dir.rmdir()
    check("meter.jsonl (new): append failure WARNs and never blocks settle delivery",
          len(sent) == before_sent + 1
          and "meter append failed for worker-meter2" in log_after[len(log_before):],
          f"sent {before_sent}->{len(sent)}")

    # 30. P1-3: second quiet wake once at +QUIET on a frozen seq (wakes =
    # delivered count persisted in stalls, <=2), suppressed on seq move
    # or a working child. Each subcase is its own fake watcher/state.
    def stall_case(label, name, child, child_status):
        (OUT / f"{name}.md").unlink(missing_ok=True)
        case_seqs = {name: 5, child: 3}
        case_family = {child: child_status}
        case_panes = {"w9:pStall": {"name": name, "status": "done", "named": True},
                      "w9:pStallC": {"name": child, "status": child_status, "named": True}}
        w, box = fake_watcher(label, case_seqs, case_panes)
        w.meter_path = TMP / f"meter.selftest-{label}.jsonl"
        w.meter_path.unlink(missing_ok=True)
        w.quiet_ms = 0.2
        w.panes = {pid: dict(entry) for pid, entry in case_panes.items()}
        w.live_family = lambda slug: [{"name": n, "status": s} for n, s in case_family.items()
                                      if child_re(slug).match(n)]
        w.arm_stall(name)
        return w, box, case_seqs, case_family

    def stall_wait(w, secs):
        time.sleep(secs)
        w.run_timers()

    sw, sw_sent, _sw_seqs, _sw_family = stall_case(
        "stall2", "foreman-stall2", "worker-stall2", "idle")
    stall_wait(sw, 0.3)  # first wake; second armed at +QUIET with wakes=1
    stall_first = len(sw_sent)
    stall_payload = json.loads(sw.state_path.read_text()) if sw.state_path.exists() else {}
    stall_timer = stall_payload.get("stalls", {}).get("foreman-stall2", [])
    stall_wait(sw, 0.1)  # second not due yet
    stall_before_second = len(sw_sent)
    stall_wait(sw, 0.25)  # +QUIET from the first wake: second fires
    stall_wait(sw, 0.3)  # no third wake, ever, this episode
    check("second wake once at +QUIET on frozen seq, wakes<=2",
          stall_first == 1 and stall_before_second == 1 and len(sw_sent) == 2
          and "quiet" in sw_sent[-1] and len(stall_timer) == 4
          and stall_timer[2] == 5 and stall_timer[3] == 1
          and "foreman-stall2" not in sw.stalls,
          f"first={stall_first} before_second={stall_before_second} "
          f"total={len(sw_sent)} timer={stall_timer} stalls={list(sw.stalls)}")
    sw.state_path.unlink(missing_ok=True)
    sw.meter_path.unlink(missing_ok=True)

    mw, mw_sent, mw_seqs, _mw_family = stall_case(
        "stall2move", "foreman-stallmove", "worker-stallmove", "idle")
    stall_wait(mw, 0.3)  # first wake
    mw_seqs["foreman-stallmove"] = 6  # seq moved while the second was armed
    stall_wait(mw, 0.3)
    stall_wait(mw, 0.3)
    check("second wake suppressed when seq moved: no second wake",
          len(mw_sent) == 1 and "foreman-stallmove" not in mw.stalls,
          f"{len(mw_sent)} prompt(s) stalls={list(mw.stalls)}")
    mw.state_path.unlink(missing_ok=True)
    mw.meter_path.unlink(missing_ok=True)

    bw, bw_sent, _bw_seqs, bw_family = stall_case(
        "stall2busy", "foreman-stallbusy", "worker-stallbusy", "idle")
    stall_wait(bw, 0.3)  # first wake while the child was idle
    bw_family["worker-stallbusy"] = "working"
    stall_wait(bw, 0.3)
    stall_wait(bw, 0.3)
    check("second wake suppressed while child working: no fire",
          len(bw_sent) == 1 and "foreman-stallbusy" not in bw.stalls,
          f"{len(bw_sent)} prompt(s) stalls={list(bw.stalls)}")
    bw.state_path.unlink(missing_ok=True)
    bw.meter_path.unlink(missing_ok=True)

    # 31. P1-G (+B-5 identity): watch --restart death poll, via fake
    # pid_alive/kill/ensure seams plus an injected _pid_is_our_watcher stub
    # (the seam for B-5; no real /proc read, no real watcher signalled) on
    # the real pid file under the drill TMP: dies on SIGTERM -> no SIGKILL
    # and unlink; survives SIGTERM -> exactly one SIGKILL, then death and
    # unlink; never dies -> no unlink and no second start; foreign pid ->
    # no signal at all, stale pid file unlinked, fresh start ensured.
    restart_real = {name: globals()[name] for name in
                    ("refuse_leaf", "read_pid", "pid_alive", "ensure_watcher",
                     "_pid_is_our_watcher")}
    restart_real_kill = os.kill
    restart_real_sleep = time.sleep
    restart_pane = "w9:pRestart"
    restart_pid_path = pid_file(restart_pane)

    def run_restart(mode):
        rstate = {"alive": True, "signals": [], "ensure": []}

        def fake_kill(pid, sig):
            rstate["signals"].append(sig)
            if sig == signal.SIGKILL and mode != "never":
                rstate["alive"] = False
            elif sig == signal.SIGTERM and mode == "dies":
                rstate["alive"] = False

        globals().update({
            "refuse_leaf": lambda *_a, **_k: None,
            "read_pid": lambda pane: 424242,
            "pid_alive": lambda pid: rstate["alive"],
            "_pid_is_our_watcher": lambda pid, pane: mode != "foreign",
            "ensure_watcher": lambda pane: rstate["ensure"].append(pane) or "watcher started (pid 999)",
        })
        os.kill = fake_kill
        time.sleep = lambda *_a, **_k: None
        restart_pid_path.parent.mkdir(parents=True, exist_ok=True)
        restart_pid_path.write_text("424242")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cmd_watch(argparse.Namespace(
                selftest=False, stop=False, restart=True, pane=restart_pane))
        return rc, out.getvalue(), rstate, restart_pid_path.exists()

    try:
        rc_a, _out_a, st_a, exists_a = run_restart("dies")
        rc_b, _out_b, st_b, exists_b = run_restart("survives")
        rc_c, out_c, st_c, exists_c = run_restart("never")
        check("restart waits death, SIGKILL once, unlink only when dead",
              rc_a == 0 and st_a["signals"] == [signal.SIGTERM]
              and not exists_a and st_a["ensure"] == [restart_pane]
              and rc_b == 0 and st_b["signals"] == [signal.SIGTERM, signal.SIGKILL]
              and not exists_b and st_b["ensure"] == [restart_pane]
              and rc_c == 0 and st_c["signals"] == [signal.SIGTERM, signal.SIGKILL]
              and exists_c and st_c["ensure"] == [] and "still alive" in out_c,
              f"dies rc={rc_a} sig={st_a['signals']} exists={exists_a} ensure={st_a['ensure']}; "
              f"survives rc={rc_b} sig={st_b['signals']} exists={exists_b} ensure={st_b['ensure']}; "
              f"never rc={rc_c} sig={st_c['signals']} exists={exists_c} ensure={st_c['ensure']}")
        rc_f, _out_f, st_f, exists_f = run_restart("foreign")
        check("restart foreign-pid not signalled (injected pid-identity stub) (B-5)",
              rc_f == 0 and st_f["signals"] == [] and not exists_f
              and st_f["ensure"] == [restart_pane],
              f"foreign rc={rc_f} sig={st_f['signals']} exists={exists_f} ensure={st_f['ensure']}")
        check("_pid_is_our_watcher (real /proc): own selftest pid is not a watcher for a fake pane",
              restart_real["_pid_is_our_watcher"](os.getpid(), restart_pane) is False,
              "self pid has no watch token for restart_pane")
    finally:
        globals().update(restart_real)
        os.kill = restart_real_kill
        time.sleep = restart_real_sleep
        restart_pid_path.unlink(missing_ok=True)

    # 31b. B-7 identity: watch --stop, via fake pid_alive/kill seams plus an
    # injected _pid_is_our_watcher stub (mirroring B-5 above; no real /proc
    # read, no real watcher signalled) on the real pid file under the drill
    # TMP: foreign pid -> no signal, stale pid file unlinked; verified
    # watcher -> existing SIGTERM stop signalling, pid file unlinked.
    stop_real = {name: globals()[name] for name in
                 ("refuse_leaf", "read_pid", "pid_alive", "_pid_is_our_watcher")}
    stop_real_kill = os.kill
    stop_real_sleep = time.sleep
    stop_pane = "w9:pStop"
    stop_pid_path = pid_file(stop_pane)
    stop_pid = 424243

    def run_stop(mode):
        sstate = {"alive": True, "signals": []}

        def fake_kill(pid, sig):
            sstate["signals"].append(sig)
            if sig == signal.SIGTERM:
                sstate["alive"] = False

        globals().update({
            "refuse_leaf": lambda *_a, **_k: None,
            "read_pid": lambda pane: stop_pid,
            "pid_alive": lambda pid: sstate["alive"],
            "_pid_is_our_watcher": lambda pid, pane: mode != "foreign",
        })
        os.kill = fake_kill
        time.sleep = lambda *_a, **_k: None
        stop_pid_path.parent.mkdir(parents=True, exist_ok=True)
        stop_pid_path.write_text(str(stop_pid))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cmd_watch(argparse.Namespace(
                selftest=False, stop=True, restart=False, pane=stop_pane))
        return rc, out.getvalue(), sstate, stop_pid_path.exists()

    try:
        rc_f, out_f, st_f, exists_f = run_stop("foreign")
        rc_v, out_v, st_v, exists_v = run_stop("verified")
        check("watch --stop identity: foreign pid not signalled, verified watcher signalled",
              rc_f == 0 and st_f["signals"] == [] and not exists_f
              and "not our watcher" in out_f
              and rc_v == 0 and st_v["signals"] == [signal.SIGTERM]
              and not exists_v and f"stopped watcher {stop_pid}" in out_v,
              f"foreign rc={rc_f} sig={st_f['signals']} exists={exists_f} out={out_f.strip()!r}; "
              f"verified rc={rc_v} sig={st_v['signals']} exists={exists_v} out={out_v.strip()!r}")
    finally:
        globals().update(stop_real)
        os.kill = stop_real_kill
        time.sleep = stop_real_sleep
        stop_pid_path.unlink(missing_ok=True)

    # 32. P1-GONE: exactly one GONE wake (status gone, via enqueue/flush/
    # meter) when a pane drops out after ABSENT_TICKS retention; the
    # persisted once-marker blocks repeats, clears on reappear so a
    # second disappearance wakes again, and subset/empty snapshots
    # never fire. Refresh stubs mimic _refresh's absent bookkeeping.
    (OUT / "worker-gone.md").unlink(missing_ok=True)
    gw, gw_sent = fake_watcher("gone1", {"worker-gone": 9, "worker-stay": 4}, {})
    gw.meter_path = TMP / "meter.selftest-gone1.jsonl"
    gw.meter_path.unlink(missing_ok=True)
    gone_target, gone_filler = "w9:pGone", "w9:pStay"
    gone_entry = {"name": "worker-gone", "status": "idle", "named": True}
    stay_entry = {"name": "worker-stay", "status": "idle", "named": True}

    def gw_snap(panes):
        def _snap():
            gw.panes = {pid: dict(entry) for pid, entry in panes.items()}
        return _snap

    gw.panes = {gone_target: dict(gone_entry), gone_filler: dict(stay_entry)}
    gw.absent = {gone_target: ABSENT_TICKS + 1}
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # retention expired: the one GONE fires
    gone_first_sent = len(gw_sent)
    gone_payload_first = json.loads(gw.state_path.read_text()) if gw.state_path.exists() else {}
    gw.panes = {gone_target: dict(gone_entry), gone_filler: dict(stay_entry)}
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # baseline re-lists it absent: marker blocks a repeat
    gone_repeat_sent = len(gw_sent)
    gw2, _gw2_sent = fake_watcher("gone1", {"worker-gone": 9}, {}, fresh=False)
    gw2._load_state()
    gw_loaded_gone = dict(gw2.gone)
    gw.absent.pop(gone_target, None)
    gw.refresh = gw_snap({gone_target: gone_entry, gone_filler: stay_entry})
    gw.reconcile()  # reappears in the snapshot: marker clears, no wake
    gone_reappear_sent = len(gw_sent)
    gone_payload_cleared = json.loads(gw.state_path.read_text()) if gw.state_path.exists() else {}
    gw.absent[gone_target] = ABSENT_TICKS + 1
    gw.refresh = gw_snap({gone_filler: stay_entry})
    gw.reconcile()  # second disappearance: second (and only) GONE again
    try:
        gone_meter = [json.loads(line) for line in gw.meter_path.read_text().splitlines() if line.strip()]
    except OSError:
        gone_meter = []
    check("exactly one GONE per disappearance",
          gone_first_sent == 1 and gone_repeat_sent == 1 and gone_reappear_sent == 1
          and len(gw_sent) == 2
          and all("[herdr event] worker-gone gone - report" in message
                  and "status: gone" in message for message in gw_sent)
          and gone_payload_first.get("gone") == {"worker-gone": gone_target}
          and gw_loaded_gone == {"worker-gone": gone_target}
          and gone_payload_cleared.get("gone") == {}
          and gw.gone == {"worker-gone": gone_target}
          and [row.get("status") for row in gone_meter if row.get("name") == "worker-gone"] == ["gone", "gone"],
          f"first={gone_first_sent} repeat={gone_repeat_sent} reappear={gone_reappear_sent} "
          f"total={len(gw_sent)} payload={gone_payload_first.get('gone')} loaded={gw_loaded_gone} "
          f"cleared={gone_payload_cleared.get('gone')} meter={gone_meter}")
    gw.state_path.unlink(missing_ok=True)
    gw.meter_path.unlink(missing_ok=True)

    subw, sub_sent = fake_watcher("gone-sub", {"worker-sub": 1, "worker-stay2": 2}, {})
    subw.meter_path = TMP / "meter.selftest-gone-sub.jsonl"
    subw.meter_path.unlink(missing_ok=True)
    sub_target, sub_filler = "w9:pSub", "w9:pStay2"
    sub_entry = {"name": "worker-sub", "status": "idle", "named": True}
    sub_stay = {"name": "worker-stay2", "status": "idle", "named": True}
    subw.panes = {sub_target: dict(sub_entry), sub_filler: dict(sub_stay)}
    subw.absent = {sub_target: 1}

    def sub_snap():
        subw.panes = {sub_filler: dict(sub_stay)}

    subw.refresh = sub_snap
    subw.reconcile()  # subset snapshot, first absent tick: no GONE
    sub_subset_sent = len(sub_sent)
    subw.panes = {sub_target: dict(sub_entry), sub_filler: dict(sub_stay)}

    def empty_snap():
        subw.panes = {}
        subw.last_snapshot_count = 0

    subw.refresh = empty_snap
    subw.reconcile()  # empty snapshot: defensive keep-baseline, no GONE
    check("subset/empty snapshot no GONE: retention not expired, empty baseline kept",
          sub_subset_sent == 0 and len(sub_sent) == 0 and not subw.gone
          and set(subw.panes) == {sub_target, sub_filler},
          f"subset={sub_subset_sent} sent={len(sub_sent)} gone={subw.gone} panes={sorted(subw.panes)}")
    subw.state_path.unlink(missing_ok=True)
    subw.meter_path.unlink(missing_ok=True)

    # 33. P2-1 adaptive hold: no-sibling immediate (existing kept);
    #     sibling-working held to the wall-clock cap (fire_wall=enq+cap),
    #     early flush on sibling clear (run_timers tick check), blocked and
    #     GONE bypass, cap=0 kill-switch = coalesce only, and the >=10-sample
    #     p75 clamp seeded from a fake meter tail (policy numbers: default
    #     cap 120s, env HERDR_WATCH_HOLD_MAX_MS).
    def hold_case(label, coalesce, hold_max, panes):
        w, box = fake_watcher(label, {}, panes)
        w.coalesce = coalesce
        w.hold_max = hold_max
        w.panes = {pid: dict(entry) for pid, entry in panes.items()}
        w.meter_path = TMP / f"meter.selftest-{label}.jsonl"
        w.meter_path.unlink(missing_ok=True)
        w.hold_samples = []
        return w, box

    def hold_cleanup(w, names=()):
        w.state_path.unlink(missing_ok=True)
        w.meter_path.unlink(missing_ok=True)
        for _name in names:
            (OUT / f"{_name}.md").unlink(missing_ok=True)

    def hold_pane(name, status="working"):
        return {"name": name, "status": status, "named": True}

    # no-sibling: immediate even with a long hold cap.
    (OUT / "worker-holdns.md").write_text("# worker-holdns\n\nns result\n")
    hnsw, hns_sent = hold_case("holdns", 0.05, 10.0, {"w9:pHN": hold_pane("worker-holdns")})
    hnsw.ingest("w9:pHN", "idle")
    hns_ok = len(hns_sent) == 1 and "worker-holdns" in hns_sent[0]
    hold_cleanup(hnsw, ("worker-holdns",))

    # sibling working: held past coalesce, flushed at cap.
    (OUT / "worker-holda.md").write_text("# worker-holda\n\nhold result\n")
    hw, h_sent = hold_case("holdcap", 0.05, 0.6,
                           {"w9:pHA": hold_pane("worker-holda"),
                            "w9:pHB": hold_pane("worker-holdb")})
    hw.ingest("w9:pHA", "idle")
    h_entry = hw.pending.get("worker-holda", {})
    h_gap = (h_entry.get("fire_wall", 0) - h_entry.get("enq_wall", 0)) \
        if isinstance(h_entry.get("fire_wall"), (int, float)) else -1
    h_immediate = len(h_sent)
    time.sleep(0.25)  # > coalesce (0.05s), < cap (0.6s): sibling still working
    hw.run_timers()
    h_at_coalesce = len(h_sent)
    time.sleep(0.5)  # past cap expiry
    hw.run_timers()
    h_at_cap = len(h_sent)
    check("no-sibling=immediate (existing kept); sibling=held-to-cap",
          hns_ok and h_immediate == 0 and h_at_cap == 1 and "worker-holda" in h_sent[0]
          and abs(h_gap - 0.6) < 0.2,
          f"no_sibling_sent={len(hns_sent) if hns_ok else 0} fire_gap={h_gap:.2f} "
          f"immediate={h_immediate} at_coalesce={h_at_coalesce} at_cap={h_at_cap}")
    check("sibling not flushed at coalesce while sibling works, flushed at cap",
          h_at_coalesce == 0 and h_at_cap == 1,
          f"at_coalesce={h_at_coalesce} at_cap={h_at_cap} coalesce=0.05 cap=0.6")
    hold_cleanup(hw, ("worker-holda",))

    # early flush: sibling pane leaves "working" without its own settle wake.
    (OUT / "worker-holde.md").write_text("# worker-holde\n\nearly result\n")
    hew, he_sent = hold_case("holdearly", 0.05, 10.0,
                             {"w9:pHE": hold_pane("worker-holde"),
                              "w9:pHF": hold_pane("worker-holdf")})
    hew.ingest("w9:pHE", "idle")
    he_held = len(he_sent)
    hew.panes["w9:pHF"]["status"] = "idle"  # tick snapshot: sibling no longer working
    hew.run_timers()
    check("sibling clears -> early flush",
          he_held == 0 and len(he_sent) == 1 and "worker-holde" in he_sent[0],
          f"held={he_held} after_clear={len(he_sent)} cap=10")
    hold_cleanup(hew, ("worker-holde",))

    # blocked and GONE bypass a long hold while a sibling works.
    (OUT / "worker-holdg.md").write_text("# worker-holdg\n\ngone result\n")
    hgw, hg_sent = hold_case("holdgone", 0.05, 10.0,
                             {"w9:pHG": hold_pane("worker-holdg"),
                              "w9:pHH": hold_pane("worker-holdh")})
    hgw.ingest("w9:pHG", "blocked")
    hg_blocked = len(hg_sent)
    hgw.panes["w9:pHG"]["status"] = "working"
    hgw.enqueue("worker-holdg", "gone")  # reconcile's GONE seam (same call)
    hg_gone = len(hg_sent)
    check("blocked bypass; gone bypass",
          hg_blocked == 1 and hg_gone == 2 and "blocked" in hg_sent[0]
          and "gone" in hg_sent[-1],
          f"blocked={hg_blocked} gone_total={hg_gone} cap=10")
    hold_cleanup(hgw, ("worker-holdg",))

    # kill-switch: cap=0 sibling path is coalesce-only; no-sibling immediate.
    (OUT / "worker-holdk.md").write_text("# worker-holdk\n\nkill result\n")
    (OUT / "worker-holdl.md").write_text("# worker-holdl\n\nkill2 result\n")
    hkw, hk_sent = hold_case("holdkill", 0.3, 0.0,
                             {"w9:pHK": hold_pane("worker-holdk"),
                              "w9:pHL": hold_pane("worker-holdl")})
    hkw.ingest("w9:pHK", "idle")
    hk_entry = hkw.pending.get("worker-holdk", {})
    hk_gap = (hk_entry.get("fire_wall", 0) - hk_entry.get("enq_wall", 0)) \
        if isinstance(hk_entry.get("fire_wall"), (int, float)) else -1
    hk_immediate = len(hk_sent)
    time.sleep(0.15)  # < coalesce, sibling still working
    hkw.run_timers()
    hk_before = len(hk_sent)
    time.sleep(0.35)  # > coalesce: coalesce flush, not a 120s(policy) hold
    hkw.run_timers()
    hk_at_coalesce = len(hk_sent)
    hkw.ingest("w9:pHL", "idle")  # now no sibling working: immediate
    hk_nosibling = len(hk_sent)
    check("cap0 kill-switch = coalesce flush; no-sibling stays immediate",
          hk_immediate == 0 and hk_before == 0 and hk_at_coalesce == 1
          and hk_nosibling == 2 and abs(hk_gap - 0.3) < 0.2,
          f"fire_gap={hk_gap:.2f} immediate={hk_immediate} before={hk_before} "
          f"at_coalesce={hk_at_coalesce} nosibling_total={hk_nosibling}")
    hold_cleanup(hkw, ("worker-holdk", "worker-holdl"))

    # p75 clamp: >=10 seeded meter gaps of 0.1s clamp a 2.0s cap to 0.1s.
    fake_meter = TMP / "meter.selftest-holdp75-seed.jsonl"
    fake_meter.write_text("".join(
        json.dumps({"ts": 1000.0 + i * 10 + 0.1, "name": "worker-holdp",
                    "status": "idle", "seq": i, "enq_wall": 1000.0 + i * 10}) + "\n"
        for i in range(12)))
    (OUT / "worker-holdp.md").write_text("# worker-holdp\n\np75 result\n")
    hpw, hp_sent = hold_case("holdp75", 0.05, 2.0,
                             {"w9:pHP": hold_pane("worker-holdp"),
                              "w9:pHQ": hold_pane("worker-holdq")})
    hpw.meter_path = fake_meter
    hpw._seed_hold_samples()
    hp_n = len(hpw.hold_samples)
    hp_p75 = hpw._p75(hpw.hold_samples) if hpw.hold_samples else -1
    hp_eff = hpw._effective_hold()
    hpw.meter_path = TMP / "meter.selftest-holdp75.jsonl"
    hpw.meter_path.unlink(missing_ok=True)  # seeded samples stay in-memory
    hpw.ingest("w9:pHP", "idle")
    hp_entry = hpw.pending.get("worker-holdp", {})
    hp_gap = (hp_entry.get("fire_wall", 0) - hp_entry.get("enq_wall", 0)) \
        if isinstance(hp_entry.get("fire_wall"), (int, float)) else -1
    time.sleep(0.25)  # > clamped 0.1s cap, << 2.0s policy cap; sibling working
    hpw.run_timers()
    check("p75 clamp < default when >=10 seeded samples (fake meter file under drill TMP)",
          hp_n == 12 and abs(hp_p75 - 0.1) < 1e-9 and abs(hp_eff - 0.1) < 1e-9
          and abs(hp_gap - 0.1) < 0.05 and len(hp_sent) == 1,
          f"seeded={hp_n} p75={hp_p75} effective={hp_eff} fire_gap={hp_gap:.3f} "
          f"policy_cap=2.0 coalesce=0.05 sent={len(hp_sent)}")
    hold_cleanup(hpw, ("worker-holdp",))
    fake_meter.unlink(missing_ok=True)

    _hold_env_old = os.environ.get("HERDR_WATCH_HOLD_MAX_MS")
    try:
        def _env_hold(raw):
            if raw is None:
                os.environ.pop("HERDR_WATCH_HOLD_MAX_MS", None)
            else:
                os.environ["HERDR_WATCH_HOLD_MAX_MS"] = raw
            return _hold_max_s()
        _env_ok = (_env_hold("120000") == 120.0 and _env_hold("0") == 0.0
                   and _env_hold("45000") == 45.0 and _env_hold(None) == 120.0
                   and _env_hold("bogus") == 120.0 and _env_hold("-5") == 120.0
                   and _env_hold("1.5") == 120.0)
        _hold_finite_ok = (_env_hold("nan") == 120.0 and _env_hold("+inf") == 120.0
                           and _env_hold("1e400") == 120.0)
    finally:
        if _hold_env_old is None:
            os.environ.pop("HERDR_WATCH_HOLD_MAX_MS", None)
        else:
            os.environ["HERDR_WATCH_HOLD_MAX_MS"] = _hold_env_old
    check("HERDR_WATCH_HOLD_MAX_MS env: 0/valid honored, invalid/negative -> 120s policy default",
          _env_ok, "120000->120 0->0 45000->45 unset/bogus/-5/1.5->120")
    check("_hold_max_s nan/+inf/1e400 -> default 120s, import safe",
          _hold_finite_ok, "nan/+inf/1e400->120")

    # 34. P2-6 log rotation (>10MB policy, single .1, failure swallowed) and
    #     save/load failure WARN logging (no crash, defaults stand).
    _real_log34 = globals()["LOG"]
    rot_log = TMP / "herdr-watch.selftest-rotate.log"
    rot_log.write_bytes(b"ROTATE-MARKER\n" + b"x" * LOG_ROTATE_BYTES)
    Path(str(rot_log) + ".1").write_text("old backup\n")
    globals()["LOG"] = rot_log
    try:
        log("after-rotate-marker", "w9:pSelf")
    finally:
        globals()["LOG"] = _real_log34
    rot_backup = Path(str(rot_log) + ".1")
    rot_backup_head = rot_backup.read_bytes()[:32] if rot_backup.exists() else b""
    rot_fresh = rot_log.read_text(errors="replace") if rot_log.exists() else ""
    rot_ok = (rot_backup.exists() and rot_backup.stat().st_size > LOG_ROTATE_BYTES
              and rot_backup_head.startswith(b"ROTATE-MARKER")
              and "after-rotate-marker" in rot_fresh and "ROTATE-MARKER" not in rot_fresh
              and rot_log.stat().st_size < LOG_ROTATE_BYTES)
    rot_log.unlink(missing_ok=True)
    rot_backup.unlink(missing_ok=True)
    # Rotation failure (.1 is a directory): dropped silently, append lands.
    rot2_log = TMP / "herdr-watch.selftest-rotate2.log"
    rot2_log.write_bytes(b"ROTATE2-MARKER\n" + b"y" * LOG_ROTATE_BYTES)
    Path(str(rot2_log) + ".1").mkdir(exist_ok=True)
    globals()["LOG"] = rot2_log
    rot2_raised = None
    try:
        log("after-rotate2-marker", "w9:pSelf")
    except Exception as error:  # noqa: BLE001 - asserted below
        rot2_raised = error
    finally:
        globals()["LOG"] = _real_log34
    rot2_ok = (rot2_raised is None and rot2_log.exists()
               and "after-rotate2-marker" in rot2_log.read_text(errors="replace"))
    rot2_log.unlink(missing_ok=True)
    Path(str(rot2_log) + ".1").rmdir()

    sfw, _sfw_sent = fake_watcher("savefail", {}, {})
    sf_blocker = TMP / "selftest-savefail-blocker"
    sf_blocker.write_text("not a directory\n")
    sfw.state_path = sf_blocker / "state.json"
    try:
        _log_before34 = LOG.read_text(errors="replace")
    except OSError:
        _log_before34 = ""
    sf_raised = None
    try:
        sfw._save_state()
    except Exception as error:  # noqa: BLE001 - asserted below
        sf_raised = error
    try:
        _log_after34 = LOG.read_text(errors="replace")
    except OSError:
        _log_after34 = ""
    sf_ok = sf_raised is None and "WARN state save failed" in _log_after34[len(_log_before34):]
    sf_blocker.unlink(missing_ok=True)

    lfw, _lfw_sent = fake_watcher("loadfail", {}, {})
    lfw.state_path.write_text("not json{{")
    try:
        _log_before34b = LOG.read_text(errors="replace")
    except OSError:
        _log_before34b = ""
    lf_raised = None
    try:
        lfw._load_state()
    except Exception as error:  # noqa: BLE001 - asserted below
        lf_raised = error
    try:
        _log_after34b = LOG.read_text(errors="replace")
    except OSError:
        _log_after34b = ""
    lf_ok = (lf_raised is None and lfw.panes == {} and lfw.announced == {}
             and "WARN state load failed" in _log_after34b[len(_log_before34b):])
    lfw.state_path.unlink(missing_ok=True)
    check(">10MB rotates once; save/load failure logged not swallowed",
          rot_ok and rot2_ok and sf_ok and lf_ok,
          f"rotate_ok={rot_ok} rotate_fail_swallowed={rot2_ok} "
          f"save_logged={sf_ok} ({sf_raised!r}) load_logged={lf_ok} ({lf_raised!r}) "
          f"limit={LOG_ROTATE_BYTES}")

    # 35. P2-6 ensure_watcher: survival sleep(0.6) outside the flock (stub
    #     lock/sleep order recording; sleep probes lock-free with LOCK_NB),
    #     and the /proc cmdline survival check (_pid_is_our_watcher) present.
    ensure_real_globals = {name: globals()[name] for name in
                           ("TMP", "read_pid", "pid_alive", "_pid_is_our_watcher",
                            "watcher_log_file", "dead_file", "pid_file", "self_ws")}
    ensure_real_flock = fcntl.flock
    ensure_real_popen = subprocess.Popen
    ensure_real_sleep = time.sleep
    ensure_tmp = TMP / "selftest-ensure-tmp"
    shutil.rmtree(ensure_tmp, ignore_errors=True)
    ensure_tmp.mkdir(parents=True, exist_ok=True)
    ensure_events: list = []
    ensure_free: dict = {}

    def _ensure_flock(fd, op):
        ensure_events.append(("flock", op))
        return ensure_real_flock(fd, op)

    class _FakeChild:
        pid = 999001

    def _ensure_popen(cmd, **_kw):
        ensure_events.append(("spawn", list(cmd)))
        return _FakeChild()

    def _ensure_sleep(seconds):
        ensure_events.append(("sleep", seconds))
        try:
            with (ensure_tmp / "orq.lock").open("a") as probe:
                try:
                    ensure_real_flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    ensure_free["free"] = True
                    ensure_real_flock(probe, fcntl.LOCK_UN)
                except BlockingIOError:
                    ensure_free["free"] = False
        except OSError:
            ensure_free["free"] = False

    ensure_result = ensure_pid_text = ""
    try:
        globals().update({
            "TMP": ensure_tmp,
            "read_pid": lambda pane: None,
            "pid_alive": lambda pid: False,
            "_pid_is_our_watcher": lambda pid, pane: False,
            "watcher_log_file": lambda pane: ensure_tmp / "watcher.log",
            "dead_file": lambda pane: ensure_tmp / "watcher.dead",
            "pid_file": lambda pane: ensure_tmp / "watcher.pid",
            "self_ws": lambda: "ws-test",
        })
        fcntl.flock = _ensure_flock
        subprocess.Popen = _ensure_popen  # type: ignore[misc]
        time.sleep = _ensure_sleep
        ensure_result = ensure_watcher("w9:pEnsure")
        ensure_pid_text = (ensure_tmp / "watcher.pid").read_text() \
            if (ensure_tmp / "watcher.pid").exists() else ""
    finally:
        globals().update(ensure_real_globals)
        fcntl.flock = ensure_real_flock
        subprocess.Popen = ensure_real_popen  # type: ignore[misc]
        time.sleep = ensure_real_sleep
        shutil.rmtree(ensure_tmp, ignore_errors=True)
    _ev_kinds = [kind for kind, _detail in ensure_events]
    _src35 = Path(__file__).read_text()
    _ensure_seg = _src35[_src35.index("def ensure_watcher"):_src35.index("def cmd_spawn")]
    _survive_ok = ("_pid_is_our_watcher(pid, pane)" in _ensure_seg
                   and "/proc/" in _src35[_src35.index("def _pid_is_our_watcher"):
                                           _src35.index("def watcher_dead")])
    check("ensure_watcher sleep(0.6) outside flock (stub lock/sleep order recording)",
          ensure_result == "watcher started (pid 999001)" and ensure_pid_text == "999001"
          and _ev_kinds == ["flock", "spawn", "sleep"] and ensure_free.get("free") is True
          and _survive_ok,
          f"result={ensure_result!r} events={_ev_kinds} lock_free_during_sleep={ensure_free} "
          f"cmdline_survival_present={_survive_ok}")

    # 36. P2-6 doctor bounded tail: _tail_lines helper exact on a >200-line
    #     fixture, doctor subscription semantics over the last 200 only
    #     (in -> OK, absent/early-only/missing -> WARN), no LOG.read_text in doctor.
    tail_fixture = TMP / "herdr-watch.selftest-tail.log"
    def _tail_fixture(marker_line):
        lines = []
        for i in range(1, 501):
            lines.append("[w9:pSelf] subscribed to w9:p2" if i == marker_line else f"line {i}")
        tail_fixture.write_text("\n".join(lines) + "\n")
    _tail_fixture(450)
    tail_lines = _tail_lines(tail_fixture, 200)
    tail_helper_ok = (len(tail_lines) == 200 and tail_lines[0] == "line 301"
                      and tail_lines[-1] == "line 500"
                      and any("[w9:pSelf] subscribed to" in line for line in tail_lines)
                      and _tail_lines(tail_fixture, 0) == [])
    _src36 = Path(__file__).read_text()
    _doctor_seg = _src36[_src36.index("def cmd_doctor"):_src36.index("def shutil_which")]
    tail_grep_ok = "LOG.read_text" not in _doctor_seg and "_tail_lines(LOG" in _doctor_seg

    tail_real = {name: globals()[name] for name in
                 ("caller_role", "self_pane", "self_ws", "read_pid", "watcher_dead",
                  "pid_alive", "agent_rows", "load_registry", "read_allow", "LOG")}
    try:
        globals().update({
            "caller_role": lambda: "worker",
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: "",
            "read_pid": lambda pane: None,
            "watcher_dead": lambda pane: None,
            "pid_alive": lambda pid: False,
            "agent_rows": lambda *a, **k: [],
            "load_registry": lambda: {},
            "read_allow": lambda pane: [],
            "LOG": tail_fixture,
        })
        def _doctor_tail_run():
            _out = io.StringIO()
            with contextlib.redirect_stdout(_out):
                cmd_doctor(None)
            return _out.getvalue()
        _tail_fixture(450)  # in last 200
        tail_doc_in = _doctor_tail_run()
        _tail_fixture(10)  # subscription only before the last 200
        tail_doc_early = _doctor_tail_run()
        globals()["LOG"] = TMP / "herdr-watch.selftest-tail-missing.log"
        tail_doc_missing = _doctor_tail_run()
    finally:
        globals().update(tail_real)
        tail_fixture.unlink(missing_ok=True)
    _tail_label = "watcher log has a subscription for w9:pSelf"
    check("doctor-tail: bounded last-200 (in-last200 detected; absent/OSError warned; helper exact)",
          tail_helper_ok and tail_grep_ok
          and f"OK   {_tail_label}" in tail_doc_in
          and f"WARN {_tail_label}" in tail_doc_early
          and f"WARN {_tail_label}" in tail_doc_missing,
          f"helper_first={tail_lines[0] if tail_lines else None!r} helper_n={len(tail_lines)} "
          f"grep_no_full_read={tail_grep_ok} in_ok={f'OK   {_tail_label}' in tail_doc_in} "
          f"early_warn={f'WARN {_tail_label}' in tail_doc_early} "
          f"missing_warn={f'WARN {_tail_label}' in tail_doc_missing}")

    # 37. P2-3 doctor shell-block hash WARN (never FAIL): real six identical
    #     -> OK; a mutated temp copy -> WARN naming the profile. Helper-level
    #     plus full doctor runs under stubbed pane/registry globals.
    shell_real_hashes, shell_real_bad = _shell_block_state(AGENTS)
    shell_tmp = TMP / "selftest-shell-agents"
    shutil.rmtree(shell_tmp, ignore_errors=True)
    shell_tmp.mkdir(parents=True, exist_ok=True)
    for _role in (*ROLES, "angel"):
        shutil.copy(AGENTS / f"{_role}.md", shell_tmp / f"{_role}.md")
    _worker_text = (shell_tmp / "worker.md").read_text()
    _sh_start = _worker_text.index("## Shell")
    _sh_nxt = _worker_text.find("\n## ", _sh_start)
    _sh_end = _sh_nxt if _sh_nxt >= 0 else len(_worker_text)
    _sh_seg = _worker_text[_sh_start:_sh_end].replace("rtk", "XXX", 1)
    (shell_tmp / "worker.md").write_text(_worker_text[:_sh_start] + _sh_seg + _worker_text[_sh_end:])
    shell_mut_hashes, shell_mut_bad = _shell_block_state(shell_tmp)

    shell_real_globals = {name: globals()[name] for name in
                          ("caller_role", "self_pane", "self_ws", "read_pid", "watcher_dead",
                           "pid_alive", "agent_rows", "load_registry", "read_allow", "AGENTS")}
    try:
        globals().update({
            "caller_role": lambda: "worker",
            "self_pane": lambda: "w9:pSelf",
            "self_ws": lambda: "",
            "read_pid": lambda pane: None,
            "watcher_dead": lambda pane: None,
            "pid_alive": lambda pid: False,
            "agent_rows": lambda *a, **k: [],
            "load_registry": lambda: {},
            "read_allow": lambda pane: [],
        })
        def _doctor_shell_run(agents_root):
            globals()["AGENTS"] = agents_root
            _out = io.StringIO()
            with contextlib.redirect_stdout(_out):
                cmd_doctor(None)
            return _out.getvalue()
        shell_doc_real = _doctor_shell_run(shell_real_globals["AGENTS"])
        shell_doc_mut = _doctor_shell_run(shell_tmp)
    finally:
        globals().update(shell_real_globals)
        shutil.rmtree(shell_tmp, ignore_errors=True)
    check("doctor shell-block hash: real six identical -> OK; mutated temp copy -> WARN names it",
          len(shell_real_hashes) == 6 and shell_real_bad == []
          and len(set(shell_real_hashes.values())) == 1
          and shell_mut_bad == ["worker"]
          and "OK   shell-block sha256 identical across six profiles" in shell_doc_real
          and "WARN shell-block sha256 identical across six profiles: worker divergent/missing" in shell_doc_mut
          and "FAIL shell-block" not in shell_doc_real + shell_doc_mut,
          f"real_bad={shell_real_bad} mut_bad={shell_mut_bad} "
          f"real_hash={next(iter(shell_real_hashes.values()), '')[:8]} "
          f"doc_real_ok={'OK   shell-block sha256 identical' in shell_doc_real} "
          f"doc_mut_warn={'WARN shell-block sha256 identical across six profiles: worker' in shell_doc_mut}")

    # 38. P2-6 prune-dedupe evidence: manual cmd_prune capture vs the
    #     sweep_idle Namespace capture (S6 pattern, section 23 stubs reused)
    #     run through real cmd_prune, on the same fake 2-workspace rows.
    def _orphans38(text):
        slugs = set()
        in_orph = False
        for line in text.splitlines():
            if line.startswith("orphan families"):
                in_orph = True
                continue
            if in_orph:
                if line.startswith("  --apply"):
                    break
                if line.startswith("  ") and line.strip():
                    slugs.add(line.strip().split()[0])
                elif line.strip():
                    break
        return slugs

    rows38 = [prune_row("worker-alpha", "ws-a", "w9:pA1", "sid-alpha"),
              prune_row("worker-beta", "ws-b", "w9:pB1", "sid-beta"),
              prune_row("worker-gamma", "ws-a", "w9:pG1", "sid-gamma", "working")]
    try:
        prune_setup(rows38, rows38, ws_value="ws-a")
        _out38 = io.StringIO()
        with contextlib.redirect_stdout(_out38):
            cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                         idle_hours=2.0, all_workspaces=False))
        manual_scoped38 = _orphans38(_out38.getvalue())
        prune_setup(rows38, rows38, ws_value="ws-a")
        _out38 = io.StringIO()
        with contextlib.redirect_stdout(_out38):
            cmd_prune(argparse.Namespace(apply=False, close_orphans=False, older_than=1.0,
                                         idle_hours=2.0, all_workspaces=True))
        manual_global38 = _orphans38(_out38.getvalue())

        captured38: list = []
        real_prune38 = globals()["cmd_prune"]

        def _capturing38(ns):
            captured38.append(ns)
            return 0

        globals()["cmd_prune"] = _capturing38
        try:
            sweep_idle("ws-a")
            sweep_idle("")
        finally:
            globals()["cmd_prune"] = real_prune38
        prune_setup(rows38, rows38, ws_value="ws-a")
        _out38 = io.StringIO()
        with contextlib.redirect_stdout(_out38):
            cmd_prune(captured38[0])
        sweep_scoped38 = _orphans38(_out38.getvalue())
        prune_setup(rows38, rows38, ws_value="ws-a")
        _out38 = io.StringIO()
        with contextlib.redirect_stdout(_out38):
            cmd_prune(captured38[1])
        sweep_global38 = _orphans38(_out38.getvalue())
        dedupe_ok38 = (manual_scoped38 == sweep_scoped38 == {"alpha"}
                       and manual_global38 == sweep_global38 == {"alpha", "beta"}
                       and [(c.workspace, c.all_workspaces) for c in captured38]
                       == [("ws-a", False), ("", True)])
    finally:
        globals().update(prune_real)
        shutil.rmtree(prune_tmp, ignore_errors=True)
    check("prune dedupe evidence: manual capture == sweep_idle-Namespace capture orphans on same fake 2-ws rows",
          dedupe_ok38,
          f"manual_scoped={sorted(manual_scoped38)} sweep_scoped={sorted(sweep_scoped38)} "
          f"manual_global={sorted(manual_global38)} sweep_global={sorted(sweep_global38)} "
          f"captured={[(c.workspace, c.all_workspaces) for c in captured38]}")

    # 39. wakefix D1: two-watcher scoping. Empty allow admits/subscribes to
    # nobody but self; a non-empty allow is unchanged. (Spawn appends only
    # to the spawner's list: see the extended spawn check in section 26.)
    wf_agents = [
        {"pane_id": "w9:wfA", "name": "foreman-wfa", "agent_status": "idle", "workspace_id": "w9"},
        {"pane_id": "w9:wfA1", "name": "worker-wfa", "agent_status": "working", "workspace_id": "w9"},
        {"pane_id": "w9:sib1", "name": "worker-sib", "agent_status": "working", "workspace_id": "w9"},
        {"pane_id": "w9:wfB", "name": "foreman-wfb", "agent_status": "idle", "workspace_id": "w9"},
        {"pane_id": "w9:wfB1", "name": "worker-wfb", "agent_status": "working", "workspace_id": "w9"},
    ]
    wf_real_herdr = globals()["herdr_json"]
    globals()["herdr_json"] = lambda *a, **k: {"result": {"snapshot": {"agents": wf_agents}}}
    try:
        wf_a = Watcher("w9:wfA", "w9", allow=["w9:wfA1"])
        wf_a.state_path = TMP / "herdr-watch-state.selftest-wakefix-a.json"
        wf_a.refresh()
        check("wakefix D1: non-empty allow admits only listed child + self",
              sorted(wf_a.panes) == ["w9:wfA", "w9:wfA1"] and wf_a.watched_ids() == ["w9:wfA1"],
              f"panes={sorted(wf_a.panes)} watched={wf_a.watched_ids()}")
        wf_b = Watcher("w9:wfB", "w9", allow=[])
        wf_b.state_path = TMP / "herdr-watch-state.selftest-wakefix-b.json"
        wf_b.refresh()
        check("wakefix D1: empty allow admits/subscribes to no sibling panes",
              sorted(wf_b.panes) == ["w9:wfB"] and wf_b.watched_ids() == [],
              f"panes={sorted(wf_b.panes)} watched={wf_b.watched_ids()}")
        wf_b.panes["w9:sib1"] = {"name": "worker-sib", "status": "working", "named": True}
        check("wakefix D1: watched_ids re-checks allow (stale sibling not subscribed)",
              wf_b.watched_ids() == [], f"watched={wf_b.watched_ids()}")
        # D1 tick-level: tick reloads allow from the list file, reconcile ->
        # _refresh drops disallowed retained panes from self.panes itself
        # (merged excludes them), so settle/GONE consumers never see them.
        wf_subs: list = []

        def wf_stub_subscribe(wref):
            def _go():
                wf_subs.append((wref.pane, wref.watched_ids()))
                wref.subscribed = wref.watched_ids()
            return _go

        list_file("w9:wfA").parent.mkdir(parents=True, exist_ok=True)
        list_file("w9:wfA").write_text("w9:wfA1\n")
        list_file("w9:wfB").write_text("")
        wf_a.subscribe = wf_stub_subscribe(wf_a)
        wf_b.subscribe = wf_stub_subscribe(wf_b)
        wf_b.subscribed = ["w9:sib1"]
        wf_a.tick()
        wf_b.tick()
        check("wakefix D1: tick two-watcher panes clean (sibling dropped, listed child kept)",
              sorted(wf_a.panes) == ["w9:wfA", "w9:wfA1"]
              and wf_a.watched_ids() == ["w9:wfA1"] and wf_a.subscribed == ["w9:wfA1"]
              and sorted(wf_b.panes) == ["w9:wfB"] and wf_b.watched_ids() == []
              and wf_b.subscribed == [] and ("w9:wfB", []) in wf_subs,
              f"a_panes={sorted(wf_a.panes)} a_sub={wf_a.subscribed} "
              f"b_panes={sorted(wf_b.panes)} b_sub={wf_b.subscribed} subs={wf_subs}")
        # D2 integration: watcher constructed from its list file alone (no
        # hand-set allow); empty file admits self only. Then the spawn
        # append (cmd_spawn :859-860 shape) is picked up by the live
        # watcher's next tick reload with no hand-set allow.
        list_file("w9:wfB").write_text("")
        wf_live = Watcher("w9:wfB", "w9")
        wf_live.state_path = TMP / "herdr-watch-state.selftest-wakefix-live.json"
        wf_live.refresh()
        check("wakefix D2: watcher from empty list file admits self only (no hand-set allow)",
              wf_live.allow == [] and sorted(wf_live.panes) == ["w9:wfB"]
              and wf_live.watched_ids() == [],
              f"allow={wf_live.allow} panes={sorted(wf_live.panes)} watched={wf_live.watched_ids()}")
        wf_live.subscribe = wf_stub_subscribe(wf_live)
        with list_file("w9:wfB").open("a") as wf_handle:
            wf_handle.write("w9:wfB1\n")
        wf_live.tick()
        check("wakefix D2: spawn append -> live watcher tick admits child (no hand-set allow)",
              wf_live.allow == ["w9:wfB1"] and "w9:wfB1" in wf_live.panes
              and wf_live.watched_ids() == ["w9:wfB1"] and wf_live.subscribed == ["w9:wfB1"],
              f"allow={wf_live.allow} panes={sorted(wf_live.panes)} sub={wf_live.subscribed}")
        list_file("w9:wfA").unlink(missing_ok=True)
        list_file("w9:wfB").unlink(missing_ok=True)
    finally:
        globals()["herdr_json"] = wf_real_herdr

    # 39b. wakefix D2: announced only after a proved delivery. A working own
    # pane defers unannounced to the outbox; idle + seq proof announces once;
    # status transition also proves; error envelope / no proof do not.
    wf_d = Watcher("w9:wfD", "", allow=["w9:wfD1"])
    wf_d.state_path = TMP / "herdr-watch-state.selftest-wakefix-d.json"
    wf_d.state_path.unlink(missing_ok=True)
    wf_d.inbox_path = TMP / "wake-inbox.selftest-wakefix-d.md"
    wf_d.inbox_path.unlink(missing_ok=True)
    wf_d.meter_path = TMP / "meter.selftest-wakefix-d.jsonl"
    wf_d.meter_path.unlink(missing_ok=True)
    wf_d.proof_wait_s = 0.3
    wf_seq = {"foreman-wfd": 10}
    wf_d.read_seq = lambda name: wf_seq.get(name)
    wf_d.refresh = lambda: None
    wf_d.panes = {"w9:wfD": {"name": "foreman-wfd", "status": "working", "named": True},
                  "w9:wfD1": {"name": "worker-wfd", "status": "idle", "named": True}}
    wf_prompts: list = []
    wf_mode = {"kind": "ok"}

    def wf_run(cmd, timeout=60, cwd=None):
        wf_prompts.append(list(cmd))
        if wf_mode["kind"] == "error":
            return subprocess.CompletedProcess(
                cmd, 0, stdout='{"error": {"message": "agent_blocked"}}', stderr="")
        if wf_mode["kind"] == "seq":
            wf_seq["foreman-wfd"] = wf_seq.get("foreman-wfd", 10) + 1
        return subprocess.CompletedProcess(
            cmd, 0, stdout='{"result": {"agent": {"pane_id": "w9:wfD"}}}', stderr="")

    wf_real_run = globals()["run"]
    globals()["run"] = wf_run
    wf_d.deliver = wf_d._deliver
    (OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.enqueue("worker-wfd", "done")  # buffered: own pane working
    wf_d.flush()  # hold-expiry attempt while own pane still working
    check("wakefix D2: busy target stays unannounced + queued, no prompt sent",
          not wf_prompts and "worker-wfd" not in wf_d.announced and len(wf_d.outbox) == 1,
          f"prompts={len(wf_prompts)} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    wf_mode["kind"] = "seq"
    wf_d.panes["w9:wfD"]["status"] = "idle"
    if wf_d.outbox:
        wf_d.outbox[0]["next"] = 0.0
    wf_d.drain_outbox()
    check("wakefix D2: idle delivery with seq proof announces exactly once",
          len(wf_prompts) == 1 and not wf_d.outbox
          and wf_d.announced.get("worker-wfd") == wf_d.report_head("worker-wfd")["mtime"],
          f"prompts={len(wf_prompts)} announced={wf_d.announced}")
    wf_mode["kind"] = "ok"
    wf_calls = {"n": 0}

    def wf_status_refresh():
        wf_calls["n"] += 1  # call 1 = _deliver entry refresh (keep idle); polls flip
        if wf_calls["n"] > 1:
            wf_d.panes["w9:wfD"]["status"] = "working"

    wf_d.refresh = wf_status_refresh
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_before = len(wf_prompts)
    wf_status_ok = wf_d._deliver("wake status proof")
    check("wakefix D2: clean prompt with status-transition proof delivers",
          wf_status_ok is True and len(wf_prompts) == wf_before + 1,
          f"ok={wf_status_ok} prompts={len(wf_prompts) - wf_before}")
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_mode["kind"] = "error"
    wf_before = len(wf_prompts)
    wf_error_ok = wf_d._deliver("wake error")
    check("wakefix D2: prompt error-envelope fails (existing 2-attempt policy)",
          wf_error_ok is False and len(wf_prompts) == wf_before + 2,
          f"ok={wf_error_ok} prompts={len(wf_prompts) - wf_before}")
    wf_mode["kind"] = "ok"
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_before = len(wf_prompts)
    wf_unproven_ok = wf_d._deliver("wake unproven")
    check("wakefix D2: clean prompt without turn proof is not delivered, one prompt",
          wf_unproven_ok is False and len(wf_prompts) == wf_before + 1,
          f"ok={wf_unproven_ok} prompts={len(wf_prompts) - wf_before}")
    # B2: cached snapshot says idle, but the _deliver entry refresh flips
    # own to working -> no prompt, False, flush queues it unannounced.
    (OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes = {"w9:wfD": {"name": "foreman-wfd", "status": "idle", "named": True},
                  "w9:wfD1": {"name": "worker-wfd", "status": "idle", "named": True}}
    wf_d.refresh = lambda: wf_d.panes["w9:wfD"].update(status="working")
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix B2: stale-idle snapshot, entry refresh working -> no prompt, queued unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # B1: own pane absent/unknown at _deliver; refresh stub flips it to
    # working (the clean-envelope stub is installed but must not be called)
    # -> False, zero prompts, zero announced, outbox entry retained.
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes.pop("w9:wfD", None)

    def wf_absent_refresh():
        wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}

    wf_d.refresh = wf_absent_refresh
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix B1: absent own pane, refresh flips working -> False, no prompt, retained unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # D pack:52a: entry refresh raises while cache says idle -> fail closed
    # (never fall through to cached panes): 0 prompts, retained unannounced.
    (OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes = {"w9:wfD": {"name": "foreman-wfd", "status": "idle", "named": True},
                  "w9:wfD1": {"name": "worker-wfd", "status": "idle", "named": True}}

    def wf_raise_refresh():
        raise OrqError("pane list unavailable")

    wf_d.refresh = wf_raise_refresh
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix D pack52: entry refresh raises -> no prompt, retained unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # D pack:52b: entry refresh leaves own pane absent (cached idle gone)
    # -> unknown-after-refresh defer: 0 prompts, retained unannounced.
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_mode["kind"] = "ok"
    wf_d.panes = {"w9:wfD": {"name": "foreman-wfd", "status": "idle", "named": True},
                  "w9:wfD1": {"name": "worker-wfd", "status": "idle", "named": True}}

    def wf_absent_after_refresh():
        wf_d.panes.pop("w9:wfD", None)

    wf_d.refresh = wf_absent_after_refresh
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "done")
    check("wakefix D pack52: entry refresh leaves own absent -> no prompt, retained unannounced",
          len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
          and "worker-wfd" not in wf_d.announced,
          f"prompts={len(wf_prompts) - wf_before} outbox={len(wf_d.outbox)} announced={wf_d.announced}")
    # D6: direct _deliver while working (clean envelope installed) -> False, 0 prompts.
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}
    wf_mode["kind"] = "ok"
    wf_before = len(wf_prompts)
    wf_direct_ok = wf_d._deliver("wake direct busy")
    check("wakefix D6: direct _deliver while working -> False, zero prompts",
          wf_direct_ok is False and len(wf_prompts) == wf_before,
          f"ok={wf_direct_ok} prompts={len(wf_prompts) - wf_before}")
    # D3: blocked settle flushes at once (enqueue bypass), but _deliver=False
    # on own-working must queue unannounced (flush outbox path), then a later
    # idle drain announces exactly once.
    (OUT / "worker-wfd.md").write_text("status: done\nDid the wakefix delivery work.\n")
    wf_d.announced.pop("worker-wfd", None)
    wf_d.outbox.clear()
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "working", "named": True}
    wf_mode["kind"] = "ok"
    wf_before = len(wf_prompts)
    wf_d.enqueue("worker-wfd", "blocked")
    wf_blocked_queued = (len(wf_prompts) == wf_before and len(wf_d.outbox) == 1
                         and "worker-wfd" not in wf_d.announced)
    wf_d.panes["w9:wfD"]["status"] = "idle"
    wf_mode["kind"] = "seq"
    if wf_d.outbox:
        wf_d.outbox[0]["next"] = 0.0
    wf_before = len(wf_prompts)
    wf_d.drain_outbox()
    check("wakefix D3: blocked settle while own working queued unannounced, idle drain announces once",
          wf_blocked_queued and len(wf_prompts) == wf_before + 1 and not wf_d.outbox
          and wf_d.announced.get("worker-wfd") == wf_d.report_head("worker-wfd")["mtime"],
          f"queued={wf_blocked_queued} prompts={len(wf_prompts) - wf_before} announced={wf_d.announced}")
    # D4: drain_outbox breaks after the first False (existing loop), so one
    # pass pays at most one proof poll; the second due entry is untouched.
    wf_d.announced.pop("worker-wfd", None)
    wf_d.refresh = lambda: None
    wf_d.panes["w9:wfD"] = {"name": "foreman-wfd", "status": "idle", "named": True}
    wf_mode["kind"] = "ok"
    wf_d.outbox = [{"message": "wake drain first", "announced": [], "attempts": 0, "next": 0.0},
                   {"message": "wake drain second", "announced": [], "attempts": 0, "next": 0.0}]
    wf_before = len(wf_prompts)
    wf_d.drain_outbox()
    check("wakefix D4: drain stops after first unproven False (one proof poll per pass)",
          len(wf_prompts) == wf_before + 1 and len(wf_d.outbox) == 2
          and wf_d.outbox[0]["attempts"] == 1 and wf_d.outbox[1]["attempts"] == 0,
          f"prompts={len(wf_prompts) - wf_before} outbox={[(e['attempts']) for e in wf_d.outbox]}")
    wf_d.outbox.clear()
    globals()["run"] = wf_real_run
    (OUT / "worker-wfd.md").unlink(missing_ok=True)
    wf_d.state_path.unlink(missing_ok=True)
    wf_d.inbox_path.unlink(missing_ok=True)
    wf_d.meter_path.unlink(missing_ok=True)

    # 39c. wakefix D3: verdict-first report never invents status:blocked;
    # HEAD at line 14 (past the old windows) is found in the bounded head.
    wf_hash = "abcdef0123456789abcdef0123456789abcdef01"
    wf_lines = (["verdict: blocked - apply 1 score correction before overall"]
                + [f"detail line {index}" for index in range(2, 14)]
                + [f"HEAD: {wf_hash}", "worktree: /tmp/opencode/wakefix-fixture"])
    (OUT / "worker-wf-verdict.md").write_text("\n".join(wf_lines) + "\n")
    wf_verdict_msg, _wf_verdict_announced = wf_d.compose_wake("worker-wf-verdict", "done")
    check("wakefix D3: verdict-first keeps event status + verdict summary, finds late head/worktree",
          "status: blocked" not in wf_verdict_msg.split("\n")
          and "status: done" in wf_verdict_msg.split("\n")
          and "summary: verdict: blocked - apply 1 score correction before overall" in wf_verdict_msg.split("\n")
          and f"head: {wf_hash}" in wf_verdict_msg
          and "worktree: /tmp/opencode/wakefix-fixture" in wf_verdict_msg,
          wf_verdict_msg.replace("\n", " | "))
    (OUT / "worker-wf-verdict.md").unlink(missing_ok=True)
    (OUT / "worker-wf-missing.md").unlink(missing_ok=True)
    # D5: genuine status line 1 wins (first-match parser); a quoted
    # status:/commit/worktree mid-line at line 20 must not become fields,
    # and no genuine HEAD line exists to be found.
    wf_q_hash = "cafebabe1234567"
    wf_q_lines = (["status: done", "Genuine summary line."]
                  + [f"detail line {index}" for index in range(3, 20)]
                  + [f"quoted review: commit {wf_q_hash} worktree: /tmp/quoted-fixture status: blocked"])
    (OUT / "worker-wf-quoted.md").write_text("\n".join(wf_q_lines) + "\n")
    wf_q_msg, _wf_q_announced = wf_d.compose_wake("worker-wf-quoted", "done")
    check("wakefix D5: quoted status/commit in body ignored, no quoted head/worktree/detail",
          "status: done" in wf_q_msg and "status: blocked" not in wf_q_msg
          and "summary: Genuine summary line." in wf_q_msg
          and wf_q_hash not in wf_q_msg and "/tmp/quoted-fixture" not in wf_q_msg
          and "head:" not in wf_q_msg and "worktree:" not in wf_q_msg
          and "detail line 3" not in wf_q_msg,
          wf_q_msg.replace("\n", " | "))
    (OUT / "worker-wf-quoted.md").unlink(missing_ok=True)
    wf_missing_msg, wf_missing_announced = wf_d.compose_wake("worker-wf-missing", "done")
    check("wakefix D3: missing report still safe (status only, nothing announced)",
          wf_missing_msg.split("\n") == [
              f"[herdr event] worker-wf-missing done - report {OUT / 'worker-wf-missing.md'}",
              "status: done"]
          and not wf_missing_announced, repr(wf_missing_msg))

    print("all checks passed" if failures == 0 else f"{failures} check(s) failed")
    return 0 if failures == 0 else 1


# --- entry point ------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orq", description="Herdr orchestration: spawn, brief, watch, retire.")
    sub = parser.add_subparsers(dest="command", required=True)

    spawn = sub.add_parser("spawn", help="new family agent in its own tab")
    spawn.add_argument("role", choices=ROLES)
    spawn.add_argument("slug")
    spawn.add_argument("--model", metavar="PROVIDER/MODEL", default=None)
    spawn.add_argument("--dry-run", action="store_true")
    spawn.add_argument("--no-scope", metavar="REASON", default=None)
    spawn.set_defaults(func=cmd_spawn)

    brief = sub.add_parser("brief", help="write a brief file and print the dispatch line")
    brief.add_argument("role", choices=ROLES)
    brief.add_argument("slug")
    brief.set_defaults(func=cmd_brief)

    dispatch = sub.add_parser("dispatch", help="prompt a live agent, and prove it started")
    dispatch.add_argument("role", choices=ROLES)
    dispatch.add_argument("slug")
    dispatch.set_defaults(func=cmd_dispatch)

    fresh = sub.add_parser("fresh", help="new session in the same pane; refuses mid-slice")
    fresh.add_argument("role", choices=[role for role in ROLES if role != "foreman"])
    fresh.add_argument("slug")
    fresh.add_argument("--keep-old", action="store_true", help="leave the previous session on disk")
    fresh.set_defaults(func=cmd_fresh)

    retire = sub.add_parser("retire", help="close a family's panes, delete its sessions")
    retire.add_argument("target", help="slug, or one agent name")
    retire.add_argument("--force", action="store_true")
    retire.add_argument("--keep-sessions", action="store_true", help="leave the transcripts behind")
    retire.set_defaults(func=cmd_retire)

    prune = sub.add_parser("prune", help="sweep dead agent sessions and stale pane ids")
    prune.add_argument("--apply", action="store_true", help="delete, do not just report")
    prune.add_argument("--close-orphans", action="store_true",
                       help="with --apply, also close the idle panes listed")
    prune.add_argument("--older-than", type=float, default=1.0, metavar="HOURS")
    prune.add_argument("--idle-hours", type=float, default=IDLE, metavar="HOURS",
                       help="leave a family alone until it has been idle this long")
    prune.add_argument("--all-workspaces", action="store_true",
                       help="prune every workspace, not just this pane's (default)")
    prune.set_defaults(func=cmd_prune)

    pack = sub.add_parser("reviewpack", help="the diff as one file for a reviewer")
    pack.add_argument("slug")
    pack.add_argument("rev", nargs="?", default="HEAD")
    pack.add_argument("--repo", default=os.getcwd())
    pack.set_defaults(func=cmd_reviewpack)

    watch = sub.add_parser("watch", help="the event watcher (daemon)")
    watch.add_argument("--pane")
    watch.add_argument("--workspace")
    watch.add_argument("--restart", action="store_true")
    watch.add_argument("--stop", action="store_true")
    watch.add_argument("--selftest", action="store_true")
    watch.add_argument("--print-wake", metavar="AGENT")
    watch.add_argument("--print-wake-status", default=None)
    watch.add_argument("wake_status", nargs="?", default=None, help="status for --print-wake")
    watch.set_defaults(func=cmd_watch)

    status = sub.add_parser("status", help="what is running, and where")
    status.set_defaults(func=cmd_status)

    doctor = sub.add_parser("doctor", help="check the wiring this skill depends on")
    doctor.set_defaults(func=cmd_doctor)

    registry = sub.add_parser("registry", help="read or update one registry record (locked)")
    regsub = registry.add_subparsers(dest="registry_command", required=True)
    reg_get = regsub.add_parser("get", help="print a record, or one key of it, as JSON")
    reg_get.add_argument("slug")
    reg_get.add_argument("key", nargs="?", default=None)
    reg_get.set_defaults(func=cmd_registry_get)
    reg_set = regsub.add_parser("set", help="set one field of a record from a JSON value")
    reg_set.add_argument("slug")
    reg_set.add_argument("key")
    reg_set.add_argument("value", metavar="json-value")
    reg_set.add_argument("--force", action="store_true")
    reg_set.set_defaults(func=cmd_registry_set)
    reg_init = regsub.add_parser("init", help="create a planning registry record")
    reg_init.add_argument("slug")
    reg_init.add_argument("--task", required=True)
    reg_init.set_defaults(func=cmd_registry_init)

    verify = sub.add_parser("verify", help="run acceptance_cmd in the record worktree")
    verify.add_argument("slug")
    verify.add_argument("--timeout", type=_timeout_arg, default=None, metavar="SECONDS",
                        help=f"bound the run in seconds (record acceptance_timeout or 600, max {VERIFY_MAX_TIMEOUT_S})")
    verify.add_argument("--reuse", action="store_true",
                        help="reuse stored verify iff rechecked clean at current HEAD now; refused falls through to a run")
    verify.set_defaults(func=cmd_verify)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except OrqError as error:
        print(f"orq: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
