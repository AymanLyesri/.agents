"""Extracted from watcher.py group B (delivery/outbox/compose). Watcher inherits via DeliveryMixin.
Delivery outcomes (the _deliver state machine returns tri-state
"delivered" / "busy" / "failed"; flush queues and drain_outbox retains
unannounced except on delivered):
- busy: own pane working, own status unknown, or entry refresh raises ->
  log + "busy" BEFORE any prompt (queued/retained unannounced, attempt NOT
  counted unless ORQ_OUTBOX_BUSY_COUNTS=1). Busy never ages out: the entry
  retries until the pane can take the prompt; only a real failure
  dead-letters, at OUTBOX_MAX_ATTEMPTS. A refresh exception inside
  turn_observed likewise yields no proof from the stale cache.
- failed: prompt-envelope-error (after the 2-attempt policy) or
  proof-timeout (clean prompt, no turn observed, no second prompt) ->
  "failed", counted with backoff; at OUTBOX_MAX_ATTEMPTS the head
  dead-letters (wake-dead.<pane>.jsonl) instead of a log-only drop.
- delivered: envelope-clean + observed seq/status proof, the sole
  delivered path; flush/drain_outbox announce only on delivered.
Legacy deliver seams returning True/None/False normalise to
delivered/delivered/failed via _outcome_of.
Queued wakes whose every named family is retired are dropped with a log
line at drain time, never prompted.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time

from . import lean, paths, registry

REPEAT = "repeat of an earlier wake; ignore if handled"
_WAKE_ID_RE = re.compile(r"^wake-id: [0-9a-f]{12}$")
_EVENT_NAME_RE = re.compile(r"^\[herdr event\] (\S+) ", re.MULTILINE)

class DeliveryMixin:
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

    # -- composition ---------------------------------------------------------

    def compose_wake(self, name: str, status: str) -> tuple[str, list[tuple[str, int]]]:
        return lean.compose_wake(name, status)

    def compose_batch(self, items: list[dict]) -> tuple[str, list[tuple[str, int]]]:
        return lean.compose_batch(items)

    # -- delivery ------------------------------------------------------------

    def _read_seq_or_none(self, own_name: str | None) -> int | None:
        try:
            return self.read_seq(own_name) if own_name else None
        except (paths.OrqError, KeyError, TypeError):
            return None

    @staticmethod
    def _outcome_of(result) -> str:
        if result == "busy":
            return "busy"
        if result in ("delivered", True, None):
            return "delivered"
        if result in ("failed", False):
            return "failed"
        return "delivered" if result else "failed"

    @staticmethod
    def _wake_id_for(body, announced, enq_wall) -> str:
        return hashlib.sha1(f"{','.join(name for name, _ in announced)}|{enq_wall:.6f}|{body}".encode()).hexdigest()[:12]

    @staticmethod
    def _ensure_wake_id(message, announced, enq_wall) -> str:
        first = message.split("\n", 1)[0] if isinstance(message, str) else ""
        if _WAKE_ID_RE.match(first or ""):
            return message
        return f"wake-id: {DeliveryMixin._wake_id_for(message, announced, enq_wall)}\n{message}"

    @staticmethod
    def _body_of(message) -> str:
        text = message if isinstance(message, str) else ""
        first, sep, rest = text.partition("\n")
        return rest if sep and _WAKE_ID_RE.match(first) else text

    @staticmethod
    def _wake_names(entry) -> list[str]:
        """Families an outbox entry speaks for: announced pairs + wake headers."""
        names: list[str] = []
        raw = entry.get("announced") if isinstance(entry, dict) else None
        for pair in raw if isinstance(raw, list) else []:
            if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                    and isinstance(pair[0], str) and pair[0] not in names:
                names.append(pair[0])
        message = entry.get("message") if isinstance(entry, dict) else ""
        for name in _EVENT_NAME_RE.findall(DeliveryMixin._body_of(message)):
            if name not in names:
                names.append(name)
        return names

    def _stale_outbox_entry(self, entry, reg) -> list[str]:
        """Names of an entry whose every family is retired; [] means keep it.

        Fail-open: no names, a live/shipped family or a missing record is not
        stale, and a registry error never drops a queued wake.
        """
        names = self._wake_names(entry)
        if not names:
            return []
        try:
            return names if all(self.retired_family(name, reg) for name in names) else []
        except paths.OrqError:
            return []

    def _purge_stale_outbox(self, reg=None) -> None:
        """Drop queued wakes for retired families (all names retired) with a log."""
        if not self.outbox:
            return
        if reg is None:
            try:
                reg = registry.load_registry()
            except paths.OrqError:
                return
        dropped: list[str] = []
        survivors: list[dict] = []
        for entry in self.outbox:
            names = self._stale_outbox_entry(entry, reg)
            if names:
                dropped.extend(names)
            else:
                survivors.append(entry)
        if not dropped:
            return
        self.outbox = survivors
        self._save_outbox()
        paths.log(f"stale queued wake dropped (family retired): "
                  f"{','.join(sorted(set(dropped)))}", self.pane)

    def _dead_letter_path(self, recipient=None):
        return self.inbox_path.parent / f"wake-dead.{paths.pane_slug(recipient or self.pane)}.jsonl"

    def _dead_letter(self, item: dict, reason: str) -> None:
        # Row construction stays inside the try and announced pairs are
        # validated: drain_outbox has already popped the head, so a raise
        # here would lose the entry and abort the drain. Same pair shape
        # _load_outbox restores (str name, numeric mtime); skip the rest.
        try:
            announced = []
            raw = item.get("announced") if isinstance(item, dict) else None
            for pair in raw if isinstance(raw, list) else []:
                if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                        and isinstance(pair[0], str) and isinstance(pair[1], (int, float)):
                    announced.append([pair[0], pair[1]])
            recipient = item.get("recipient") if isinstance(item, dict) \
                and isinstance(item.get("recipient"), str) and item.get("recipient") else self.pane
            row = {"ts": time.time(), "pane": self.pane, "reason": reason, "recipient": recipient,
                   "attempts": item.get("attempts") if isinstance(item.get("attempts"), int) else 0,
                   "enq_wall": item.get("enq_wall") if isinstance(item.get("enq_wall"), (int, float)) else None,
                   "message": item.get("message", ""),
                   "announced": announced}
            path = self._dead_letter_path(recipient)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
        except (OSError, TypeError, ValueError, AttributeError) as error:
            paths.log(f"dead-letter append failed: {error}", self.pane)

    def _meter_delivery(self, outcome: str, attempts: int, recipient=None) -> None:
        row = {"ts": time.time(), "kind": "delivery", "outcome": outcome,
               "attempts": attempts if isinstance(attempts, int) else 0,
               "pane": self.pane,
               "recipient": recipient if isinstance(recipient, str) and recipient else self.pane}
        try:
            with self.meter_path.open("a") as handle:
                handle.write(json.dumps(row) + "\n")
        except OSError as error:
            paths.log(f"meter delivery append failed: {error}", self.pane)

    def _fresh_panes(self):
        """Read a live snapshot for delivery freshness without clobbering the
        event baseline in self.panes. self.refresh() used to overwrite
        panes[pid].status directly; a working->done settle that landed while
        another wake was being delivered was swallowed and never announced
        (scout-t3vm, 2026-12-15). tick()/reconcile() own baseline diffing."""
        baseline = {pid: dict(entry) for pid, entry in self.panes.items()}
        try:
            self.refresh()
            return {pid: dict(entry) for pid, entry in self.panes.items()}
        finally:
            self.panes = baseline

    def _deliver(self, message: str, recipient=None) -> str:
        target = recipient if isinstance(recipient, str) and recipient else self.pane
        # Deferral is delivery, not holding: a working own pane cannot take
        # this as a new turn yet, so return False and let flush/outbox retry
        # it when the pane next idles. Blocked settles still flush at once.
        # Fresh snapshot first: cached panes may be stale/absent, and the
        # gate + before-snapshots below must be taken after this refresh.
        try:
            fresh = self._fresh_panes()
        except Exception as error:
            paths.log(f"delivery deferred: refresh failed: {error}", self.pane)
            return "busy"
        own = fresh.get(target) or {}
        if not own.get("status") or own.get("status") == "unknown":
            paths.log(f"delivery deferred: own pane {target} status unknown", self.pane)
            return "busy"
        if own.get("status") == "working":
            paths.log(f"delivery deferred: own pane {target} working", self.pane)
            return "busy"
        before_status = own.get("status")
        own_name = own.get("name") or None
        before_seq = self._read_seq_or_none(own_name)

        def turn_observed() -> bool:
            seq = self._read_seq_or_none(own_name)
            if before_seq is not None and seq is not None and seq > before_seq:
                return True
            try:
                fresh = self._fresh_panes()
            except Exception:
                return False
            status = (fresh.get(target) or {}).get("status")
            # Status proof needs a known before-status: observed "working"
            # with before unknown is a pre-existing turn, not proof. Only
            # the seq branch above may prove in that case (defence in depth;
            # the entry guard already defers unknown-before deliveries).
            if not status or status == "unknown" or not before_status or before_status == "unknown":
                return False
            return status != before_status

        error = ""
        for attempt in (1, 2):
            try:
                proc = paths.run(["herdr", "agent", "prompt", target, message], timeout=120)
                try:
                    answer = json.loads(proc.stdout) if proc.stdout else {}
                except json.JSONDecodeError:
                    answer = {}
                if not isinstance(answer, dict):
                    answer = {}
                envelope_error = answer.get("error")
                if proc.returncode == 0 and not envelope_error:
                    # Bounded synchronous wait <= proof_wait_s (6.0s, watcher.py)
                    # for turn proof; an unproven clean prompt gets no 2nd prompt.
                    deadline = time.monotonic() + self.proof_wait_s
                    while True:
                        if turn_observed():
                            paths.log(f"prompted {target} ({len(message)}B)", self.pane)
                            return "delivered"
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        time.sleep(min(0.5, remaining))
                    # Unproven: no second prompt here; the outbox retry may
                    # re-prompt later (at-least-once, see report).
                    paths.log(f"prompt unproven: no turn observed for {target}", self.pane)
                    return "failed"
                detail = envelope_error.get("message") if isinstance(envelope_error, dict) else envelope_error
                error = str(detail or (proc.stderr or proc.stdout).strip())[:300]
            except (paths.OrqError, subprocess.SubprocessError, OSError) as caught:
                error = str(caught)[:300]
            if attempt == 1:
                time.sleep(1)  # bounded wait between the 2 attempts
        # Queueing is the caller's job (flush/drain_outbox persist the outbox);
        # this seam only reports the outcome.
        paths.log(f"prompt failed: {error}", self.pane)
        return "failed"

    @staticmethod
    def _backoff_delay(attempts: int) -> float:
        # Policy: OUTBOX_BACKOFF_BASE_S doubling per failed attempt, capped at
        # OUTBOX_BACKOFF_CAP_S (the cap is already reached at exponent 4).
        exponent = max(0, min(attempts - 1, 4))
        return min(paths.OUTBOX_BACKOFF_CAP_S, paths.OUTBOX_BACKOFF_BASE_S * 2 ** exponent)

    def _save_outbox(self) -> bool:
        """Persist the outbox as JSON lines at inbox_path (same wake-inbox name
        via control_file, structured content): message, announced, attempts
        and next-retry wall time per entry, so a reload loses none of them.
        Returns True iff persisted (or the empty-outbox unlink was done);
        existing callers ignore the result, migration gates unlink on it."""
        try:
            offset = time.time() - paths.now()  # monotonic -> wall, once per save
            lines = []
            for entry in self.outbox:
                if not isinstance(entry.get("message"), str):
                    continue
                attempts = entry.get("attempts")
                next_mono = entry.get("next")
                enq_wall = entry.get("enq_wall")
                lines.append(json.dumps({
                    "message": entry["message"],
                    "announced": [[name, mtime] for name, mtime in entry.get("announced", [])],
                    "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                    "next_wall": next_mono + offset if isinstance(next_mono, (int, float))
                    else time.time(),
                    "enq_wall": enq_wall if isinstance(enq_wall, (int, float)) else time.time(),
                    "recipient": entry.get("recipient") if isinstance(entry.get("recipient"), str)
                    and entry.get("recipient") else self.pane,
                }))
            if not lines:
                self.inbox_path.unlink(missing_ok=True)
                return True
            tmp = self.inbox_path.with_name(self.inbox_path.name + ".tmp")
            paths.atomic_write(tmp, self.inbox_path, "\n".join(lines) + "\n")
            return True
        except (OSError, TypeError, ValueError) as error:
            paths.log(f"outbox persist failed: {error}", self.pane)
            return False

    @staticmethod
    def _parse_outbox_text(text: str, default_recipient, legacy_enq_wall) -> list[dict]:
        # Shared by _load_outbox (root file) and _migrate_legacy_inboxes
        # (legacy per-pane files): structured JSON-lines keep their
        # attempts/backoff/announced/recipient (default=default_recipient);
        # any bad line makes the whole file ONE legacy entry, attempts=0,
        # due now, leading "---\n" stripped, enq_wall=legacy_enq_wall.
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            return []
        structured: list[dict] | None = []
        for line in lines:
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                structured = None
                break
            if not isinstance(entry, dict) or not isinstance(entry.get("message"), str):
                structured = None
                break
            attempts = entry.get("attempts")
            announced = []
            for pair in entry.get("announced", []) if isinstance(entry.get("announced"), list) else []:
                if isinstance(pair, (list, tuple)) and len(pair) == 2 \
                        and isinstance(pair[0], str) and isinstance(pair[1], (int, float)):
                    announced.append((pair[0], pair[1]))
            next_wall = entry.get("next_wall")
            due = paths.now() + (next_wall - time.time()) if isinstance(next_wall, (int, float)) else paths.now()
            enq_wall = entry.get("enq_wall")
            structured.append({
                "message": entry["message"],
                "announced": announced,
                "attempts": attempts if isinstance(attempts, int) and attempts > 0 else 0,
                "next": due,
                "enq_wall": enq_wall if isinstance(enq_wall, (int, float)) else legacy_enq_wall,
                "recipient": entry.get("recipient") if isinstance(entry.get("recipient"), str)
                and entry.get("recipient") else default_recipient,
            })
        if structured is None:
            message = text.strip("\n")
            if message.startswith("---\n"):
                message = message[4:]
            if message == "---" or not message.strip():
                return []
            return [{"message": message, "announced": [], "attempts": 0,
                     "next": paths.now(), "enq_wall": legacy_enq_wall,
                     "recipient": default_recipient, "_legacy_markdown": True}]
        return structured

    def _load_outbox(self) -> None:
        """Reload wakes queued before a restart, so a block that cost us the
        prompt does not cost us the settle too (scout-exec-clmm, 2026-12-05:
        prompted while the orchestrator pane was blocked on a question, the
        wake landed in the inbox, and nothing ever re-sent it).

        Structured JSON-lines entries reload with attempts/backoff/announced
        intact. Legacy choice: a markdown inbox without that metadata loads
        as ONE entry holding the whole legacy content, attempts=0, due now
        (the old "\n---\n" split is ambiguous when a message contains it).

        Physical/logical split: this loads only the one physical root inbox
        (self.inbox_path); entries carry a logical recipient pane, defaulting
        to this watcher pane. Legacy per-pane files are folded in by
        _migrate_legacy_inboxes at startup, not here."""
        self.outbox = []
        try:
            text = self.inbox_path.read_text(errors="replace")
        except OSError:
            return
        # Root legacy path keeps enq=time.time() (unchanged byte-identical).
        self.outbox = self._parse_outbox_text(text, self.pane, time.time())
        for entry in self.outbox:
            entry.pop("_legacy_markdown", None)
            entry["message"] = self._ensure_wake_id(
                entry["message"], entry.get("announced", []), entry.get("enq_wall", time.time()))
        if self.outbox:
            self._save_outbox()
            paths.log(f"reloaded {len(self.outbox)} queued wake(s) from {self.inbox_path}", self.pane)

    def _migrate_legacy_inboxes(self) -> None:
        # Finding 6 (C-migration): fold every legacy per-foreman inbox
        # (TMP + LEGACY) into the one physical root inbox, keeping each
        # entry's logical recipient. Order per file is merge-append-save-
        # then-unlink: legacy files are unlinked only after the survivors
        # are durably saved (or nothing was appended), so a crash between
        # save and unlink re-migrates harmlessly (dedupe below).
        # Assumption: no legacy per-foreman watcher is alive during
        # migration (single root watcher invariant).
        try:
            root_resolved = self.inbox_path.resolve()
        except OSError:
            root_resolved = self.inbox_path
        files = [p for p in sorted({*paths.TMP.glob("wake-inbox.*.md"),
                                     *paths.LEGACY.glob("wake-inbox.*.md")})
                 if p.resolve() != root_resolved]
        for path in files:
            try:
                text = path.read_text(errors="replace")
            except OSError as error:
                paths.log(f"legacy inbox unreadable, kept: {path}: {error}", self.pane)
                continue
            try:
                legacy_enq_wall = path.stat().st_mtime
            except OSError:
                legacy_enq_wall = time.time()
            default_recipient = paths.pane_from_slug(
                path.stem.removeprefix("wake-inbox.")) or self.pane
            entries = self._parse_outbox_text(text, default_recipient, legacy_enq_wall)
            unstamped_bodies = [entry["message"] for entry in entries]
            legacy_flags = [entry.pop("_legacy_markdown", False) for entry in entries]
            for entry in entries:
                entry["message"] = self._ensure_wake_id(
                    entry["message"], entry.get("announced", []),
                    entry.get("enq_wall", time.time()))
            seen = {(e.get("recipient") if isinstance(e.get("recipient"), str)
                     and e.get("recipient") else self.pane, e.get("message"))
                    for e in self.outbox if isinstance(e.get("message"), str)}
            seen_bodies = {((e.get("recipient") if isinstance(e.get("recipient"), str)
                             and e.get("recipient") else self.pane), self._body_of(e.get("message")))
                           for e in self.outbox if isinstance(e.get("message"), str)}
            survivors = []
            for entry, unstamped_body, is_legacy_markdown in zip(entries, unstamped_bodies, legacy_flags):
                key = (entry.get("recipient"), entry["message"])
                if key in seen:
                    continue
                # D4: legacy-markdown root+shadow duplicates stamp from
                # different enq_walls (root load time vs shadow mtime), so
                # stamped dedupe misses them; also dedupe those candidates
                # on the unstamped body. Structured repeats with a distinct
                # enq_wall are legit and keep stamped-only dedupe.
                if is_legacy_markdown and (entry.get("recipient"), unstamped_body) in seen_bodies:
                    continue
                seen.add(key)
                seen_bodies.add((entry.get("recipient"), self._body_of(entry["message"])))
                survivors.append(entry)
            self.outbox.extend(survivors)
            saved = self._save_outbox() if survivors else True
            if survivors and not saved:
                paths.log(f"legacy inbox kept (root save failed): {path}", self.pane)
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError as error:
                paths.log(f"legacy inbox unlink failed, kept: {path}: {error}", self.pane)
            if survivors:
                paths.log(f"migrated {len(survivors)} queued wake(s) from legacy inbox {path}", self.pane)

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
            if isinstance(getattr(self, "tree", None), dict) and pid == self.pane:
                continue
            if (entry["named"] and entry["status"] == "blocked"
                    and known.get(pid) != "blocked"):
                paths.log(f"{entry['name']}: blocked before this watcher started (wake)", self.pane)
                self.enqueue(entry["name"], "blocked", pid)

    def drain_outbox(self) -> None:
        def recipient_of(entry):
            recipient = entry.get("recipient") if isinstance(entry, dict) else None
            return recipient if isinstance(recipient, str) and recipient else self.pane

        self._purge_stale_outbox()
        # Per-recipient passes in order of first due entry. A recipient with
        # survivors (busy/failed, not dead-lettered) is finished for this
        # call; other recipients still process. Within a recipient, collection
        # stops at its first non-due entry and at the batch cap (legacy rules).
        finished: set[str] = set()
        while True:
            recipient = None
            for entry in self.outbox:
                candidate = recipient_of(entry)
                if candidate not in finished and entry.get("next", 0) <= paths.now():
                    recipient = candidate
                    break
            if recipient is None:
                break
            included: list[dict] = []
            parts: list[str] = []
            priors: list[int] = []
            included_idx: list[int] = []
            for index, entry in enumerate(self.outbox):
                if recipient_of(entry) != recipient:
                    continue
                if entry.get("next", 0) > paths.now():
                    break
                if not isinstance(entry.get("enq_wall"), (int, float)):
                    entry["enq_wall"] = time.time()
                entry["message"] = self._ensure_wake_id(
                    entry["message"], entry.get("announced", []), entry["enq_wall"])
                prior = entry.get("attempts") if isinstance(entry.get("attempts"), int) else 0
                seg = (REPEAT + "\n" if prior > 0 else "") + entry["message"]
                if included and len("\n\n".join(parts + [seg])) > paths.BATCH_CAP:
                    break
                included.append(entry)
                parts.append(seg)
                priors.append(prior)
                included_idx.append(index)
            if not included:
                finished.add(recipient)
                continue
            joined = "\n\n".join(parts)
            included_ids = {id(entry) for entry in included}
            remaining = [(index, entry) for index, entry in enumerate(self.outbox)
                         if id(entry) not in included_ids]
            self.outbox = [entry for _, entry in remaining]
            outcome = self._outcome_of(self.deliver(joined, recipient))
            if outcome == "delivered":
                for entry in included:
                    for name, mtime in entry.get("announced", []):
                        self.announced[name] = mtime
                self._save_state()
                self._save_outbox()
                paths.log(f"queued wake delivered on retry ({len(joined)}B)", self.pane)
                self._meter_delivery(outcome, max(p + 1 for p in priors), recipient)
                continue
            if outcome == "busy" and not paths.busy_counts():
                survivors: list[dict] = []
                survivor_idx: list[int] = []
                for entry, prior, index in zip(included, priors, included_idx):
                    entry["attempts"] = prior
                    # Busy never ages out: it retries until the pane can take
                    # the prompt; only real failures reach the attempt cap.
                    entry["next"] = paths.now() + self._backoff_delay(max(1, prior))
                    survivors.append(entry)
                    survivor_idx.append(index)
                self.outbox = [entry for _, entry in sorted(remaining + list(zip(survivor_idx, survivors)))]
                self._save_outbox()
                self._meter_delivery(outcome, max(priors), recipient)
                finished.add(recipient)
                continue
            survivors = []
            survivor_idx = []
            new_attempts: list[int] = []
            for entry, prior, index in zip(included, priors, included_idx):
                attempts = prior + 1
                new_attempts.append(attempts)
                entry["attempts"] = attempts
                if attempts >= paths.OUTBOX_MAX_ATTEMPTS:
                    paths.log(f"outbox head skipped after {attempts} attempts: "
                        f"{self._body_of(entry['message'])[:80]!r}", self.pane)
                    self._dead_letter(entry, "max-attempts")
                else:
                    entry["next"] = paths.now() + self._backoff_delay(attempts)
                    survivors.append(entry)
                    survivor_idx.append(index)
            self.outbox = [entry for _, entry in sorted(remaining + list(zip(survivor_idx, survivors)))]
            self._save_outbox()
            self._meter_delivery(outcome, max(new_attempts), recipient)
            if survivors:
                finished.add(recipient)
