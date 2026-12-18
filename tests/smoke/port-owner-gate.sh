#!/usr/bin/env bash
# port-owner-gate.sh — shared assertion: the systemd unit the track supervises
# must be the sole owner of the smoke port.
#
# Why this exists (2026-12-07, review round 1 on staging-nmm): HTTP 200 does
# not prove the supervised deploy is healthy. A foreign process — there a
# system-scope hermes-dashboard.service, but it can also be a detached child
# that survived a stop — served a fully green :9119 while the monitored user
# unit crash-looped on BACKEND_PORT_IN_USE. A suite that asserts only on page
# behavior would certify the squatter. So every smoke run is gated: the unit's
# MainPID must be the only pid listening on the port, before the suite starts
# and again after it finishes.
#
# Usage:
#   source port-owner-gate.sh              # runner scripts: set UNIT/PORT
#                                          # before sourcing, then call check_owner
#   port-owner-gate.sh [unit] [port]       # standalone: print verdict, exit its code
#
# Functions available after sourcing:
#   main_pid       -> the user unit's MainPID ("0" when inactive)
#   all_listeners  -> unique pids listening on $PORT (may be empty)
#   check_owner    -> prints one verdict line; 0 only if MainPID is the sole listener
#
# Fail-closed by construction: an unparseable state (no listener, inactive
# unit, multiple listeners) is a gate failure, never a pass.
: "${UNIT:=hermes-dashboard.service}"
: "${PORT:=9119}"

main_pid() {
  systemctl --user show "$UNIT" -p MainPID --value 2>/dev/null
}

all_listeners() {
  ss -ltnp 2>/dev/null \
    | awk -v port="$PORT" '$4 ~ (":" port "$") && match($0, /pid=[0-9]+/) {print substr($0, RSTART+4, RLENGTH-4)}' \
    | sort -u
}

check_owner() {
  local main listeners
  main="$(main_pid)"; main="${main:-0}"
  listeners="$(all_listeners | tr '\n' ' ')"; listeners="${listeners% }"
  if [ -z "$listeners" ]; then
    echo "gate FAIL: nothing listens on :$PORT (unit $UNIT MainPID=$main)"
    return 1
  fi
  if [ "$main" = "0" ]; then
    echo "gate FAIL: $UNIT is not running, yet :$PORT is owned by pid(s): $listeners"
    return 1
  fi
  if [ "$listeners" != "$main" ]; then
    echo "gate FAIL: :$PORT owned by pid(s) [$listeners], unit $UNIT MainPID=$main (foreign supervisor or detached squatter)"
    return 1
  fi
  echo "gate OK: :$PORT owned solely by $UNIT MainPID $main"
}

# When run directly (not sourced), perform the check and exit with its code.
(return 0 2>/dev/null) || { UNIT="${1:-$UNIT}"; PORT="${2:-$PORT}"; check_owner; exit $?; }
