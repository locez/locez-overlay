# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit optfeature shell-completion

DESCRIPTION="Fast, modern Gentoo Portage frontend in Rust (prebuilt binary)"
HOMEPAGE="https://github.com/locez/mortis"
SRC_URI="
	amd64? (
		https://github.com/locez/mortis/releases/download/v${PV}/mortis-v${PV}-x86_64-unknown-linux-musl.tar.gz
			-> ${P}-amd64.tar.gz
	)
	arm64? (
		https://github.com/locez/mortis/releases/download/v${PV}/mortis-v${PV}-aarch64-unknown-linux-musl.tar.gz
			-> ${P}-arm64.tar.gz
	)
"
S="${WORKDIR}"

LICENSE="|| ( Apache-2.0 MIT )"
# Dependent crate licenses
LICENSE+="
	Apache-2.0 BSD BSD-2 BZIP2 ISC MIT Unicode-3.0 ZLIB
"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="strip"

RDEPEND="
	!app-portage/mortis
	app-misc/ca-certificates
	sys-apps/portage
"

QA_PREBUILT="usr/bin/mortis"

src_install() {
	local arch_dir="mortis-v${PV}-$(usex amd64 x86_64 aarch64)-unknown-linux-musl"
	dobin "${arch_dir}/mortis"
	dodoc "${arch_dir}/README.md"

	newbashcomp "${arch_dir}/completions/mortis.bash" mortis
	newzshcomp "${arch_dir}/completions/mortis.zsh" _mortis
	newfishcomp "${arch_dir}/completions/mortis.fish" mortis.fish
}

pkg_postinst() {
	optfeature "emerge.log build timing and history queries (qlop)" app-portage/portage-utils
	optfeature "native git repository syncing (mortis sync)" dev-vcs/git
	optfeature "native rsync repository syncing (mortis sync)" net-misc/rsync
}
