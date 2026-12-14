"""Spawn: role models, ownership gate, watcher ensure, cmd_spawn.

Extracted from orq.py (batch A). Caller identity (agent_rows/caller_name/
caller_role/refuse_leaf) lives in paths.py, the bottom of the DAG, so
registry/verify/prune/watcher need no spawn (or cli) import for it; this
module imports registry one-way.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import paths, registry

def role_model(role: str) -> str:
    try:
        text = (paths.AGENTS / f"{role}.md").read_text()
    except OSError as error:
        raise paths.OrqError(f"no role profile for {role}: {error}") from error
    found = re.search(r"^model:\s*(.+)$", text, re.MULTILINE)
    if not found:
        raise paths.OrqError(f"no model: line in {paths.AGENTS / f'{role}.md'}")
    return found.group(1).strip()


def check_spawn_ownership(caller_name: str | None, target_role: str, target_slug: str) -> None:
    """Family gate for `cmd_spawn`, pure in its arguments (see selftest matrix).

    None/angel may spawn anything (the orchestrator's pane is unnamed);
    a foreman may spawn leaves only inside its own family, where family
    strips a trailing `-N` slice suffix, so `foreman-<slug>` may spawn
    `worker-<slug>-2` and vice versa. A foreman never spawns a foreman,
    and a leaf never spawns. Unknown named roles are left to
    `paths.refuse_leaf`, which `cmd_spawn` runs first.
    """
    if not caller_name:
        return
    caller = caller_name.split("-", 1)[0]
    if caller == "angel" or caller not in ("foreman", *paths.LEAF_ROLES):
        return
    if caller in paths.LEAF_ROLES:
        raise paths.OrqError(
            f"refusing: {caller} is a leaf role and cannot spawn agents. "
            f"Only {' and '.join(paths.SPAWNERS)} manage agents; report the need upward."
        )
    if target_role == "foreman":
        raise paths.OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    caller_slug = caller_name.split("-", 1)[1] if "-" in caller_name else ""

    def family_of(value: str) -> str:
        return re.sub(r"-\d+$", "", value)

    if family_of(caller_slug) != family_of(target_slug):
        raise paths.OrqError(
            f"refusing: {caller_name} (family {family_of(caller_slug)!r}) cannot spawn "
            f"{target_role}-{target_slug} (family {family_of(target_slug)!r}); "
            f"a foreman spawns only its own family"
        )


def ensure_watcher(pane: str) -> str:
    arg_pane = pane
    pane = paths.resolve_root(pane)
    lock_path = paths.TMP / "orq.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    started_pid: int | None = None
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        pid = paths.read_pid(pane)
        if pid and paths.pid_alive(pid) and paths._pid_is_our_watcher(pid, pane):
            if pane == arg_pane:
                return f"watcher running (pid {pid})"
            return f"watcher running (pid {pid}) for root {pane}"
        workspace = (paths.read_tree_map(pane) or {}).get("workspace") or paths.self_ws()
        with paths.watcher_log_file(pane).open("a") as log_handle:
            paths.dead_file(pane).unlink(missing_ok=True)
            child = subprocess.Popen(
                [sys.executable, str(paths.ENTRY), "watch", "--pane", pane, "--workspace", workspace],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log_handle,
                start_new_session=True,
                close_fds=True,
            )
        paths.pid_file(pane).write_text(str(child.pid))
        started_pid = child.pid
    # Survival sleep outside the flock: the lock is released (with-block exit)
    # before sleeping, so other ensure_watcher callers are not blocked on it.
    time.sleep(0.6)
    if pane == arg_pane:
        return f"watcher started (pid {started_pid})"
    return f"watcher started (pid {started_pid}) for root {pane}"


def create_session(role: str, model: str, name: str, cwd=None) -> str:
    """Mint an empty session via a transient `opencode serve`.

    Per-mint process + port (plus a generated server password passed by env,
    proven honored by serve) keeps concurrent mints airtight: no shared
    daemon, pidfile or portfile, and the serve is always terminated in
    ``finally``. The session persists after serve shutdown; callers attach
    it with `--session`, so the first real turn is the dispatch prompt.
    """
    password = secrets.token_urlsafe(24)
    auth_token = base64.b64encode(f"opencode:{password}".encode()).decode()
    auth = "Basic " + auth_token

    def clean(text) -> str:
        return (str(text or "").replace(auth, "***").replace(auth_token, "***")
                .replace(password, "***")[:200])

    base, hash_sep, variant = model.partition("#")
    provider, sep, model_id = base.partition("/")
    if (hash_sep and not variant) or not sep or not provider or not model_id:
        raise paths.OrqError(f"session create failed: bad model {clean(model)!r} (want provider/model[#variant])")
    model_ref: dict = {"id": model_id, "providerID": provider}
    if variant:
        model_ref["variant"] = variant

    last_err = "serve never became ready"
    for attempt in range(3):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            finally:
                sock.close()
            env = dict(os.environ, OPENCODE_SERVER_PASSWORD=password)
            proc = subprocess.Popen(
                ["opencode", "serve", "--hostname", "127.0.0.1", "--port", str(port)],
                cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as error:
            raise paths.OrqError(f"session create failed: {clean(error)}") from error
        try:
            base_url = f"http://127.0.0.1:{port}"
            ready = False
            deadline = time.time() + 30
            while time.time() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    req = urllib.request.Request(base_url + "/api/session", headers={"Authorization": auth})
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        if resp.status == 200:
                            ready = True
                            break
                except urllib.error.HTTPError as error:
                    try:
                        error.read()
                    except Exception:
                        pass
                    last_err = f"HTTP {error.code} polling /api/session"
                except Exception as error:  # connection refused while serve starts
                    last_err = clean(error)
                time.sleep(0.3)
            if not ready:
                if attempt < 2:
                    continue
                raise paths.OrqError(f"session create failed: transient serve not ready: {clean(last_err)}")
            identity_ok = False
            probe_err = ""
            try:
                req = urllib.request.Request(base_url + "/openapi.json", headers={"Authorization": auth})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    probe = json.loads(resp.read() or b"")
                info = probe.get("info") if isinstance(probe, dict) else None
                title = info.get("title") if isinstance(info, dict) else None
                identity_ok = title == "opencode HttpApi"
                if not identity_ok:
                    probe_err = f"unexpected serve identity {clean(title)!r}"
            except Exception as error:
                probe_err = clean(error)
            if not identity_ok:
                last_err = probe_err or "serve identity probe failed"
                if attempt < 2:
                    continue
                raise paths.OrqError(f"session create failed: transient serve not ready: {clean(last_err)}")
            body = json.dumps({"title": name, "agent": role, "model": model_ref}).encode()
            req = urllib.request.Request(
                base_url + "/api/session", data=body, method="POST",
                headers={"Authorization": auth, "Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
            except urllib.error.HTTPError as error:
                detail = ""
                try:
                    detail = error.read()
                except Exception:
                    pass
                raise paths.OrqError(
                    f"session create failed: HTTP {error.code} {clean(detail or error.reason)}") from error
            except Exception as error:
                raise paths.OrqError(f"session create failed: {clean(error)}") from error
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                raise paths.OrqError(f"session create failed: bad response {clean(raw)}")
            if not isinstance(parsed, dict):
                raise paths.OrqError(f"session create failed: bad response {clean(raw)}")
            data = parsed.get("data")
            if data is not None and not isinstance(data, dict):
                raise paths.OrqError(f"session create failed: no id in response {clean(raw)}")
            sid = (data or {}).get("id") or parsed.get("id")
            if not isinstance(sid, str) or not sid:
                raise paths.OrqError(f"session create failed: no id in response {clean(raw)}")
            return sid
        finally:
            try:
                if proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        try:
                            proc.wait(timeout=5)
                        except Exception:
                            pass
            except Exception:
                pass


def cmd_spawn(args) -> int:
    role, slug = args.role, args.slug
    if role not in paths.ROLES:
        raise paths.OrqError(f"role must be one of {', '.join(paths.ROLES)}")
    # Placement: here, before the dry-run return and any session creation,
    # so a dry-run validates --model "" too.
    if getattr(args, "model", None) == "":
        raise paths.OrqError('refusing: --model "" is empty; pass a provider/model or omit --model')
    caller = paths.caller_role()
    paths.refuse_leaf("spawn agents")
    if role == "foreman" and caller == "foreman":
        raise paths.OrqError("refusing: a foreman does not spawn another foreman (two levels, never three)")
    registry.validate_slug(slug)
    if role == "foreman":
        try:
            record = registry.load_registry().get(slug)
        except paths.OrqError:
            record = None
        if record is None:
            raise paths.OrqError(
                f"refusing: no registry record for {slug}; create it first: "
                f"orq registry init {slug} --task \"<text>\""
            )
        if (
            isinstance(record, dict)
            and not record.get("scope")
            and not getattr(args, "no_scope", None)
            and not record.get("no_scope_reason")
        ):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
        if not isinstance(record, dict) and not getattr(args, "no_scope", None):
            raise paths.OrqError(
                f"refusing: {slug} has no scope; add one to the record, "
                f"or pass --no-scope \"<reason>\""
            )
    name = f"{role}-{slug}"
    if any(row["name"] == name for row in paths.agent_rows()):
        print(f"exists: {name}")
        return 0
    model = getattr(args, "model", None) or role_model(role)
    workdir = Path(os.environ.get("HERDR_SPAWN_CWD") or os.getcwd()).resolve()

    if args.dry_run:
        print(f"workdir: {workdir}")
        print(f"session: transient serve POST /api/session --agent {role} --model {model} --title {name} (empty session, no prompt)")
        print("pane:    herdr pane split --current --direction down --new-tab")
        print(f"agent:   herdr agent start {name} --kind opencode")
        return 0

    # Gate-first: pane + ownership before any session/pane creation; the
    # dry-run above stays pane-less on purpose.
    paths.require_pane()
    check_spawn_ownership(paths.caller_name(), role, slug)

    _spawn_t0 = time.monotonic()
    sid = create_session(role, model, name, cwd=workdir)
    paths.log(f"spawn timing mint {name}: {time.monotonic() - _spawn_t0:.3f}s", paths.self_pane() or None)

    pane_id = None
    try:
        _split_t0 = time.monotonic()
        pane = paths.herdr_json("pane", "split", "--current", "--direction", "down", "--cwd", str(workdir), "--no-focus")
        pane_id = pane.get("result", {}).get("pane", {}).get("pane_id")
        moved = paths.herdr_json("pane", "move", pane_id, "--new-tab", "--label", name, "--no-focus")
        pane_id = moved.get("result", {}).get("move_result", {}).get("pane_id") or pane_id
        paths.log(f"spawn timing split-move {name}: {time.monotonic() - _split_t0:.3f}s", paths.self_pane() or None)

        _start_t0 = time.monotonic()
        last = ""
        for _ in range(5):
            started = paths.run(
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
            raise paths.OrqError(f"start failed: {last[:300]}")
        paths.log(f"spawn timing start {name}: {time.monotonic() - _start_t0:.3f}s", paths.self_pane() or None)

        existing = paths.read_allow(paths.require_pane())
        if pane_id not in existing:
            with paths.list_file(paths.require_pane()).open("a") as handle:
                handle.write(f"{pane_id}\n")
        paths.record_tree_spawn(paths.require_pane(), pane_id, name, role, slug, paths.self_ws())
        # The watcher drops a settle only when a record exists whose stage is
        # not live (`record is not None` in retired_family); spawn writes
        # stage=working so this family is explicitly live, not merely no-record.
        # A slice (`3dchart-2`) is the same family: its record is the family's,
        # and its agent lives in that record's agents map under the full name.
        family = re.sub(r"-\d+$", "", slug)

        def mutate(registry):
            record = registry.setdefault(family, {"task": "", "created": paths.iso()})
            record["stage"] = "working"
            record.setdefault("agents", {})[name] = {"role": role}
            if role == "foreman" and getattr(args, "no_scope", None):
                record["no_scope_reason"] = args.no_scope
                if slug != family and isinstance(registry.get(slug), dict):
                    registry[slug]["no_scope_reason"] = args.no_scope

        registry.registry_update(mutate)
    except Exception:
        try:
            if pane_id:
                paths.run(["herdr", "pane", "close", pane_id], timeout=30)
        except Exception:
            pass
        try:
            if sid:
                paths.delete_session({"id": sid, "directory": str(workdir)})
        except Exception:
            pass
        try:
            if pane_id:
                remaining = [p for p in paths.legacy_allow(paths.require_pane()) if p != pane_id]
                paths.list_file(paths.require_pane()).write_text("".join(f"{p}\n" for p in remaining))
                paths.remove_tree_panes([pane_id])
        except Exception:
            pass
        raise
    print(f"spawned {name} pane={pane_id}")
    print(ensure_watcher(paths.require_pane()))
    tab = os.environ.get("HERDR_TAB_ID")
    if tab:
        paths.run(["herdr", "tab", "focus", tab], timeout=10)
    return 0
