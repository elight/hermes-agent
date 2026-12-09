#!/usr/bin/env bash
# staging-smoke.sh — run the scripted browser smoke suite on a staging VM and
# report the result to direwolf (track from ~/.config/staging-smoke/env).
#
# Card t_0f0c3c1c (staging-main wiring; same shape serves staging-nmm).
# Invoked two ways:
#   * deploy path: staging-deploy.sh execs this after a health-green deploy
#   * nightly path: systemd user timer staging-smoke.timer (no deploy)
# No LLM anywhere in this path: the suite is scripted Playwright (see
# optional-skills/software-development/smoke-test-authoring/SKILL.md).
#
# Doctrine:
#   - A run is NEVER silently absent. If the harness itself dies, direwolf
#     still gets one failed synthetic test ("suite-harness") — absence must
#     never read as green.
#   - Artifacts (Playwright report + junit + logs + run.json) ship in one
#     report.tar.gz AND are archived atomically on this VM's own NAS mount.
#   - The ingest token is read from the environment (sourced file, mode 600),
#     never argv, never a card, never the report meta.
#   - flock: a nightly run and a deploy run must not race for the dashboard.
set -u

HOME_DIR="${HOME:?}"
REPO_DIR="${REPO_DIR:-$HOME_DIR/.hermes/hermes-agent}"
CONF="$HOME_DIR/.config/staging-smoke/env"
LOCK="$HOME_DIR/.hermes/run/smoke.lock"
BIN_DIR="$HOME_DIR/.hermes/bin"
VENV="$HOME_DIR/.venvs/smoke"
TRIGGER="manual"
[ "${1:-}" = "--trigger" ] && TRIGGER="${2:-manual}"

log() { printf 'staging-smoke[%s]: %s\n' "$TRIGGER" "$*"; }
[ -f "$CONF" ] || { log "missing $CONF (run deploy/staging/staging-setup.sh)"; exit 2; }
# shellcheck disable=SC1090
. "$CONF"   # SMOKE_TRACK, DASHBOARD_URL, SMOKE_CRED_FILE, DIREWOLF_ENV
export SMOKE_TRACK DASHBOARD_URL SMOKE_CRED_FILE 2>/dev/null || true
if [ -f "${DIREWOLF_ENV:-}" ]; then
  set -a; . "$DIREWOLF_ENV"; set +a   # export so direwolf_push.py inherits them
fi

# Resident-copy doctrine (same as deploy-test.sh): ~/.hermes/bin survives ref
# resets and is not a pm store root, so the newest script that has ever been
# deployed is what cron/timers will run.
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
[ "$SELF" = "$BIN_DIR/staging-smoke.sh" ] || cp "$SELF" "$BIN_DIR/staging-smoke.sh"
chmod +x "$BIN_DIR/staging-smoke.sh" 2>/dev/null || true

mkdir -p "$(dirname "$LOCK")"
exec 9>"$LOCK"
if ! flock -n 9; then
  log "another smoke run holds $LOCK; exiting 75 (no report — the running one reports)"
  exit 75
fi

