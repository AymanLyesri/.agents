"""Lean wake-block extraction as pure functions.

Extracted from Watcher (batch B, with hardening): report_head, _flatten,
_lean_block, compose_wake, compose_batch. Watcher keeps thin delegating
shims for report_head/compose_wake/compose_batch this batch (_flatten and
_lean_block are lean-internal); fresh_report stays on Watcher (not pure).
Hardening:
(a) verdict-first summary before any status: line keeps the event token,
(b) summary picker skips canonical metadata lines; an explicit summary:
    value (prefix stripped) wins over the fallback picker,
(c) worktree token retry past tokens without /, capped at 120 chars,
(d) blocker literal "none" suppressed with no fallback, fallback remainder
    from the untruncated status source line,
(e) an oversize first batch block truncates to BATCH_CAP instead of "".
Caps unchanged: status<=80, summary<=240, blocker<=240.
"""
from __future__ import annotations

import re

from . import paths

_METADATA_RE = re.compile(r"(?:status|summary|head|tree|worktree|blocker|evidence|log)\s*:", re.I)


def report_head(name: str) -> dict | None:
    path = paths.input_file(paths.OUT, f"{name}.md")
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


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _lean_block(name: str, status: str, report) -> str:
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
    status_raw = ""
    status_at = -1
    for index, line in enumerate(lines):
        match = re.match(r"status\s*:\s*(.*)", line.lstrip(), re.I)
        if match:
            status_raw = _flatten(match.group(1))
            status_value = status_raw[:80]
            status_at = index
            break
    summary = ""
    summary_at = -1
    for index, line in enumerate(lines):  # explicit summary: key wins, prefix stripped
        match = re.match(r"summary\s*:\s*(.*)", line.lstrip(), re.I)
        if match:
            value = _flatten(match.group(1))
            if value:
                summary = value[:237] + "..." if len(value) > 240 else value
                summary_at = index
                break
    if not summary:
        for index, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "|")):
                continue
            if _METADATA_RE.match(line.lstrip()):
                continue
            summary = _flatten(line)
            if len(summary) > 240:
                summary = summary[:237] + "..."
            summary_at = index
            break
    # (a) verdict-first: a summary preceding any status: line keeps token.
    if not status_value or (status_at >= 0 and 0 <= summary_at < status_at):
        status_value = token[:80]
    commit_hash = ""
    worktree = ""
    for line in lines:  # whole bounded head, line-start forms only (status-parser idiom)
        if not commit_hash:
            match = re.match(r"(?:HEAD|commit)\b\s*(?:[:=\-]\s*)?([0-9a-fA-F]{7,40})(?![0-9A-Za-z])", line.lstrip(), re.I)
            if match:
                commit_hash = match.group(1)
        if not worktree:
            match = re.match(r"worktree\w*\s*[:=\-]?\s*(.*)", line.lstrip(), re.I)
            if match:
                for tok in re.findall(r"[^\s`,;]+", match.group(1)):
                    if "/" in tok:  # (c) first token containing / wins
                        worktree = tok.rstrip(".,)")[:120]
                        break
        if commit_hash and worktree:
            break
    tree = ""
    evidence = ""
    log = ""
    for line in lines:
        stripped = line.lstrip()
        if not tree:
            match = re.match(r"tree\s*[:=\-]?\s*([0-9a-fA-F]{7,40})", stripped, re.I)
            if match:
                tree = match.group(1)
        if not evidence:
            match = re.match(r"evidence\s*:\s*(.*)", stripped, re.I)
            if match:
                value = _flatten(match.group(1))
                if value:
                    evidence = value[:240]
        if not log:
            match = re.match(r"log\s*:\s*(.*)", stripped, re.I)
            if match:
                for tok in re.findall(r"[^\s`,;]+", match.group(1)):
                    if "/" in tok:  # first /-containing token (worktree idiom)
                        log = tok.rstrip(".,)")[:120]
                        break
        if tree and evidence and log:
            break
    blocker = ""
    blocker_suppressed = False
    if token == "blocked" or status_value.lower().startswith("blocked"):
        for line in lines:
            match = re.match(r"blocker\w*\s*[:\-–—]?\s*(.*)", line.lstrip(), re.I)
            if match and _flatten(match.group(1)):
                value = _flatten(match.group(1))
                if value.lower() == "none":  # (d) suppressed, no fallback
                    blocker_suppressed = True
                else:
                    blocker = value[:240]
                break
        if not blocker and not blocker_suppressed and status_at >= 0:
            remainder = re.sub(r"^blocked\b\s*[:\-–—]?\s*", "", status_raw, flags=re.I)
            if remainder and remainder != status_raw:
                blocker = remainder[:240]
    path = report["path"] if report else paths.OUT / f"{name}.md"
    size = f" ({max(1, round(report['bytes'] / 1024))} KiB)" if report else ""
    block = [f"[herdr event] {name} {token} - report {path}{size}",
             f"status: {status_value}"]
    if summary:
        block.append(f"summary: {summary}")
    if commit_hash:
        block.append(f"head: {commit_hash}")
    if tree:
        block.append(f"tree: {tree}")
    if worktree:
        block.append(f"worktree: {worktree}")
    if blocker:
        block.append(f"blocker: {blocker}")
    if evidence:
        block.append(f"evidence: {evidence}")
    if log:
        block.append(f"log: {log}")
    return "\n".join(block)


def compose_wake(name: str, status: str) -> tuple[str, list[tuple[str, int]]]:
    report = report_head(name)
    announced = [(name, report["mtime"])] if report else []
    return _lean_block(name, status, report), announced


def compose_batch(items: list[dict]) -> tuple[str, list[tuple[str, int]]]:
    order = {"blocked": 0, "done": 1, "idle": 2}
    items = sorted(items, key=lambda item: order.get(item["status"], 3))
    blocks: list[str] = []
    used = 0
    announced: list[tuple[str, int]] = []
    for index, item in enumerate(items):
        report = report_head(item["name"])
        block = _lean_block(item["name"], item["status"], report)
        extra = len(block) + (2 if blocks else 0)  # "\n\n" separator
        if used + extra > paths.BATCH_CAP:
            if index == 0 and not blocks:  # (e) oversize first block truncates
                blocks.append(block[:paths.BATCH_CAP])
                if report:
                    announced.append((item["name"], report["mtime"]))
                break
            continue
        blocks.append(block)
        used += extra
        if report:
            announced.append((item["name"], report["mtime"]))
    return "\n\n".join(blocks), announced
