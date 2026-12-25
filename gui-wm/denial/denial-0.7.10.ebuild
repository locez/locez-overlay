# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

RUST_MIN_VER="1.98.0"

inherit cargo desktop systemd unpacker xdg

DESCRIPTION="Flutter-native Wayland compositor and desktop shell"
HOMEPAGE="https://denialwm.org https://github.com/denialwm/denial"
SRC_URI="
	https://github.com/denialwm/denial/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	https://github.com/locez/locez-overlay-distfiles/releases/download/${CATEGORY}-${PN}-${PV}/${P}-deps.tar.xz
	amd64? ( https://github.com/denialwm/denial/releases/download/v${PV}/denial-${PV}-1-x86_64.pkg.tar.zst )
	arm64? ( https://github.com/denialwm/denial/releases/download/v${PV}/denial-${PV}-1-aarch64.pkg.tar.zst )
"
DENIAL_ROOT="${WORKDIR}/denial-${PV}"
DENIAL_AOT_ROOT="${WORKDIR}/usr"
S="${DENIAL_ROOT}/compositor"

LICENSE="GPL-3+ Apache-2.0 BSD CC-BY-SA-4.0 GPL-3 OFL-1.1"
# Dependent Rust crate licenses
LICENSE+="
	0BSD BSD-2 Boost-1.0 ISC MIT Unicode-3.0 Unicode-DFS-2016 ZLIB
"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
IUSE="test"
RESTRICT="strip !test? ( test )"

COMMON_DEPEND="
	dev-libs/glib:2
	dev-libs/libinput:=
	dev-libs/wayland
	media-libs/libglvnd
	media-libs/mesa
	media-libs/vulkan-loader
	sys-auth/polkit
	sys-auth/seatd:=
	virtual/libudev
	x11-libs/libxkbcommon
"
DEPEND="${COMMON_DEPEND}"
BDEPEND+="
	app-arch/zstd
	virtual/pkgconfig
"
RDEPEND="
	!gui-wm/denial-bin
	${COMMON_DEPEND}
	~dev-libs/denial-flutter-engine-bin-${PV}
	app-misc/ddcutil
	app-shells/bash
	gnome-extra/zenity
	gui-libs/xdg-desktop-portal-wlr
	media-libs/fontconfig
	media-libs/libpulse
	sys-apps/coreutils
	sys-apps/dbus
	sys-apps/xdg-desktop-portal
	sys-apps/xdg-desktop-portal-gtk
	sys-auth/rtkit
	sys-libs/pam
	x11-base/xwayland
	x11-misc/xkeyboard-config
"

QA_PREBUILT="
	usr/lib/denial-apps/polkit
	usr/lib/denial-apps/settings
	usr/lib/denial/flutter/lib/libapp.so
"
QA_PRESTRIPPED="${QA_PREBUILT}"
QA_FLAGS_IGNORED="
	usr/bin/denial-portal
	usr/bin/denialctl
	usr/bin/deniald
"

src_unpack() {
	unpack "${P}.tar.gz" "${P}-deps.tar.xz"
	cargo_gen_config
	if [[ -f "${ECARGO_HOME}/git-sources.toml" ]]; then
		cat "${ECARGO_HOME}/git-sources.toml" >> "${ECARGO_HOME}/config.toml" || die
	fi
	use amd64 && unpacker "${DISTDIR}/denial-${PV}-1-x86_64.pkg.tar.zst"
	use arm64 && unpacker "${DISTDIR}/denial-${PV}-1-aarch64.pkg.tar.zst"
}

src_configure() {
	local myfeatures=( flutter )
	cargo_src_configure
}

src_compile() {
	cargo_src_compile --bin deniald --bin denialctl
	cargo_src_compile -p denial-portal --bin denial-portal
}

src_test() {
	cargo_src_test --lib --bin deniald --bin denialctl
	cargo_src_test -p denial-portal
}

src_install() {
	dobin "$(cargo_target_dir)/deniald"
	dobin "$(cargo_target_dir)/denialctl"
	dobin "$(cargo_target_dir)/denial-portal"
	dobin "${DENIAL_ROOT}/packaging/arch/denial-session"

	exeinto /usr/lib/denial
	doexe "${DENIAL_ROOT}/packaging/denial-protect-session"

	systemd_dounit "${DENIAL_ROOT}/packaging/denial-protect@.service"
	systemd_douserunit \
		"${DENIAL_ROOT}/packaging/denial-session.target" \
		"${DENIAL_ROOT}/packaging/arch/denial-portal.service" \
		"${DENIAL_AOT_ROOT}/lib/systemd/user/denial-polkit-agent.service"

	exeinto /usr/lib/systemd/system-sleep
	doexe "${DENIAL_ROOT}/packaging/denial-suspend-mode"
	exeinto /usr/lib/elogind/system-sleep
	doexe "${DENIAL_ROOT}/packaging/denial-suspend-mode"

	exeinto /usr/lib/denial-apps
	doexe "${DENIAL_AOT_ROOT}/lib/denial-apps/polkit"
	doexe "${DENIAL_AOT_ROOT}/lib/denial-apps/settings"
	dosym -r /usr/lib/denial-apps/polkit /usr/bin/denial-polkit-agent
	dosym -r /usr/lib/denial-apps/settings /usr/bin/denial-settings

	exeinto /usr/lib/denial/flutter/lib
	doexe "${DENIAL_AOT_ROOT}/lib/denial/flutter/lib/libapp.so"

	insinto /usr/lib/denial/flutter
	doins "${DENIAL_AOT_ROOT}/lib/denial/flutter/.denial-ui-source.json"

	insinto /usr/lib/denial/flutter/data
	doins -r "${DENIAL_AOT_ROOT}/lib/denial/flutter/data/flutter_assets"

	domenu "${DENIAL_AOT_ROOT}/share/applications/"*.desktop
	doicon -s 512 "${DENIAL_AOT_ROOT}/share/icons/hicolor/512x512/apps/org.denialwm.Settings.png"

	insinto /usr/share/wayland-sessions
	doins "${DENIAL_ROOT}/packaging/arch/denial.desktop"

	insinto /usr/share/xdg-desktop-portal
	doins "${DENIAL_ROOT}/packaging/arch/denial-portals.conf"
	insinto /usr/share/xdg-desktop-portal/portals
	doins "${DENIAL_ROOT}/packaging/arch/denial.portal"
	insinto /usr/share/dbus-1/services
	doins "${DENIAL_ROOT}/packaging/arch/org.freedesktop.impl.portal.desktop.denial.service"

	insinto /usr/share/polkit-1/rules.d
	doins "${DENIAL_AOT_ROOT}/share/polkit-1/rules.d/"*.rules

	insinto /etc/geoclue/conf.d
	newins "${DENIAL_ROOT}/packaging/geoclue-denial.conf" 90-denial.conf
	insinto /etc/xdg/xdg-desktop-portal-wlr
	newins "${DENIAL_ROOT}/packaging/arch/xdg-desktop-portal-wlr-Denial" Denial
	insinto /etc/denial
	doins "${DENIAL_ROOT}/packaging/arch/outputs.conf" "${DENIAL_ROOT}/packaging/arch/session.conf"

	insinto /usr/share/denial/dictionaries
	doins "${DENIAL_AOT_ROOT}/share/denial/dictionaries/"*.words.gz
	insinto /usr/share/denial/settings
	doins "${DENIAL_AOT_ROOT}/share/denial/settings/SOURCE_LOCK.json"

	insinto /usr/share/denial
	echo "${PV}" > "${T}/version" || die
	doins "${T}/version"

	doman \
		"${DENIAL_ROOT}/docs/man/denial-portal.1" \
		"${DENIAL_ROOT}/docs/man/denial-session.1" \
		"${DENIAL_ROOT}/docs/man/denialctl.1" \
		"${DENIAL_ROOT}/docs/man/deniald.1"

	dodoc \
		"${DENIAL_ROOT}/README.md" \
		"${DENIAL_ROOT}/compositor/text-prediction/data/ATTRIBUTION.md" \
		"${DENIAL_ROOT}/packages/denial_flutter_sdk/assets/cursors/BIBATA_MODERN_ICE.md" \
		"${DENIAL_ROOT}/packages/denial_flutter_sdk/assets/cursors/bibata_modern_ice.sha256" \
		"${DENIAL_ROOT}/packages/denial_flutter_sdk/assets/fonts/README.md" \
		"${DENIAL_ROOT}/packages/denial_flutter_sdk/assets/fonts/JetBrainsMono.sha256" \
		"${DENIAL_ROOT}/packages/denial_flutter_sdk/assets/wallpapers/ATTRIBUTION.md"
}
