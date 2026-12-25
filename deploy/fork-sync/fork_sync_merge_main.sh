#!/bin/sh
# cron wrapper: automation A (card t_08d4ac5f).
# Copy or symlink to ~/.hermes/scripts/fork_sync_merge_main.sh; hermes cron
# --script takes no arguments, so each subcommand needs its own wrapper.
# Point FORKSYNC_REPO at the deployed hermes-agent checkout.
exec python3 "${FORKSYNC_REPO:-/home/claude/repos/elight/hermes-agent}/scripts/fork_sync_merge.py" merge-main
