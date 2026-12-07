#!/usr/bin/env bash
# staging-setup.sh — one-time bring-up of the smoke track on a fresh staging
# VM (card t_0f0c3c1c acceptance run). Userland only: staging VMs have no
# root, so Chromium's shared-library and font dependencies are extracted from
# Debian packages into the Hermes tool store instead of apt-installed.
#
#   bash deploy/staging/staging-setup.sh <track:main|nmm> [dashboard_url]
#
# Idempotent. Does NOT hold secrets: the direwolf ingest token must already
# live at ~/.config/direwolf/push.env (provisioned; mode 600).
set -u

HOME_DIR="${HOME:?}"
TRACK="${1:?usage: staging-setup.sh <main|nmm> [dashboard_url]}"
DASHBOARD_URL="${2:-http://127.0.0.1:9119}"
REPO_DIR="${REPO_DIR:-$HOME_DIR/.hermes/hermes-agent}"
VENV="$HOME_DIR/.venvs/smoke"
TOOLS="$HOME_DIR/.hermes/tools"
LIBS="$TOOLS/browser-libs"
CONF_DIR="$HOME_DIR/.config/staging-smoke"

log() { printf 'staging-setup: %s\n' "$*"; }
[ -d "$REPO_DIR/.git" ] || { log "no repo at $REPO_DIR (run provisioning first)"; exit 1; }

# --- 1. venv via the Hermes uv (Debian python3 has no ensurepip) -------------
UV="$(ls -d "$TOOLS"/uv-*/uv 2>/dev/null | head -1 || true)"
[ -n "$UV" ] || { log "no uv in $TOOLS (tool store missing?)"; exit 1; }
[ -x "$VENV/bin/python" ] || "$UV" venv --python 3.13 "$VENV"
export VIRTUAL_ENV="$VENV"
"$UV" pip install -r "$REPO_DIR/tests/smoke/requirements.txt" >/dev/null
"$VENV/bin/playwright" install chromium --only-shell

# --- 2. Chromium shared libs + fonts, userland (no root on staging) ---------
# Verified on staging-main 2026-12-07: the headless shell needs these Debian
# packages' .so files, and *some* font (Skia aborts on an empty fontconfig).
mkdir -p "$LIBS/lib" "$LIBS/fonts"
if ! command -v dpkg-deb >/dev/null; then
  log "dpkg-deb missing; cannot extract browser libs on this OS"; exit 1
fi
PKG_LIST="libnspr4 libnss3 libatk1.0-0t64 libatk-bridge2.0-0t64 libcups2t64
libdrm2 libgbm1 libasound2t64 libatspi2.0-0t64 libxcomposite1 libxdamage1
libxext6 libxfixes3 libxrandr2 libxkbcommon0 libx11-6 libxcb1 libcairo2
libpango-1.0-0 libxau6 libxdmcp6 libxi6 libxrender1"
if [ ! -f "$LIBS/fonts/DejaVuSans.ttf" ]; then
  PKG_LIST="$PKG_LIST fonts-dejavu-core fontconfig-config"
fi
WORK="$(mktemp -d)"
cd "$WORK"
# shellcheck disable=SC2086
apt-get download $PKG_LIST >/dev/null 2>&1 || log "WARNING: some browser-lib packages failed to download"
for d in ./*.deb; do [ -e "$d" ] && dpkg-deb -x "$d" x; done
find x \( -name '*.so*' \) \( -type f -o -type l \) -exec cp -nL {} "$LIBS/lib/" \; 2>/dev/null
ldconfig -n "$LIBS/lib" 2>/dev/null || true
find x \( -name '*.ttc' -o -name '*.ttf' \) -exec cp {} "$LIBS/fonts/" \; 2>/dev/null
[ -d x/etc/fonts/conf.d ] && cp -rL x/etc/fonts/conf.d "$LIBS/fonts-conf.d" 2>/dev/null
cd "$HOME_DIR"; rm -rf "$WORK"
cat > "$LIBS/fonts.conf" <<EOF
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>$LIBS/fonts</dir>
  <cachedir>$HOME_DIR/.cache/fontconfig-staging</cachedir>
  <include ignore_missing="yes">$LIBS/fonts-conf.d</include>
  <match target="pattern"><edit name="family" mode="prepend" binding="strong"><string>DejaVu Sans</string></edit></match>
</fontconfig>
EOF
export LD_LIBRARY_PATH="$LIBS/lib" FONTCONFIG_FILE="$LIBS/fonts.conf"
"$VENV/bin/python" - <<'PY' || { log "FATAL: chromium does not launch — inspect browser-libs"; exit 1; }
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    b = p.chromium.launch(headless=True)
    b.new_page().goto("about:blank")
    b.close()
print("chromium launch OK")
PY

# --- 3. smoke config (no secrets) --------------------------------------------
mkdir -p "$CONF_DIR"
umask 077
cat > "$CONF_DIR/env" <<EOF
# staging-smoke configuration (deploy/staging/staging-setup.sh)
SMOKE_TRACK=$TRACK
DASHBOARD_URL=$DASHBOARD_URL
SMOKE_CRED_FILE=$HOME_DIR/TESTING-CREDENTIALS.txt
DIREWOLF_ENV=$HOME_DIR/.config/direwolf/push.env
EOF

# --- 4. resident scripts + user units + linger -------------------------------
mkdir -p "$HOME_DIR/.hermes/bin" "$HOME_DIR/.config/systemd/user"
cp "$REPO_DIR/deploy/staging/staging-smoke.sh" "$REPO_DIR/deploy/staging/direwolf_push.py" "$HOME_DIR/.hermes/bin/"
chmod +x "$HOME_DIR/.hermes/bin/staging-smoke.sh" "$REPO_DIR/deploy/staging/"*.sh
install -m 0644 "$REPO_DIR/deploy/systemd/staging-dashboard.service" "$HOME_DIR/.config/systemd/user/"
install -m 0644 "$REPO_DIR/deploy/systemd/staging-smoke.service" "$HOME_DIR/.config/systemd/user/"
install -m 0644 "$REPO_DIR/deploy/systemd/staging-smoke.timer" "$HOME_DIR/.config/systemd/user/"
loginctl enable-linger "$USER" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now staging-smoke.timer
systemctl --user enable staging-dashboard.service >/dev/null 2>&1 || true

# --- 5. report config sanity (never prints the token) ------------------------
# shellcheck disable=SC1091
. "$CONF_DIR/env"; [ -f "$DIREWOLF_ENV" ] && . "$DIREWOLF_ENV"
[ -n "${DIREWOLF_URL:-}" ] && [ -n "${DIREWOLF_INGEST_TOKEN:-}" ] \
  || { log "FATAL: $DIREWOLF_ENV missing — provision the ingest env first"; exit 1; }
log "setup complete: track=$TRACK venv=$VENV timer=staging-smoke.timer"
log "first deploy: bash $REPO_DIR/deploy/staging/staging-deploy.sh main"
