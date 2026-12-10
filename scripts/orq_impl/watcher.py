"""Watcher daemon: subscribe/snapshot/tick/holds/quiet/gone/outbox/deliver.

Extracted from orq.py (batch C1). Cross-module names are read via the
defining module (paths./registry./spawn./prune./lean.) at call time;
same-module helpers stay bare. Instance seams (self.deliver/read_seq/
live_family/refresh) are unchanged.

Delivery outcomes (the _deliver state machine; flush queues and
drain_outbox retains-with-backoff, both unannounced, on False):
- defer-busy: own pane working -> log + False (queued/retained unannounced).
- defer-unknown: own pane status unknown -> log + False (same).
- defer-refresh-exception: entry refresh raises -> log
  "delivery deferred: refresh failed: ..." + False BEFORE any prompt or
  before-snapshots (queued/retained unannounced, no prompt, no announce).
  A refresh exception inside turn_observed likewise returns False: no
  proof from the stale cache this poll.
- prompt-envelope-error -> retry unannounced: error envelope or prompt
  failure -> False after the 2-attempt policy (queued/retained).
- proof-timeout -> retry unannounced: clean prompt but no turn observed
  before the deadline -> False, no second prompt in this call.
- announced ONLY on envelope-clean + observed seq/status proof: the sole
  True path; flush/drain_outbox announce only on non-False.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import socket
import subprocess
import sys
import time
import traceback

from . import lean, paths, prune, registry, spawn

# Interim selftest hook (batch C1): selftest() still lives in interim
# orq.py this batch, which sets this to its selftest. The cli/selftest
# batch MUST remove this hook and wire cli -> selftest directly.
selftest_runner = None


def subscribed_ids(panes, allow, self_pane):
    """Pure scoping: named panes in `allow`, excluding self, sorted.

    Empty allow => [] (self excluded, NEVER workspace-all/filterless).
    Does not mutate `panes` or `allow`.
    """
    return sorted(pid for pid, entry in panes.items()
                  if entry["named"] and pid != self_pane and pid in allow)


class Watcher:
    """One orchestrator's event stream. Events are hints; the snapshot is truth."""

    def __init__(self, pane: str, ws: str = "", allow: list[str] | None = None):
        self.pane = pane
        self.ws = ws
        self.coalesce = paths.COALESCE
        # policy/env sibling-working hold cap (120s default; 0 = kill-switch).
        self.hold_max = paths.HOLD_MAX
        # Settle-gap samples (flush ts - enq_wall), seeded from the meter tail
        # at start and appended in-memory as settles flush (P1-13 rows).
        self.hold_samples: list[float] = []
        self.quiet_ms = paths.QUIET
        # Bounded turn-proof poll after a clean prompt (dispatch working-wait scale).
        self.proof_wait_s = 6.0
        self.panes: dict[str, dict] = {}
        self.allow = allow if allow is not None else paths.read_allow(pane)
        self.sock: socket.socket | None = None
        self.sel = selectors.DefaultSelector()
        self.buf = ""
        self.subscribed: list[str] = []
        # name -> {name,status,enq_wall,fire_wall,seq}; persisted as a list.
        self.pending: dict[str, dict] = {}
        # Wakes the pane could not accept (blocked on a question, prompt
        # failed). They keep retrying from here; the inbox file is the durable
        # copy and is reloaded by loop() after a restart.
        self.outbox: list[dict] = []
        self.pane_missing_grace = paths.PANE_MISSING_GRACE
        self.own_seen_at = paths.now()
        self.last_snapshot_count = 1  # unknown yet; 0 means the snapshot was empty
        self.absent: dict[str, int] = {}
        self.state_path = paths.state_file(pane)
        self.meter_path = paths.meter_file()
        self._seed_hold_samples()
        self.flush_at: float | None = None
        # Loaded v2 pending, validated against the first refresh snapshot
        # before joining self.pending (see _validate_restored_pending).
        self._restored_pending: list[dict] = []
        self._restored_flush_wall: float | None = None
        self.stalls: dict[str, list] = {}
        # name -> pane_id whose disappearance already woke GONE once;
        # cleared when the pane reappears in a snapshot.
        self.gone: dict[str, str] = {}
        self.family_at_hold: dict[str, dict] = {}
        self.report_at_work: dict[str, int | None] = {}
        self.announced: dict[str, int] = {}
        self.inbox_path = paths.inbox_file(pane)
        self.next_tick_at = paths.now()
        self.sweep_at = paths.now() + paths.SWEEP
        self.reconnect_at = 0.0
        self.stop = False
        # seams for the selftest
        self.deliver = self._deliver
        self.read_seq = self._state_seq
        self.live_family = self._live_family
        self.refresh = self._refresh
        self.fails = 0
        self._sleep = time.sleep

    # -- external facts ------------------------------------------------------

    def _state_seq(self, name: str) -> int | None:
        try:
            agent = paths.herdr_json("agent", "get", name).get("result", {}).get("agent", {})
        except (paths.OrqError, KeyError):
            return None
        seq = agent.get("state_change_seq")
        return seq if isinstance(seq, int) else None

    def _live_family(self, slug: str) -> list[dict]:
        """A foreman's children are in HIS pane list, not this subscription.

        Ask Herdr live by name: a grandchild is visible without being watched.
        """
        try:
            agents = paths.herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
        except (paths.OrqError, KeyError, TypeError) as error:
            paths.log(f"family snapshot failed: {error}", self.pane)
            return []
        pattern = paths.child_re(slug)
        return [
            {"name": agent["name"], "status": agent.get("agent_status")}
            for agent in agents
            if (not self.ws or agent.get("workspace_id") == self.ws)
            and isinstance(agent.get("name"), str)
            and pattern.match(agent["name"])
        ]

    def _refresh(self) -> None:
        agents = paths.herdr_json("api", "snapshot").get("result", {}).get("snapshot", {}).get("agents", [])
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
            present[pane_id] = {
                "name": name or (agent.get("terminal_title") or "").split("|")[-1].strip(),
                "status": agent.get("agent_status"),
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
                  "fire_wall": time.time(), "seq": None}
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
            }
            tmp = self.state_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.state_path)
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
                   ("pending", "flush_wall", "stalls", "gone", "family_at_hold", "report_at_work")):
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
                restored.append({
                    "name": entry["name"],
                    "status": entry["status"],
                    "enq_wall": entry.get("enq_wall") if isinstance(entry.get("enq_wall"), (int, float)) else 0.0,
                    "fire_wall": entry.get("fire_wall") if isinstance(entry.get("fire_wall"), (int, float)) else None,
                    "seq": seq if isinstance(seq, int) else None,
                })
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
        flush_wall = self._restored_flush_wall
        self._restored_pending = []
        self._restored_flush_wall = None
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
        valid = valid[:paths.MAX_PENDING]
        for entry in valid:
            self.pending[entry["name"]] = entry
        if valid:
            now_wall = time.time()
            candidates = [entry["fire_wall"] for entry in valid
                          if isinstance(entry.get("fire_wall"), (int, float))]
            if isinstance(flush_wall, (int, float)):
                candidates.append(flush_wall)
            target_wall = min(candidates) if candidates else now_wall
            self.flush_at = paths.now() + (target_wall - now_wall)  # past = fire on next timers
        dropped = len(entries) - len(valid) - len(deferred)
        if dropped or deferred:
            paths.log(f"restored pending: kept {len(valid)}, dropped {dropped}, "
                f"deferred {len(deferred)} (not settled at seq)", self.pane)
        self._save_state()

    def watched_ids(self) -> list[str]:
        # Re-check allow here too: panes admitted before the list emptied
        # must stop being subscribed even if _refresh has not dropped them.
        return subscribed_ids(self.panes, self.allow, self.pane)

    # -- report files --------------------------------------------------------

    def report_head(self, name: str) -> dict | None:
        return lean.report_head(name)

    def fresh_report(self, name: str) -> dict | None:
        """This task's result, not the previous one and not one already announced.

        Identity, not time: a report unchanged since the pane last started working
        is the answer to the previous task. A report already announced once is the
        answer to this one, already delivered - a foreman who takes another step
        after writing it is working, not reporting.
        """
        report = self.report_head(name)
        if report is None:
            return None
        before = self.report_at_work.get(name)
        if before is not None and before == report["mtime"]:
            return None
        if self.announced.get(name) == report["mtime"]:
            return None
        return report

    @staticmethod
    def _flatten(text: str) -> str:
        return lean._flatten(text)

    # -- composition ---------------------------------------------------------

    def _lean_block(self, name: str, status: str, report) -> str:
        return lean._lean_block(name, status, report)

    def compose_wake(self, name: str, status: str) -> tuple[str, list[tuple[str, int]]]:
        return lean.compose_wake(name, status)

    def compose_batch(self, items: list[dict]) -> tuple[str, list[tuple[str, int]]]:
        return lean.compose_batch(items)

    # -- delivery ------------------------------------------------------------

    def _deliver(self, message: str) -> bool:
        # Deferral is delivery, not holding: a working own pane cannot take
        # this as a new turn yet, so return False and let flush/outbox retry
        # it when the pane next idles. Blocked settles still flush at once.
        # Fresh snapshot first: cached panes may be stale/absent, and the
        # gate + before-snapshots below must be taken after this refresh.
        try:
            self.refresh()
        except (paths.OrqError, KeyError, TypeError) as error:
            paths.log(f"delivery deferred: refresh failed: {error}", self.pane)
            return False
        own = self.panes.get(self.pane) or {}
        if not own.get("status"):
            paths.log(f"delivery deferred: own pane {self.pane} status unknown", self.pane)
            return False
        if own.get("status") == "working":
            paths.log(f"delivery deferred: own pane {self.pane} working", self.pane)
            return False
        before_status = own.get("status")
        own_name = own.get("name") or None
        try:
            before_seq = self.read_seq(own_name) if own_name else None
        except (paths.OrqError, KeyError, TypeError):
            before_seq = None

        def turn_observed() -> bool:
            try:
                seq = self.read_seq(own_name) if own_name else None
            except (paths.OrqError, KeyError, TypeError):
                seq = None
            if before_seq is not None and seq is not None and seq > before_seq:
                return True
            try:
                self.refresh()
            except (paths.OrqError, KeyError, TypeError):
                return False
            status = (self.panes.get(self.pane) or {}).get("status")
            # Status proof needs a known before-status: observed "working"
            # with before unknown is a pre-existing turn, not proof. Only
            # the seq branch above may prove in that case (defence in depth;
            # the entry guard already defers unknown-before deliveries).
            if not status or not before_status:
                return False
            return status != before_status

        error = ""
        for attempt in (1, 2):
            try:
                proc = paths.run(["herdr", "agent", "prompt", self.pane, message], timeout=120)
                try:
                    answer = json.loads(proc.stdout) if proc.stdout else {}
                except json.JSONDecodeError:
                    answer = {}
                if not isinstance(answer, dict):
                    answer = {}
                envelope_error = answer.get("error")
                if proc.returncode == 0 and not envelope_error:
                    deadline = time.monotonic() + self.proof_wait_s
                    while True:
                        if turn_observed():
                            paths.log(f"prompted {self.pane} ({len(message)}B)", self.pane)
                            return True
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.5, remaining))
                    # Unproven: no second prompt here; the outbox retry may
                    # re-prompt later (at-least-once, see report).
                    paths.log(f"prompt unproven: no turn observed for {self.pane}", self.pane)
                    return False
                detail = envelope_error.get("message") if isinstance(envelope_error, dict) else envelope_error
                error = str(detail or (proc.stderr or proc.stdout).strip())[:300]
            except (paths.OrqError, subprocess.SubprocessError) as caught:
                error = str(caught)[:300]
            if attempt == 1:
                time.sleep(1)
        # Queueing is the caller's job (flush/drain_outbox persist the outbox);
        # this seam only reports the outcome.
        paths.log(f"prompt failed: {error}", self.pane)
        return False

    @staticmethod
    def _backoff_delay(attempts: int) -> float:
        # Policy: OUTBOX_BACKOFF_BASE_S doubling per failed attempt, capped at
        # OUTBOX_BACKOFF_CAP_S (the cap is already reached at exponent 4).
        exponent = max(0, min(attempts - 1, 4))
        return min(paths.OUTBOX_BACKOFF_CAP_S, paths.OUTBOX_BACKOFF_BASE_S * 2 ** exponent)

    def _save_outbox(self) -> None:
        """Persist the outbox as JSON lines at inbox_path (same wake-inbox name
        via control_file, structured content): message, announced, attempts
        and next-retry wall time per entry, so a reload loses none of them."""
        try:
            offset = time.time() - paths.now()  # monotonic -> wall, once per save
            lines = []
            for entry in self.outbox:
                if not isinstance(entry.get("message"), str):
                    continue
                attempts = entry.get("attempts")
                next_mono = entry.get("next")
                lines.append(json.dumps({
                    "message": entry["message"],
                    "announced": [[name, mtime] for name, mtime in entry.get("announced", [])],
                    "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                    "next_wall": next_mono + offset if isinstance(next_mono, (int, float))
                    else time.time(),
                }))
            if not lines:
                self.inbox_path.unlink(missing_ok=True)
                return
            tmp = self.inbox_path.with_name(self.inbox_path.name + ".tmp")
            tmp.write_text("\n".join(lines) + "\n")
            tmp.replace(self.inbox_path)
        except (OSError, TypeError, ValueError) as error:
            paths.log(f"outbox persist failed: {error}", self.pane)

    def _load_outbox(self) -> None:
        """Reload wakes queued before a restart, so a block that cost us the
        prompt does not cost us the settle too (scout-exec-clmm, 2026-12-05:
        prompted while the orchestrator pane was blocked on a question, the
        wake landed in the inbox, and nothing ever re-sent it).

        Structured JSON-lines entries reload with attempts/backoff/announced
        intact. Legacy choice: a markdown inbox without that metadata loads
        as ONE entry holding the whole legacy content, attempts=0, due now
        (the old "\n---\n" split is ambiguous when a message contains it)."""
        self.outbox = []
        try:
            text = self.inbox_path.read_text(errors="replace")
        except OSError:
            return
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return
        structured: list[dict] = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                structured = None  # type: ignore[assignment]
                break
            if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                structured = None  # type: ignore[assignment]
                break
            attempts = entry.get("attempts")
            announced = []
            for pair in entry.get("announced", []) if isinstance(entry.get("announced"), list) else []:
                if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                        and isinstance(pair[0], str) and isinstance(pair[1], (int, float)):
                    announced.append((pair[0], pair[1]))
            next_wall = entry.get("next_wall")
            due = paths.now() + (next_wall - time.time()) if isinstance(next_wall, (int, float)) else paths.now()
            structured.append({
                "message": entry["message"],
                "announced": announced,
                "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                "next": due,
            })
        if structured is None:
            message = text.strip("\n")
            if message.startswith("---\n"):
                message = message[4:]
            if message.strip():
                structured = [{"message": message, "announced": [], "attempts": 0, "next": paths.now()}]
        self.outbox = structured or []
        if self.outbox:
            paths.log(f"reloaded {len(self.outbox)} queued wake(s) from {self.inbox_path}", self.pane)

    def _announce_preexisting_blocked(self) -> None:
        """A pane blocked before this watcher first ran has no transition to
        reconcile: with no persisted baseline there is no previous status, so
        the tick never ingests it and a foreman sitting on a question is
        invisible until it happens to move. Announce it once at startup,
        unless the persisted baseline already recorded it blocked."""
        known = {pid: entry["status"] for pid, entry in self.panes.items()}
        try:
            self.refresh()
        except (paths.OrqError, KeyError, TypeError) as error:
            paths.log(f"startup blocked check failed: {error}", self.pane)
            return
        for pid, entry in list(self.panes.items()):
            if (entry["named"] and entry["status"] == "blocked"
                    and known.get(pid) != "blocked"):
                paths.log(f"{entry['name']}: blocked before this watcher started (wake)", self.pane)
                self.enqueue(entry["name"], "blocked")

    def drain_outbox(self) -> None:
        while self.outbox and self.outbox[0]["next"] <= paths.now():
            item = self.outbox.pop(0)
            if self.deliver(item["message"]) is not False:
                for name, mtime in item.get("announced", []):
                    self.announced[name] = mtime
                self._save_state()
                self._save_outbox()
                paths.log(f"queued wake delivered on retry ({len(item['message'])}B)", self.pane)
            else:
                attempts = item.get("attempts")
                item["attempts"] = (attempts if isinstance(attempts, int) else 0) + 1
                if item["attempts"] >= paths.OUTBOX_MAX_ATTEMPTS:
                    # Policy: skip-after-N — a poison head must not block the
                    # queue forever; entries behind it then proceed. Its
                    # settles stay unannounced, so they can be re-announced.
                    paths.log(f"outbox head skipped after {item['attempts']} attempts: "
                        f"{item['message'][:80]!r}", self.pane)
                    self._save_outbox()
                    continue
                item["next"] = paths.now() + self._backoff_delay(item["attempts"])
                self.outbox.insert(0, item)
                self._save_outbox()
                break

    # -- state machine -------------------------------------------------------

    def others_working(self) -> bool:
        return any(entry["named"] and entry["status"] == "working" for entry in self.panes.values())

    def _seed_hold_samples(self) -> None:
        # Bounded tail seed: last 64KiB of meter.jsonl, last 200 settle gaps
        # (gap = flush ts - enq_wall per P1-13 meter row).
        self.hold_samples = []
        try:
            with self.meter_path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                handle.seek(max(0, handle.tell() - 65536))
                tail = handle.read().decode(errors="replace")
        except OSError:
            return
        for line in tail.splitlines()[-200:]:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and isinstance(row.get("ts"), (int, float)) \
                    and isinstance(row.get("enq_wall"), (int, float)):
                gap = row["ts"] - row["enq_wall"]
                if gap >= 0:
                    self.hold_samples.append(gap)
        self.hold_samples = self.hold_samples[-200:]

    @staticmethod
    def _p75(samples: list[float]) -> float:
        ordered = sorted(samples)
        n = len(ordered)
        idx = max(0, min(n - 1, (3 * n + 3) // 4 - 1))  # nearest-rank p75
        return ordered[idx]

    def _effective_hold(self) -> float:
        # policy: after >=10 samples, cap = min(env/policy cap,
        # max(coalesce, p75(samples))). Pre-P2-1 gaps are ~coalesce-sized,
        # so the clamp engaging near coalesce is the honest baseline.
        if len(self.hold_samples) >= 10:
            return min(self.hold_max, max(self.coalesce, self._p75(self.hold_samples)))
        return self.hold_max

    def meter_row(self, item: dict) -> None:
        # No token/step field exists in any herdr row payload this code reads
        # (agent_rows pass-through, snapshot agents, agent get): the only numeric
        # source is state_change_seq, logged as seq — never relabelled as steps.
        ts = time.time()
        row = {"ts": ts, "name": item["name"], "status": item["status"],
               "seq": item.get("seq"), "enq_wall": item.get("enq_wall")}
        enq_wall = item.get("enq_wall")
        if isinstance(enq_wall, (int, float)) and ts - enq_wall >= 0:
            self.hold_samples.append(ts - enq_wall)
            self.hold_samples = self.hold_samples[-200:]
        try:
            with self.meter_path.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
        except OSError as error:
            paths.log(f"meter append failed for {item['name']}: {error}", self.pane)

    def flush(self) -> None:
        self.flush_at = None
        if not self.pending:
            return
        items = []
        for name, entry in self.pending.items():
            if isinstance(entry, dict):
                items.append({"name": entry["name"], "status": entry["status"],
                              "seq": entry.get("seq") if isinstance(entry.get("seq"), int) else None,
                              "enq_wall": entry.get("enq_wall")
                              if isinstance(entry.get("enq_wall"), (int, float)) else None})
            else:
                items.append({"name": name, "status": entry, "seq": None, "enq_wall": None})
        # Cleared before delivery, so metering here fires exactly once per settle:
        # immediate, held/coalesced, stall and restored pending all pass through.
        self.pending = {}
        for item in items:
            self.meter_row(item)
        if len(items) == 1:
            message, announced = self.compose_wake(items[0]["name"], items[0]["status"])
        else:
            message, announced = self.compose_batch(items)
        summary = ",".join(f"{item['name']}:{item['status']}" for item in items)
        paths.log(f"flush {summary} ({len(message)}B)", self.pane)
        if self.deliver(message) is not False:
            for name, mtime in announced:
                self.announced[name] = mtime
            self._save_state()
        else:
            # Not delivered, not announced: marking it announced here is what
            # swallowed scout-exec-clmm - the settle was recorded as told, the
            # inbox copy was never re-sent, and reconciliation stayed silent.
            # attempts=1: the delivery that just failed in this flush counts.
            self.outbox.append({"message": message, "announced": announced, "attempts": 1,
                                "next": paths.now() + self._backoff_delay(1)})
            self._save_outbox()
            self._save_state()  # pending/flush change persists even when delivery failed
            paths.log(f"wake queued for retry ({summary})", self.pane)

    def enqueue(self, name: str, status: str) -> None:
        enq_wall = time.time()
        entry = {"name": name, "status": status, "enq_wall": enq_wall,
                 "fire_wall": enq_wall + self.coalesce, "seq": self.read_seq(name)}
        self.pending[name] = entry
        # Blocked and GONE bypass the hold (immediate); no sibling working is
        # immediate, as before. Sibling-working holds to the adaptive cap
        # (fire_wall = enq + cap); cap 0 is the kill-switch (coalesce only).
        if status in ("blocked", "gone") or not self.others_working() \
                or len(self.pending) > paths.MAX_PENDING:
            self.flush()
            return
        delay = self.coalesce if self.hold_max <= 0 else self._effective_hold()
        entry["fire_wall"] = enq_wall + delay
        if self.flush_at is None:
            self.flush_at = paths.now() + delay
            paths.log(f"buffered {name}:{status} ({len(self.pending)} pending)", self.pane)
        self._save_state()

    def family_record(self, name: str, reg: dict | None = None) -> dict | None:
        """The registry record that owns this agent, most specific name first.

        `reviewer-stablepairs-2` is the second attempt at a family, and
        `stablepairs-2` can be a record of its own beside the retired
        `stablepairs`. Stripping the numeric suffix unconditionally landed on
        the retired parent and filed every settle of the live family as
        "family retired, not delivered" (2026-12-05T12:13Z, reviewer wake
        missed). A slice without its own record still falls back to the base
        slug, which is why both names are tried.
        """
        stem = re.sub(r"^(foreman|planner|worker|reviewer|scout)-", "", name)
        if reg is None:
            try:
                reg = registry.load_registry()
            except paths.OrqError:
                return None
        for slug in (stem, re.sub(r"-\d+$", "", stem)):
            record = reg.get(slug)
            if record is not None:
                return record
        return None

    def retired_family(self, name: str, registry: dict | None = None) -> bool:
        """The registry is the ledger: a family it no longer marks live is not news.

        A pane closed by `orq retire` does not end the run - the session keeps
        going in the background service and can spawn children and write reports
        long after the family was abandoned. Those settles are noise, and acting
        on one restarts work the owner already stopped. Only a record this
        session's own registry still marks live may reach the orchestrator.
        """
        record = self.family_record(name, registry)
        # `shipped` is how a family ends on its own: the foreman writes the
        # report, marks the ledger, then goes idle. Treating it as retired
        # swallowed the one settle that says the work is done - foreman-universe
        # was dropped as "not delivered" at 18:29 and the orchestrator only
        # found out when the owner asked why. Only a family taken away by hand
        # (`retired`, `abandoned`, `cancelled`) is not news.
        return record is not None and record.get("stage") not in (
            "planning",
            "working",
            "review",
            "shipped",
        )

    def shipped_family(self, name: str, registry: dict | None = None) -> bool:
        """The family closed itself: its report is the settle, not a step."""
        record = self.family_record(name, registry)
        return record is not None and record.get("stage") == "shipped"

    def should_speak(self, previous: str, status: str, name: str) -> bool | str:
        if previous == status:
            return False
        if status == "blocked":
            return True
        if not (status in ("idle", "done") and previous == "working"):
            return False
        if name.startswith("foreman-"):
            if self.shipped_family(name):
                # A family that closed itself is not "between steps". Deliver
                # its report once, then stay quiet: on 2026-12-04 a shipped
                # foreman flickered working -> done, was held for "no report",
                # and the stall woke the orchestrator 20 minutes later about
                # work it had already read.
                report = self.report_head(name)
                if report and report["mtime"] != self.report_at_work.get(name):
                    self.report_at_work[name] = report["mtime"]
                    return True
                return False
            if not self.fresh_report(name):
                return paths.HOLD
        return True

    def clear_stall(self, name: str) -> None:
        self.stalls.pop(name, None)

    def family_working(self, slug: str) -> bool:
        return any(child["status"] == "working" for child in self.live_family(slug))

    def snapshot_family(self, name: str, slug: str) -> None:
        if name in self.family_at_hold:
            return
        self.family_at_hold[name] = {
            child["name"]: self.read_seq(child["name"]) for child in self.live_family(slug)
        }

    def family_moved(self, name: str) -> bool:
        seqs = self.family_at_hold.get(name)
        if not seqs:
            return False
        for child, was in seqs.items():
            current = self.read_seq(child)
            if current is not None and was is not None and current != was:
                return True
        return False

    def arm_stall(self, name: str, round_: int = 0, wakes: int = 0) -> None:
        if name in self.stalls:
            return
        armed_at = self.read_seq(name)
        self.snapshot_family(name, name.removeprefix("foreman-"))
        self.stalls[name] = [paths.now() + self.quiet_ms, round_, armed_at, wakes]
        self._save_state()

    def handle_stall(self, name: str) -> None:
        if name not in self.stalls:
            return
        if self.retired_family(name):
            self.stalls.pop(name, None)
            self.family_at_hold.pop(name, None)
            self._save_state()
            paths.log(f"{name}: quiet wake dropped (family retired)", self.pane)
            return
        timer = self.stalls.pop(name)
        round_, armed_at = timer[1], timer[2]
        # wakes = quiet wakes already delivered this episode, <=2. >0 here
        # means this deadline is the one second-wake deadline (first + QUIET).
        wakes = timer[3] if len(timer) > 3 and isinstance(timer[3], int) else 0
        if self.fresh_report(name):
            self.family_at_hold.pop(name, None)
            self._save_state()
            return
        entry = next((item for item in self.panes.values() if item["name"] == name), None)
        if not entry or entry["status"] not in ("idle", "done"):
            self.family_at_hold.pop(name, None)
            self._save_state()
            return
        slug = name.removeprefix("foreman-")
        waiting = self.family_working(slug)
        moved = self.read_seq(name) != armed_at
        child_moved = self.family_moved(name)
        minutes = max(1, round(self.quiet_ms / 60))
        status = f"quiet {minutes}m: no report, nothing working, no activity"
        if wakes >= 1:
            # Second wake, exactly once iff still frozen, no child
            # working/moved, and no fresh report (gated above). Else disarm:
            # no third wake this episode; a new episode re-arms via ingest.
            if wakes >= 2 or waiting or moved or child_moved:
                self.family_at_hold.pop(name, None)
                self._save_state()
                paths.log(f"{name}: second quiet wake suppressed "
                    f"(waiting={waiting} moved={moved} child_moved={child_moved})", self.pane)
                return
            paths.log(f"{name}: {status} (second wake)", self.pane)
            self.family_at_hold.pop(name, None)
            self.enqueue(name, status)
            return
        if round_ < paths.QUIET_ROUNDS and (waiting or moved or child_moved):
            why = "a child is working" if waiting else ("a child is active" if child_moved else "he is active")
            paths.log(f"{name}: quiet but {why} - re-arming", self.pane)
            self.family_at_hold.pop(name, None)
            self.arm_stall(name, round_ + 1, wakes)  # no wake delivered yet
            return
        paths.log(f"{name}: {status} (wake)", self.pane)
        self.family_at_hold.pop(name, None)
        self.enqueue(name, status)
        # Arm the ONE second wake at first_wake + QUIET (quiet_ms == QUIET).
        self.arm_stall(name, paths.QUIET_ROUNDS, wakes + 1)

    def ingest(self, pane_id: str | None, status: str | None, from_snapshot: bool = False) -> None:
        if not pane_id or not status or pane_id == self.pane:
            return
        known = self.panes.get(pane_id)
        if known is None:
            if not from_snapshot:
                self.refresh()
            known = self.panes.get(pane_id)
        if known is None or not known["named"]:
            paths.log(f"{pane_id}: {status} outside this session's family (quiet)", self.pane)
            return
        name = known["name"]
        previous = known["status"] or "unknown"
        self.panes[pane_id] = {**known, "status": status}
        self._save_state()

        if self.retired_family(name):
            self.pending.pop(name, None)
            self.clear_stall(name)
            self._save_state()
            paths.log(f"{name}: {status} (family retired, not delivered)", self.pane)
            return

        if status == "working":
            if name.startswith("foreman-"):
                report = self.report_head(name)
                self.report_at_work[name] = report["mtime"] if report else None
                self.family_at_hold.pop(name, None)
            self.clear_stall(name)
            if self.pending.pop(name, None) is not None:
                paths.log(f"{name}: working again, dropped from the batch", self.pane)
            if not self.pending:
                self.flush_at = None
            self._save_state()
            return

        speak = self.should_speak(previous, status, name)
        if speak is True:
            self.enqueue(name, status)
        elif speak == paths.HOLD:
            paths.log(f"{name}: {previous} -> {status} (held: foreman between steps, no report)", self.pane)
            self.arm_stall(name)
        else:
            paths.log(f"{name}: {previous} -> {status} (quiet)", self.pane)

    # -- loop ----------------------------------------------------------------

    def next_timeout(self) -> float:
        deadlines = [self.next_tick_at]
        if self.flush_at is not None:
            deadlines.append(self.flush_at)
        if self.outbox:
            deadlines.append(self.outbox[0]["next"])
        deadlines.extend(timer[0] for timer in self.stalls.values())
        return max(0.0, min(1.0, min(deadlines) - paths.now()))

    def run_timers(self) -> None:
        self.drain_outbox()
        # Tick check in the loop path: a held settle flushes early once no
        # sibling remains working, else at cap expiry (flush_at).
        if self.pending and self.flush_at is not None and not self.others_working():
            self.flush()
        elif self.flush_at is not None and paths.now() >= self.flush_at:
            self.flush()
        if self.sweep_at <= paths.now():
            self.sweep_at = paths.now() + paths.SWEEP
            try:
                summary = prune.sweep_idle(self.ws)
            except (paths.OrqError, KeyError, TypeError) as error:
                paths.log(f"sweep failed: {error}", self.pane)
            else:
                if summary:
                    paths.log(summary, self.pane)
        for name in [name for name, timer in self.stalls.items() if timer[0] <= paths.now()]:
            self.handle_stall(name)

    def reconcile(self) -> None:
        """Catch a transition that never arrived as an event.

        The socket is a latency optimisation, not a source of truth: panes that
        settled while we were reconnecting, or that were spawned after the last
        subscribe, are found here within one tick.
        """
        before = {pid: entry["status"] for pid, entry in self.panes.items()}
        kept = {pid: dict(entry) for pid, entry in self.panes.items()}
        try:
            self.refresh()
        except (paths.OrqError, KeyError, TypeError) as error:
            paths.log(f"snapshot failed: {error}", self.pane)
            return
        if self.last_snapshot_count == 0 and before:
            # An empty snapshot is a snapshot fault, not a mass retirement:
            # keep the baseline and report that nothing happened.
            self.panes = kept
            paths.log(f"empty snapshot - keeping {len(kept)} known pane(s)", self.pane)
            return
        self._validate_restored_pending()
        for pid, entry in self.panes.items():
            previous = before.get(pid)
            current = entry["status"]
            if previous is not None and previous != current:
                entry["status"] = previous  # ingest reads prev, then sets it
                self.ingest(pid, current, from_snapshot=True)
        for pid in [item for item in before if item not in self.panes]:
            paths.log(f"{pid}: gone from snapshot", self.pane)
            gone_entry = kept.get(pid) or {}
            gone_name = gone_entry.get("name") or ""
            # GONE only once ABSENT_TICKS retention has expired (a subset
            # snapshot or an allow-list drop never gets here), exactly once
            # per disappearance: the persisted marker blocks repeats until
            # the same pane reappears in a snapshot (cleared below).
            if (not gone_name or not gone_entry.get("named") or pid == self.pane
                    or self.absent.get(pid, 0) <= paths.ABSENT_TICKS or gone_name in self.gone):
                continue
            self.gone[gone_name] = pid
            self.enqueue(gone_name, "gone")
        present_names = {entry["name"] for pid, entry in self.panes.items()
                         if pid not in self.absent and entry.get("named") and entry.get("name")}
        cleared_gone = [name for name in self.gone if name in present_names]
        for name in cleared_gone:
            del self.gone[name]
        if cleared_gone:
            self._save_state()

    def tick(self) -> None:
        allow = paths.read_allow(self.pane)
        if allow != self.allow:
            self.allow = allow
        self.reconcile()
        if self.stop:
            return
        # A watcher whose own pane is gone (retired foreman) must not wander
        # on prompting a dead target forever - but absence from a snapshot
        # is not death. Snapshots arrive as subsets, prune rewrites the
        # lists from whatever snapshot it caught, and the own pane is
        # normally absent from the allow-filtered set altogether: the old
        # 6-tick rule exited a healthy watcher ~60s after any such rewrite
        # (foreman-stablepairs watcher, 2026-12-05 11:00Z - scout settle
        # missed). Exit only after a grace of healthy snapshots in which
        # the own pane never appeared. own_seen_at moves only in _refresh,
        # on a snapshot that actually contains the pane.
        if paths.now() - self.own_seen_at > self.pane_missing_grace:
            paths.log(f"own pane {self.pane} absent from snapshot for "
                f"{round(paths.now() - self.own_seen_at)}s - watcher exiting", self.pane)
            self.stop = True
            return
        if self.watched_ids() != self.subscribed:
            self.subscribe()

    def subscribe(self) -> None:
        self.close_socket()
        ids = self.watched_ids()
        if not ids:
            self.subscribed = []
            return
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(5)
            sock.connect(str(paths.SOCKET_PATH))
            sock.sendall(
                (
                    json.dumps(
                        {
                            "id": f"orchestrator-watch-{self.pane}",
                            "method": "events.subscribe",
                            "params": {
                                "subscriptions": [
                                    {"type": "pane.agent_status_changed", "pane_id": pid} for pid in ids
                                ]
                            },
                        }
                    )
                    + "\n"
                ).encode()
            )
            sock.setblocking(True)
        except OSError as error:
            paths.log(f"connect failed: {error}; retry on next tick", self.pane)
            self.subscribed = []
            return
        self.sock = sock
        self.sel.register(sock, selectors.EVENT_READ)
        self.subscribed = ids
        paths.log(f"subscribed to {','.join(ids)} ws={self.ws or 'any'} (self {self.pane})", self.pane)

    def close_socket(self) -> None:
        if self.sock is not None:
            try:
                self.sel.unregister(self.sock)
            except (KeyError, ValueError):
                pass
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self.buf = ""

    def read_socket(self) -> None:
        if self.sock is None:
            return
        try:
            chunk = self.sock.recv(65536)
        except OSError as error:
            paths.log(f"read failed: {error}", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        if not chunk:
            paths.log("connection closed; reconnecting on next tick", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        self.buf += chunk.decode(errors="replace")
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            self.handle_message(message)

    def handle_message(self, message: dict) -> None:
        if message.get("error", {}).get("code") == "events_lost":
            paths.log("events_lost: reopening subscription", self.pane)
            self.subscribed = []
            self.close_socket()
            return
        if message.get("result", {}).get("type") == "subscription_started":
            paths.log("subscription_started", self.pane)
            return
        data = message.get("data") or message
        if (message.get("event") or data.get("event")) != "pane.agent_status_changed":
            return
        self.ingest(data.get("pane_id"), data.get("agent_status"))

    def _loop_once(self) -> None:
        try:
            events = self.sel.select(self.next_timeout())
        except OSError:
            events = []
        for key, _ in events:
            if key.fileobj is self.sock:
                self.read_socket()
        self.run_timers()
        if paths.now() >= self.next_tick_at:
            self.tick()
            self.next_tick_at = paths.now() + paths.TICK

    def _write_dead(self, error: Exception) -> None:
        line = f"{paths.iso()} {type(error).__name__}: {' '.join(str(error).split())}\n"
        for path in (paths.dead_file(self.pane), paths.TMP / paths.dead_file(self.pane).name):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(line)
                return
            except OSError:
                continue
        # log() swallows OSError, so a marker that cannot be written must surface on stderr instead.
        print(f"watcher dead marker could not be written for {self.pane}: {line.strip()}", file=sys.stderr)

    def loop(self) -> int:
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)
        paths.pid_file(self.pane).write_text(str(os.getpid()))
        paths.log(f"watcher start pid={os.getpid()}", self.pane)
        self._load_state()
        self._load_outbox()
        self._announce_preexisting_blocked()
        self.fails = 0
        while not self.stop:
            try:
                self._loop_once()
            except Exception as error:
                self.fails += 1
                paths.log(f"watcher loop failed ({self.fails}/5):\n{traceback.format_exc()}", self.pane)
                if self.fails >= 5:
                    self._save_state()
                    self._write_dead(error)
                    self.close_socket()
                    return 3
                self._sleep(min(2 ** self.fails, 30))
            else:
                self.fails = 0
        self._save_state()  # loop-exit after _stop: pending/stalls/flush survive restart
        self.close_socket()
        paths.log("watcher stop", self.pane)
        return 0

    def _stop(self, *_) -> None:
        self.stop = True


def _poll_pid_dead(pid: int, attempts: int) -> bool:
    for _ in range(attempts):
        if not paths.pid_alive(pid):
            return True
        time.sleep(0.1)
    return not paths.pid_alive(pid)


def _restart_watcher(pane: str) -> bool:
    """Stop the watcher for pane, unlinking its pid file only once the pid
    is confirmed dead. SIGTERM gets a 10s grace, then one SIGKILL and a
    brief re-poll. False means still alive: caller must not unlink and
    must not start a second watcher (ensure_watcher's pid-alive
    early-return is the backstop, but do not rely on asking it)."""
    pid = paths.read_pid(pane)
    if pid and paths.pid_alive(pid):
        if not paths._pid_is_our_watcher(pid, pane):
            # Recycled/foreign pid (or unreadable /proc): never signal it;
            # unlink the stale pid file and let the caller start fresh.
            paths.pid_file(pane).unlink(missing_ok=True)
            return True
        os.kill(pid, signal.SIGTERM)
        if not _poll_pid_dead(pid, 100):  # 100 x 0.1s = 10s SIGTERM grace
            os.kill(pid, signal.SIGKILL)
            if not _poll_pid_dead(pid, 20):
                return False
    paths.pid_file(pane).unlink(missing_ok=True)
    return True


def cmd_watch(args) -> int:
    if args.selftest:
        return selftest_runner()
    spawn.refuse_leaf("run the watcher")
    if args.stop:
        pane = args.pane or paths.require_pane()
        pid = paths.read_pid(pane)
        if not pid or not paths.pid_alive(pid):
            print(f"no watcher for {pane}")
            return 1
        if not paths._pid_is_our_watcher(pid, pane):
            # Recycled/foreign pid (or unreadable /proc): never signal it;
            # unlink the stale pid file (B-7, mirroring _restart_watcher).
            paths.pid_file(pane).unlink(missing_ok=True)
            print(f"watcher pid {pid} for {pane} is not our watcher (stale pid file); cleared without signalling")
            return 0
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            if not paths.pid_alive(pid):
                break
            time.sleep(0.1)
        paths.pid_file(pane).unlink(missing_ok=True)
        print(f"stopped watcher {pid}")
        return 0
    if args.restart:
        pane = args.pane or paths.require_pane()
        if _restart_watcher(pane):
            print(spawn.ensure_watcher(pane))
        else:
            print(f"watcher for {pane} still alive after SIGTERM+SIGKILL; "
                  "pid file kept, not restarted")
        try:
            print("\n".join(paths.LOG.read_text().splitlines()[-4:]))
        except OSError:
            print("(no log yet)")
        return 0
    if args.print_wake:
        watcher = Watcher(args.pane or paths.self_pane() or "w9:p1", args.workspace or paths.self_ws())
        watcher.refresh()
        status = args.wake_status or args.print_wake_status or "idle"
        message, _ = watcher.compose_wake(args.print_wake, status)
        print(f"{len(message)}B\n---\n{message}")
        return 0
    pane = args.pane or paths.require_pane()
    return Watcher(pane, args.workspace or paths.self_ws()).loop()
