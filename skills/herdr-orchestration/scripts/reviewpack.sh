#!/usr/bin/env bash
# Package a review: the diff, the file list, and the questions - nothing else to
# explore. A reviewer that reads the tree instead of the change costs several
# times more for the same findings.
#   bash /home/ayman/.agents/skills/herdr-orchestration/scripts/reviewpack.sh 3dchart [rev] [-- paths...]
# Writes /home/ayman/.agents/skills/herdr-orchestration/scripts/review-<slug>.md and prints its path and size.
set -uo pipefail

SLUG=${1:?slug}
REV=${2:-HEAD}
REPO=${REPO:-/home/ayman/.agents/skills/herdr-orchestration/scripts/trading}
OUT=/home/ayman/.agents/skills/herdr-orchestration/scripts/review-$SLUG.md

cd "$REPO" || exit 1

{
  echo "# Review pack: $SLUG"
  echo
  echo "Repo: $REPO"
  echo "Diff: ${REV}..working tree   Branch: $(git rev-parse --abbrev-ref HEAD)"
  echo "HEAD: $(git rev-parse --short HEAD) $(git log -1 --format=%s)"
  echo
  echo "This file IS the change. Read it and judge it; do not survey the tree, do"
  echo "not read dependency source (node_modules, vendored crates), and do not run"
  echo "git commands of your own. If a fact you need is not here, say exactly what"
  echo "is missing and stop."
  echo
  echo "## Files touched"
  echo '```'
  git diff --stat "$REV"
  echo '```'
  echo
  echo "## Untracked files (new, contents follow in the diff below if tracked)"
  echo '```'
  git status --porcelain | awk '$1=="??"{print $2}'
  echo '```'
  echo
  echo "## Diff"
  echo '```diff'
  git diff "$REV" -- . ':(exclude)web/node_modules' ':(exclude)target'
  echo '```'
} >"$OUT"

hunks=$(grep -c '^[+-][^+-]' "$OUT" || true)
bytes=$(wc -c <"$OUT")
echo "pack: $OUT  ($((bytes / 1024)) KiB)"
if [ "$hunks" -lt 5 ]; then
  echo "WARNING: almost no changed lines against $REV. The tree may already be"
  echo "         committed: pass the base revision (e.g. the commit before the work)."
fi
if [ "$bytes" -gt 400000 ]; then
  echo "WARNING: over 400 KiB. Split the review by directory, or send --stat only"
  echo "         and the hunks that matter; a diff this size is a slice too big."
fi
