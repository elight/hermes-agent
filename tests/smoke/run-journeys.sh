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
if [ $# -gt 0 ]; then
  npx playwright test "$@"
else
  npx playwright test
fi
