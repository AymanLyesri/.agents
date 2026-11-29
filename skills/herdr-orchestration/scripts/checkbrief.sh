#!/usr/bin/env bash
# Gate a planner/reviewer brief: it must carry measured facts, not an invitation
# to explore. Each tool call a role makes re-sends its whole context, so a brief
# that sends it looking is paid for many times.
#   bash /home/ayman/.agents/skills/herdr-orchestration/scripts/checkbrief.sh /home/ayman/.agents/skills/herdr-orchestration/scripts/brief-x.txt planner
# Reports only: it never blocks a dispatch. The numbers are the point - a brief
# with few facts and many chores is the expensive one. Deciding is the orchestrator's.
set -uo pipefail

BRIEF=${1:?brief file}
ROLE=${2:?planner|reviewer}
[ -r "$BRIEF" ] || { echo "unreadable: $BRIEF"; exit 1; }

# Facts: `path:line` or `path:` references, quoted backticks, "measured" markers.
refs=$(grep -oE '[A-Za-z0-9_./-]+\.(rs|ts|tsx|js|md|json|sh|py):[0-9]+' "$BRIEF" | wc -l | tr -d ' ')
quoted=$(grep -oE '`[^`]+`' "$BRIEF" | wc -l | tr -d ' ')
measured=$(grep -ciE '\bmeasured\b' "$BRIEF" || true)

# Anti-patterns: phrases that tell the model to go find things instead of judging.
bad=$(grep -inE 'look around|explore the (code|repo)|survey the|understand the codebase|figure out where|read the relevant files' "$BRIEF" || true)

# Work assigned: an imperative to check/verify/measure something, which is a tool
# call (or five) the role will spend its context on. The planner should receive
# facts, not chores.
assigned=$(grep -inE '\b(check|verify|confirm|measure|inspect|trace|find|locate|read)\b.*(\b(file|line|code|tree|repo|function|type|route|test|spec)\b|[A-Za-z0-9_./-]+\.(rs|ts|tsx|md|json|sh|py):?[0-9]*)' "$BRIEF" || true)
assigned_n=$(printf '%s' "$assigned" | grep -c . || true)

status=0
echo "brief: $BRIEF  role: $ROLE"
echo "  path:line refs : $refs"
echo "  quoted spans   : $quoted"
echo "  'measured'     : $measured"
echo "  chores assigned: $assigned_n"

if [ -n "$bad" ]; then
  echo "  PROBLEM: the brief asks the model to explore:"
  echo "$bad" | sed 's/^/    /'
  status=0
fi

if [ "$refs" -lt 3 ]; then
  echo "  PROBLEM: fewer than 3 file:line facts. A $ROLE turn without a dossier is"
  echo "        the 8x cost case: send scout-<slug> first and put its facts in the brief."
  status=0
fi

if [ "$assigned_n" -gt 2 ]; then
  echo "  WARN: $assigned_n lines assign verification work; each is a tool call:"
  printf '%s\n' "$assigned" | head -5 | sed 's/^/    /'
  echo "        Turn these into facts with scout, or you are paying for discovery."
fi

[ "$status" -eq 0 ] && echo "  ok: dispatch"
exit "$status"
