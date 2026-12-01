#!/usr/bin/env bash
# Restart THIS orchestrator's watcher. One watcher per orchestrator pane: each
# subscribes only to its own workspace, so two Angel sessions on one machine no
# longer wake each other about the other's children. The log is shared.
#   bash scripts/restart-watch.sh      # from the orchestrator's own shell
set -uo pipefail
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOG=/tmp/opencode/herdr-watch.log           # herdr-watch.mjs appends here
PANE=${HERDR_PANE_ID:-}
WS=${HERDR_WORKSPACE_ID:-}

[ -z "$PANE" ] && {
  echo "HERDR_PANE_ID unset: run this from the orchestrator's shell, not a detached one"
  exit 1
}
PID_FILE=/tmp/opencode/herdr-watch.${PANE//:/-}.pid

if [ -r "$PID_FILE" ]; then
  kill "$(cat "$PID_FILE")" 2>/dev/null
  sleep 0.3
fi

ARGS=(--pane "$PANE")
[ -n "$WS" ] && ARGS+=(--workspace "$WS")
# Family scope: only the panes this orchestrator spawned. Absent the file, keep
# the old workspace-wide behaviour.
LIST_FILE=/tmp/opencode/herdr-watch-panes.${PANE//:/-}
if [ -s "$LIST_FILE" ]; then
  ARGS+=(--panes "$(paste -sd, "$LIST_FILE")")
fi
setsid nohup node "$SELF_DIR/herdr-watch.mjs" "${ARGS[@]}" >/dev/null 2>&1 &
echo "$!" >"$PID_FILE"

sleep 1.2
echo "--- last lines of $LOG"
tail -4 "$LOG" 2>/dev/null || echo "(no log yet)"
echo "--- pid: $(cat "$PID_FILE") pane=$PANE ws=${WS:-any}"
