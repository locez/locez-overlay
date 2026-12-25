# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop systemd unpacker xdg

DESCRIPTION="Flutter-native Wayland compositor and desktop shell (binary package)"
HOMEPAGE="https://denialwm.org https://github.com/denialwm/denial"
SRC_URI="
	amd64? ( https://github.com/denialwm/denial/releases/download/v${PV}/denial-${PV}-1-x86_64.pkg.tar.zst )
	arm64? ( https://github.com/denialwm/denial/releases/download/v${PV}/denial-${PV}-1-aarch64.pkg.tar.zst )
"
S="${WORKDIR}"

LICENSE="GPL-3+ Apache-2.0 BSD CC-BY-SA-4.0 GPL-3 OFL-1.1"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"

RDEPEND="
	!gui-wm/denial
	~dev-libs/denial-flutter-engine-bin-${PV}
	app-misc/ddcutil
	app-shells/bash
	dev-libs/glib:2
	dev-libs/libinput:=
	dev-libs/wayland
	gnome-extra/zenity
	gui-libs/xdg-desktop-portal-wlr
	media-libs/fontconfig
	media-libs/libglvnd
	media-libs/libpulse
	media-libs/mesa
	media-libs/vulkan-loader
	sys-apps/coreutils
	sys-apps/dbus
	sys-apps/xdg-desktop-portal
	sys-apps/xdg-desktop-portal-gtk
	sys-auth/polkit
	sys-auth/rtkit
	sys-auth/seatd:=
	sys-libs/pam
	virtual/libudev
	x11-base/xwayland
	x11-libs/libxkbcommon
	x11-misc/xkeyboard-config
"
BDEPEND="
	app-arch/gzip
	app-arch/zstd
"

RESTRICT="strip"
QA_PREBUILT="
	usr/bin/denial-portal
	usr/bin/denialctl
	usr/bin/deniald
	usr/lib/denial-apps/polkit
	usr/lib/denial-apps/settings
	usr/lib/denial/flutter/lib/libapp.so
"
QA_PRESTRIPPED="${QA_PREBUILT}"

src_prepare() {
	gunzip usr/share/man/man1/*.gz || die
	default
}

src_install() {
	dobin \
		usr/bin/denial-portal \
		usr/bin/denial-session \
		usr/bin/denialctl \
		usr/bin/deniald

	exeinto /usr/lib/denial
	doexe usr/lib/denial/denial-protect-session

	systemd_dounit usr/lib/systemd/system/denial-protect@.service
	systemd_douserunit \
		usr/lib/systemd/user/denial-polkit-agent.service \
		usr/lib/systemd/user/denial-portal.service \
		usr/lib/systemd/user/denial-session.target

	exeinto /usr/lib/systemd/system-sleep
	doexe usr/lib/systemd/system-sleep/denial-suspend-mode
	exeinto /usr/lib/elogind/system-sleep
	doexe usr/lib/elogind/system-sleep/denial-suspend-mode

	exeinto /usr/lib/denial-apps
	doexe usr/lib/denial-apps/polkit usr/lib/denial-apps/settings
	dosym -r /usr/lib/denial-apps/polkit /usr/bin/denial-polkit-agent
	dosym -r /usr/lib/denial-apps/settings /usr/bin/denial-settings

	exeinto /usr/lib/denial/flutter/lib
	doexe usr/lib/denial/flutter/lib/libapp.so

	insinto /usr/lib/denial/flutter
	doins usr/lib/denial/flutter/.denial-ui-source.json

	insinto /usr/lib/denial/flutter/data
	doins -r usr/lib/denial/flutter/data/flutter_assets

	domenu usr/share/applications/*.desktop
	doicon -s 512 usr/share/icons/hicolor/512x512/apps/org.denialwm.Settings.png

	insinto /usr/share/wayland-sessions
	doins usr/share/wayland-sessions/denial.desktop

	insinto /usr/share/xdg-desktop-portal
	doins usr/share/xdg-desktop-portal/denial-portals.conf
	insinto /usr/share/xdg-desktop-portal/portals
	doins usr/share/xdg-desktop-portal/portals/denial.portal
	insinto /usr/share/dbus-1/services
	doins usr/share/dbus-1/services/org.freedesktop.impl.portal.desktop.denial.service

	insinto /usr/share/polkit-1/rules.d
	doins usr/share/polkit-1/rules.d/*.rules

	insinto /etc/geoclue/conf.d
	doins etc/geoclue/conf.d/90-denial.conf
	insinto /etc/xdg/xdg-desktop-portal-wlr
	doins etc/xdg/xdg-desktop-portal-wlr/Denial
	insinto /etc/denial
	doins etc/denial/outputs.conf etc/denial/session.conf

	insinto /usr/share/denial/dictionaries
	doins usr/share/denial/dictionaries/*.words.gz
	insinto /usr/share/denial/settings
	doins usr/share/denial/settings/SOURCE_LOCK.json

	insinto /usr/share/denial
	doins usr/share/denial/version

	doman \
		usr/share/man/man1/denial-portal.1 \
		usr/share/man/man1/denial-session.1 \
		usr/share/man/man1/denialctl.1 \
		usr/share/man/man1/deniald.1

	dodoc \
		usr/share/doc/denial/README.md \
		usr/share/doc/denial/CURSORS.md \
		usr/share/doc/denial/DICTIONARIES.md \
		usr/share/doc/denial/FONTS.md \
		usr/share/doc/denial/BIBATA_MODERN_ICE.sha256 \
		usr/share/doc/denial/JETBRAINS_MONO.sha256 \
		usr/share/doc/denial/ROBOTO_FLEX.sha256 \
		usr/share/doc/denial/WALLPAPERS.md \
		usr/share/doc/denial/copyright
}
