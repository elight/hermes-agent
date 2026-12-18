#!/usr/bin/env bash
# ============================================================================
# deploy-test.sh — deploy a ref to the TEST Hermes (the card's ship-rule step 3).
#
#   canonical clone : $CANON_DIR   (default /home/claude/repos/elight/hermes-agent)
#   test checkout   : $REPO_DIR    (default /home/claude/work/hermes-agent-test)
#                     — a git WORKTREE of the canonical clone, detached at the
#                       deployed ref. Never a second clone: this repo's clone
#                       costs 2-5 GB on a VM whose disk runs at 99%.
#   ref under test  : $REF         (a branch OR tag name on $REMOTE, which
#                                   defaults to the elight fork's 'origin'.
#                                   $BRANCH still works as the fallback for
#                                   back-compat; if both are set, REF wins)
#   soak provenance : $CARD        (optional: card id recorded in SOAK.json)
#   unit            : $UNIT        (fixed: hermes-test-serve)
#   listener        : 127.0.0.1:10119 (fixed — this script deploys nothing else)
#
# What it does, in order, every run:
#   0. create the test worktree from the canonical clone if it does not exist
#   1. resolve $REF on $REMOTE — a tag, a branch, or refuse (ambiguous when
#      both exist, absent when neither) — fetch it, detach the worktree at
#      its commit. Tags come via refs/tags/ with --no-tags; the branch path
#      (refs/heads/ -> refs/remotes/) never runs for a tag.
#   2. make the checkout's uv environment satisfiable (see UV_LOCK below)
#   3. build the dashboard SPA  -> hermes_cli/web_dist      (the :10119 UI)
#      build the Webapp bundle  -> apps/desktop/dist-webapp (npm run build:webapp)
#   4. install/refresh deploy/systemd/hermes-test-serve.service (the unit is
#      versioned here so the test env is never hand-made again)
#   5. restart the test unit and wait for /api/health == 200
#   6. print the deployed commit sha
#   7. rewrite SOAK.json at the checkout root: {ref, kind, commit, deployed_at,
#      card, ...} — what the slot is holding. kind=soak for an elight-stable-*
#      tag; the daily probe (deploy/soak-probe.sh -> a copy in $BIN_DIR) pins
#      its PASS/FAIL checks to this file and records its counters in it.
#
# Idempotent: every step is "make it so", not "do it once"; running it twice
# back-to-back is this tool's acceptance test.
#
# Self-heal: the script keeps a copy at $BIN_DIR/deploy-test.sh (untracked,
# survives the reset) so it can deploy a ref that does not yet contain this
# file — including main, before the deploy-tooling PR merges. Run either copy;
# behaviour is identical. The resident home is ~/.hermes/bin, NOT
# ~/.hermes/tools: that is pm's install store, and `hermes pm gc` (6-hourly
# ops cron) rmtree's every dir under it that facts.json does not record —
# which is how the soak probe kept vanishing (cards t_b0414488, t_e921904e).
#
# NEVER touches: hermes-serve.service (:9119, production), hermes-webui.service
# (:9120), the default profile, the canonical clone's own checkout, or any
# directory other than $REPO_DIR. The guards below fail closed rather than
# trusting the caller.
#
# UV_LOCK: the pinned uv (0.13.5) cannot vouch for main's uv.lock on this VM
# (`uv lock --check` reports it needs updating; the lock carries a git-pinned
# dependency the offline check cannot fetch). The step below re-locks LOCALLY
# when the check fails. The regenerated uv.lock is never committed or pushed —
# the checkout is a deploy target, not a PR branch.
#
# Env overrides: CANON_DIR REPO_DIR REF BRANCH CARD REMOTE UNIT PORT
#                HEALTH_TIMEOUT SKIP_FRONTEND=1 INSTALL_UNIT=0
# ============================================================================
set -euo pipefail

CANON_DIR="${CANON_DIR:-/home/claude/repos/elight/hermes-agent}"
REPO_DIR="${REPO_DIR:-/home/claude/work/hermes-agent-test}"
BRANCH="${BRANCH:-}"
REF="${REF:-}"
# REF is the current interface (branch or tag); BRANCH stays as the back-compat
# fallback. Neither set deploys main, exactly as before.
DEPLOY_REF="${REF:-$BRANCH}"
DEPLOY_REF="${DEPLOY_REF:-main}"
REMOTE="${REMOTE:-origin}"   # in the canonical clone, origin == the elight fork (upstream == NousResearch)
UNIT="${UNIT:-hermes-test-serve}"
PORT="${PORT:-10119}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
SKIP_FRONTEND="${SKIP_FRONTEND:-0}"
INSTALL_UNIT="${INSTALL_UNIT:-1}"

