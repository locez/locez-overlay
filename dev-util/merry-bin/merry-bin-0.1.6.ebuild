# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit linux-info optfeature shell-completion toolchain-funcs

DESCRIPTION="Rust-native coding agent and runtime (prebuilt binary)"
HOMEPAGE="https://github.com/locez/merry"
SRC_URI="
	amd64? (
		https://github.com/locez/merry/releases/download/v${PV}/merry-v${PV}-x86_64-unknown-linux-musl.tar.gz
			-> ${P}-amd64.tar.gz
	)
	arm64? (
		https://github.com/locez/merry/releases/download/v${PV}/merry-v${PV}-aarch64-unknown-linux-musl.tar.gz
			-> ${P}-arm64.tar.gz
	)
"
S="${WORKDIR}"

LICENSE="|| ( Apache-2.0 MIT )"
# Dependent crate licenses
LICENSE+="
	Apache-2.0 Apache-2.0-with-LLVM-exceptions BSD Boost-1.0
	CDLA-Permissive-2.0 ISC MIT MIT-0 MPL-2.0 Unicode-3.0
	Unicode-DFS-2016 WTFPL-2 ZLIB
"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
RESTRICT="strip"

RDEPEND="
	!dev-util/merry
	app-misc/ca-certificates
"

QA_PREBUILT="usr/bin/merry"

CONFIG_CHECK="
	~SECURITY_LANDLOCK
	~SECCOMP
	~SECCOMP_FILTER
"

WARNING_SECURITY_LANDLOCK="CONFIG_SECURITY_LANDLOCK: needed for Merry's default Landlock \
workspace sandbox; without it actions fail closed unless run with --sandbox off"
WARNING_SECCOMP="CONFIG_SECCOMP: needed for Merry's sandbox seccomp syscall filter"
WARNING_SECCOMP_FILTER="CONFIG_SECCOMP_FILTER: needed for Merry's sandbox seccomp syscall filter"

pkg_setup() {
	if use kernel_linux; then
		linux-info_pkg_setup

		if kernel_is -lt 5 13; then
			ewarn "Merry's Landlock workspace sandbox requires Linux 5.13 or newer."
			ewarn "Process actions will fail closed at runtime unless launched with --sandbox off."
		fi

		if linux_config_exists; then
			local lsm
			lsm=$(linux_chkconfig_string LSM)
			if [[ -n ${lsm} && ${lsm} != *landlock* ]]; then
				ewarn "CONFIG_LSM=\"${lsm}\" does not include landlock."
				ewarn "Add 'landlock' to CONFIG_LSM or boot with lsm=landlock,... to use the default sandbox."
			fi
		fi
	fi
}

src_install() {
	local arch_dir="merry-v${PV}-$(usex amd64 x86_64 aarch64)-unknown-linux-musl"
	dobin "${arch_dir}/merry"
	dodoc "${arch_dir}/README.md"

	if ! tc-is-cross-compiler; then
		"${ED}/usr/bin/merry" completions bash > "${T}/merry.bash" || die
		"${ED}/usr/bin/merry" completions zsh > "${T}/_merry" || die
		"${ED}/usr/bin/merry" completions fish > "${T}/merry.fish" || die
		newbashcomp "${T}/merry.bash" merry
		newzshcomp "${T}/_merry" _merry
		newfishcomp "${T}/merry.fish" merry.fish
	fi
}

pkg_postinst() {
	optfeature "parallel subagent worktree isolation" dev-vcs/git
	optfeature "faster content search (rg)" sys-apps/ripgrep
	optfeature "faster file lookup (fd)" sys-apps/fd
	optfeature "opening links and the web viewer in a system browser" x11-misc/xdg-utils
	optfeature "built-in headless browser tools (browser_tab/browser_network)" \
		www-client/google-chrome www-client/microsoft-edge
}
