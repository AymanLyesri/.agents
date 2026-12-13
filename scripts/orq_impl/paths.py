"""Path constants and plumbing shared by every orq_impl module.

Extracted from orq.py (batch A); bottom of the DAG: imports no orq_impl module.
__file__ here is scripts/orq_impl/paths.py, so SKILL is parents[2] and ENTRY
(parents[1] / "orq.py") is the resolved shim the watcher daemon re-execs.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

SKILL = Path(__file__).resolve().parents[2]
AGENTS = SKILL / "agents"
ENTRY = Path(__file__).resolve().parents[1] / "orq.py"  # resolved shim path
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
    raw = os.environ.get(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value):
        print(f"orq: warning: invalid {name}={raw!r}; using default {float(default)} (env units)", file=sys.stderr)
        return float(default)
    return value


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
COALESCE = _envnum("HERDR_WATCH_COALESCE_MS", 3000) / 1000
QUIET = _envnum("HERDR_WATCH_QUIET_MS", 1200000) / 1000
QUIET_ROUNDS = 4
MAX_PENDING = 6
STATE_MAX_AGE_S = 6 * 3600  # policy: v2 persisted keys older than this are ignored on load
LOG_ROTATE_BYTES = 10 * 1024 * 1024  # policy: rotate LOG past 10MB to a single .1 backup
BATCH_CAP = 1800
OUTBOX_BACKOFF_BASE_S = 5.0  # policy: first outbox retry delay, doubles per failed attempt
OUTBOX_BACKOFF_CAP_S = 60.0  # policy: outbox retry delay cap
OUTBOX_MAX_ATTEMPTS = 5  # policy: dead-letter the outbox head after this many failed deliveries
OUTBOX_BUSY_DEAD_AGE_S = 30 * 60  # policy: a busy outbox entry older than this dead-letters


def busy_counts() -> bool:
    # Rollback (wakefixv3): ORQ_OUTBOX_BUSY_COUNTS=1 restores counting busy
    # deferrals as attempts. Read dynamically so tests can toggle it.
    return os.environ.get("ORQ_OUTBOX_BUSY_COUNTS") == "1"


def hold_scope_all() -> bool:
    # Rollback (wakefixv3): ORQ_HOLD_SCOPE=all restores the all-pane hold.
    return os.environ.get("ORQ_HOLD_SCOPE") == "all"
TICK = _envnum("ORQ_TICK_S", 10.0)
# Own-pane absence in a snapshot is not death: snapshots arrive as subsets
# (2026-12-05 10:57Z and 11:00Z dropped whole panes and both watchers in the
# workspace exited on it). Only a long run of healthy snapshots with no sign
# of the own pane means the pane really was retired under us.
PANE_MISSING_GRACE = _envnum("HERDR_WATCH_PANE_MISSING_S", 600)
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


def snapshot_agents() -> list:
    return herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])


def lingering(record, live) -> bool:
    return (
        record.get("stage") in ("planning", "working", "review")
        and not any(name in live for name in (record.get("agents") or {}))
    )


def atomic_write(tmp: Path, target: Path, text: str) -> None:
    tmp.write_text(text)
    tmp.replace(target)


def self_pane() -> str:
    return os.environ.get("HERDR_PANE_ID", "")


def self_ws() -> str:
    return os.environ.get("HERDR_WORKSPACE_ID", "")


def require_pane() -> str:
    pane = self_pane()
    if not pane:
        raise OrqError("HERDR_PANE_ID unset: run this from the orchestrator's pane, not a detached shell")
    return pane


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


def delete_session(session: dict) -> bool:
    directory = session.get("directory")
    cwd = Path(directory) if directory and Path(directory).is_dir() else None
    proc = run(["opencode", "session", "delete", session["id"]], timeout=120, cwd=cwd)
    return proc.returncode == 0
