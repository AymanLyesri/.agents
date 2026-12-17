"""Extracted from watcher.py group C (state machine). Semantics frozen; Watcher inherits via WatchMachineMixin."""
from __future__ import annotations

import json
import os
import re
import time

from . import paths, registry

class WatchMachineMixin:
    # -- state machine -------------------------------------------------------

    @staticmethod
    def _family_key(name: str) -> str:
        stem = re.sub(rf"^(?:{'|'.join(paths.ROLES)})-", "", name or "")
        return re.sub(r"-\d+$", "", stem)

    def others_working(self, names=None, recipient=None) -> bool:
        # Sibling hold is family-scoped: a settle holds only for a working
        # same-family sibling (slug after role/-N strip; N slices of one
        # slug are one family). ORQ_HOLD_SCOPE=all restores the old
        # all-pane hold. The watcher own pane and the settling panes
        # themselves never count as the sibling. In tree mode with a
        # recipient, the candidate must also be that recipient's direct
        # tree child (recipient itself excluded, mirroring self.pane).
        tree_scope = recipient is not None and isinstance(getattr(self, "tree", None), dict)
        if paths.hold_scope_all():
            if not tree_scope:
                return any(entry["named"] and entry["status"] == "working"
                           for entry in self.panes.values())
            return any(
                pid not in (self.pane, recipient)
                and entry["named"] and entry["status"] == "working"
                and self._parent_of(pid) == recipient
                for pid, entry in self.panes.items())
        # Callers always pass non-empty bucket names (enqueue/run_timers);
        # names=None/empty keeps the signature compatible and holds nobody.
        targets = list(names) if names is not None else []
        families = {self._family_key(name) for name in targets}
        settling = set(targets)
        return any(
            pid != self.pane
            and (not tree_scope or (pid != recipient and self._parent_of(pid) == recipient))
            and entry["named"] and entry["status"] == "working"
            and entry.get("name") not in settling
            and self._family_key(entry.get("name") or "") in families
            for pid, entry in self.panes.items())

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
            if isinstance(row, dict) and row.get("kind") != "delivery" \
                    and isinstance(row.get("ts"), (int, float)) \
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

    def meter_row(self, item: dict, batch_size=None, flush_reason=None,
                  report_mtime=None) -> None:
        # No token/step field exists in any herdr row payload this code reads
        # (agent_rows pass-through, snapshot agents, agent get): the only numeric
        # source is state_change_seq, logged as seq — never relabelled as steps.
        ts = time.time()
        row = {"ts": ts, "name": item["name"], "status": item["status"],
               "seq": item.get("seq"), "enq_wall": item.get("enq_wall"),
               "batch_size": batch_size, "flush_reason": flush_reason,
               "report_mtime": report_mtime,
               "recipient": item.get("recipient") if isinstance(item.get("recipient"), str) else self.pane}
        enq_wall = item.get("enq_wall")
        if isinstance(enq_wall, (int, float)) and ts - enq_wall >= 0:
            self.hold_samples.append(ts - enq_wall)
            self.hold_samples = self.hold_samples[-200:]
        try:
            with self.meter_path.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
        except OSError as error:
            paths.log(f"meter append failed for {item['name']}: {error}", self.pane)

    def _pending_buckets(self):
        buckets: dict[str, list] = {}
        for entry in self.pending.values():
            recipient = entry.get("recipient") if isinstance(entry, dict) else None
            key = recipient if isinstance(recipient, str) and recipient else self.pane
            buckets.setdefault(key, []).append(entry)
        return buckets

    def _chain_records(self) -> dict:
        """Validated tree chains; malformed entries skipped, never raises."""
        try:
            tree = getattr(self, "tree", None)
            if not isinstance(tree, dict):
                return {}
            chains = tree.get("chains")
            if not isinstance(chains, dict):
                return {}
            out = {}
            for cid, rec in chains.items():
                if not isinstance(cid, str) or not cid or not isinstance(rec, dict):
                    continue
                recipient = rec.get("recipient")
                members = rec.get("members")
                cap_wall = rec.get("cap_wall")
                if not isinstance(recipient, str) or not recipient:
                    continue
                if not isinstance(members, list) or not members \
                        or not all(isinstance(m, str) for m in members):
                    continue
                if not isinstance(cap_wall, (int, float)) or isinstance(cap_wall, bool):
                    continue
                out[cid] = dict(rec)
            return out
        except Exception:
            return {}

    def _pid_for_name(self, name):
        for pid, entry in getattr(self, "panes", {}).items():
            if isinstance(entry, dict) and entry.get("name") == name:
                return pid
        tree = getattr(self, "tree", None)
        if isinstance(tree, dict) and isinstance(tree.get("panes"), dict):
            for pid, entry in tree["panes"].items():
                if isinstance(entry, dict) and entry.get("name") == name:
                    return pid
        return None

    def _chain_id_for(self, name, pane_id, recipient):
        pid = pane_id if isinstance(pane_id, str) and pane_id else self._pid_for_name(name)
        if not pid:
            return None
        records = self._chain_records()
        for cid in sorted(records):
            if records[cid]["recipient"] == recipient and pid in records[cid]["members"]:
                return cid
        return None

    def _chain_pending_pids(self, cid):
        pids = set()
        for entry in self.pending.values():
            if isinstance(entry, dict) and entry.get("chain") == cid and entry.get("name"):
                pid = self._pid_for_name(entry["name"])
                if pid:
                    pids.add(pid)
        return pids

    def _chain_complete(self, cid) -> bool:
        rec = self._chain_records().get(cid)
        if rec is None:
            return False
        done = self._chain_pending_pids(cid) | set(
            getattr(self, "chain_flushed", {}).get(cid) or [])
        return set(rec["members"]).issubset(done)

    def _recompute_flush_at(self) -> None:
        walls = [entry.get("fire_wall") for entry in self.pending.values()
                 if isinstance(entry, dict) and isinstance(entry.get("fire_wall"), (int, float))]
        if walls:
            self.flush_at = min(walls) - (time.time() - paths.now())
        else:
            self.flush_at = paths.now() if any(
                isinstance(e, dict) and e.get("name") and not e.get("chain")
                for e in self.pending.values()) else None

    def flush(self, reason: str = "immediate", recipient=None, chain=None) -> None:
        buckets = self._pending_buckets()
        if recipient is not None:
            if recipient not in buckets:
                self._recompute_flush_at()
                return
            self._flush_bucket(reason, recipient, chain)
            return
        if not buckets:
            self.flush_at = None
            return
        for bucket_recipient in list(buckets):
            self._flush_bucket(reason, bucket_recipient, chain)

    def _flush_bucket(self, reason: str, recipient: str, chain=None) -> None:
        # chain=None => unchained entries only; a chain id => that chain only.
        originals = []
        for name, entry in list(self.pending.items()):
            entry_recipient = entry.get("recipient") if isinstance(entry, dict) else None
            key = entry_recipient if isinstance(entry_recipient, str) and entry_recipient else self.pane
            if key != recipient:
                continue
            entry_chain = entry.get("chain") if isinstance(entry, dict) else None
            if chain is None:
                if isinstance(entry_chain, str) and entry_chain:
                    continue
            elif entry_chain != chain:
                continue
            originals.append(dict(entry) if isinstance(entry, dict) else
                             {"name": name, "status": entry, "enq_wall": None})
        if not originals:
            self._recompute_flush_at()
            return
        try:
            reg = registry.load_registry()
        except paths.OrqError:
            reg = None
        if reg is not None:
            stale = [orig for orig in originals
                     if self.retired_family(orig.get("name") or "", reg)]
            if stale:
                stale_names = {orig["name"] for orig in stale}
                for name in stale_names:
                    self.pending.pop(name, None)
                for orig in stale:
                    cid = orig.get("chain") if isinstance(orig, dict) else None
                    if isinstance(cid, str) and cid:
                        pid = self._pid_for_name(orig["name"])
                        flushed = self.chain_flushed.setdefault(cid, [])
                        if pid and pid not in flushed:
                            flushed.append(pid)
                originals = [orig for orig in originals if orig["name"] not in stale_names]
                self._recompute_flush_at()
                self._save_state()
                paths.log(f"stale pending dropped (family retired): "
                          f"{','.join(sorted(stale_names))}", self.pane)
                if not originals:
                    return
        items = []
        for orig in originals:
            items.append({"name": orig["name"], "status": orig["status"],
                          "seq": orig.get("seq") if isinstance(orig.get("seq"), int) else None,
                          "enq_wall": orig.get("enq_wall")
                          if isinstance(orig.get("enq_wall"), (int, float)) else None,
                          "metered": bool(orig.get("metered")),
                          "chain": orig.get("chain") if isinstance(orig.get("chain"), str) else None,
                          "recipient": recipient})
        # Bucket cleared before delivery, so metering here fires exactly once
        # per settle: immediate, held/coalesced, stall and restored pending
        # all pass through. Overflow leftovers re-enter pending below flagged
        # metered, so their follow-up flush does not meter a second time.
        for orig in originals:
            self.pending.pop(orig["name"], None)
        self._recompute_flush_at()
        for item in items:
            if not item["metered"]:
                try:
                    report = self.report_head(item["name"])
                except OSError:
                    report = None  # pending already cleared: never abort flush here
                self.meter_row(item, batch_size=len(items), flush_reason=reason,
                               report_mtime=report["mtime"] if report else None)
        if len(items) == 1:
            message, announced = self.compose_wake(items[0]["name"], items[0]["status"])
        else:
            message, announced = self.compose_batch(items)
        summary = ",".join(f"{item['name']}:{item['status']}" for item in items)
        paths.log(f"flush {summary} ({len(message)}B)", self.pane)
        # Settles whose block did not fit the composed message (batch
        # overflow) are not in it: re-queue them as follow-up pending.
        # Header inclusion, not announced, decides: a delivered block with
        # no report file is in the message but never in announced.
        included = {item["name"] for item in items
                    if f"[herdr event] {item['name']} " in message}
        chain_accounting_changed = False
        if chain is not None:
            flushed = self.chain_flushed.setdefault(chain, [])
            for item in items:
                if item["name"] in included:
                    pid = self._pid_for_name(item["name"])
                    if pid and pid not in flushed:
                        flushed.append(pid)
                        chain_accounting_changed = True
        leftovers = [orig for orig in originals if orig["name"] not in included]
        included_enqs = [item["enq_wall"] for item in items
                         if item["name"] in included
                         and isinstance(item["enq_wall"], (int, float))]
        enq_min = min(included_enqs) if included_enqs else time.time()
        message = self._ensure_wake_id(message, announced, enq_min)
        outcome = self._outcome_of(self.deliver(message, recipient))
        if outcome == "delivered":
            for name, mtime in announced:
                self.announced[name] = mtime
            self._save_state()
            self._meter_delivery(outcome, 1, recipient)
        else:
            # Not delivered, not announced: marking it announced here is what
            # swallowed scout-exec-clmm - the settle was recorded as told, the
            # inbox copy was never re-sent, and reconciliation stayed silent.
            # Busy does not count an attempt (rollback flag restores counting);
            # a real failure here counts 1, the delivery that just failed.
            busy_uncounted = outcome == "busy" and not paths.busy_counts()
            attempts = 0 if busy_uncounted else 1
            self.outbox.append({"message": message, "announced": announced,
                                "attempts": attempts,
                                "enq_wall": enq_min, "recipient": recipient,
                                "next": paths.now() + self._backoff_delay(max(1, attempts))})
            self._save_outbox()
            self._save_state()  # pending/flush change persists even when delivery failed
            self._meter_delivery(outcome, attempts, recipient)
            paths.log(f"wake queued for retry ({summary})", self.pane)
        if leftovers:
            for orig in leftovers:
                entry = dict(orig)
                entry.setdefault("name", orig.get("name"))
                if not isinstance(entry.get("enq_wall"), (int, float)):
                    entry["enq_wall"] = time.time()
                entry["fire_wall"] = time.time()
                entry["metered"] = True
                if not (isinstance(entry.get("recipient"), str) and entry.get("recipient")):
                    entry["recipient"] = recipient
                self.pending[entry["name"]] = entry
            self._recompute_flush_at()  # leftovers due on the next timers tick, no spin here
            self._save_state()
            paths.log(f"overflow re-queued {','.join(e['name'] for e in leftovers)}", self.pane)
        if chain is not None and not leftovers:
            # Drop the flushed accounting only once every member is shipped
            # (pending union flushed covers the record); a partial flush
            # (blocked/gone/complete or metered-overflow follow-up, shipped
            # as reason "cap") keeps it so the residual can complete.
            rec = self._chain_records().get(chain)
            if rec is not None:
                done = self._chain_pending_pids(chain) | set(
                    self.chain_flushed.get(chain) or [])
                if set(rec["members"]).issubset(done) and chain in self.chain_flushed:
                    del self.chain_flushed[chain]
                    chain_accounting_changed = True
        if chain_accounting_changed:
            self._save_state()

    def enqueue(self, name: str, status: str, pane_id=None) -> None:
        recipient = self._recipient_for_pane(pane_id) if pane_id else self._recipient_for_name(name)
        if recipient is None:
            return  # tree mode: the root's own settle is silent
        enq_wall = time.time()
        entry = {"name": name, "status": status, "enq_wall": enq_wall,
                 "fire_wall": enq_wall + self.coalesce, "seq": self.read_seq(name),
                 "recipient": recipient}
        cid = self._chain_id_for(name, pane_id, recipient)
        chain_rec = self._chain_records().get(cid) if cid else None
        if cid and chain_rec is not None:
            entry["chain"] = cid
            # no flush cap: held until chain completes or blocked/gone; overflow leftovers re-stamp due at _flush_bucket
            entry["fire_wall"] = None
        else:
            cid = None
        self.pending[name] = entry
        bucket_names = [item.get("name") for item in self.pending.values()
                        if isinstance(item, dict) and item.get("name")
                        and not item.get("chain")
                        and (item.get("recipient") if isinstance(item.get("recipient"), str)
                             and item.get("recipient") else self.pane) == recipient]
        # Blocked and GONE bypass the hold (immediate, this bucket only); no
        # sibling working is immediate, as before. Sibling-working holds to
        # the adaptive cap (fire_wall = enq + cap); cap 0 is the kill-switch
        # (coalesce only). The immediate gate covers this recipient's bucket:
        # flush() ships that bucket, so a cross-bucket check would release
        # another recipient's held settle early.
        if status in ("blocked", "gone"):
            if cid:
                self.flush("blocked", recipient, chain=cid)
            else:
                self.flush("blocked", recipient)
            return
        if cid:
            # Chained settles supersede the legacy sibling hold (incl.
            # ORQ_HOLD_SCOPE=all): held until the predetermined set is
            # complete (pending stamped union already-flushed); no time cap.
            if self._chain_complete(cid):
                self.flush("chain-complete", recipient, chain=cid)
            else:
                self._recompute_flush_at()
                self._save_state()
            return
        if not self.others_working(bucket_names, recipient) or len(bucket_names) > paths.MAX_PENDING:
            self.flush("immediate", recipient)
            return
        delay = self.coalesce if self.hold_max <= 0 else self._effective_hold()
        entry["fire_wall"] = enq_wall + delay
        self._recompute_flush_at()
        # First held in this bucket; the global flush_at may already be set
        # by another bucket's hold, which must not suppress this log.
        if len(bucket_names) == 1:
            paths.log(f"buffered {name}:{status} ({len(bucket_names)} pending)", self.pane)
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
        stem = re.sub(rf"^(?:{'|'.join(paths.ROLES)})-", "", name)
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

    def _purge_stale_pending(self) -> None:
        """Drop queued settles (pending and restored) whose family is retired.

        A retire between enqueue and flush would otherwise still prompt the
        parent about work the owner stopped. Fail-open on an unreadable
        registry. A dropped chained settle counts its pid as flushed so a live
        residual chain can still complete.
        """
        if not self.pending and not self._restored_pending:
            return
        try:
            reg = registry.load_registry()
        except paths.OrqError:
            return
        dropped: list[str] = []
        for name in list(self.pending):
            if not isinstance(name, str) or not self.retired_family(name, reg):
                continue
            entry = self.pending.pop(name)
            dropped.append(name)
            cid = entry.get("chain") if isinstance(entry, dict) else None
            if isinstance(cid, str) and cid:
                pid = self._pid_for_name(name)
                flushed = self.chain_flushed.setdefault(cid, [])
                if pid and pid not in flushed:
                    flushed.append(pid)
        kept: list[dict] = []
        for entry in self._restored_pending:
            name = entry.get("name") if isinstance(entry, dict) else None
            if isinstance(name, str) and self.retired_family(name, reg):
                dropped.append(name)
                cid = entry.get("chain") if isinstance(entry, dict) else None
                if isinstance(cid, str) and cid:
                    pid = self._pid_for_name(name)
                    flushed = self.chain_flushed.setdefault(cid, [])
                    if pid and pid not in flushed:
                        flushed.append(pid)
            else:
                kept.append(entry)
        if not dropped:
            return
        self._restored_pending = kept
        self._recompute_flush_at()
        self._save_state()
        paths.log(f"stale pending dropped (family retired): "
                  f"{','.join(sorted(set(dropped)))}", self.pane)

    def should_speak(self, previous: str, status: str, name: str) -> bool | str:
        if status == "blocked":
            return previous != status
        if status not in ("idle", "done"):
            return False
        if previous == status:
            # Duplicate settle event (socket repeats done, or the working edge
            # was never observed). Still speak when an unseen report exists:
            # the report is the settle evidence (scout-t3vm, 2026-12-15).
            if name in self.pending:
                return False
            report = self.fresh_report(name)
            if not report:
                return False
            if name.startswith("foreman-"):
                self.report_at_work[name] = report["mtime"]
            return True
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
                return paths.HOLD if previous == "working" else False
            return True
        if previous == "working":
            return True
        # Missed working edge: baseline was idle/done while the agent ran; a
        # fresh unseen report is the settle evidence.
        return bool(self.fresh_report(name))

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
        if status not in paths.TIER1_STATUSES:
            if status != "unknown":
                paths.log(f"{pane_id}: backend status {status!r} -> unknown (tier1)", self.pane)
            status = "unknown"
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
                self._recompute_flush_at()
            if not self.pending:
                self.flush_at = None
            self._save_state()
            return

        speak = self.should_speak(previous, status, name)
        if speak is True:
            self.enqueue(name, status, pane_id)
        elif speak == paths.HOLD:
            paths.log(f"{name}: {previous} -> {status} (held: foreman between steps, no report)", self.pane)
            self.arm_stall(name)
        else:
            paths.log(f"{name}: {previous} -> {status} (quiet)", self.pane)
