# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop systemd xdg

DESCRIPTION="Local AI gateway and model manager pooling subscriptions across coding agents"
HOMEPAGE="https://usemagpie.ai https://github.com/yetone/magpie"
SRC_URI="
	gui? (
		amd64? ( https://github.com/yetone/magpie/releases/download/v${PV}/magpie-linux-amd64 -> ${P}-gui-amd64 )
		arm64? ( https://github.com/yetone/magpie/releases/download/v${PV}/magpie-linux-arm64 -> ${P}-gui-arm64 )
		https://raw.githubusercontent.com/yetone/magpie/v${PV}/site/public/img/icon-256.png -> ${P}-icon-256.png
	)
	!gui? (
		amd64? ( https://github.com/yetone/magpie/releases/download/v${PV}/magpie-cli-linux-amd64 -> ${P}-cli-amd64 )
		arm64? ( https://github.com/yetone/magpie/releases/download/v${PV}/magpie-cli-linux-arm64 -> ${P}-cli-arm64 )
	)
"
S="${WORKDIR}"

LICENSE="MIT"
# Statically linked Go dependencies and embedded third-party notices
LICENSE+=" Apache-2.0 BSD BSD-2 ISC MPL-2.0 Unicode-3.0"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
IUSE="gui"
REQUIRED_USE="elibc_musl? ( !gui )"
RESTRICT="strip"

# Runtime deps for the GUI binary match the NEEDED sonames of magpie-linux-amd64;
# the -gui build is a statically linked Go binary with no shared-library deps.
RDEPEND="
	gui? (
		dev-libs/glib:2
		dev-libs/wayland
		media-libs/fontconfig:1.0
		net-libs/libsoup:3.0
		net-libs/webkit-gtk:4.1
		x11-libs/gdk-pixbuf:2
		x11-libs/gtk+:3
		x11-libs/libX11
	)
"

QA_PREBUILT="usr/bin/magpie"

src_unpack() {
	:
}

src_install() {
	local flavor=$(usex gui gui cli)
	local arch=$(usex amd64 amd64 arm64)
	newbin "${DISTDIR}/${P}-${flavor}-${arch}" magpie

	systemd_newunit "${FILESDIR}/magpie-at.service" magpie@.service

	if use gui; then
		newicon -s 256 "${DISTDIR}/${P}-icon-256.png" magpie.png
		cat > "${T}/magpie.desktop" <<-EOF || die
			[Desktop Entry]
			Type=Application
			Name=magpie
			Comment=Every agent's model. One place.
			Exec=/usr/bin/magpie %u
			Icon=magpie
			StartupWMClass=magpie
			Categories=Development;Utility;
			MimeType=x-scheme-handler/magpie;
			Terminal=false
		EOF
		domenu "${T}/magpie.desktop"
	fi
}

pkg_postinst() {
	xdg_pkg_postinst
	elog "Magpie is installed as /usr/bin/magpie."
	if ! use gui; then
		elog "Built without USE=gui (headless CLI/TUI/Web UI build)."
		elog "Run 'magpie tui' or 'magpie web', or enable USE=gui for the desktop app."
	fi
	elog "To run Magpie headlessly on boot via systemd:"
	elog "  systemctl enable --now magpie@<user>.service"
	elog "Optional overrides (MAGPIE_SERVE_ARGS, MAGPIE_WEB_KEY, MAGPIE_ADDR) can be"
	elog "placed in /etc/magpie/env or /etc/magpie/<user>.env."
	elog "Alternatively, run 'magpie daemon install --web' for a per-user service."
}
