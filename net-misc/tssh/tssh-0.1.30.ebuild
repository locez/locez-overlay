# Copyright 2026-2027 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit go-module optfeature

MY_PN="trzsz-ssh"
MY_P="${MY_PN}-${PV}"

DESCRIPTION="OpenSSH-compatible SSH client with server selector, trzsz, and UDP roaming"
HOMEPAGE="https://github.com/trzsz/trzsz-ssh https://trzsz.github.io/tssh"
SRC_URI="
	https://github.com/trzsz/${MY_PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	https://github.com/locez/locez-overlay-distfiles/releases/download/${CATEGORY}-${PN}-${PV}/${P}-deps.tar.xz
"
S="${WORKDIR}/${MY_P}"

LICENSE="Apache-2.0 BSD BSD-2 ISC MIT MPL-2.0 Unlicense"
SLOT="0"
KEYWORDS="~amd64 ~arm64"

# Upstream requires Go 1.26.0 or newer.
BDEPEND=">=dev-lang/go-1.26.2:="

src_compile() {
	ego build -buildvcs=false -trimpath -o "${T}/${PN}" ./cmd/tssh
}

src_test() {
	ego test -p 1 ./...
}

src_install() {
	dobin "${T}/${PN}"
	dodoc README.md README.cn.md README.en.md
}

pkg_postinst() {
	optfeature "UDP roaming server support (--udp)" net-misc/tsshd
	optfeature "Zmodem (rz/sz) file transfer support (--zmodem)" net-dialup/lrzsz
	optfeature "tmux split-pane batch login support" app-misc/tmux
}
