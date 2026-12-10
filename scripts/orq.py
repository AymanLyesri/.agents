#!/usr/bin/env python3
"""orq - the ordo runtime.

One program for the whole layer: spawning family agents, packaging briefs and
review packs, retiring panes, and the event watcher that wakes an orchestrator
when a child settles. Python 3.9+, stdlib only, no build step: the file you read
is the thing that runs.

    orq spawn worker 3dchart
    orq brief worker 3dchart < draft.md
    orq fresh planner 3dchart
    orq retire 3dchart [--force]
    orq reviewpack 3dchart [rev]
    orq watch [--restart|--stop|--selftest]
    orq status
    orq doctor

Everything is one-shot except `watch`, which is the long-lived daemon: one per
orchestrator pane, subscribing to that pane's children over Herdr's socket.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import io
import json
import math
import os
import re
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from orq_impl import paths as _impl_paths
from orq_impl.paths import (
    SKILL, AGENTS, ENTRY, TMP, LEGACY, LOG, OUT, BRIEFS, REVIEWS, STATE, 
    SOCKET_PATH, ROLES, SPAWNERS, LEAF_ROLES, SLUG_RE, HOLD_MAX, COALESCE, 
    QUIET, QUIET_ROUNDS, MAX_PENDING, STATE_MAX_AGE_S, LOG_ROTATE_BYTES, 
    BATCH_CAP, OUTBOX_BACKOFF_BASE_S, OUTBOX_BACKOFF_CAP_S, 
    OUTBOX_MAX_ATTEMPTS, TICK, PANE_MISSING_GRACE, ABSENT_TICKS, SWEEP, 
    IDLE, HOLD, OrqError, _envnum, _hold_max_s, now, log, _tail_lines, run, 
    herdr_json, self_pane, self_ws, require_pane, pane_slug, control_file, 
    input_file, list_file, pid_file, inbox_file, state_file, 
    watcher_log_file, dead_file, meter_file, read_allow, child_re, iso, 
    pid_alive, read_pid, _pid_is_our_watcher, watcher_dead, delete_session, 
)

from orq_impl import registry as _impl_registry
from orq_impl.registry import (
    STAGES, load_registry, save_registry, registry_lock, registry_update, 
    validate_slug, git_head, git_dirty, cmd_registry_init, 
    cmd_registry_get, cmd_registry_set, _timeout_ok, _shipped_refusal, 
    VERIFY_MAX_TIMEOUT_S, 
)

from orq_impl import spawn as _impl_spawn
from orq_impl.spawn import (
    role_model, agent_rows, caller_name, caller_role, refuse_leaf, 
    check_spawn_ownership, ensure_watcher, cmd_spawn, 
)

from orq_impl import verify as _impl_verify
from orq_impl.verify import (
    VERIFY_DEFAULT_TIMEOUT_S, VERIFY_KILL_GRACE_S, REUSE_DENY_RE, 
    _reuse_refusal, _timeout_arg, cmd_verify, 
)

from orq_impl import brief_dispatch as _impl_brief
from orq_impl.brief_dispatch import (report_convention, SHELL_RULE, cmd_brief, cmd_dispatch, meter)

from orq_impl import prune as _impl_prune
from orq_impl.prune import (
    live_session_ids, session_roots, list_sessions, AGENT_SESSION, idle_hours,
    idle_candidates, cmd_prune, sweep_idle, cmd_fresh, cmd_retire, cmd_reviewpack,
)

from orq_impl import status_doctor as _impl_status_doctor
from orq_impl.status_doctor import (
    cmd_status, _shell_block_span, _shell_block_state, cmd_doctor, shutil_which,
)

from orq_impl import lean as _impl_lean
from orq_impl.lean import (report_head, _flatten, _lean_block, compose_wake, compose_batch)

from orq_impl import watcher as _impl_watcher
from orq_impl.watcher import (Watcher, subscribed_ids, _poll_pid_dead, _restart_watcher, cmd_watch)

from orq_impl.cli import main

# --- registry ---------------------------------------------------------------

# --- the watcher ------------------------------------------------------------


# --- status and doctor ------------------------------------------------------


# --- entry point ------------------------------------------------------------


if __name__ == "__main__":
    sys.exit(main())
