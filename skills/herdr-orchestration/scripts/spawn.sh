#!/usr/bin/env bash
# Spawn a task-family agent: <role> <slug>, in its own tab, and re-arm the watcher.
#   bash /home/ayman/.agents/skills/herdr-orchestration/scripts/spawn.sh scout boardnarrow
# Idempotent-ish: refuses if an agent with that name already exists.
set -uo pipefail

ROLE=${1:?role (foreman|planner|worker|reviewer|scout)}
SLUG=${2:?slug}
NAME="$ROLE-$SLUG"
SKILL=/home/ayman/.agents/skills/herdr-orchestration

if herdr agent list | jq -e --arg n "$NAME" '.result.agents[] | select(.name == $n)' >/dev/null 2>&1; then
  echo "exists: $NAME"
  exit 0
fi

MODEL=$(sed -n 's/^model: //p' "$SKILL/agents/$ROLE.md")
[ -z "$MODEL" ] && { echo "no model: line in $SKILL/agents/$ROLE.md"; exit 1; }

cd /home/ayman || exit 1
SID=$(opencode run --agent "$ROLE" --model "$MODEL" --title "$NAME" --format json \
  "Acknowledge and wait." | jq -r -s '.[0].sessionID')
[ -z "$SID" ] || [ "$SID" = "null" ] && { echo "session create failed"; exit 1; }

PANE=$(herdr pane split --current --direction down --cwd "$PWD" --no-focus \
  | jq -r '.result.pane.pane_id')
PANE=$(herdr pane move "$PANE" --new-tab --label "$NAME" --no-focus \
  | jq -r '.result.move_result.pane.pane_id')

# A freshly moved pane needs a moment before its shell is attachable; Herdr
# answers `agent_pane_busy` until then. Retry instead of failing the spawn.
for attempt in 1 2 3 4 5; do
  OUT=$(herdr agent start "$NAME" --kind opencode --pane "$PANE" --timeout 60000 -- --session "$SID" 2>&1)
  if echo "$OUT" | jq -e '.result.agent' >/dev/null 2>&1; then
    echo "$OUT" | jq -r '.result.agent | "spawned \(.name) pane=\(.pane_id) tab=\(.tab_id) status=\(.agent_status)"'
    break
  fi
  sleep 1
  [ "$attempt" = 5 ] && { echo "start failed: $OUT"; exit 1; }
done

LIST_FILE=/tmp/opencode/herdr-watch-panes.${HERDR_PANE_ID//:/-}
grep -qxF "$PANE" "$LIST_FILE" 2>/dev/null || echo "$PANE" >>"$LIST_FILE"
bash /home/ayman/.agents/skills/herdr-orchestration/scripts/restart-watch.sh | grep -E "subscribed|pid:" | tail -2
[ -n "${HERDR_TAB_ID:-}" ] && herdr tab focus "$HERDR_TAB_ID" >/dev/null 2>&1
