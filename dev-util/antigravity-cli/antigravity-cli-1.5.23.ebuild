# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

DESCRIPTION="Google Antigravity CLI (agy) - terminal-based AI coding agent"
HOMEPAGE="https://antigravity.google/product/antigravity-cli"

MY_BUILD_ID="4790387785728000"
MY_URI="https://storage.googleapis.com/antigravity-public/antigravity-cli/${PV}-${MY_BUILD_ID}"
SRC_URI="
	amd64? (
		elibc_glibc? ( ${MY_URI}/linux-x64/cli_linux_x64.tar.gz -> ${P}-amd64-glibc.tar.gz )
		elibc_musl? ( ${MY_URI}/linux-x64-musl/cli_linux_x64_musl.tar.gz -> ${P}-amd64-musl.tar.gz )
	)
	arm64? (
		elibc_glibc? ( ${MY_URI}/linux-arm/cli_linux_arm64.tar.gz -> ${P}-arm64-glibc.tar.gz )
		elibc_musl? ( ${MY_URI}/linux-arm-musl/cli_linux_arm64_musl.tar.gz -> ${P}-arm64-musl.tar.gz )
	)
"
S="${WORKDIR}"

LICENSE="all-rights-reserved"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="bindist mirror strip"

QA_PREBUILT="usr/bin/agy"

src_install() {
	newbin antigravity agy
}

pkg_postinst() {
	elog "Antigravity CLI is installed as /usr/bin/agy."
	elog "Updates are managed by Portage; do not run 'agy update' as root."
}
