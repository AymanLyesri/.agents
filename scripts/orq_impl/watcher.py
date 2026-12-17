"""Watcher daemon shell: __init__, loop/tick/socket, and cmd_watch.

Extracted from orq.py (batch C1). Cross-module names are read via the
defining module (paths./prune./spawn.) at call time; same-module helpers
stay bare. Instance seams (self.deliver/read_seq/live_family/refresh)
are unchanged. State/snapshot: watchstate.WatchStateMixin. Delivery/
outbox/compose (incl. the delivery-outcome table): delivery.DeliveryMixin.
State machine (holds/stall/ingest/flush): watchmachine.WatchMachineMixin.
"""
from __future__ import annotations

import json
import os
import selectors
import signal
import socket
import sys
import time
import traceback

from . import paths, prune, spawn
from .delivery import DeliveryMixin
from .watchmachine import WatchMachineMixin
from .watchstate import WatchStateMixin, subscribed_ids

__all__ = ["Watcher", "subscribed_ids", "cmd_watch"]


class Watcher(WatchStateMixin, DeliveryMixin, WatchMachineMixin):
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
        # Bounded wait: turn-proof poll after a clean prompt blocks
        # synchronously <= proof_wait_s (6.0s here); delivery.py also
        # sleep(1)s between its 2 attempts (dispatch working-wait scale).
        self.proof_wait_s = 6.0
        self.panes: dict[str, dict] = {}
        self.allow = allow if allow is not None else paths.read_allow(pane)
        self.tree = None
        self._tree_bad_logged = False
        self._unknown_parent_warned: set = set()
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
        # chain id -> pane_ids already shipped in a partial chain flush
        # (cap/blocked/gone or BATCH_CAP overflow), so a later settle can
        # complete the residual set without re-shipping them.
        self.chain_flushed: dict[str, list[str]] = {}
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


    # -- loop ----------------------------------------------------------------

    def next_timeout(self) -> float:
        deadlines = [self.next_tick_at]
        if self.flush_at is not None:
            deadlines.append(self.flush_at)
        if self.outbox:
            deadlines.append(min(entry.get("next") if isinstance(entry.get("next"), (int, float)) else paths.now()
                                 for entry in self.outbox))
        deadlines.extend(timer[0] for timer in self.stalls.values())
        return max(0.0, min(1.0, min(deadlines) - paths.now()))

    def run_timers(self) -> None:
        self._purge_stale_pending()
        self.drain_outbox()
        # Tick check in the loop path: a held settle flushes early once no
        # sibling remains working, else at cap expiry. Per recipient bucket:
        # cap expiry (fire_wall) first, else sibling-cleared for that bucket.
        for recipient, entries in list(self._pending_buckets().items()):
            # Chained entries first, per chain: blocked/gone flushes the
            # arrived subset at once; a completed set flushes as one;
            # metered overflow leftovers (fire_wall stamped due at
            # watchmachine.py:306) follow up next tick. Chained entries
            # otherwise carry fire_wall=None and never flush on time; a
            # vanished record's stamp is due only when metered.
            records = self._chain_records()
            chain_ids = sorted({entry["chain"] for entry in entries
                                if isinstance(entry, dict)
                                and isinstance(entry.get("chain"), str) and entry.get("chain")})
            for cid in chain_ids:
                chain_entries = [entry for entry in entries
                                 if isinstance(entry, dict) and entry.get("chain") == cid
                                 and entry.get("name") in self.pending]
                if not chain_entries:
                    continue
                if any(entry.get("status") in ("blocked", "gone") for entry in chain_entries):
                    self.flush("blocked", recipient, chain=cid)
                elif cid in records and self._chain_complete(cid):
                    self.flush("chain-complete", recipient, chain=cid)
                elif any(entry.get("metered") and isinstance(entry.get("fire_wall"), (int, float))
                         and entry["fire_wall"] <= time.time() for entry in chain_entries):
                    self.flush("cap", recipient, chain=cid)
            # Unchained subset keeps the legacy cap/sibling-cleared logic,
            # scoped so a chained settle neither counts nor ships here.
            live = [entry for entry in self._pending_buckets().get(recipient, [])
                    if isinstance(entry, dict) and entry.get("name")
                    and not entry.get("chain")]
            names = [entry["name"] for entry in live]
            # Cap is bucket-local: only this subset's numeric fire_walls due
            # count. A non-numeric wall (restored as None, see
            # _load_state/_validate_restored_pending) never borrows the
            # global flush_at, which may be another bucket's deadline; the
            # sibling-cleared branch below is its bucket-local fallback.
            due = any(
                isinstance(entry.get("fire_wall"), (int, float))
                and entry["fire_wall"] <= time.time()
                for entry in live)
            if due:
                self.flush("cap", recipient)
            elif names and not self.others_working(names, recipient):
                self.flush("sibling-cleared", recipient)
        # Prune flushed accounting for chains no longer in the tree record.
        # Skip when the tree itself is unavailable: _chain_records() returns
        # {} then too, which would delete live accounting on a treeless tick.
        _pruned = []
        if isinstance(getattr(self, "tree", None), dict):
            _records = self._chain_records()
            _pruned = [cid for cid in list(getattr(self, "chain_flushed", {}))
                       if cid not in _records]
        for _cid in _pruned:
            del self.chain_flushed[_cid]
        if _pruned:
            self._save_state()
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
            self.enqueue(gone_name, "gone", pid)
        present_names = {entry["name"] for pid, entry in self.panes.items()
                         if pid not in self.absent and entry.get("named") and entry.get("name")}
        cleared_gone = [name for name in self.gone if name in present_names]
        for name in cleared_gone:
            del self.gone[name]
        if cleared_gone:
            self._save_state()

    def tick(self) -> None:
        self.reload_tree()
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
        self._migrate_legacy_inboxes()
        self.reload_tree()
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
    paths.refuse_leaf("run the watcher")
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
        pane = paths.resolve_root(args.pane or paths.require_pane())
        if _restart_watcher(pane):
            print(spawn.ensure_watcher(pane))
        else:
            print(f"watcher for {pane} still alive after SIGTERM+SIGKILL; "
                  "pid file kept, not restarted")
        try:
            print("\n".join(paths._tail_lines(paths.LOG, 4)))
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
    root = paths.resolve_root(pane)
    if root != pane:
        print(f"pane {pane} belongs to tree root {root}; ensured root watcher, no second watcher for {pane}: {spawn.ensure_watcher(pane)}")
        return 0
    return Watcher(pane, args.workspace or paths.self_ws()).loop()
