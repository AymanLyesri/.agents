"""Land: green-ref serial landing of one commit with exact attribution.

`orq land <slug> --commit <ref>` merges the commit onto refs/ordo/green in a
temp candidate worktree, runs the record acceptance_cmd there, and only on
green merges in the shipping tree, moves the ref, writes the verify record,
sets stage shipped through the registry gate, and retires the family.
`orq land --init-green <slug>` sets the ref to shipping HEAD once acceptance
passes there. No other path moves the ref.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import re
import shutil
import tempfile
from pathlib import Path

from . import lifecycle, paths, registry, verify

GREEN_REF = "refs/ordo/green"


def _git(tree, *args, timeout=60):
    return paths.run(["git", "-C", str(tree), *args], timeout=timeout)


def _resolve(tree, refspec) -> str | None:
    try:
        proc = _git(tree, "rev-parse", "--verify", "-q", refspec, timeout=30)
    except Exception:
        return None
    out = (proc.stdout or "").strip()
    return out.splitlines()[0] if proc.returncode == 0 and out else None


def shipping_tree(record_worktree) -> Path:
    """Main worktree of the repo holding record_worktree: first worktree line."""
    if not record_worktree:
        raise paths.OrqError("refusing: record has no worktree; land needs one to find the shipping tree")
    try:
        proc = _git(record_worktree, "worktree", "list", "--porcelain", timeout=30)
    except Exception as error:
        raise paths.OrqError(f"refusing: cannot list worktrees for {record_worktree}: {error}") from error
    if proc.returncode != 0:
        raise paths.OrqError(
            f"refusing: cannot list worktrees for {record_worktree}: {(proc.stderr or proc.stdout).strip()}")
    for line in (proc.stdout or "").splitlines():
        if line.startswith("worktree "):
            return Path(line[len("worktree "):].strip())
    raise paths.OrqError(f"refusing: no worktree listed for {record_worktree}")


@contextlib.contextmanager
def _land_lock(shipping):
    common = _resolve_shipping_common_dir(shipping)
    lock_path = common / "ordo-land.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a")
    except OSError as error:
        raise paths.OrqError(f"refusing: land lock unavailable ({lock_path}: {error})") from error
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise paths.OrqError(
                f"refusing: land lock held ({lock_path}): another land is in progress") from error
        yield lock_path
    finally:
        handle.close()


def _resolve_shipping_common_dir(shipping) -> Path:
    proc = _git(shipping, "rev-parse", "--git-common-dir", timeout=30)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        raise paths.OrqError(f"refusing: cannot find git common dir for shipping tree {shipping}")
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = Path(shipping) / common
    return common.resolve()


def _load(slug):
    registry.validate_slug(slug)
    data = registry.load_registry()
    if slug not in data:
        raise paths.OrqError(f"no such slug: {slug}")
    record = data[slug]
    if not isinstance(record, dict):
        raise paths.OrqError(f"registry record is not an object: {slug}")
    wt = record.get("worktree")
    if not wt or not Path(wt).is_dir():
        raise paths.OrqError(f"refusing: worktree for {slug} does not exist: {wt}")
    cmd = verify._acceptance_cmd(record, slug)
    timeout_s = verify._acceptance_timeout(record, slug)
    return record, shipping_tree(wt), cmd, timeout_s


def _default_merge(tree, commit_sha, message):
    return _git(tree, "merge", "--no-ff", "-m", message, commit_sha)


def _default_retire(slug):
    return lifecycle.cmd_retire(
        argparse.Namespace(target=slug, force=False, keep_sessions=False))


def _default_busy(slug):
    """Live working/blocked agent names for slug's family (lifecycle busy predicate)."""
    pattern = re.compile(rf"^(foreman|planner|worker|reviewer|scout)-{re.escape(slug)}(-\d+)?$")
    rows = paths.agent_rows(paths.self_ws() or None)
    return [row["name"] for row in rows
            if pattern.match(row["name"]) and row.get("agent_status") in ("working", "blocked")]


def _tail_lines(text, count=5):
    lines = (text or "").splitlines()
    return lines[-count:]


def _remove_candidate(shipping, candidate, tmpdir) -> None:
    try:
        _git(shipping, "worktree", "remove", "--force", str(candidate), timeout=30)
    except Exception:
        pass
    if candidate.exists():
        shutil.rmtree(candidate, ignore_errors=True)
    try:
        _git(shipping, "worktree", "prune", timeout=30)
    except Exception:
        pass
    shutil.rmtree(tmpdir, ignore_errors=True)


