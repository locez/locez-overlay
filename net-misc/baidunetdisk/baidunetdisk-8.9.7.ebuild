# Copyright 2020-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop unpacker xdg

DESCRIPTION="Baidu Net Disk is a cloud storage client (Linux Version)"
HOMEPAGE="https://pan.baidu.com/"
SRC_URI="https://issuecdn.baidupcs.com/issue/netdisk/LinuxGuanjia/${PV}/${PN}_${PV}_amd64.deb"

S="${WORKDIR}"
LICENSE="BaiduNetDisk"
SLOT="0"
KEYWORDS="-* ~amd64"
RESTRICT="strip mirror bindist"

# Note: dev-cpp/gtkmm:2.4 is verified required by 8.9.7 binaries;
# re-check whether newer releases still link against it.
RDEPEND="
	app-accessibility/at-spi2-core:2
	app-crypt/p11-kit
	dev-cpp/atkmm:0
	dev-cpp/cairomm:0
	dev-cpp/glibmm:2
	dev-cpp/gtkmm:2.4
	dev-cpp/pangomm:1.4
	dev-libs/expat
	dev-libs/glib:2
	dev-libs/libsigc++:2
	dev-libs/nspr
	dev-libs/nss
	media-libs/alsa-lib
	media-libs/fontconfig
	media-libs/freetype
	media-libs/mesa
	net-print/cups
	sys-apps/dbus
	x11-libs/cairo
	x11-libs/gdk-pixbuf:2
	x11-libs/gtk+:2
	x11-libs/gtk+:3[cups,X,wayland]
	x11-libs/libX11
	x11-libs/libXScrnSaver
	x11-libs/libXcomposite
	x11-libs/libXdamage
	x11-libs/libXext
	x11-libs/libXfixes
	x11-libs/libXrandr
	x11-libs/libXtst
	x11-libs/libdrm
	x11-libs/libxcb
	x11-libs/libxkbcommon
	x11-libs/pango
"

QA_PREBUILT="*"

src_install() {
	insinto /opt
	doins -r opt/"${PN}"
	find "${ED}" -type d -name "node_gyp_bins" -exec rm -rf {} + 2>/dev/null || true
	find "${ED}" -type d -empty -delete 2>/dev/null || true

	fperms +x /opt/"${PN}"/"${PN}"
	fperms +x /opt/"${PN}"/baidunetdiskhost
	fperms +x /opt/"${PN}"/netdisk_service
	fperms +x /opt/"${PN}"/chrome-sandbox
	fperms +x /opt/"${PN}"/chrome_crashpad_handler

	dosym -r /opt/{"${PN}"/"${PN}",bin/"${PN}"}

	gzip -d usr/share/doc/"${PN}"/*.gz || die
	dodoc usr/share/doc/"${PN}"/*

	domenu usr/share/applications/"${PN}".desktop
	doicon -s scalable usr/share/icons/hicolor/scalable/apps/"${PN}".svg
}
