"""Split a flat shared state root into per-tree directories.

Older layout: one BASE directory held tasks.json, briefs/, out/, review/,
pi-sessions/, prompts/ and herdr/wake control files for every Angel tree at
once. Per-tree layout: BASE/trees/<tree>/ holds one complete state root;
BASE only keeps the trees/ directories (and the migration lock/attic bucket).

Migration is partition-only: every record, brief, report, session and
control file is matched to a tree by pane workspace (w6:pK1 -> w6), by the
legacy tree maps (`herdr-watch-tree.<root>.json`), by registry sid/name, or
by session/worktree path. Anything unmatched goes to trees/unassigned/,
never deleted. Re-running is a no-op once the flat root is empty.
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import re
import shutil
from pathlib import Path

from . import paths


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _empty_field(value) -> bool:
    return value is None or value == "" or value == [] or value == {}


def _merge_record(legacy: dict, existing: dict) -> dict:
    """Merge one legacy registry record into an already-split per-tree record.

    The existing per-tree record wins for every non-empty field (it is the
    newer live state: e.g. a retired stage must not be resurrected by a stale
    legacy record); an empty existing field never clobbers a legacy one.
    Agents are unioned by name, keeping the legacy base and overlaying
    non-empty existing fields per agent.
    """
    merged = dict(legacy)
    for key, value in existing.items():
        if key == "agents":
            continue
        if not _empty_field(value):
            merged[key] = value
    legacy_agents = legacy.get("agents") if isinstance(legacy.get("agents"), dict) else {}
    existing_agents = existing.get("agents") if isinstance(existing.get("agents"), dict) else {}
    agents: dict = {}
    for name in (*legacy_agents, *(n for n in existing_agents if n not in legacy_agents)):
        old = legacy_agents.get(name)
        new = existing_agents.get(name)
        if isinstance(old, dict) and isinstance(new, dict):
            agent = dict(old)
            for key, value in new.items():
                if not _empty_field(value) or key not in agent:
                    agent[key] = value
        elif isinstance(old, dict):
            agent = old
        elif isinstance(new, dict):
            agent = new
        else:
            agent = old if old is not None else new
        agents[name] = agent
    if agents or "agents" in legacy or "agents" in existing:
        merged["agents"] = agents
    return merged


def _pane_ws(pane) -> str:
    if not isinstance(pane, str) or ":" not in pane:
        return ""
    raw = pane.split(":", 1)[0]
    return _ws_slug(raw) if raw else ""


def _pane_slug_ws(slug: str) -> str:
    # "w6-pK1" style: workspace is the part before the first dash.
    raw = slug.split("-", 1)[0] if slug else ""
    return _ws_slug(raw) if raw else ""


def _session_meta(path: Path) -> dict:
    meta = {"sid": "", "name": "", "cwd": ""}
    try:
        with path.open("r", errors="replace") as handle:
            for _ in range(4):
                line = handle.readline(65536)
                if not line:
                    break
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "session":
                    meta["sid"] = str(data.get("id") or "")
                    meta["cwd"] = str(data.get("cwd") or "")
                elif data.get("type") == "session_info":
                    meta["name"] = str(data.get("name") or "")
                    meta["sid"] = meta["sid"] or str(data.get("id") or "")
    except OSError:
        pass
    if not meta["sid"]:
        stem = path.name[:-len(".jsonl")] if path.name.endswith(".jsonl") else path.name
        meta["sid"] = stem.rsplit("_", 1)[-1]
    return meta


def _ws_slug(value: str) -> str:
    key = re.sub(r"[^A-Za-z0-9._-]+", "_", value or "").strip("._-")
    return key or "unassigned"


def migrate_legacy(base: Path | None = None) -> dict:
    """Partition flat state under base into base/trees/<tree>/.

    Returns a summary dict; safe to call on an already-migrated root.
    """
    base = Path(base) if base is not None else Path(paths.BASE)
    if base == paths.TMP and paths.LEGACY == paths.TMP and not (base / "trees").is_dir():
        # Explicit ORDO_PI_TMP already names one exact tree root.
        return {"skipped": "exact root", "base": str(base)}
    summary: dict = {"base": str(base), "trees": {}, "unassigned": 0}
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / ".migrate.lock"
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _migrate_locked(base, summary)
    return summary


def _migrate_locked(base: Path, summary: dict) -> None:
    trees = base / "trees"
    trees.mkdir(parents=True, exist_ok=True)

    # Empty legacy dirs must not keep an already-migrated root in "work to do"
    # forever; symlinks (including dangling ones) count as flat inventory.
    for p in sorted(base.iterdir()):
        if p.name == "trees" or p.is_symlink() or not p.is_dir():
            continue
        with contextlib.suppress(OSError):
            if not any(p.iterdir()):
                p.rmdir()
    flat_files = [p for p in base.iterdir()
                  if (p.is_file() or p.is_symlink()) and p.name != ".migrate.lock"]
    flat_dirs = [p for p in base.iterdir()
                 if p.is_dir() and p.name != "trees" and any(p.iterdir())]
    if not flat_files and not flat_dirs and not (base / "tasks.json").exists():
        return

    # --- tree maps: workspace, pane -> tree/workspace, agent name -> workspace
    pane_ws: dict[str, str] = {}
    root_ws: dict[str, str] = {}
    name_ws: dict[str, str] = {}
    tree_map_ws: dict[str, str] = {}
    for path in sorted(base.glob("herdr-watch-tree.*.json")):
        data = _load_json(path, None)
        if not isinstance(data, dict):
            continue
        root = data.get("root") or path.stem.removeprefix("herdr-watch-tree.").replace("-", ":", 1)
        ws = _ws_slug(str(data.get("workspace") or _pane_ws(root) or _pane_slug_ws(path.stem)))
        tree_map_ws[path.name] = ws
        if isinstance(root, str) and root:
            root_ws[root] = ws
            pane_ws[root] = ws
        panes = data.get("panes")
        if isinstance(panes, dict):
            for pane, entry in panes.items():
                if isinstance(pane, str):
                    pane_ws[pane] = pane_ws.get(pane) or ws
                if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"]:
                    name_ws[entry["name"]] = ws

    # --- sessions: sid/name/cwd -> workspace (needed to attribute pane-less records)
    sess_meta: dict[str, dict] = {}
    sess_dir = base / "pi-sessions"
    if sess_dir.is_dir():
        for path in sorted(sess_dir.rglob("*")):
            if path.is_file():
                meta = _session_meta(path)
                sess_meta[path.name] = meta
                if meta["name"] and meta["name"] not in name_ws:
                    pass  # resolved below via records/worktrees
    cwd_ws: dict[str, str] = {}
    slug_ws: dict[str, str] = {}
    sid_ws: dict[str, str] = {}

    # Pre-existing per-tree records are attribution evidence too: after a
    # split, a tree that already owns a slug/agent/session/worktree keeps
    # them even when the legacy tree map no longer names the panes.
    for ws_dir in sorted(p for p in trees.iterdir() if p.is_dir()):
        ws = ws_dir.name
        if ws in ("unassigned", "_unassigned"):
            continue
        existing_tasks = _load_json(ws_dir / "tasks.json", {})
        if not isinstance(existing_tasks, dict):
            continue
        for slug, record in existing_tasks.items():
            if not isinstance(slug, str):
                continue
            slug_ws.setdefault(slug, ws)
            if not isinstance(record, dict):
                continue
            agents = record.get("agents") if isinstance(record.get("agents"), dict) else {}
            for name, entry in agents.items():
                if isinstance(name, str) and name:
                    name_ws.setdefault(name, ws)
                if isinstance(entry, dict):
                    sid = (entry.get("sid") or entry.get("session_id")
                           or entry.get("session") or entry.get("id"))
                    if isinstance(sid, str) and sid:
                        sid_ws.setdefault(sid, ws)
            wt = record.get("worktree")
            if isinstance(wt, str) and wt:
                cwd_ws.setdefault(wt, ws)

    # --- registry records -> workspace
    tasks_path = base / "tasks.json"
    tasks = _load_json(tasks_path, {})
    if not isinstance(tasks, dict):
        tasks = {}
    # First pass: pre-existing tree ownership, pane evidence, tree-map names.
    for slug, record in tasks.items():
        if not isinstance(record, dict):
            continue
        ws = slug_ws.get(slug, "")
        agents = record.get("agents") if isinstance(record.get("agents"), dict) else {}
        for name, entry in agents.items():
            if not isinstance(name, str):
                continue
            ws = ws or name_ws.get(name, "")
            if isinstance(entry, dict):
                ws = ws or _pane_ws(entry.get("pane")) or ""
        slug_ws[slug] = ws
    # Worktree -> workspace from session cwd + record agents' session names.
    for slug, record in tasks.items():
        if not isinstance(record, dict) or not slug_ws.get(slug):
            continue
        wt = record.get("worktree")
        if isinstance(wt, str) and wt:
            cwd_ws.setdefault(wt, slug_ws[slug])
    for meta in sess_meta.values():
        if meta["cwd"] in cwd_ws and meta["name"] and meta["name"] not in name_ws:
            name_ws[meta["name"]] = cwd_ws[meta["cwd"]]
    # Second pass: fill sid/name/worktree evidence now that cwd_ws exists.
    for slug, record in tasks.items():
        if not isinstance(record, dict):
            continue
        agents = record.get("agents") if isinstance(record.get("agents"), dict) else {}
        ws = slug_ws.get(slug, "")
        for name, entry in agents.items():
            if not isinstance(name, str):
                continue
            if ws:
                name_ws.setdefault(name, ws)
            if isinstance(entry, dict):
                sid = entry.get("sid") or entry.get("session_id") or entry.get("session") or entry.get("id")
                if isinstance(sid, str) and sid:
                    if ws:
                        sid_ws.setdefault(sid, ws)
                    else:
                        for meta in sess_meta.values():
                            if meta["sid"] == sid:
                                found = name_ws.get(name) or cwd_ws.get(meta["cwd"], "")
                                if found:
                                    ws = found
                                    name_ws.setdefault(name, ws)
                                    sid_ws.setdefault(sid, ws)
                                break
        if not ws:
            wt = record.get("worktree")
            if isinstance(wt, str):
                ws = cwd_ws.get(wt, "")
        if not ws:
            for meta in sess_meta.values():
                if meta["name"] and meta["name"] in name_ws and slug in meta["name"]:
                    ws = name_ws[meta["name"]]
                    break
        slug_ws[slug] = ws or "unassigned"
        ws = slug_ws[slug]
        for name, entry in agents.items():
            if isinstance(name, str):
                name_ws.setdefault(name, ws)
            if isinstance(entry, dict):
                sid = entry.get("sid") or entry.get("session_id") or entry.get("session") or entry.get("id")
                if isinstance(sid, str) and sid:
                    sid_ws.setdefault(sid, ws)
    # Attach sessions by sid, name, or cwd.
    for fname, meta in sess_meta.items():
        ws = sid_ws.get(meta["sid"]) or name_ws.get(meta["name"]) or cwd_ws.get(meta["cwd"]) or ""
        if ws:
            sid_ws.setdefault(meta["sid"], ws)
            if meta["name"]:
                name_ws.setdefault(meta["name"], ws)

    # --- destination helpers
    def ensure_tree(ws: str) -> Path:
        ws = _ws_slug(ws or "unassigned")
        dest = trees / ws
        root = trees.resolve()
        target = dest.resolve()
        if (trees.is_symlink() or dest.is_symlink()
                or (target != root and root not in target.parents)):
            raise paths.OrqError(f"refusing tree outside {root}: {dest}")
        dest.mkdir(parents=True, exist_ok=True)
        summary["trees"].setdefault(ws, {})
        return dest

    def move(src: Path, dest: Path) -> bool:
        if not src.exists() and not src.is_symlink():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            # Keep both: prefer the existing migrated copy and park the new one.
            stem, suffix = dest.stem, dest.suffix
            alt = dest.with_name(f"{stem}.dup{suffix}")
            n = 2
            while alt.exists():
                alt = dest.with_name(f"{stem}.dup{n}{suffix}")
                n += 1
            dest = alt
        shutil.move(str(src), str(dest))
        return True

    # --- registry: write one tasks.json per workspace
    per_ws_records: dict[str, dict] = {}
    for slug, record in tasks.items():
        if not isinstance(record, dict):
            continue
        ws = slug_ws.get(slug) or "unassigned"
        per_ws_records.setdefault(ws, {})[slug] = record
    for ws, records in per_ws_records.items():
        dest = ensure_tree(ws) / "tasks.json"
        existing = _load_json(dest, {})
        if not isinstance(existing, dict):
            existing = {}
        merged = dict(existing)
        for slug, record in records.items():
            old = merged.get(slug)
            if isinstance(old, dict):
                merged[slug] = _merge_record(record, old)
            else:
                merged[slug] = record
        # Atomic under the migration lock: tmp file beside the destination.
        tmp = dest.with_name(dest.name + ".tmp")
        tmp.write_text(json.dumps(merged, indent=2) + "\n")
        tmp.replace(dest)
        summary["trees"][ws]["tasks"] = summary["trees"][ws].get("tasks", 0) + 1
    if tasks_path.exists():
        tasks_path.unlink()

    # --- artifact directories (out/briefs/review/prompts): match by name/slug
    match_names = sorted(name_ws.items(), key=lambda kv: -len(kv[0]))
    match_slugs = sorted(((s, w) for s, w in slug_ws.items() if s), key=lambda kv: -len(kv[0]))

    def artifact_ws(filename: str) -> str:
        for name, ws in match_names:
            if filename == name + ".md" or filename.startswith(name + "."):
                return ws
        for slug, ws in match_slugs:
            if filename == slug or filename.startswith(slug + ".") or filename.startswith(slug + "-"):
                return ws
        return "unassigned"

    deferred: list[tuple[str, Path, Path]] = []
    artifact_dirs: list[Path] = []
    for sub in ("out", "briefs", "review", "prompts"):
        d = base / sub
        if not d.is_dir():
            continue
        artifact_dirs.append(d)
        for src in sorted(p for p in d.rglob("*") if p.is_file()):
            rel = src.relative_to(d)
            ws = artifact_ws(src.name)
            if ws == "unassigned" and len(rel.parts) > 1:
                ws = artifact_ws(rel.parts[0])
            if ws == "unassigned":
                deferred.append((sub, src, rel))
                continue
            if move(src, ensure_tree(ws) / sub / rel):
                summary["trees"][ws][sub] = summary["trees"][ws].get(sub, 0) + 1
    # Unnamed artifacts (e.g. audit-api.md) are attributed by the brief/report
    # text that names their path. Searched against already-migrated text.
    def ref_ws(filename: str) -> str:
        hits: dict[str, int] = {}
        for ws_dir in sorted(trees.iterdir()):
            if not ws_dir.is_dir() or ws_dir.name == "unassigned":
                continue
            for sub in ("briefs", "out", "review"):
                root = ws_dir / sub
                if not root.is_dir():
                    continue
                for f in root.rglob("*"):
                    if not f.is_file() or f.stat().st_size > 512_000:
                        continue
                    try:
                        text = f.read_text(errors="replace")
                    except OSError:
                        continue
                    if filename in text:
                        hits[ws_dir.name] = hits.get(ws_dir.name, 0) + 1
        if not hits:
            return "unassigned"
        return max(hits.items(), key=lambda kv: kv[1])[0]

    for sub, src, rel in deferred:
        ws = ref_ws(src.name)
        if move(src, ensure_tree(ws) / sub / rel):
            summary["trees"][ws][sub] = summary["trees"][ws].get(sub, 0) + 1
    for d in artifact_dirs:
        with contextlib.suppress(OSError):
            shutil.rmtree(d)

    # --- sessions
    if sess_dir.is_dir():
        for src in sorted(p for p in sess_dir.rglob("*") if p.is_file()):
            meta = _session_meta(src)
            ws = (sid_ws.get(meta["sid"]) or name_ws.get(meta["name"])
                  or cwd_ws.get(meta["cwd"]) or "unassigned")
            dest = ensure_tree(ws) / "pi-sessions" / src.name
            move(src, dest)
            summary["trees"][ws]["pi-sessions"] = summary["trees"][ws].get("pi-sessions", 0) + 1
        with contextlib.suppress(OSError):
            shutil.rmtree(sess_dir)

    # --- root control files (herdr/wake/meter/locks/log)
    log_text = ""
    if (base / "herdr-watch.log").is_file():
        with contextlib.suppress(OSError):
            log_text = (base / "herdr-watch.log").read_text(errors="replace")
    for src in sorted(flat_files):
        name = src.name
        if name in ("herdr-watch.log", "tasks.json"):
            continue
        if name in tree_map_ws:
            ws = tree_map_ws[name]
        elif name.startswith("herdr-watch-tree."):
            stem = name[len("herdr-watch-tree."):]
            root = stem[:-len(".json")] if stem.endswith(".json") else stem
            ws = root_ws.get(root.replace("-", ":", 1)) or _pane_slug_ws(stem)
        else:
            prefix = None
            for pre in ("herdr-watch-state.", "herdr-watch.", "herdr-watch-panes.",
                        "herdr-watch-panes.", "wake-inbox.", "wake-dead.", "watch-"):
                if name.startswith(pre):
                    prefix = pre
                    break
            if prefix:
                tail = name[len(prefix):]
                pane_slug = tail.split(".", 1)[0]
                ws = pane_ws.get(pane_slug.replace("-", ":", 1)) or _pane_slug_ws(pane_slug)
            else:
                ws = "unassigned"
        if move(src, ensure_tree(ws) / name):
            summary["trees"][ws].setdefault("files", 0)
            summary["trees"][ws]["files"] += 1

    # Shared watcher log: give every discovered tree its own copy. A tree that
    # already has a log keeps it and gets the legacy text as
    # herdr-watch.log.legacy instead. The old shared file is then dropped.
    # Pre-existing trees/<ws>/ dirs count as known even with no other evidence.
    known_ws = sorted({*summary["trees"].keys(), *tree_map_ws.values(), *slug_ws.values(),
                       *(p.name for p in trees.iterdir() if p.is_dir())})
    known_ws = [ws for ws in known_ws if ws and ws != "unassigned"]
    if (base / "herdr-watch.log").is_file():
        for ws in known_ws or ["unassigned"]:
            dest = ensure_tree(ws) / "herdr-watch.log"
            written = False
            if not dest.exists():
                with contextlib.suppress(OSError):
                    dest.write_text(log_text)
                    written = True
            else:
                # Existing tree log wins; keep the legacy text beside it once.
                alt = dest.with_name(dest.name + ".legacy")
                if not alt.exists():
                    with contextlib.suppress(OSError):
                        alt.write_text(log_text)
                        written = True
            if written:
                summary["trees"][ws]["log"] = summary["trees"][ws].get("log", 0) + 1
        with contextlib.suppress(OSError):
            (base / "herdr-watch.log").unlink()

    # Drop now-empty legacy directories and any empty trees.
    for p in sorted(base.iterdir()):
        if p.is_dir() and p.name != "trees":
            with contextlib.suppress(OSError):
                p.rmdir()
    for ws in list(summary["trees"].keys()):
        if summary["trees"][ws]:
            continue
        dest = trees / ws
        with contextlib.suppress(OSError):
            dest.rmdir()
        if not dest.exists():
            summary["trees"].pop(ws, None)
    unassigned_dir = trees / "unassigned"
    summary["unassigned"] = (sum(1 for p in unassigned_dir.rglob("*")
                                if p.is_file() or p.is_symlink())
                             if unassigned_dir.is_dir() else 0)
