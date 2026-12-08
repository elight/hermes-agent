#!/usr/bin/env bash
# setup-pw-libs.sh — user-scope chromium system libraries for Playwright
# (no root): download the .deb packages and unpack them into
# ~/.local/pw-libs/extract. The run scripts export LD_LIBRARY_PATH and
# FONTCONFIG_* from there. Proven on staging-nmm; replicated for
# staging-main after a live libnspr4.so failure.
set -euo pipefail
DEST="$HOME/.local/pw-libs"
mkdir -p "$DEST/debs" "$DEST/extract"
cd "$DEST/debs"
PKGS="libnspr4 libnss3 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 \
libpango-1.0-0 libcairo2 libasound2t64 libatspi2.0-0 libglib2.0-0t64 \
libx11-6 libxcb1 libxext6 libfontconfig1 fonts-dejavu-core fonts-liberation \
libxi6 libxau6 libxdmcp6 libxrender1"
for p in $PKGS; do
  ls "$p"_*.deb >/dev/null 2>&1 && continue
  # Debian/Ubuntu renamed several libs with a t64 suffix; try both spellings.
  ok=""
  for v in "$p" "${p%t64}" "${p}t64"; do
    if apt-get download "$v" >/dev/null 2>&1; then ok=1; break; fi
  done
  [ -n "$ok" ] || echo "MISS:$p"
done
for d in *.deb; do
  dpkg-deb -x "$d" "$DEST/extract"
done
# fontconfig glue: chromium dies with no fonts.conf on some images
mkdir -p "$DEST/extract/etc/fonts"
mkdir -p "$HOME/.fonts" "$HOME/.fontcache"
cp -n "$DEST/extract/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf" "$HOME/.fonts/" 2>/dev/null || true
cat > "$DEST/extract/etc/fonts/fonts.conf" <<'XML'
<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <dir>__HOME__/.fonts</dir>
  <dir>__HOME__/.local/share/fonts</dir>
  <dir>/usr/share/fonts</dir>
  <cachedir>__HOME__/.fontcache</cachedir>
</fontconfig>
XML
sed -i "s|__HOME__|$HOME|g" "$DEST/extract/etc/fonts/fonts.conf"
echo "PW_LIBS_READY $DEST/extract"
