#!/bin/sh
# Open exactly one kanban card for a staging deploy that died (card t_8945b06e).
#
# The deploy automation (card t_0f3cf12f) calls this whenever a deploy stage
# fails — provisioning, code sync, service restart, or the deploy-time check:
#
#   deploy/fork-sync/deploy_report_failure.sh \
#       <track main|nmm> <deployed-sha> <branch> <stage> <ci-link-or-''> <log-file-or-''>
#
# Hotfix branches report under track main (staging-main runs them).
# Exit 0 means the kernel holds the card for this (track, SHA) — filed now or
# deduplicated against a card already open. Any non-zero means NO receipt: the
# deploy log itself is then the only evidence, so log the failure loudly too.
set -eu
TRACK="${1:?usage: track sha branch stage ci-link log-file}"
SHA="${2:?usage: track sha branch stage ci-link log-file}"
BRANCH="${3:?usage: track sha branch stage ci-link log-file}"
STAGE="${4:?usage: track sha branch stage ci-link log-file}"
CILINK="${5:-}"
LOG="${6:-}"
# Word-splitting is intentional here: empty extras must vanish from argv
# entirely so the script's own defaults apply, and the values we pass
# (URLs, paths authored by the deploy host) contain no shell field separators.
# shellcheck disable=SC2086
exec python3 "${FORKSYNC_REPO:-/home/claude/repos/elight/hermes-agent}/scripts/fork_sync_merge.py" \
    report-deploy-fail --track "$TRACK" --sha "$SHA" --branch "$BRANCH" \
    --stage "$STAGE" ${CILINK:+--ci-link "$CILINK"} ${LOG:+--detail-file "$LOG"}
