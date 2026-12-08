#!/usr/bin/env bash
# run-journeys.sh — execute the t_af0e689d journey specs against the local
# dashboard with the scripted fake model. Loopback only; credentials from the
# standard staging file. Usage: run-journeys.sh [spec-file ...]
set -uo pipefail
cd "$(dirname "$0")"
export PATH="$HOME/.local/lib/nodejs/node-current/bin:$PATH"
PW_LIBS="$HOME/.local/pw-libs/extract"
if [ -d "$PW_LIBS" ]; then
  export LD_LIBRARY_PATH="$PW_LIBS/usr/lib/x86_64-linux-gnu:$PW_LIBS/lib/x86_64-linux-gnu:${LD_LIBRARY_PATH:-}"
  export FONTCONFIG_FILE="$PW_LIBS/etc/fonts/fonts.conf"
  export FONTCONFIG_PATH="$PW_LIBS/etc/fonts"
fi
export SMOKE_BASE_URL="${SMOKE_BASE_URL:-http://127.0.0.1:9119}"
export SMOKE_USER="${SMOKE_USER:-test}"
# Run environment record for direwolf (Amendment 2): fake-model script
# version + runner versions. Best effort; missing fake-model must not abort.
{
  FAKE_SCRIPT=$(curl -fsS --max-time 3 http://127.0.0.1:8099/healthz 2>/dev/null \
    | node -e 'let s="";process.stdin.on("data",d=>s+=d).on("end",()=>{try{console.log(JSON.parse(s).script)}catch(e){console.log("absent")}})') || FAKE_SCRIPT=absent
  PW_VER=$(npx playwright --version 2>/dev/null || echo unknown)
  printf '{"fake_model_script":"%s","playwright":"%s","base_url":"%s"}' "$FAKE_SCRIPT" "$PW_VER" "$SMOKE_BASE_URL" > env.json
}
START_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)
if [ $# -gt 0 ]; then
  npx playwright test "$@"
  RC=$?
else
  npx playwright test
  RC=$?
fi
# Amendment 2: the staging Hermes server log for the run's window, shipped
# beside the report. The suite runs on the staging VM as the same user that
# runs the dashboard unit, so both halves of the server timeline are local:
# the user journal (unit stdout/stderr) for the start..end window, plus any
# ~/.hermes/logs/*.log file the server wrote during the run. Best-effort by
# design — a missing collector is recorded in window.txt and must never
# change the suite verdict (RC is preserved below).
END_UTC=$(date -u +%Y-%m-%dT%H:%M:%SZ)
rm -rf server-logs
mkdir -p server-logs
printf 'start_utc=%s\nend_utc=%s\nuser=%s\nhost=%s\n' \
  "$START_UTC" "$END_UTC" "$(id -un)" "$(hostname)" > server-logs/window.txt
# journalctl wants "YYYY-MM-DD HH:MM:SS UTC", not the ISO Z form.
J_FROM="${START_UTC/T/ }"; J_FROM="${J_FROM/Z/ UTC}"
J_TO="${END_UTC/T/ }"; J_TO="${J_TO/Z/ UTC}"
if command -v journalctl >/dev/null 2>&1; then
  # stderr goes into the log too: when journalctl itself fails, its error
  # line is the recorded reason.
  journalctl --user --since="$J_FROM" --until="$J_TO" --no-pager -q \
    > server-logs/journal.log 2>&1 || true
  [ -s server-logs/journal.log ] || echo "no user-journal output in window (unit scope or XDG_RUNTIME_DIR)" > server-logs/journal.log
else
  echo "journalctl not available on this host" > server-logs/journal.log
fi
find "$HOME/.hermes/logs" -type f -name '*.log' -newermt "$START_UTC" \
  -exec cp -f {} server-logs/ \; 2>/dev/null
exit $RC
