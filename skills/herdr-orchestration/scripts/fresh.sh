#!/usr/bin/env bash
# Reset a family role's context without losing its pane: new session, same agent
# name, same tab. Use when a planner or reviewer has carried several slices and
# every new turn re-sends them all.
#   bash /home/ayman/.agents/skills/herdr-orchestration/scripts/fresh.sh planner 3dchart
set -uo pipefail

ROLE=${1:?role (planner|worker|reviewer|scout)}
SLUG=${2:?slug}
NAME="$ROLE-$SLUG"
SKILL=/home/ayman/.agents/skills/herdr-orchestration

PANE=$(herdr agent list | jq -r --arg n "$NAME" '.result.agents[] | select(.name==$n) | .pane_id')
[ -z "$PANE" ] && { echo "no such agent: $NAME (spawn it instead)"; exit 1; }

MODEL=$(sed -n 's/^model: //p' "$SKILL/agents/$ROLE.md")
if herdr agent get "$NAME" | jq -e '.result.agent.agent_status == "working"' >/dev/null 2>&1; then
  echo "refusing: $NAME is working; reset it between slices, not during one"
  exit 1
fi

SID=$(opencode run --agent "$ROLE" --model "$MODEL" --title "$NAME" --format json \
  "Acknowledge and wait." | jq -r -s '.[0].sessionID')
[ -z "$SID" ] || [ "$SID" = "null" ] && { echo "session create failed"; exit 1; }

herdr agent start "$NAME" --kind opencode --pane "$PANE" --timeout 60000 -- --session "$SID" \
  | jq -r '.result.agent | "reset \(.name) -> new session, pane \(.pane_id)"'
bash /home/ayman/.agents/skills/herdr-orchestration/scripts/restart-watch.sh | grep -E "subscribed|pids" | tail -2
