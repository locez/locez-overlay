# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

DESCRIPTION="Headless persistent terminal runtime for AI coding agents (prebuilt binary)"
HOMEPAGE="https://herdr.dev/core https://github.com/herdrdev/herdr-core"
SRC_URI="
	amd64? ( https://releases.herdr.dev/core/${PV}/herdr-core-linux-x86_64.tar.gz -> ${P}-amd64.tar.gz )
	arm64? ( https://releases.herdr.dev/core/${PV}/herdr-core-linux-aarch64.tar.gz -> ${P}-arm64.tar.gz )
"
S="${WORKDIR}"

LICENSE="Apache-2.0"
# Dependent crates, vendored libghostty-vt, and statically linked musl licenses
LICENSE+=" Apache-2.0-with-LLVM-exceptions BSD MIT Unicode-3.0 Unlicense"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="strip"

RDEPEND="!app-misc/herdr-core"

QA_PREBUILT="usr/bin/herdr-core"

src_install() {
	dobin herdr-core
	dosym herdr-core /usr/bin/hc
}
