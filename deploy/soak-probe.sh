#!/usr/bin/env bash
# ============================================================================
# soak-probe.sh — the daily PASS/FAIL for the hermes-test soak slot.
#
# Companion of deploy-test.sh (same deploy/ dir; cron runs the self-installed
# copy in ~/.hermes/bin/, refreshed on every deploy). Prints
# exactly ONE line:
#
#   soak: idle idle_days=N           no SOAK.json — nothing pinned, exit 0
#                                   (N = idle probes already in SOAK.log
#                                   since the last PASS/FAIL; idle is logged
#                                   too — an unpinned slot stays visible)
#   soak: PASS ref=... kind=... ...  every check held
#   soak: FAIL ref=... ... reasons=[...]   exit 1 (the cron entry books a
#                                          failed run; SOAK.log carries the
#                                          history either way)
#
# The checks (all of them run every time; one verdict line at the end):
#   unit       systemctl --user is-active hermes-test-serve == active
#   health     GET http://127.0.0.1:10119/api/health == 200
#   head       git rev-parse HEAD == SOAK.json commit (slot still holds the pin)
#   nrestarts  systemctl NRestarts unchanged since the last probe (counter kept
#              in SOAK.json). The first probe after a deploy only records the
#              baseline — a deploy restarts the unit on purpose.
#   err        new err-or-worse journal lines for the unit since the last probe
#              (since deployed_at on the first probe); > ERR_LIMIT fails.
#
# SOAK.json is rewritten atomically (tmp+mv, via jq) with nrestarts,
# last_probe_at, last_result; everything else is preserved. The probe is
# read-mostly: it NEVER restarts, redeploys, or edits anything but SOAK.json
# and the SOAK.log append.
#
# Schedule: hermes cron job `hermes-test-soak-probe` on the principal-engineer
# profile, daily ~06:00 America/New_York, --no-agent (this script IS the job).
# See deploy/RUNBOOK.md "Soak pinning".
#
# Env overrides (all optional): SLOT_DIR SOAK_FILE SOAK_LOG UNIT PORT ERR_LIMIT
# ============================================================================
set -uo pipefail

SLOT_DIR="${SLOT_DIR:-/home/claude/work/hermes-agent-test}"
SOAK_FILE="${SOAK_FILE:-$SLOT_DIR/SOAK.json}"
SOAK_LOG="${SOAK_LOG:-$SLOT_DIR/SOAK.log}"
UNIT="${UNIT:-hermes-test-serve}"
PORT="${PORT:-10119}"
ERR_LIMIT="${ERR_LIMIT:-10}"

# The cron/gateway context may not carry the user-session env systemctl and
# journalctl --user need.
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
export DBUS_SESSION_BUS_ADDRESS="${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}"

NOW="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Idle is a verdict too: it joins SOAK.log with the same UTC stamp as
# PASS/FAIL (no silent gap in the audit trail) and carries the consecutive
# idle count so an unpinned slot is visible in one glance. The count is the
# run of idle lines already at the tail of SOAK.log - each probe appends
# exactly one line, so that run is the number of idle probes since the last
# PASS/FAIL. SOAK.json stays untouched: a deploy owns that file.
[ -f "$SOAK_FILE" ] || {
  IDLE_DAYS="$(awk '/soak: idle/{n++; next} {n=0} END{print n+0}' "$SOAK_LOG" 2>/dev/null)"
  [ -n "$IDLE_DAYS" ] || IDLE_DAYS=0
  LINE="soak: idle idle_days=$IDLE_DAYS"
  echo "$LINE"
  printf '%s %s\n' "$NOW" "$LINE" >> "$SOAK_LOG" || true
  exit 0
}

for tool in jq git curl systemctl journalctl; do
  command -v "$tool" >/dev/null || { echo "$NOW soak: FAIL reasons=[missing tool: $tool]" | tee -a "$SOAK_LOG" >&2; exit 1; }
done

# flat-string/null reader; numbers come back as strings, null/absent as empty
get() { jq -r --arg k "$1" '.[$k] // empty' "$SOAK_FILE" 2>/dev/null; }

