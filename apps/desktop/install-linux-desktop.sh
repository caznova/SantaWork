#!/usr/bin/env bash
# Installs the SantaWork launcher into the XDG application menu (~/.local/share/applications).
# Usage: apps/desktop/install-linux-desktop.sh [--autostart]   (--autostart also starts it at login)
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$APPS"
chmod +x "$HERE/santawork-linux.sh"
sed -e "s|^Exec=.*|Exec=\"$HERE/santawork-linux.sh\"|" -e "s|^Icon=.*|Icon=$HERE/assets/santawork.png|" "$HERE/io.santawork.app.desktop" > "$APPS/io.santawork.app.desktop"
if [ "${1:-}" = "--autostart" ]; then
  AUTOSTART="${XDG_CONFIG_HOME:-$HOME/.config}/autostart"
  mkdir -p "$AUTOSTART"
  cp "$APPS/io.santawork.app.desktop" "$AUTOSTART/"
fi
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" || true
echo "Installed $APPS/io.santawork.app.desktop"
echo "Optional native window + tray: pip install -r $HERE/requirements-desktop.txt (plus gir1.2-webkit2-4.1 / gir1.2-ayatanaappindicator3-0.1 from your distro)"
