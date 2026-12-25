# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit unpacker

DESCRIPTION="Prebuilt Flutter Engine runtime for Denial"
HOMEPAGE="https://denialwm.org https://github.com/denialwm/denial"
SRC_URI="
	amd64? (
		https://github.com/denialwm/denial/releases/download/v${PV}/denial-flutter-engine-1.${PV}-1-x86_64.pkg.tar.zst
			-> ${P}-amd64.pkg.tar.zst
	)
	arm64? (
		https://github.com/denialwm/denial/releases/download/v${PV}/denial-flutter-engine-1.${PV}-1-aarch64.pkg.tar.zst
			-> ${P}-arm64.pkg.tar.zst
	)
"
S="${WORKDIR}"

LICENSE="BSD"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"

RDEPEND="media-libs/fontconfig"
BDEPEND="app-arch/zstd"

RESTRICT="strip"
QA_PREBUILT="usr/lib/denial/flutter/lib/libflutter_engine.so"
QA_PRESTRIPPED="${QA_PREBUILT}"

src_install() {
	exeinto /usr/lib/denial/flutter/lib
	doexe usr/lib/denial/flutter/lib/libflutter_engine.so

	insinto /usr/lib/denial/flutter/data
	doins usr/lib/denial/flutter/data/icudtl.dat

	insinto /usr/share/denial/flutter-engine
	doins -r usr/share/denial/flutter-engine/.

	dodoc usr/share/doc/denial-flutter-engine/BUILD_INFO.md
	dodoc usr/share/doc/denial-flutter-engine/copyright
}
