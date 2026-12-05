#!/bin/sh
# cron wrapper: CI failure card for nmm (card t_08d4ac5f).
# Copy or symlink to ~/.hermes/scripts/fork_sync_check_ci.sh
exec python3 "${FORKSYNC_REPO:-/home/claude/repos/elight/hermes-agent}/scripts/fork_sync_merge.py" check-ci
