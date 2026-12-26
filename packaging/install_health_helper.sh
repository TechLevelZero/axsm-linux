#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Lets the logged-in desktop user read AXS card health without a password.
# Installs a root-owned copy of axsm.py + the axsm-health helper, and a polkit
# action that allows ONLY that helper for the active local session.
#
#   sudo sh packaging/install_health_helper.sh            install / update
#   sudo sh packaging/install_health_helper.sh --remove   uninstall
set -e
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
HERE=$(cd "$(dirname "$0")/.." && pwd)
LIB=/usr/local/libexec/axsm
POL=/usr/share/polkit-1/actions/org.local.axsm.health.policy

if [ "$1" = "--remove" ]; then
    rm -rf "$LIB" "$POL"
    echo "removed"
    exit 0
fi

install -d -o root -g root -m 0755 "$LIB"
install -o root -g root -m 0644 "$HERE/axsm.py" "$LIB/axsm.py"
install -o root -g root -m 0755 "$HERE/axsm-health" "$LIB/axsm-health"
rm -rf "$LIB/__pycache__"

cat > "$POL" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <action id="org.local.axsm.health">
    <description>Read Sony AXS memory card health</description>
    <message>Authentication is required to read AXS card health</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>yes</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">/usr/local/libexec/axsm/axsm-health</annotate>
  </action>
</policyconfig>
EOF
chmod 0644 "$POL"
echo "installed $LIB/axsm-health and $POL"
echo "test:  pkexec $LIB/axsm-health"