def _mark_shipped(slug, shipping) -> None:
    def mutate(data):
        if slug not in data or not isinstance(data.get(slug), dict):
            raise paths.OrqError(f"no such slug: {slug}")
        record = data[slug]
        reason = registry._shipped_refusal(
            record, registry.git_head(shipping), registry.git_dirty(shipping),
            registry.git_tree(shipping))
        if reason:
            raise paths.OrqError(
                f"refusing: {slug} stage shipped requires a passing verify at current HEAD "
                f"({reason}); run orq verify {slug} or pass --force")
        record["stage"] = "shipped"

    registry.registry_update(mutate)


def init_green(slug) -> int:
    _record, shipping, cmd, timeout_s = _load(slug)
    with _land_lock(shipping):
        if _resolve(shipping, GREEN_REF) is not None:
            raise paths.OrqError(
                f"refusing: {GREEN_REF} already exists at {_resolve(shipping, GREEN_REF)}; "
                "init-green does nothing")
        if registry.git_dirty(shipping):
            raise paths.OrqError(f"refusing: shipping tree is dirty: {shipping}; init-green makes no change")
        head = registry.git_head(shipping)
        if not head:
            raise paths.OrqError(f"refusing: shipping tree has no HEAD: {shipping}")
        result = verify.run_acceptance(cmd, shipping, timeout_s, slug=slug)
        if result["exit"] != 0:
            tail = "\n".join(_tail_lines(result["output"]))
            raise paths.OrqError(
                f"refusing: init-green acceptance failed for {slug} (exit {result['exit']})"
                + (f"\n{tail}" if tail else ""))
        if registry.git_dirty(shipping):
            raise paths.OrqError(
                f"refusing: shipping tree dirty after init-green acceptance: {shipping}; init-green makes no change")
        if registry.git_head(shipping) != head:
            raise paths.OrqError(
                f"refusing: shipping HEAD moved during init-green acceptance "
                f"(now {registry.git_head(shipping)!r} != {head!r}); init-green makes no change")
        proc = _git(shipping, "update-ref", GREEN_REF, head, "0" * 40)
        if proc.returncode != 0:
            raise paths.OrqError(
                f"refusing: cannot set {GREEN_REF} to {head}: {(proc.stderr or proc.stdout).strip()}")
        print(f"land --init-green {slug}: green {head}")
        return 0


