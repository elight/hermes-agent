#!/bin/sh
# cron wrapper: automation B (card t_08d4ac5f).
# Copy or symlink to ~/.hermes/scripts/fork_sync_sync_upstream.sh
exec python3 "${FORKSYNC_REPO:-/home/claude/repos/elight/hermes-agent}/scripts/fork_sync_merge.py" sync-upstream
