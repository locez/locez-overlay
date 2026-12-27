# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

RUST_MIN_VER="1.95.0"

inherit cargo linux-info optfeature shell-completion toolchain-funcs

DESCRIPTION="Rust-native coding agent and runtime (CLI and interactive TUI)"
HOMEPAGE="https://github.com/locez/merry"
SRC_URI="
	https://github.com/locez/${PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	https://github.com/locez/locez-overlay-distfiles/releases/download/${CATEGORY}-${PN}-${PV}/${P}-deps.tar.xz
"

LICENSE="|| ( Apache-2.0 MIT )"
# Dependent crate licenses
LICENSE+="
	Apache-2.0 Apache-2.0-with-LLVM-exceptions BSD Boost-1.0
	CDLA-Permissive-2.0 ISC MIT MIT-0 MPL-2.0 Unicode-3.0
	Unicode-DFS-2016 WTFPL-2 ZLIB
"
SLOT="0"
KEYWORDS="~amd64 ~arm64"
IUSE="+system-sqlite +web"

DEPEND="
	dev-libs/oniguruma:=
	system-sqlite? ( >=dev-db/sqlite-3.45.3:3= )
"
RDEPEND="
	${DEPEND}
	!dev-util/merry-bin
	app-misc/ca-certificates
"
BDEPEND+="
	dev-build/cmake
	virtual/pkgconfig
"

QA_FLAGS_IGNORED="usr/bin/merry"

DOCS=(
	README.md
	README.zh-CN.md
	SANDBOX.md
)

# Merry's default Linux workspace sandbox needs Landlock (Landlock ABI V1,
# Linux 5.13+) plus a seccomp syscall filter. These are runtime-only
# requirements (the build succeeds without them), so use the "~" soft form.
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
	rust_pkg_setup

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

src_configure() {
	export RUSTONIG_SYSTEM_LIBONIG=1

	local myfeatures=(
		pdf
		syntax-highlight
		sandbox
		bash-ast
		chatgpt-siwc
	)
	use system-sqlite || myfeatures+=( bundled-sqlite )
	use web && myfeatures+=( web )

	cargo_src_configure --no-default-features
}

src_compile() {
	cargo_src_compile -p merry-cli --bin merry

	if ! tc-is-cross-compiler; then
		local merry="$(cargo_target_dir)/merry"
		"${merry}" completions bash > "${T}/merry.bash" || die
		"${merry}" completions zsh > "${T}/_merry" || die
		"${merry}" completions fish > "${T}/merry.fish" || die
	fi
}

src_test() {
	cargo_src_test -p merry-cli
}

src_install() {
	dobin "$(cargo_target_dir)/merry"
	einstalldocs

	if ! tc-is-cross-compiler; then
		newbashcomp "${T}/merry.bash" merry
		newzshcomp "${T}/_merry" _merry
		newfishcomp "${T}/merry.fish" merry.fish
	fi

	insinto /usr/share/merry
	doins examples/config.toml
}

pkg_postinst() {
	elog "Reference configuration is installed at:"
	elog "  ${EPREFIX}/usr/share/${PN}/config.toml"
	elog "Copy it to \${XDG_CONFIG_HOME:-~/.config}/merry/config.toml to customize."

	optfeature "parallel subagent worktree isolation" dev-vcs/git
	optfeature "faster content search (rg)" sys-apps/ripgrep
	optfeature "faster file lookup (fd)" sys-apps/fd
	optfeature "opening links and the web viewer in a system browser" x11-misc/xdg-utils
	optfeature "built-in headless browser tools (browser_tab/browser_network)" \
		www-client/google-chrome www-client/microsoft-edge
}