cd "$REPO_DIR" || { log "no repo at $REPO_DIR"; exit 2; }
SHA="$(git rev-parse HEAD)"
REF="main"
STAMP="$HOME_DIR/.hermes/deploy-stamp.json"
if [ -f "$STAMP" ]; then
  REF="$(sed -n 's/.*"ref": *"\([^"]*\)".*/\1/p' "$STAMP" | head -1)"
  [ -n "$REF" ] || REF="main"
fi

EPOCH="$(date +%s)"
STARTED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
RUN_ID="$(date -u +%Y-%m-%dT%H%M%SZ)-$(git rev-parse --short=10 HEAD)"
CLIENT_RUN_ID="${REF}-${SHA}-${EPOCH}"
# no-tmp: the run dir lives in the VM's own state dir (real disk, per-VM,
# removed by the EXIT trap), never on the system tmpfs.
OUT="$(mktemp -d -p "$HOME_DIR/.hermes/run" 'smoke-run.XXXXXX')"
trap 'rm -rf "$OUT"' EXIT

# Hermes tool store (uv/node/pnpm) + browser libs extracted userland.
for d in "$HOME_DIR"/.hermes/tools/*/ "$HOME_DIR"/.hermes/tools/*/bin; do
  [ -d "$d" ] && PATH="$PATH:$d"
done
export PATH
BROWSER_LIBS="$HOME_DIR/.hermes/tools/browser-libs"
if [ -d "$BROWSER_LIBS/lib" ]; then
  export LD_LIBRARY_PATH="$BROWSER_LIBS/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
# The base image has no fonts; Skia aborts without them (t_0f0c3c1c bring-up).
if [ -f "$BROWSER_LIBS/fonts.conf" ]; then
  export FONTCONFIG_FILE="$BROWSER_LIBS/fonts.conf"
fi

log "track=${SMOKE_TRACK:-?} ref=$REF sha=$(git rev-parse --short HEAD) out=$OUT"

# Serving-bytes gate (round-1 review, blocker 2): this suite must never run
# against — above all never report GREEN for — a process we did not deploy.
# The :PORT listener owner must BE the staging dashboard unit's MainPID, with
# that unit named in its cgroup. Before ops cleared the squatter (t_83f6baa3)
# two GREEN rows archived against stale bytes; the nightly has no deploy to
# gate it, so the gate lives here. Refused: report a named RED synthetic test
# (doctrine: never absence) and exit 1.
SMOKE_UNIT="${SMOKE_UNIT:-staging-dashboard}"
SRV_PORT="$(printf '%s' "${DASHBOARD_URL:-http://127.0.0.1:9119}" \
  | sed -n 's~^http://[A-Za-z0-9._-]*:\([0-9][0-9]*\).*~\1~p')"
[ -n "$SRV_PORT" ] || SRV_PORT=9119
SRV_PID="$(ss -tlnp 2>/dev/null | awk -v p=":$SRV_PORT" '$4 ~ p"$" \
  { match($0, /pid=[0-9]+/); if (RSTART) print substr($0, RSTART+4, RLENGTH-4) }' | sort -u | head -1)"
SRV_MAIN="$(systemctl --user show "$SMOKE_UNIT" --property=MainPID --value 2>/dev/null || echo 0)"
SRV_CG="$(sed -n 's|^0::/\(.*\)$|\1|p' "/proc/${SRV_PID:-0}/cgroup" 2>/dev/null)"
SERVE_GATE=ok
GATE_DETAIL=""
if [ -z "$SRV_PID" ]; then
  SERVE_GATE=refused
  GATE_DETAIL="no visible listener owner on :$SRV_PORT (a holder outside this account is invisible to ss)"
elif [ "$SRV_PID" != "$SRV_MAIN" ] || [ "${SRV_CG##*/}" != "$SMOKE_UNIT.service" ]; then
  SERVE_GATE=refused
  GATE_DETAIL=":$SRV_PORT owner pid $SRV_PID cgroup ${SRV_CG:-unreadable} is not $SMOKE_UNIT MainPID $SRV_MAIN"
fi
log "serving gate=$SERVE_GATE (port=$SRV_PORT owner=${SRV_PID:-none} unit=$SMOKE_UNIT MainPID=${SRV_MAIN:-0})"
if [ "$SERVE_GATE" != ok ]; then
  cat > "$OUT/junit.xml" <<XML
<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite name="staging-smoke" tests="1" failures="1">
<testcase classname="staging_smoke" name="serving-bytes-gate" time="0.0">
<failure message="$SMOKE_UNIT does not own :$SRV_PORT">refusing to smoke bytes we did not deploy: $GATE_DETAIL</failure>
</testcase></testsuite></testsuites>
XML
  RC=1
else
  SMOKE_RUN=1 SMOKE_RUN_ID="$RUN_ID" \
    "$VENV/bin/python" -m pytest "$REPO_DIR/tests/smoke" \
      --confcutdir "$REPO_DIR/tests/smoke" \
      --base-url "${DASHBOARD_URL:-http://127.0.0.1:9119}" \
      --junitxml="$OUT/junit.xml" \
      --output="$OUT/pw-results" \
      --tracing retain-on-failure \
      -q 2>&1 | tee "$OUT/pytest.log"
  RC=${PIPESTATUS[0]}
fi
FINISHED="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Server-side evidence for the run window (amendment: every run ships logs).
if command -v journalctl >/dev/null; then
  journalctl --user --no-pager --since "@$EPOCH" > "$OUT/journal-user.log" 2>&1 || true
fi
tail -n 400 "$HOME_DIR"/.hermes/logs/dashboard.log > "$OUT/dashboard.log.tail" 2>/dev/null || true

# run.json: the meta block direwolf archives next to the sha (plugin versions
# included, per t_49374ab2 amendment 8).
"$VENV/bin/python" - "$OUT/run.json" <<PY
import json, os, socket, subprocess
meta = {
    "track": os.environ.get("SMOKE_TRACK", "main"),
    "ref": "$REF", "sha": "$SHA", "trigger": "$TRIGGER",
    "client_run_id": "$CLIENT_RUN_ID", "run_id": "$RUN_ID",
    "started_at": "$STARTED", "finished_at": "$FINISHED",
    "host": socket.gethostname(),
    "dashboard_url": os.environ.get("DASHBOARD_URL", ""),
    "pytest_rc": $RC,
    "serving_gate": "$SERVE_GATE", "served_pid": "${SRV_PID:-}",
    "gate_detail": "$GATE_DETAIL",
}
try:
    meta["hermes_version"] = subprocess.run(
        ["$HOME_DIR/.local/bin/hermes", "--version"],
        capture_output=True, text=True, timeout=60).stdout.strip()
except Exception as e:
    meta["hermes_version"] = f"unavailable: {e}"
try:
    meta["playwright_version"] = subprocess.run(
        ["$VENV/bin/playwright", "--version"],
        capture_output=True, text=True, timeout=60).stdout.strip()
except Exception as e:
    meta["playwright_version"] = f"unavailable: {e}"
try:
    with open(os.path.expanduser("~/.hermes/plugins/.install-metadata.json")) as fh:
        meta["plugins"] = json.load(fh)
except Exception as e:
    meta["plugins"] = f"unreadable: {e}"
with open("$OUT/run.json", "w") as fh:
    json.dump(meta, fh, indent=1)
PY

tar -czf "$HOME_DIR/smoke-report-$RUN_ID.tar.gz" -C "$OUT" . 2>/dev/null
TAR="$HOME_DIR/smoke-report-$RUN_ID.tar.gz"

# NAS archive (this VM's own Media2 subdir), tmp+rename so a partial directory
# can never be read as a run.
if findmnt -rn /mnt/staging >/dev/null 2>&1; then
  DEST="/mnt/staging/reports/runs/${SMOKE_TRACK:-main}/$RUN_ID"
  if mkdir -p "$(dirname "$DEST")" 2>/dev/null \
     && cp -a "$OUT" "/mnt/staging/reports/runs/${SMOKE_TRACK:-main}/.tmp-$RUN_ID" 2>/dev/null \
     && mv "/mnt/staging/reports/runs/${SMOKE_TRACK:-main}/.tmp-$RUN_ID" "$DEST" 2>/dev/null; then
    log "NAS archive: $DEST"
  else
    rm -rf "/mnt/staging/reports/runs/${SMOKE_TRACK:-main}/.tmp-$RUN_ID" 2>/dev/null
    log "WARNING: NAS archive failed (direwolf report is authoritative)"
  fi
else
  log "WARNING: /mnt/staging not mounted; skipping NAS archive"
fi

# The report must reach direwolf even when the suite is RED (that is the whole
# point of the track). Failures here are loud in the log; the exit code still
# reflects the suite verdict.
SMOKE_TRACK="${SMOKE_TRACK:-main}" \
  "$VENV/bin/python" "$REPO_DIR/deploy/staging/direwolf_push.py" \
    --junit "$OUT/junit.xml" --meta "$OUT/run.json" --tarball "$TAR"
PUSH_RC=$?
[ "$PUSH_RC" = 0 ] || log "ERROR: direwolf push failed (rc=$PUSH_RC)"
rm -f "$TAR"

log "verdict: $([ "$RC" = 0 ] && echo GREEN || echo RED) (pytest rc=$RC, push rc=$PUSH_RC)"
[ "$RC" = 0 ] && exit 0
exit 1
