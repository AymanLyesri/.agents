"""Extracted from watcher.py group B (delivery/outbox/compose). Semantics frozen; Watcher inherits via DeliveryMixin.
Delivery outcomes (the _deliver state machine; flush queues and
drain_outbox retains-with-backoff, both unannounced, on False):
- defer-busy: own pane working -> log + False (queued/retained unannounced).
- defer-unknown: own pane status unknown -> log + False (same).
- defer-refresh-exception: entry refresh raises -> log
  "delivery deferred: refresh failed: ..." + False BEFORE any prompt or
  before-snapshots (queued/retained unannounced, no prompt, no announce).
  A refresh exception inside turn_observed likewise returns False: no
  proof from the stale cache this poll.
- drain-drop-after-max-attempts: an outbox head that reaches
  OUTBOX_MAX_ATTEMPTS failed deliveries is popped and logged as skipped,
  its settles left unannounced, and the next entry behind it proceeds.
- prompt-envelope-error -> retry unannounced: error envelope or prompt
  failure -> False after the 2-attempt policy (queued/retained).
- proof-timeout -> retry unannounced: clean prompt but no turn observed
  before the deadline -> False, no second prompt in this call.
- announced ONLY on envelope-clean + observed seq/status proof: the sole
  True path; flush/drain_outbox announce only on non-False.
"""
from __future__ import annotations

import json
import subprocess
import time

from . import lean, paths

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
        except Exception as error:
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
            except Exception:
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
            except (paths.OrqError, subprocess.SubprocessError, OSError) as caught:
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
