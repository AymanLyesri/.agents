"""Reviewpack command, split from prune.py (refactor3).

Cross-module names are read via the defining module (paths./registry.)
at call time.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import paths, registry


def cmd_reviewpack(args) -> int:
    registry.validate_slug(args.slug)
    repo = Path(args.repo).resolve()
    probe = paths.run(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], timeout=30)
    if probe.returncode != 0:
        raise paths.OrqError(f"not a git repo: {repo} ({probe.stderr.strip()})")
    repo = Path(probe.stdout.strip())
    paths.REVIEWS.mkdir(parents=True, exist_ok=True)
    out = paths.REVIEWS / f"{args.slug}.md"
    base = args.rev

    def git(*git_args: str, timeout: float = 120) -> str:
        proc = paths.run(["git", *git_args], timeout=timeout, cwd=repo)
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
