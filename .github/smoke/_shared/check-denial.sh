#!/usr/bin/env bash
# Shared smoke verification for gui-wm/denial and gui-wm/denial-bin.
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")"

bash "${SHARED_DIR}/check-elf.sh" \
	/usr/bin/deniald \
	/usr/bin/denialctl \
	/usr/bin/denial-portal \
	/usr/lib/denial-apps/polkit \
	/usr/lib/denial-apps/settings \
	/usr/lib/denial/flutter/lib/libapp.so \
	/usr/lib/denial/flutter/lib/libflutter_engine.so

test -x /usr/bin/denial-session
bash -n /usr/bin/denial-session
test -L /usr/bin/denial-polkit-agent
test -L /usr/bin/denial-settings
test -x /usr/lib/denial/denial-protect-session

test -f /usr/lib/denial/flutter/.denial-ui-source.json
test -d /usr/lib/denial/flutter/data/flutter_assets
test -s /usr/lib/denial/flutter/data/icudtl.dat

test -f /usr/share/wayland-sessions/denial.desktop
test -f /usr/share/applications/org.denialwm.Settings.desktop
test -f /usr/share/applications/org.denialwm.Welcome.desktop
test -f /usr/share/icons/hicolor/512x512/apps/org.denialwm.Settings.png
test -f /usr/share/xdg-desktop-portal/denial-portals.conf
test -f /usr/share/xdg-desktop-portal/portals/denial.portal
test -f /usr/share/dbus-1/services/org.freedesktop.impl.portal.desktop.denial.service
test -f /etc/xdg/xdg-desktop-portal-wlr/Denial
test -f /etc/denial/outputs.conf
test -f /etc/denial/session.conf
test -f /etc/geoclue/conf.d/90-denial.conf
test -f /usr/lib/systemd/user/denial-session.target
test -f /usr/lib/systemd/user/denial-portal.service
test -f /usr/lib/systemd/user/denial-polkit-agent.service
test -f /usr/lib/systemd/system/denial-protect@.service

test -f /usr/share/denial/version
if [[ -n "${CI_PKG_PV:-}" ]]; then
	[[ "$(tr -d '[:space:]' < /usr/share/denial/version)" == "${CI_PKG_PV}" ]]
fi

denialctl --help >/dev/null
deniald --help >/dev/null