PROFILE_HOME="/home/claude/.hermes/profiles/hermes-test"
UNIT_SRC="deploy/systemd/hermes-test-serve.service"
UNIT_DST="/home/claude/.config/systemd/user/hermes-test-serve.service"
BIN_DIR="/home/claude/.hermes/bin"

log()  { printf 'deploy-test: %s\n' "$*"; }
fail() { printf 'deploy-test: ERROR: %s\n' "$*" >&2; exit 1; }

# --- fail-closed guards (production is not reachable from this script) ------
REPO_REAL="$(cd "$REPO_DIR" 2>/dev/null && pwd -P || true)"
[ -z "$REPO_REAL" ] || {
  [ "$REPO_REAL" != "/home/claude/.hermes/hermes-agent" ] \
    || fail "REPO_DIR is production's checkout ($REPO_REAL); refusing"
  [ "$REPO_REAL" != "$(cd "$CANON_DIR" 2>/dev/null && pwd -P || echo "$CANON_DIR")" ] \
    || fail "REPO_DIR is the canonical clone itself; refusing"
}
case "$UNIT" in
  hermes-serve*|hermes-webui*|hermes-gateway*) fail "refusing to restart $UNIT (production unit)";;
esac
[ "$UNIT" = "hermes-test-serve" ] || fail "refusing: UNIT=$UNIT is not the test unit"
[ "$PORT" = "10119" ] || fail "refusing: this script deploys only the test listener (:10119)"
[ -f "$PROFILE_HOME/config.yaml" ] || fail "test profile missing: $PROFILE_HOME/config.yaml (hermes profile create hermes-test)"

command -v git  >/dev/null || fail "git not on PATH"
command -v uv   >/dev/null || fail "uv not on PATH"
command -v systemctl >/dev/null || fail "systemctl not on PATH"
command -v curl >/dev/null || fail "curl not on PATH"
command -v jq   >/dev/null || fail "jq not on PATH (SOAK.json is written with jq)"
[ -d "$CANON_DIR/.git" ] || fail "canonical clone missing at $CANON_DIR"