REF="$(get ref)";     KIND="$(get kind)"
PIN="$(get commit)";  NR_BASE="$(get nrestarts)"
SINCE="$(get last_probe_at)"; [ -z "$SINCE" ] && SINCE="$(get deployed_at)"

FAILS=()

# --- unit active -------------------------------------------------------------
UNIT_STATE="$(systemctl --user is-active "$UNIT" 2>/dev/null || true)"
[ "$UNIT_STATE" = "active" ] || FAILS+=("unit=$UNIT_STATE")

# --- health 200 --------------------------------------------------------------
CODE="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "http://127.0.0.1:$PORT/api/health" || true)"
[ "$CODE" = "200" ] || FAILS+=("health=$CODE")

# --- HEAD still holds the pinned commit --------------------------------------
HEAD_SHA="$(git -C "$SLOT_DIR" rev-parse HEAD 2>/dev/null || true)"
if [ -z "$HEAD_SHA" ] || [ "$HEAD_SHA" != "$PIN" ]; then
  FAILS+=("head=${HEAD_SHA:0:10} != pinned ${PIN:0:10}")
fi

# --- NRestarts unchanged since the last probe --------------------------------
NR="$(systemctl --user show "$UNIT" -p NRestarts --value 2>/dev/null || true)"
if [ -z "$NR" ]; then
  FAILS+=("NRestarts unreadable")
  NR_NOTE="nrestarts=?"
elif [ -z "$NR_BASE" ]; then
  NR_NOTE="nrestarts=$NR(baseline)"
elif [ "$NR" != "$NR_BASE" ]; then
  FAILS+=("unit restarted (NRestarts $NR_BASE -> $NR)")
  NR_NOTE="nrestarts=$NR(was $NR_BASE)"
else
  NR_NOTE="nrestarts=$NR"
fi

# --- new err-or-worse journal lines since the last probe ----------------------
ERR_COUNT=""
if [ -n "$SINCE" ]; then
  ERR_COUNT="$(journalctl --user -u "$UNIT" -p err --since "$SINCE" -q --no-pager 2>/dev/null | grep -c . || true)"
fi
if [ -z "$ERR_COUNT" ]; then
  FAILS+=("journal unreadable")
elif [ "$ERR_COUNT" -gt "$ERR_LIMIT" ]; then
  FAILS+=("journal err lines $ERR_COUNT > $ERR_LIMIT")
fi

# --- verdict ------------------------------------------------------------------
if [ "${#FAILS[@]}" -eq 0 ]; then RESULT="PASS"; else RESULT="FAIL"; fi
LINE="soak: $RESULT ref=${REF:-?} kind=${KIND:-?} commit=${PIN:0:10} unit=$UNIT_STATE health=$CODE head=${HEAD_SHA:0:10} $NR_NOTE err=${ERR_COUNT:-?} since=${SINCE:-?}"
if [ "$RESULT" = "FAIL" ]; then
  REASONS=""
  for r in "${FAILS[@]}"; do REASONS="${REASONS:+$REASONS; }$r"; done
  LINE="$LINE reasons=[$REASONS]"
fi
echo "$LINE"
printf '%s %s\n' "$NOW" "$LINE" >> "$SOAK_LOG" || true

# --- record probe state in SOAK.json (atomic; other fields untouched) ---------
TMP="$SOAK_FILE.tmp.$$"
if jq --arg nr "$NR" --arg at "$NOW" --arg res "$RESULT" \
     '.nrestarts = (if $nr == "" then .nrestarts else ($nr | tonumber) end)
      | .last_probe_at = $at
      | .last_result = $res' "$SOAK_FILE" > "$TMP" 2>/dev/null; then
  mv "$TMP" "$SOAK_FILE"
else
  rm -f "$TMP"
  echo "soak: WARNING SOAK.json state update failed ($SOAK_FILE untouched)" >&2
fi

[ "$RESULT" = "PASS" ] || exit 1
