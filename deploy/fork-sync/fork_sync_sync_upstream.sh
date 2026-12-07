#!/bin/sh
# house: t_08d4ac5f — weekly fast-forward of upstream-main, merged into nmm (llmbox host leg)
# cron wrapper: automation B (card t_08d4ac5f).
# Copy or symlink to ~/.hermes/scripts/fork_sync_sync_upstream.sh
exec python3 "${FORKSYNC_REPO:-/home/claude/repos/elight/hermes-agent}/scripts/fork_sync_merge.py" sync-upstream  # windows-footgun: ok — POSIX-only llmbox cron wrapper; never runs on Windows
