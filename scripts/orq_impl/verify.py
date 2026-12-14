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
    cur_tree = registry.git_tree(wt)
    if not ver.get("tree") or ver.get("tree") != cur_tree:
        return f"verify tree missing/mismatched (verify={ver.get('tree')!r} current={cur_tree!r})"
    return None


def _timeout_arg(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    if not registry._timeout_ok(value):
        raise argparse.ArgumentTypeError(f"timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {text!r}")
    return value


def _acceptance_cmd(record, slug) -> str:
    cmd = record.get("acceptance_cmd")
    if not isinstance(cmd, str) or not cmd:
        message = (
            f"refusing: {slug} has no acceptance_cmd; set it with: "
            f"orq registry set {slug} acceptance_cmd '\"<command>\"'"
        )
        scope = record.get("scope") if isinstance(record.get("scope"), dict) else {}
        if scope.get("acceptance"):
            message += " (scope.acceptance is prose, not runnable)"
        raise paths.OrqError(message)
    return cmd


def _acceptance_timeout(record, slug, cli_timeout=None) -> int:
    if cli_timeout is not None:
        if not registry._timeout_ok(cli_timeout):
            raise paths.OrqError(f"refusing: --timeout must be an integer in 1..{registry.VERIFY_MAX_TIMEOUT_S}, got {cli_timeout!r}")
        return cli_timeout
    if "acceptance_timeout" in record:
        if not registry._timeout_ok(record.get("acceptance_timeout")):
            raise paths.OrqError(
                f"refusing: {slug} acceptance_timeout must be a JSON integer in "
                f"1..{registry.VERIFY_MAX_TIMEOUT_S}, got {record.get('acceptance_timeout')!r}")
        return record["acceptance_timeout"]
    return VERIFY_DEFAULT_TIMEOUT_S


def run_acceptance(cmd, cwd, timeout_s, slug=None) -> dict:
    """Run acceptance_cmd in cwd with the verify timeout/kill rules; write logs iff slug."""
    t0 = time.monotonic()
    proc = subprocess.Popen(
        ["/bin/sh", "-c", cmd], cwd=Path(cwd),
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
    if slug:
        paths.OUT.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        ts = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{int(time.time() * 1000) % 1000:03d}"
        (paths.OUT / f"{slug}.verify-{pid}-{ts}.log").write_text(output)
        # Latest copy under the exact old name: the only exact-name reader is the
        # selftest gate check, so base name is kept alongside the per-run copy.
        (paths.OUT / f"{slug}.verify.log").write_text(output)
    return {
        "cmd": cmd,
        "exit": 124 if timed_out else proc.returncode,
        "timed_out": timed_out,
        "timeout_s": timeout_s,
        "sha256": hashlib.sha256(output.encode()).hexdigest(),
        "elapsed_s": round(time.monotonic() - t0, 3),
        "output": output,
    }


def write_verify_record(slug, **fields) -> None:
    """The only path that writes a verify record (cmd_verify and land)."""
    fields.setdefault("ts", paths.iso())

    def mutate(data):
        if slug not in data:
            raise paths.OrqError(f"no such slug: {slug}")
        if not isinstance(data[slug], dict):
            raise paths.OrqError(f"registry record is not an object: {slug}")
        data[slug]["verify"] = dict(fields)

    registry.registry_update(mutate)


def cmd_verify(args) -> int:
    paths.refuse_leaf("run verify")
    registry.validate_slug(args.slug)
    data = registry.load_registry()
    if args.slug not in data:
        raise paths.OrqError(f"no such slug: {args.slug}")
    record = data[args.slug]
    if not isinstance(record, dict):
        raise paths.OrqError(f"registry record is not an object: {args.slug}")
    cmd = _acceptance_cmd(record, args.slug)
    wt = record.get("worktree")
    if not wt:
        raise paths.OrqError(f"refusing: {args.slug} has no worktree in registry; verify needs one")
    if not Path(wt).is_dir():
        raise paths.OrqError(f"refusing: worktree for {args.slug} does not exist: {wt}")
    if getattr(args, "reuse", False):
        reason = _reuse_refusal(record, wt)
        if reason is None:
            _ver = record.get("verify") if isinstance(record.get("verify"), dict) else {}
            print(f"verify {args.slug}: reuse exit {_ver.get('exit')} head {_ver.get('head')} tree {_ver.get('tree')} worktree {wt} (stored verify rechecked clean at current HEAD now; not re-run)")
            return 0
        print(f"verify {args.slug}: reuse refused: {reason}; running")
    timeout_s = _acceptance_timeout(record, args.slug, getattr(args, "timeout", None))
    head_pre = registry.git_head(wt)
    dirty_pre = registry.git_dirty(wt)
    result = run_acceptance(cmd, wt, timeout_s, slug=args.slug)
    head = registry.git_head(wt)
    dirty = dirty_pre or registry.git_dirty(wt)
    tree = registry.git_tree(wt)
    write_verify_record(
        args.slug, cmd=cmd, exit=result["exit"], head=head, head_pre=head_pre,
        tree=tree, dirty=dirty, timed_out=result["timed_out"],
        timeout_s=timeout_s, sha256=result["sha256"], elapsed_s=result["elapsed_s"])
    print(f"verify {args.slug}: exit {result['exit']} head {head} tree {tree} worktree {wt}")
    for line in result["output"].splitlines()[-5:]:
        print(line)
    return result["exit"]
