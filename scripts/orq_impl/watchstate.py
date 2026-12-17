"""Extracted from watcher.py group A (snapshot/state). Semantics frozen; Watcher inherits via WatchStateMixin.
Pure subscribed_ids lives here at module level (re-exported from watcher for compatibility)."""
from __future__ import annotations

import json
import time

from . import paths, registry

def subscribed_ids(panes, allow, self_pane):
    """Pure scoping: named panes in `allow`, excluding self, sorted.

    Empty allow => [] (self excluded, NEVER workspace-all/filterless).
    Does not mutate `panes` or `allow`.
    """
    return sorted(pid for pid, entry in panes.items()
                  if entry["named"] and pid != self_pane and pid in allow)


class WatchStateMixin:
    # -- external facts ------------------------------------------------------

    def _state_seq(self, name: str) -> int | None:
        # Tier-2 seq: prefer herdr state_change_seq when it is an int
        # (drill proved it present for Pi); fall back to the pi session-file
        # size for the agent's sid (0 when absent). Unknown sid with no
        # herdr seq stays None (unknown seq).
        agent = {}
        try:
            agent = paths.herdr_json("agent", "get", name).get("result", {}).get("agent", {}) or {}
        except (paths.OrqError, KeyError, TypeError):
            agent = {}
        if isinstance(agent, dict) and type(agent.get("state_change_seq")) is int:
            return agent["state_change_seq"]
        sid = registry.agent_sid(name, agent if isinstance(agent, dict) else None)
        if not sid:
            return None
        return paths.pi_session_size(sid)

    def _live_family(self, slug: str) -> list[dict]:
        """A foreman's children are in HIS pane list, not this subscription.

        Ask Herdr live by name: a grandchild is visible without being watched.
        """
        try:
            agents = paths.snapshot_agents()
        except (paths.OrqError, KeyError, TypeError) as error:
            paths.log(f"family snapshot failed: {error}", self.pane)
            return []
        pattern = paths.child_re(slug)
        return [
            {"name": agent["name"], "status": paths.tier1_status(agent.get("agent_status"))}
            for agent in agents
            if (not self.ws or agent.get("workspace_id") == self.ws)
            and isinstance(agent.get("name"), str)
            and pattern.match(agent["name"])
        ]

    def _tree_map_path(self):
        name = f"herdr-watch-tree.{paths.pane_slug(self.pane)}.json"
        primary = paths.pid_file(self.pane).parent / name
        if primary.exists():
            return primary
        fallback = paths.control_file(name)
        if fallback.exists():
            return fallback
        return primary

    def reload_tree(self) -> None:
        path = self._tree_map_path()
        try:
            text = path.read_text()
        except FileNotFoundError:
            self.tree = None
            self._tree_bad_logged = False
            self._unknown_parent_warned = set()
            self.allow = paths.read_allow(self.pane)
            return
        except (OSError, UnicodeDecodeError) as error:
            bad = str(error)
            data = None
        else:
            bad = ""
            data = None
            try:
                data = json.loads(text)
            except (json.JSONDecodeError, TypeError, ValueError) as error:
                bad = str(error)
            if not bad:
                if not isinstance(data, dict):
                    bad = "not an object"
                elif not isinstance(data.get("panes"), dict):
                    bad = "panes not an object"
                elif not isinstance(data.get("root"), str) or data.get("root") != self.pane:
                    bad = "root mismatch"
                elif not isinstance(data.get("workspace"), str) or (self.ws and data.get("workspace") != self.ws):
                    bad = "workspace mismatch"
        if bad:
            if not getattr(self, "_tree_bad_logged", False):
                paths.log(f"tree map invalid: {bad} - keeping last good", self.pane)
                self._tree_bad_logged = True
            if isinstance(getattr(self, "tree", None), dict):
                self.allow = sorted(self.tree.get("panes") or {})
            else:
                self.allow = paths.read_allow(self.pane)
            return
        self.tree = data
        self._tree_bad_logged = False
        panes = data.get("panes") or {}
        warned = getattr(self, "_unknown_parent_warned", None)
        if isinstance(warned, set):
            # Pane-id keys leave with the pane; name keys (no ":") are not pane
            # ids, so they stay deduped until the map goes absent (above).
            self._unknown_parent_warned = {pid for pid in warned
                                           if pid in panes or ":" not in str(pid)}
        self.allow = sorted(panes)

    def _parent_of(self, pid):
        tree = getattr(self, "tree", None)
        if not isinstance(tree, dict):
            return None
        panes = tree.get("panes")
        if not isinstance(panes, dict):
            return None
        entry = panes.get(pid)
        if not isinstance(entry, dict):
            return None
        parent = entry.get("parent")
        return parent if isinstance(parent, str) or parent is None else None

    def _warn_unknown_parent(self, key) -> None:
        warned = getattr(self, "_unknown_parent_warned", None)
        if not isinstance(warned, set):
            warned = set()
            self._unknown_parent_warned = warned
        if key in warned:
            return
        warned.add(key)
        paths.log(f"treeroute: pane {key} not in tree map (unknown parent) - routing to root {self.pane}", self.pane)

    def _recipient_for_pane(self, pid):
        tree = getattr(self, "tree", None)
        if not isinstance(tree, dict):
            return self.pane
        if not pid:
            return self.pane
        if pid == self.pane:
            return None
        panes = tree.get("panes") if isinstance(tree.get("panes"), dict) else {}
        entry = panes.get(pid)
        parent = entry.get("parent") if isinstance(entry, dict) else None
        if isinstance(parent, str) and parent != pid and (parent == self.pane or parent in panes):
            warned = getattr(self, "_unknown_parent_warned", None)
            if isinstance(warned, set):
                warned.discard(pid)
            return parent
        self._warn_unknown_parent(pid)
        return self.pane

    def _recipient_for_name(self, name):
        for pid, entry in self.panes.items():
            if entry.get("name") == name:
                return self._recipient_for_pane(pid)
        if not isinstance(getattr(self, "tree", None), dict):
            return self.pane
        self._warn_unknown_parent(name)
        return self.pane

    def _refresh(self) -> None:
        agents = paths.snapshot_agents()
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
                self.own_seen_at = paths.now()
            # The own pane is never in the allow list by construction: spawn
            # appends children to the list of the spawner, never the spawner
            # itself. Filtering it out here made tick() read its permanent
            # absence as death and exit ~60s after any list rewrite.
            # Empty allow admits nobody but self: an emptied list file must
            # not widen this watcher to every named workspace pane.
            if pane_id not in self.allow and pane_id != self.pane:
                continue
            name = agent.get("name") or ""
            raw_status = agent.get("agent_status")
            if raw_status is not None and raw_status not in paths.TIER1_STATUSES:
                paths.log(f"{name or pane_id}: backend status {raw_status!r} -> unknown (tier1)", self.pane)
            present[pane_id] = {
                "name": name or (agent.get("terminal_title") or "").split("|")[-1].strip(),
                "status": paths.tier1_status(raw_status),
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
            if self.absent[pid] <= paths.ABSENT_TICKS:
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
            offset = time.time() - paths.now()  # monotonic -> wall, once per save
            pending_by_name = {entry["name"]: dict(entry) for entry in self._restored_pending
                               if isinstance(entry, dict) and entry.get("name")}
            pending_by_name.update(
                {name: dict(entry) if isinstance(entry, dict) else
                 {"name": name, "status": entry, "enq_wall": time.time(),
                  "fire_wall": time.time(), "seq": None, "recipient": self.pane}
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
                "chain_flushed": {cid: list(pids) for cid, pids
                                  in (getattr(self, "chain_flushed", None) or {}).items()
                                  if isinstance(cid, str) and isinstance(pids, list)},
            }
            tmp = self.state_path.with_suffix(".json.tmp")
            paths.atomic_write(tmp, self.state_path, json.dumps(payload))
        except (OSError, TypeError, ValueError) as error:
            paths.log(f"WARN state save failed: {error}", self.pane)  # log() swallows its own OSError

    def _load_state(self) -> None:
        try:
            payload = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return  # first start: no state yet, not a failure
        except (OSError, json.JSONDecodeError, TypeError, ValueError) as error:
            paths.log(f"WARN state load failed: {error}", self.pane)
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
                   ("pending", "flush_wall", "stalls", "gone", "family_at_hold", "report_at_work", "chain_flushed")):
            return
        saved_wall = payload.get("saved_wall")
        if not isinstance(saved_wall, (int, float)) or time.time() - saved_wall > paths.STATE_MAX_AGE_S:
            paths.log("state v2 keys ignored (saved_wall older than STATE_MAX_AGE_S)", self.pane)
            self._restored_pending = []
            self._restored_flush_wall = None
            return
        offset = time.time() - paths.now()  # wall -> monotonic: mono = wall - offset
        restored: list[dict] = []
        pending = payload.get("pending")
        if isinstance(pending, list):
            for entry in pending:
                if not isinstance(entry, dict) or not isinstance(entry.get("name"), str) \
                        or not isinstance(entry.get("status"), str):
                    continue
                seq = entry.get("seq")
                rebuilt = {
                    "name": entry["name"],
                    "status": entry["status"],
                    "enq_wall": entry.get("enq_wall") if isinstance(entry.get("enq_wall"), (int, float)) else 0.0,
                    "fire_wall": entry.get("fire_wall") if isinstance(entry.get("fire_wall"), (int, float)) else None,
                    "seq": seq if isinstance(seq, int) else None,
                    "recipient": entry.get("recipient") if isinstance(entry.get("recipient"), str) else None,
                    "metered": bool(entry.get("metered")),
                }
                if isinstance(entry.get("chain"), str) and entry.get("chain"):
                    rebuilt["chain"] = entry["chain"]
                    # legacy past cap_wall must not fire after restart; metered overflow leftovers stay due
                    if not entry.get("metered"):
                        rebuilt["fire_wall"] = None
                restored.append(rebuilt)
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
        chain_flushed = payload.get("chain_flushed")
        if isinstance(chain_flushed, dict):
            self.chain_flushed = {
                cid: [pid for pid in pids if isinstance(pid, str)]
                for cid, pids in chain_flushed.items()
                if isinstance(cid, str) and isinstance(pids, list)
            }
        else:
            self.chain_flushed = {}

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
        total = len(entries)
        flush_wall = self._restored_flush_wall
        self._restored_pending = []
        self._restored_flush_wall = None
        # A family retired while we were down is not news: drop its restored
        # settles before the defer/valid partition, so they are never
        # deferred or re-queued (fail-open on an unreadable registry).
        retired_names: list[str] = []
        try:
            reg = registry.load_registry()
        except paths.OrqError:
            reg = None
        if reg is not None:
            live_entries: list[dict] = []
            for entry in entries:
                if self.retired_family(entry["name"], reg):
                    retired_names.append(entry["name"])
                    cid = entry.get("chain")
                    if isinstance(cid, str) and cid:
                        pid = self._pid_for_name(entry["name"])
                        flushed = self.chain_flushed.setdefault(cid, [])
                        if pid and pid not in flushed:
                            flushed.append(pid)
                else:
                    live_entries.append(entry)
            entries = live_entries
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
        name_to_pid = {entry["name"]: pid for pid, entry in self.panes.items()
                       if pid not in self.absent and entry.get("named") and entry.get("name")}
        stamped: list[dict] = []
        recipient_counts: dict[str, int] = {}
        for entry in valid:
            recipient = entry.get("recipient")
            if not (isinstance(recipient, str) and recipient):
                pid = name_to_pid.get(entry["name"])
                recipient = self._recipient_for_pane(pid) if pid else self.pane
                if recipient is None:
                    continue
                entry["recipient"] = recipient
            if not entry.get("chain"):
                # MAX_PENDING caps unchained buckets only; chained entries
                # neither count nor are dropped (oversize fan-out restores).
                if recipient_counts.get(recipient, 0) >= paths.MAX_PENDING:
                    continue
                recipient_counts[recipient] = recipient_counts.get(recipient, 0) + 1
            stamped.append(entry)
        valid = stamped
        for entry in valid:
            self.pending[entry["name"]] = entry
        if valid:
            now_wall = time.time()
            candidates = [entry["fire_wall"] for entry in valid
                          if isinstance(entry.get("fire_wall"), (int, float))]
            # A legacy flush_wall may be a chained cap_wall: it must not
            # schedule a chained-only hold (no time deadline, no spin).
            timed = any(not e.get("chain") or e.get("metered") for e in valid)
            if timed and isinstance(flush_wall, (int, float)):
                candidates.append(flush_wall)
            if candidates:
                self.flush_at = paths.now() + (min(candidates) - now_wall)  # past = fire on next timers
            elif timed:
                self.flush_at = paths.now()  # past = fire on next timers
            else:
                self.flush_at = None
        dropped = total - len(valid) - len(deferred)
        if retired_names:
            paths.log(f"stale pending dropped (family retired): "
                      f"{','.join(sorted(set(retired_names)))}", self.pane)
        if dropped or deferred:
            paths.log(f"restored pending: kept {len(valid)}, dropped {dropped}, "
                f"deferred {len(deferred)} (not settled at seq)", self.pane)
        self._save_state()

    def watched_ids(self) -> list[str]:
        # Re-check allow here too: panes admitted before the list emptied
        # must stop being subscribed even if _refresh has not dropped them.
        return subscribed_ids(self.panes, self.allow, self.pane)