def land_slug(slug, commit_ref, retire_fn=None, merge_fn=None, busy_fn=None) -> int:
    """Land commit_ref for slug; 0 green+retired, 1 red/partial/mismatch. Refusals raise OrqError."""
    _record, shipping, cmd, timeout_s = _load(slug)
    merge = merge_fn or _default_merge
    retire = retire_fn or _default_retire
    busy = busy_fn or _default_busy
    with _land_lock(shipping):
        if registry.git_dirty(shipping):
            raise paths.OrqError(f"refusing: shipping tree is dirty: {shipping}; land makes no change")
        green = _resolve(shipping, f"{GREEN_REF}^{{commit}}")
        if green is None:
            raise paths.OrqError(
                f"refusing: {GREEN_REF} does not exist; run orq land --init-green {slug} first")
        head = registry.git_head(shipping)
        if head != green:
            raise paths.OrqError(
                f"refusing: shipping HEAD {head!r} != {GREEN_REF} {green!r} (moved tip); land makes no change")
        commit_sha = _resolve(shipping, f"{commit_ref}^{{commit}}")
        if commit_sha is None:
            raise paths.OrqError(f"refusing: commit does not exist: {commit_ref!r}")
        if _git(shipping, "merge-base", "--is-ancestor", commit_sha, green).returncode == 0:
            raise paths.OrqError(
                f"refusing: commit {commit_sha} is already contained in green {green}")
        busy_names = busy(slug)
        if busy_names:
            raise paths.OrqError(
                f"refusing: {slug} family has working/blocked agents ({', '.join(busy_names)}); "
                "land makes no change")
        message = f"Merge {slug} ({commit_sha})\n\nOrq-Slug: {slug}\nOrq-Source-Commit: {commit_sha}\n"
        tmpdir = Path(tempfile.mkdtemp(prefix="orq-land-"))
        candidate = tmpdir / "candidate"
        try:
            add = _git(shipping, "worktree", "add", "--detach", str(candidate), green)
            if add.returncode != 0:
                raise paths.OrqError(
                    "refusing: cannot create candidate worktree: "
                    f"{(add.stderr or add.stdout).strip()}")
            merged = merge(candidate, commit_sha, message)
            if merged.returncode != 0:
                print(f"land {slug}: RED merge conflict landing {commit_sha} on green {green}; shipping untouched")
                for line in _tail_lines((merged.stdout or "") + (merged.stderr or "")):
                    print(line)
                return 1
            result = verify.run_acceptance(cmd, candidate, timeout_s, slug=slug)
            candidate_tree = registry.git_tree(candidate)
            if result["exit"] != 0:
                print(f"land {slug}: RED acceptance exit {result['exit']} for {commit_sha} "
                      f"on green {green}; shipping untouched")
                for line in _tail_lines(result["output"]):
                    print(line)
                return 1
        finally:
            _remove_candidate(shipping, candidate, tmpdir)
        old_green = green
        shipped_merge = merge(shipping, commit_sha, message)
        if shipped_merge.returncode != 0:
            print(f"land {slug}: MERGE FAILED in shipping tree for {commit_sha} after candidate green; "
                  "shipping tree left conflicted (MERGING); resolve manually or `git merge --abort`; "
                  "stopping before ref/stage/retire (not auto-reset)")
            for line in _tail_lines((shipped_merge.stdout or "") + (shipped_merge.stderr or "")):
                print(line)
            return 1
        new_head = registry.git_head(shipping)
        merged_tree = registry.git_tree(shipping)
        if merged_tree != candidate_tree:
            print(f"land {slug}: TREE MISMATCH shipping tree {merged_tree} != candidate tree "
                  f"{candidate_tree}; stopping before ref/stage/retire "
                  f"(shipping HEAD moved to {new_head} by design order, NOT auto-reset; manual fix required)")
            return 1
        # Post-shipping-merge sequence: shipping HEAD has already moved, so any
        # failure here is a loud PARTIAL (return 1), never a bare escaping error.
        try:
            upd = _git(shipping, "update-ref", GREEN_REF, new_head, old_green)
            if upd.returncode != 0:
                raise paths.OrqError(
                    f"cannot move {GREEN_REF} to {new_head}: {(upd.stderr or upd.stdout).strip()}")
            verify.write_verify_record(
                slug, cmd=cmd, exit=result["exit"], head=new_head, head_pre=old_green,
                tree=merged_tree, dirty=False, timed_out=False, timeout_s=timeout_s,
                sha256=result["sha256"], elapsed_s=result["elapsed_s"])
            _mark_shipped(slug, shipping)
        except Exception as error:
            green_now = _resolve(shipping, f"{GREEN_REF}^{{commit}}") or "absent"
            print(f"land {slug}: PARTIAL shipping merged at {new_head}; {GREEN_REF}={green_now} "
                  f"(landed+green iff {green_now} == {new_head}); post-merge step failed: "
                  f"{type(error).__name__}: {error}; manual recovery: inspect "
                  f"`git -C {shipping} log -1` and the {slug} record, finish the verify/stage "
                  f"by hand, then run `orq retire {slug}`")
            return 1
        print(f"land {slug}: green {new_head} (source {commit_sha}); verified, staged shipped tree {merged_tree} candidate_tree {candidate_tree} shipping {shipping}")
        try:
            retire_rc = retire(slug)
        except Exception as error:
            print(f"land {slug}: PARTIAL landed and green at {new_head} ({GREEN_REF} updated to "
                  f"{new_head}, stage shipped) but retire raised {type(error).__name__}: {error}; "
                  f"retire pending manual step: orq retire {slug}")
            return 1
        if retire_rc != 0:
            print(f"land {slug}: PARTIAL landed and green at {new_head} ({GREEN_REF} updated, "
                  f"stage shipped) but retire failed exit {retire_rc}; "
                  f"retire pending manual step: orq retire {slug}")
            return 1
        print(f"land {slug}: retired")
        return 0


def cmd_land(args) -> int:
    paths.refuse_leaf("land a commit")
    if getattr(args, "init_green", False) and getattr(args, "commit", None):
        raise paths.OrqError(
            "refusing: land --init-green cannot be combined with --commit <ref>; "
            "run one or the other: orq land --init-green <slug> | orq land <slug> --commit <ref>")
    if getattr(args, "init_green", False):
        if not getattr(args, "slug", None):
            raise paths.OrqError(
                "refusing: land --init-green requires a slug: orq land --init-green <slug>")
        return init_green(args.slug)
    if not getattr(args, "slug", None):
        raise paths.OrqError("refusing: land requires a slug: orq land <slug> --commit <ref>")
    if not getattr(args, "commit", None):
        raise paths.OrqError(
            f"refusing: land --commit <ref> is required: orq land {args.slug} --commit <ref>")
    return land_slug(args.slug, args.commit)
