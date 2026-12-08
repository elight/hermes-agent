#!/usr/bin/env bash
# install-fake-model.sh — wire a staging VM's Hermes profile to the scripted
# fake model (card t_af0e689d). User-scope only; writes nothing outside the
# user's home; takes a timestamped backup of config.yaml and records the
# exact restore command. Idempotent.
#
# Usage: install-fake-model.sh <suite-dir> [port]
#   e.g. install-fake-model.sh ~/t_af0e689d-smoke 8099
set -euo pipefail
SUITE_DIR=${1:?usage: install-fake-model.sh <suite-dir> [port]}
PORT=${2:-8099}
export PATH="$HOME/.local/lib/nodejs/node-current/bin:$PATH"

# 1. start the fake model if it is not already answering
if ! curl -fsS "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
  nohup node "${SUITE_DIR}/fake-model/server.mjs" --port "${PORT}" \
    --log "$HOME/fake-model-requests.jsonl" > "$HOME/fake-model.log" 2>&1 &
  sleep 1
fi
curl -fsS "http://127.0.0.1:${PORT}/healthz" || { echo "fake-model not answering on ${PORT}"; exit 1; }
echo

# 2. repoint the model block (once backed up). Only rewrites the three keys
#    when they still hold the real-inference values, so re-runs are no-ops.
CFG="$HOME/.hermes/config.yaml"
BAK="$HOME/.hermes/config.yaml.fake-model-bak"
if [ ! -f "$BAK" ]; then
  cp "$CFG" "$BAK"
  echo "backup: $BAK"
fi
python3 - "$CFG" "$PORT" <<'PYEOF'
import re, sys
cfg_path, port = sys.argv[1], sys.argv[2]
src = open(cfg_path).read()
# 1. named custom provider entry: model.provider custom:<name> resolves only
#    when `providers:` carries <name> (measured: bare custom:fake raises
#    AuthError invalid_provider at first chat turn).
fake_entry = (
    f"  smoke-fake:\n"
    f"    name: fake-model (staging smoke suite)\n"
    f"    api: http://127.0.0.1:{port}/v1\n"
    f"    transport: chat_completions\n"
    f"    default_model: smoke-fake\n"
    f"    models:\n      - smoke-fake\n      - smoke-fake-slow\n"
)
if "smoke-fake:" not in src:
    m = re.search(r"(?m)^providers:\n", src)
    if m:
        src = src[: m.end()] + fake_entry + src[m.end():]
    else:
        src = src.rstrip("\n") + "\nproviders:\n" + fake_entry
elif "api_key: fake-key-not-used" not in src:
    # Auxiliary clients warn when a named custom provider has no api_key;
    # the fake server ignores it — presence only.
    src = src.replace(f"    api: http://127.0.0.1:{port}/v1\n",
                      f"    api: http://127.0.0.1:{port}/v1\n    api_key: fake-key-not-used\n", 1)
# 2. model block: repoint to custom:smoke-fake (only from the known real
#    values, so re-runs are no-ops).
m = re.search(r"(?m)^(model:\n)((?:(?:  .*)?\n)*?)(?=\S)", src)
if not m:
    sys.exit("no top-level model: block found")
block = m.group(2)
new = block
new = new.replace("provider: custom:gozer", "provider: custom:smoke-fake")
new = new.replace("base_url: http://192.168.1.17:8080/v1",
                  f"base_url: http://127.0.0.1:{port}/v1")
new = new.replace("default: flashnext", "default: smoke-fake")
# already-repointed form
new = new.replace("provider: custom:fake", "provider: custom:smoke-fake")
# Fail CLOSED, never open: this installer exists so no smoke run can ever
# reach a real model. If the model block is not on custom:smoke-fake after
# the rewrite (config drifted off the known shapes above), abort non-zero
# and show what is actually there. A silent rc-0 here previously left a real
# provider wired in while printing success (PR #248 round 1, measured).
if "provider: custom:smoke-fake" not in new:
    print("FAIL: model block is not on provider: custom:smoke-fake "
          "(config drift — refusing to report success with a real model wired in).")
    print("actual model block:")
    print(block, end="")
    sys.exit(1)
# Same rule for the endpoint: whatever base_url survived must be loopback.
if "base_url:" in new and "http://127.0.0.1:" not in new:
    print("FAIL: model block keeps a non-loopback base_url after rewrite "
          "(config drift — refusing to report success).")
    print("actual model block:")
    print(block, end="")
    sys.exit(1)
if new != block:
    src = src[: m.start(2)] + new + src[m.end(2):]
open(cfg_path, "w").write(src)
print("model block on provider: custom:smoke-fake; providers.smoke-fake entry in place")
PYEOF
echo "restore with: cp $BAK $CFG   (then start a new chat session)"
