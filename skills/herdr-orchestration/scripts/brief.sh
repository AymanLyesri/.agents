#!/usr/bin/env bash
# Compose a brief as a FILE, so dispatch sends a path instead of pasting the
# body into the orchestrator's own transcript. Every later orchestrator turn
# re-uploads whatever is in its context; a 6 KiB brief pasted at dispatch is
# 6 KiB x every remaining turn of the session.
#
#   bash scripts/brief.sh worker 3dchart < /tmp/draft.md
#   ... | bash scripts/brief.sh planner 3dchart
#
# Body on stdin. Appends the report convention, prints the exact prompt line,
# and runs checkbrief.sh's meter in the same call (no extra turn).
set -uo pipefail

ROLE=${1:?role (foreman|planner|worker|reviewer|scout)}
SLUG=${2:?slug}
NAME="$ROLE-$SLUG"
SKILL=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
BRIEF=/tmp/opencode/briefs/$NAME.md
REPORT=/tmp/opencode/out/$NAME.md

[ -t 0 ] && { echo "body on stdin: brief.sh $ROLE $SLUG < draft.md"; exit 2; }
mkdir -p "${BRIEF%/*}" "${REPORT%/*}"

{
  cat
  if [ "$ROLE" != scout ]; then
    echo
    echo "## Report"
    echo "When the work is done or blocked, write your report to $REPORT:"
    echo "its first 20 lines are the summary (status, what changed, the"
    echo "acceptance command and its output, blockers), then the detail."
    echo "The file is the deliverable; do not paste the report into chat."
  fi
} >"$BRIEF"

echo "brief:  $BRIEF ($(wc -c <"$BRIEF" | tr -d ' ') B)"
[ "$ROLE" != scout ] && echo "report: $REPORT"
echo "dispatch:"
echo "  herdr agent prompt $NAME \"Read $BRIEF and execute it.\""
echo
bash "$SKILL/scripts/checkbrief.sh" "$BRIEF" "$ROLE"