# If the worktree exists it MUST be a linked worktree of the canonical clone —
# a full clone or a foreign worktree here is drift this script refuses to use.
if [ -e "$REPO_DIR/.git" ]; then
  [ -f "$REPO_DIR/.git" ] || fail "$REPO_DIR has a .git DIRECTORY (a full clone); the test checkout must be a worktree of $CANON_DIR. Report it; do not delete it here."
  gitdir="$(sed -n 's/^gitdir: //p' "$REPO_DIR/.git")"
  case "$gitdir" in
    "$CANON_DIR"/.git/worktrees/*) ;;
    *) fail "$REPO_DIR is not a worktree of $CANON_DIR (gitdir: $gitdir)" ;;
  esac
fi

# --- 0. self-heal: keep a copy that survives the reset ----------------------
# Any copy may deploy: when run from the test checkout itself, this installs
# the checkout's own version, so $BIN_DIR always holds the newest script
# that has ever been deployed. $BIN_DIR is not a pm store root, so
# `hermes pm gc` never prunes these copies.
mkdir -p "$BIN_DIR"
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
# The flat home makes this run's own file the install target when the operator
# invoked the resident copy — cp/install refuse same-file, so skip the leg that
# would copy a file onto itself.
[ "$SELF" = "$BIN_DIR/deploy-test.sh" ] || cp "$SELF" "$BIN_DIR/deploy-test.sh"
# The soak probe rides along: deploy/ ships both scripts, cron runs the copy
# in $BIN_DIR (see RUNBOOK "Soak pinning") so the probe always matches what
# the slot was last deployed with, and survives checkouts of refs that
# predate deploy/ entirely.
PROBE_SRC="$(dirname "$SELF")/soak-probe.sh"
if [ -f "$PROBE_SRC" ] && [ "$PROBE_SRC" != "$BIN_DIR/soak-probe.sh" ]; then
  install -m 0755 "$PROBE_SRC" "$BIN_DIR/soak-probe.sh"
fi

# --- 0b. create the test worktree on first run ------------------------------
if [ ! -e "$REPO_DIR/.git" ]; then
  [ -e "$REPO_DIR" ] && fail "$REPO_DIR exists but is not a git worktree; refusing to touch it"
  log "creating test worktree $REPO_DIR (worktree of $CANON_DIR)"
  git -C "$CANON_DIR" worktree add --detach "$REPO_DIR" "refs/remotes/$REMOTE/HEAD" >/dev/null 2>&1 \
    || git -C "$CANON_DIR" worktree add --detach "$REPO_DIR" "origin/main" >/dev/null
fi

cd "$REPO_DIR"

# --- 1. resolve the ref (tag or branch) and detach at its commit ------------
# Branch and tag names are ambiguous — the same string can exist under both
# refs/heads/ and refs/tags/. Ask the remote which exist and refuse to guess
# when both do (fail closed, same spirit as every other guard in this script).
TAG_SHA="$(git -C "$CANON_DIR" ls-remote --tags "$REMOTE" "refs/tags/$DEPLOY_REF" 2>/dev/null \
  | awk -v r="refs/tags/$DEPLOY_REF" '$2 == r { print $1; exit }' || true)"
BRANCH_SHA="$(git -C "$CANON_DIR" ls-remote --heads "$REMOTE" "refs/heads/$DEPLOY_REF" 2>/dev/null \
  | awk -v r="refs/heads/$DEPLOY_REF" '$2 == r { print $1; exit }' || true)"

if [ -n "$TAG_SHA" ] && [ -n "$BRANCH_SHA" ]; then
  fail "'$DEPLOY_REF' exists on $REMOTE as BOTH a branch and a tag; refusing to guess — deploy one explicitly"
fi

if [ -n "$TAG_SHA" ]; then
  REF_KIND="tag"
  log "fetching tag $DEPLOY_REF ($TAG_SHA) from $REMOTE"
  # The tag lands under refs/tags/ (--no-tags so the rest of the tag namespace
  # is not dragged in). The branch path below — refs/heads/ -> refs/remotes/ —
  # does not run for tags.
  git fetch --no-tags --force "$REMOTE" "refs/tags/$DEPLOY_REF:refs/tags/$DEPLOY_REF" >/dev/null \
    || fail "git fetch --no-tags --force $REMOTE refs/tags/$DEPLOY_REF:refs/tags/$DEPLOY_REF failed"
  # ^{commit} peels annotated tags and passes lightweight tags through.
  TARGET="$(git rev-parse "refs/tags/$DEPLOY_REF^{commit}")" \
    || fail "tag $DEPLOY_REF unreadable after fetch"
else
  [ -n "$BRANCH_SHA" ] || fail "'$DEPLOY_REF' is neither a tag nor a branch on $REMOTE"
  REF_KIND="branch"
  log "fetching $REMOTE/$DEPLOY_REF"
  git fetch --prune "$REMOTE" "+refs/heads/$DEPLOY_REF:refs/remotes/$REMOTE/$DEPLOY_REF" >/dev/null \
    || fail "git fetch $REMOTE $DEPLOY_REF failed"
  TARGET="$(git rev-parse "refs/remotes/$REMOTE/$DEPLOY_REF")" || fail "$REMOTE/$DEPLOY_REF not found after fetch"
fi

if [ "$(git rev-parse HEAD)" != "$TARGET" ]; then
  # A deploy target carries no local work. The ONE legitimate local change is
  # the step-2 regenerated uv.lock from a previous run (uv lock --check can
  # never pass on this VM — see RUNBOOK); restore it so it cannot block the
  # detach. Any OTHER tracked drift still fails closed: the plain checkout
  # refuses to overwrite it and the fail below names the file.
  git checkout --quiet -- uv.lock 2>/dev/null || true
  log "detaching at $DEPLOY_REF ($REF_KIND, $(git rev-parse --short "$TARGET"))"
  git checkout -q --detach "$TARGET" \
    || fail "detaching at $TARGET failed; inspect 'git status' in $REPO_DIR"
fi

# --- 2. keep the checkout's uv environment satisfiable ----------------------
if ! uv lock --check >/dev/null 2>&1; then
  log "uv.lock does not satisfy 'uv lock --check'; re-locking locally (never pushed)"
  uv lock >/dev/null || fail "uv lock failed"
fi

# --- 3. front-end artifacts --------------------------------------------------
if [ "$SKIP_FRONTEND" != "1" ]; then
  log "installing JS workspaces (pnpm install --frozen-lockfile)"
  scripts/run-in-hermes-env bash -c 'pnpm install --frozen-lockfile' >/dev/null \
    || fail "pnpm install failed"
  log "building the dashboard SPA -> hermes_cli/web_dist"
  scripts/run-in-hermes-env bash -c 'pnpm --dir web run build' >/dev/null \
    || fail "dashboard SPA build failed"
  log "building the Webapp bundle -> apps/desktop/dist-webapp (npm run build:webapp)"
  scripts/run-in-hermes-env bash -c 'npm --prefix apps/desktop run build:webapp' >/dev/null \
    || fail "Webapp bundle build failed"
  [ -f hermes_cli/web_dist/index.html ] || fail "no hermes_cli/web_dist/index.html after the build"
else
  log "SKIP_FRONTEND=1: serving the web_dist already on disk"
  [ -f hermes_cli/web_dist/index.html ] || fail "no hermes_cli/web_dist/index.html on disk"
fi

# --- 4. the unit is versioned here: install it, never hand-make it ----------
if [ "$INSTALL_UNIT" = "1" ]; then
  if [ -f "$UNIT_SRC" ]; then
    if [ ! -f "$UNIT_DST" ] || ! cmp -s "$UNIT_SRC" "$UNIT_DST"; then
      log "installing $UNIT_SRC -> $UNIT_DST"
      mkdir -p "$(dirname "$UNIT_DST")"
      install -m 0644 "$UNIT_SRC" "$UNIT_DST"
      systemctl --user daemon-reload
    fi
  else
    [ -f "$UNIT_DST" ] || fail "no $UNIT_SRC at this ref and no installed unit; deploy a ref that carries the deploy tooling (or run $BIN_DIR/deploy-test.sh after one that does)"
    log "note: this ref has no $UNIT_SRC; keeping the installed unit as-is"
  fi
fi

# --- 5. restart the test unit, wait for health ------------------------------
log "restarting $UNIT"
systemctl --user restart "$UNIT" || fail "systemctl --user restart $UNIT failed"

DEADLINE=$(( SECONDS + HEALTH_TIMEOUT ))
while :; do
  code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "http://127.0.0.1:$PORT/api/health" || true)"
  [ "$code" = "200" ] && break
  [ "$SECONDS" -ge "$DEADLINE" ] && fail "/api/health never returned 200 (last: $code after ${HEALTH_TIMEOUT}s)"
  sleep 2
done
log "/api/health = 200"

# --- 6. report ---------------------------------------------------------------
SHA="$(git rev-parse HEAD)"
SUBJECT="$(git log -1 --pretty=%s)"
log "unit: $(systemctl --user is-active "$UNIT")"
log "deployed sha: $SHA  ($SUBJECT)"

# --- 7. SOAK.json: what this slot is holding, for humans and soak-probe.sh ----
# Written on EVERY deploy — the file must never describe a ref other than the
# one checked out — so any non-soak deploy rewrites a previous soak record.
# kind=soak means the pin is an elight-stable-* tag: a release candidate
# soaking 3 calendar days per the fork release process (llmbox-wiki
# hermes-agent-fork-release-process.md). The nrestarts/last_probe_* fields are
# the probe's own state; a deploy resets them because a deploy restarts the
# unit on purpose (the probe re-baselines on its first run after this file).
SOAK_KIND="$REF_KIND"
case "$REF_KIND:$DEPLOY_REF" in
  tag:elight-stable-*) SOAK_KIND="soak" ;;
esac
jq -n \
  --arg ref "$DEPLOY_REF" --arg kind "$SOAK_KIND" --arg ref_kind "$REF_KIND" \
  --arg commit "$SHA" --arg deployed_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --arg card "${CARD:-}" \
  '{ref:$ref, kind:$kind, ref_kind:$ref_kind, commit:$commit,
    deployed_at:$deployed_at,
    card:(if $card == "" then null else $card end),
    nrestarts:null, last_probe_at:null, last_result:null}' \
  > "$REPO_DIR/SOAK.json.tmp" && mv "$REPO_DIR/SOAK.json.tmp" "$REPO_DIR/SOAK.json"
log "SOAK.json: kind=$SOAK_KIND ref=$DEPLOY_REF commit=${SHA:0:10} card=${CARD:--}"
