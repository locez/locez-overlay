# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

DESCRIPTION="Google Antigravity CLI (agy) - terminal-based AI coding agent"
HOMEPAGE="https://antigravity.google/product/antigravity-cli"

MY_BUILD_ID="5702762789470208"
MY_URI="https://storage.googleapis.com/antigravity-public/antigravity-cli/${PV}-${MY_BUILD_ID}"
# Upstream dropped the musl build line in 1.6.2: the linux_amd64_musl / linux_arm64_musl
# auto-updater manifests and their cli_linux_*_musl.tar.gz blobs no longer exist upstream.
SRC_URI="
	elibc_glibc? (
		amd64? ( ${MY_URI}/linux-x64/cli_linux_x64.tar.gz -> ${P}-amd64-glibc.tar.gz )
		arm64? ( ${MY_URI}/linux-arm/cli_linux_arm64.tar.gz -> ${P}-arm64-glibc.tar.gz )
	)
"
S="${WORKDIR}"

LICENSE="all-rights-reserved"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="bindist mirror strip"

QA_PREBUILT="usr/bin/agy"

pkg_pretend() {
	use elibc_glibc || die "Antigravity CLI ships glibc-only binaries since 1.6.2; musl is unsupported upstream."
}

src_install() {
	newbin antigravity agy
}

pkg_postinst() {
	elog "Antigravity CLI is installed as /usr/bin/agy."
	elog "Updates are managed by Portage; do not run 'agy update' as root."
}
