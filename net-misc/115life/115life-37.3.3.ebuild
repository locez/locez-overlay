# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop optfeature unpacker xdg

DESCRIPTION="115 Life cloud storage desktop client"
HOMEPAGE="https://115.com/"
SRC_URI="https://down.115.com/client/115pc/lin/115Life_${PV}.deb"
S="${WORKDIR}"

LICENSE="all-rights-reserved"
SLOT="0"
KEYWORDS="-* ~amd64"
RESTRICT="bindist mirror strip"

RDEPEND="
	app-crypt/libsecret
	dev-libs/glib:2
	dev-libs/openssl:0
	dev-util/desktop-file-utils
	media-libs/fontconfig
	media-libs/libglvnd
	media-libs/libva
	net-libs/libsoup:3.0
	net-libs/webkit-gtk:4.1
	sys-apps/dbus
	virtual/zlib
	x11-libs/gtk+:3
	x11-libs/libICE
	x11-libs/libSM
	x11-libs/libX11
	x11-libs/libXcursor
	x11-libs/libXext
	x11-libs/libXfixes
	x11-libs/libXi
	x11-libs/libXrandr
	x11-libs/libnotify
	x11-misc/xdg-utils
"

QA_PREBUILT="*"

src_install() {
	insinto /opt
	doins -r opt/115life

	fperms +x /opt/115life/Life115
	fperms +x /opt/115life/createdump

	dosym -r /opt/115life/Life115 /usr/bin/115life

	domenu usr/share/applications/life115.desktop

	local size
	for size in 16 24 32 48 64 128 256 512; do
		doicon -s "${size}" "usr/share/icons/hicolor/${size}x${size}/apps/life115.png"
	done

	gzip -d usr/share/doc/115life/changelog.gz || die
	dodoc usr/share/doc/115life/changelog
}

pkg_postinst() {
	xdg_pkg_postinst
	optfeature "Chinese font rendering" media-fonts/noto-cjk media-fonts/wqy-microhei
}
