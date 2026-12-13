"""Status and doctor.

Extracted from orq.py (batch B). Cross-module names are read via the
defining module (paths./registry./spawn.) at call time.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import paths, registry, spawn


def dead_letter_count(pane: str | None = None) -> int:
    """Rows across wake-dead.<pane>.jsonl files (one pane, or all panes)."""
    seen: set[Path] = set()
    total = 0
    if pane:
        candidates = [paths.TMP / f"wake-dead.{paths.pane_slug(pane)}.jsonl",
                      paths.LEGACY / f"wake-dead.{paths.pane_slug(pane)}.jsonl"]
    else:
        candidates = list(paths.TMP.glob("wake-dead.*.jsonl")) \
            + list(paths.LEGACY.glob("wake-dead.*.jsonl"))
    for path in candidates:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key in seen:
            continue
        seen.add(key)
        try:
            with path.open(errors="replace") as handle:
                total += sum(1 for line in handle if line.strip())
        except OSError:
            continue
    return total


def cmd_status(_args) -> int:
    pane = paths.self_pane()
    ws = paths.self_ws()
    print(f"pane {pane or '-'}  workspace {ws or '-'}")
    pid = paths.read_pid(pane) if pane else None
    dead_line = paths.watcher_dead(pane) if pane else None
    if dead_line:
        print(f"FAIL {dead_line}")
    elif pid and paths.pid_alive(pid):
        print(f"watcher pid {pid} (running)")
    else:
        print("watcher: not running  -> orq watch --restart")

    # Single snapshot: fetch once unscoped, partition locally by workspace.
    all_rows = [row for row in paths.agent_rows() if isinstance(row, dict)]
    rows = [row for row in all_rows if not ws or row.get("workspace_id") == ws]
    others = [row for row in all_rows if ws and row.get("workspace_id") != ws]
    listed = set(paths.read_allow(pane)) if pane else set()
    reg = registry.load_registry()
    if not isinstance(reg, dict):
        print(f"warning: registry is not an object ({type(reg).__name__}); treating as empty")
        reg = {}
    stages = {}
    skipped = 0
    for slug, record in reg.items():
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
    print(f"dead-letter wakes: {dead_letter_count(pane or None)}")
    print(f"\nregistry: {len(reg)} record(s) in {paths.STATE}")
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
    roles = (*paths.ROLES, "angel")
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

    pane = paths.self_pane()
    ws = paths.self_ws()
    check(os.environ.get("HERDR_ENV") == "1", f"HERDR_ENV=1 (got {os.environ.get('HERDR_ENV') or 'unset'})")
    check(bool(pane), f"HERDR_PANE_ID set (got {pane or 'unset'})")
    check(bool(shutil.which("herdr")), "herdr on PATH")
    found = shutil.which("orq")
    check(found is not None, "orq on PATH (ln -s this file into ~/.local/bin)")
    if found:
        warn(Path(found).resolve() == paths.ENTRY, f"orq resolves here ({found})")
    check(paths.SOCKET_PATH.exists(), f"socket {paths.SOCKET_PATH}")
    check(sys.version_info >= (3, 9), f"python {sys.version.split()[0]}")
    rtk = shutil.which("rtk")
    check(rtk is not None, f"rtk on PATH ({rtk or 'missing'})")
    plugin = Path.home() / ".config/opencode/plugins" / "rtk.ts"
    check(plugin.exists(), f"rtk OpenCode plugin ({plugin})")
    DOCTOR_ROLES = (*paths.ROLES, "angel")
    missing_rtk = []
    for role in DOCTOR_ROLES:
        try:
            text = (paths.AGENTS / f"{role}.md").read_text()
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
            target == (paths.AGENTS / f"{role}.md").resolve(),
            f"agent profile {role}.md -> {paths.AGENTS / f'{role}.md'}",
        )
        try:
            model = spawn.role_model(role)
            models[role] = model
            print(f"model {role}: {model}")
        except paths.OrqError as error:
            check(False, f"{role}.md model line ({error})")
    bases = set(m.partition("#")[0] for m in models.values())
    warn(len(bases) <= 1, "all role models identical" if len(bases) <= 1 else "role models differ: " + ", ".join(f"{r}={models[r]}" for r in DOCTOR_ROLES if r in models))
    _shell_hashes, _shell_bad = _shell_block_state(paths.AGENTS)
    warn(not _shell_bad, "shell-block sha256 identical across six profiles"
         + (f": {', '.join(_shell_bad)} divergent/missing" if _shell_bad
            else f" ({next(iter(_shell_hashes.values()))[:8]})"))

    try:
        reg = registry.load_registry()
        check(True, f"registry parses ({len(reg)} records)")
        live = {row["name"] for row in paths.agent_rows(ws or None)}
        lingering = [
            slug for slug, record in reg.items()
            if paths.lingering(record, live)
        ]
        warn(not lingering, f"live records with no live agent: {', '.join(lingering) or 'none'}")
    except (paths.OrqError, subprocess.SubprocessError) as error:
        check(False, f"registry: {error}")

    if pane:
        pid = paths.read_pid(pane)
        dead_line = paths.watcher_dead(pane)
        if dead_line:
            watcher_ok, watcher_label = False, dead_line
        else:
            watcher_ok = bool(pid and paths.pid_alive(pid))
            watcher_label = f"watcher pid for {pane} ({pid or 'none'}) -> orq watch --restart"
        try:
            caller = paths.caller_role()
        except (paths.OrqError, subprocess.SubprocessError) as error:
            warn(False, f"caller role lookup ({error})")
            caller = None
        # None/unnamed counts as check-required (detached/angel pane): FAIL
        # like angel/foreman; a leaf caller only WARNs on a missing watcher.
        if caller is None or caller in ("angel", "foreman"):
            check(watcher_ok, watcher_label)
        else:
            warn(watcher_ok, watcher_label)
        allow = paths.read_allow(pane)
        try:
            live_panes = {row["pane_id"] for row in paths.agent_rows()}
        except (paths.OrqError, subprocess.SubprocessError) as error:
            warn(False, f"watch list live panes ({error})")
        else:
            dead = [item for item in allow if item not in live_panes]
            warn(not dead, f"watch list has {len(dead)} dead pane(s) (harmless, pruned by retire)")
        try:
            subscribed = any(f"[{pane}] subscribed to" in line for line in paths._tail_lines(paths.LOG, 200))
        except OSError:
            subscribed = False
        warn(subscribed, f"watcher log has a subscription for {pane} ({paths.LOG})")
        _dead_n = dead_letter_count(pane)
        warn(_dead_n == 0, f"dead-letter wakes for {pane}: {_dead_n} (wake-dead.{paths.pane_slug(pane)}.jsonl)")
    check(os.access(paths.TMP, os.W_OK), f"{paths.TMP} writable")

    failures = [label for ok, label in checks if not ok]
    print(f"\n{len(checks) - len(failures)}/{len(checks)} ok, {len(warnings)} warning(s)")
    return 1 if failures else 0
