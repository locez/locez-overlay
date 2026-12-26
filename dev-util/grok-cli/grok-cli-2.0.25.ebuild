# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit shell-completion toolchain-funcs

DESCRIPTION="Grok Build CLI (grok) - terminal-based AI coding agent by xAI"
HOMEPAGE="https://grok.com/product/download"
SRC_URI="
	amd64? ( https://x.ai/cli/unified/agent-host-${PV}-linux-x86_64.zst -> ${P}-amd64.zst )
	arm64? ( https://x.ai/cli/unified/agent-host-${PV}-linux-aarch64.zst -> ${P}-arm64.zst )
"
S="${WORKDIR}"

LICENSE="all-rights-reserved"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="bindist mirror strip"

BDEPEND="app-arch/zstd"

QA_PREBUILT="usr/bin/grok"

src_unpack() {
	# Portage populates ${DISTDIR}/${A} as a symlink, which zstd refuses as a
	# positional file argument; feed it via stdin instead.
	zstd -dc < "${DISTDIR}/${A}" > "${WORKDIR}/grok" || die
}

src_install() {
	dobin "${WORKDIR}/grok"

	if ! tc-is-cross-compiler; then
		"${ED}/usr/bin/grok" completions bash > "${T}/grok.bash" || die
		"${ED}/usr/bin/grok" completions fish > "${T}/grok.fish" || die
		"${ED}/usr/bin/grok" completions zsh > "${T}/_grok" || die
		newbashcomp "${T}/grok.bash" grok
		newfishcomp "${T}/grok.fish" grok.fish
		newzshcomp "${T}/_grok" _grok
	fi
}

pkg_postinst() {
	elog "Grok Build CLI is installed as /usr/bin/grok."
	elog "Updates are managed by Portage; do not run 'grok update' as root."
}
