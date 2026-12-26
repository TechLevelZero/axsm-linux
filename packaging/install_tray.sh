#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Installs the AXS-CR1 tray app for the current user (app grid + autostart at login).
# Usage: sh packaging/install_tray.sh            (install)
#        sh packaging/install_tray.sh --remove   (uninstall)
set -e
HERE=$(cd "$(dirname "$0")/.." && pwd)
APPS="$HOME/.local/share/applications"
AUTO="$HOME/.config/autostart"
NAME=axsm-tray.desktop

if [ "$1" = "--remove" ]; then
    rm -f "$APPS/$NAME" "$AUTO/$NAME"
    pkill -f "axsm_tray.py" 2>/dev/null || true
    echo "removed"
    exit 0
fi

if ! gnome-extensions list --enabled 2>/dev/null | grep -q appindicator; then
    echo "note: enable the 'AppIndicator and KStatusNotifierItem Support' GNOME extension" >&2
fi

mkdir -p "$APPS" "$AUTO"
cat > "$APPS/$NAME" <<EOF
[Desktop Entry]
Type=Application
Name=AXS Card Reader
Comment=Dump, format and check Sony AXS memory cards
Exec=/usr/bin/python3 "$HERE/axsm_tray.py"
Icon=media-flash
Terminal=false
Categories=Utility;
X-GNOME-Autostart-enabled=true
EOF
cp "$APPS/$NAME" "$AUTO/$NAME"
desktop-file-validate "$APPS/$NAME" 2>/dev/null || true
echo "installed: $APPS/$NAME (+ autostart)"
nohup /usr/bin/python3 "$HERE/axsm_tray.py" >/dev/null 2>&1 &
echo "started"
