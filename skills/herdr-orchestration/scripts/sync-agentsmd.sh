#!/usr/bin/env bash
# Push the project's AGENTS.md from the mirror to the laptop checkout. Docs only;
# the frontend has its own sync (/tmp/opencode/sync.sh) because vite hot-reloads it.
set -euo pipefail
rsync -a --itemize-changes /tmp/opencode/trading/AGENTS.md ayman@192.168.1.103:/home/ayman/Projects/trader-skill/AGENTS.md
echo "sync: AGENTS.md done"
