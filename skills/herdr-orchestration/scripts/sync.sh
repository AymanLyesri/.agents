#!/usr/bin/env bash
# Deploy the mirror to the laptop's checkout: the whole source tree, minus the
# things that are per-machine (build caches, node_modules, the data directory,
# sqlite stores). One-way: /tmp/opencode/trading -> ayman@192.168.1.103.
#
#   bash scripts/sync.sh          # everything
#   bash scripts/sync.sh web      # only web/ (vite hot-reloads it)
set -euo pipefail

SRC=/tmp/opencode/trading/
DST=ayman@192.168.1.103:/home/ayman/Projects/trader-skill/
WHAT=${1:-all}

case "$WHAT" in
  web)   PATHS=(web/) ;;
  rust)  PATHS=(crates/ scripts/ config/ Cargo.toml Cargo.lock) ;;
  all)   PATHS=(web/ crates/ scripts/ config/ docs/ AGENTS.md Cargo.toml Cargo.lock dev.py) ;;
  *)     echo "usage: sync.sh [all|web|rust]"; exit 2 ;;
esac

EXCLUDES=(
  --exclude 'node_modules/'
  --exclude 'target/'
  --exclude 'dist/'
  --exclude '.vite/'
  --exclude '*.sqlite*'
  --exclude '.codegraph/'
)

for path in "${PATHS[@]}"; do
  rsync -a --delete "${EXCLUDES[@]}" --itemize-changes "$SRC$path" "$DST$path" \
    | awk '{print "  " $0}' | head -40
done

echo "sync: $WHAT done ($(date +%H:%M:%S))"
