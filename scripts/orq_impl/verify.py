"""Verify: bounded acceptance_cmd run, reuse check, timeout args.

Extracted from orq.py (batch A). _timeout_ok/_shipped_refusal moved down to
registry.py (see there); VERIFY_MAX_TIMEOUT_S lives there too.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from . import paths, registry

VERIFY_DEFAULT_TIMEOUT_S = 600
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
    if registry.git_dirty(wt):
        return "tree dirty now"
    cur_head = registry.git_head(wt)
    if cur_head != ver.get("head"):
        return f"HEAD moved now (current={cur_head!r} verify={ver.get('head')!r})"
    return None


def _timeout_arg(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    if not registry._timeout_ok(value):
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    return value


def cmd_verify(args) -> int:
    paths.refuse_leaf("run verify")
    registry.validate_slug(args.slug)
    data = registry.load_registry()
    if args.slug not in data:
        raise paths.OrqError(f"no such slug: {args.slug}")
    record = data[args.slug]
    if not isinstance(record, dict):
        raise paths.OrqError(f"registry record is not an object: {args.slug}")
    cmd = record.get("acceptance_cmd")
    if not isinstance(cmd, str) or not cmd:
        message = (
            f"refusing: {args.slug} has no acceptance_cmd; set it with: "
            f"orq registry set {args.slug} acceptance_cmd '\"<command>\"'"
        )
        scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
        if scope.get("acceptance"):
            message += " (scope.acceptance is prose, not runnable)"
        raise paths.OrqError(message)
    wt = record.get("worktree")
    if not wt:
        raise paths.OrqError(f"refusing: {args.slug} has no worktree in registry; verify needs one")
    if not Path(wt).is_dir():
        raise paths.OrqError(f"refusing: worktree for {args.slug} does not exist: {wt}")
    if getattr(args, "reuse", False):
        reason = _reuse_refusal(record, wt)
        if reason is None:
            print(f"verify {args.slug}: reuse (stored verify rechecked clean at current HEAD now; not re-run)")
            return 0
        print(f"verify {args.slug}: reuse refused: {reason}; running")
    cli_timeout = getattr(args, "timeout", None)
    if cli_timeout is not None:
        if not registry._timeout_ok(cli_timeout):
            raise paths.OrqError(f"refusing: --timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {cli_timeout!r}")
        timeout_s = cli_timeout
    elif "acceptance_timeout" in record:
        if not registry._timeout_ok(record.get("acceptance_timeout")):
            raise paths.OrqError(
                f"refusing: {args.slug} acceptance_timeout must be a JSON integer in "
                f"1..{registry.VERIFY_MAX_TIMEOUT_S}, got {record.get('acceptance_timeout')!r}")
        timeout_s = record["acceptance_timeout"]
    else:
        timeout_s = VERIFY_DEFAULT_TIMEOUT_S
    head_pre = registry.git_head(wt)
    dirty_pre = registry.git_dirty(wt)
    _verify_t0 = time.monotonic()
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
    paths.OUT.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    ts = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{int(time.time() * 1000) % 1000:03d}"
    (paths.OUT / f"{args.slug}.verify-{pid}-{ts}.log").write_text(output)
    # Latest copy under the exact old name: the only exact-name reader is the
    # selftest gate check, so base name is kept alongside the per-run copy.
    (paths.OUT / f"{args.slug}.verify.log").write_text(output)
    digest = hashlib.sha256(output.encode()).hexdigest()
    elapsed_s = round(time.monotonic() - _verify_t0, 3)
    exit_code = 124 if timed_out else proc.returncode
    head = registry.git_head(wt)
    dirty = dirty_pre or registry.git_dirty(wt)

    def mutate(data):
        if args.slug not in data:
            raise paths.OrqError(f"no such slug: {args.slug}")
        data[args.slug]["verify"] = {
            "cmd": cmd,
            "exit": exit_code,
            "head": head,
            "head_pre": head_pre,
            "dirty": dirty,
            "timed_out": timed_out,
            "timeout_s": timeout_s,
            "sha256": digest,
            "elapsed_s": elapsed_s,
            "ts": paths.iso(),
        }

    registry.registry_update(mutate)
    print(f"verify {args.slug}: exit {exit_code}")
    for line in output.splitlines()[-5:]:
        print(line)
    return exit_code
