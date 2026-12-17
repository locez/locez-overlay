# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

CRATES="
"

RUST_MIN_VER="1.95.0"
inherit cargo linux-info optfeature shell-completion

DESCRIPTION="rust-native coding agent & runtime"
HOMEPAGE="https://github.com/locez/merry"
SRC_URI="
	https://github.com/locez/merry/archive/refs/tags/v${PV}.tar.gz
		-> ${P}.tar.gz
	merry-cli-0.1.6-crates.tar.xz
	web? ( merry-webdeps-${PV}.tar.xz )
"

LICENSE="|| ( Apache-2.0 MIT )"
# Dependent crate licenses
LICENSE+="
	Apache-2.0 Apache-2.0-with-LLVM-exceptions BSD Boost-1.0
	CDLA-Permissive-2.0 ISC MIT MIT-0 MPL-2.0 Unicode-3.0
	Unicode-DFS-2016 WTFPL-2 ZLIB
"
SLOT="0"
KEYWORDS="~amd64"

IUSE="+system-sqlite web"

DEPEND="
	dev-libs/oniguruma
	system-sqlite? ( >=dev-db/sqlite-3.45.3 )
"
RDEPEND="
	${DEPEND}
	app-misc/ca-certificates
"
BDEPEND="
	dev-build/cmake
	virtual/pkgconfig
	web? ( >=net-libs/nodejs-22 )
"

# Merry's default Linux workspace sandbox needs Landlock (Landlock ABI V1,
# Linux 5.13+) plus a seccomp syscall filter.  These are runtime-only
# requirements (the build succeeds without them), so use the "~" soft form
# which warns instead of dying, and keeps installs working on kernels
# without /usr/src/linux sources or CONFIG_IKCONFIG_PROC.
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
	# rust.eclass normally exports pkg_setup = rust_pkg_setup().  Since we
	# override pkg_setup here, call it manually so Rust slot selection and
	# CARGO/RUSTC/PATH are still set up (respects RUST_MIN_VER).
	rust_pkg_setup

	if use kernel_linux; then
		# Runs linux-info_get_any_version() and check_extra_config()
		# against CONFIG_CHECK/WARNING_* declared above.
		linux-info_pkg_setup

		if kernel_is -lt 5 13; then
			ewarn "Merry's Landlock workspace sandbox requires Linux 5.13 or newer."
			ewarn "Process actions will fail closed at runtime unless launched with --sandbox off."
		fi

		# CONFIG_SECURITY_LANDLOCK=y alone is not sufficient: landlock must
		# also be active in the LSM ordering (CONFIG_LSM or the lsm= boot param).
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

src_prepare() {
	default

	if use web; then
		# SRC_URI's webdeps tarball is unpacked into ${WORKDIR}/node_modules
		# by cargo_src_unpack -> unpack.
		mv "${WORKDIR}/node_modules" "${S}/web/node_modules" || die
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
	if use web; then
		(
			cd "${S}/web" || die
			# Equivalent to package.json's "build" script, without npm.
			node scripts/generate-trajectory-contract.mjs || die
			./node_modules/.bin/tsc --project tsconfig.json || die
			cp dist/index.js dist/app.js || die
			cp index.html dist/index.html || die
			cp src/app.css dist/app.css || die
		) || die
	fi

	cargo_src_compile -p merry-cli --bin merry

	# Generate shell completions from the freshly built binary.
	local merry
	merry="$(cargo_target_dir)/merry"
	"${merry}" completions bash > "${T}/merry.bash" || die
	"${merry}" completions zsh > "${T}/_merry" || die
	"${merry}" completions fish > "${T}/merry.fish" || die
}

src_install() {
	cargo_src_install --path ./crates/merry-cli --bin merry

	newbashcomp "${T}/merry.bash" merry
	newzshcomp "${T}/_merry" _merry
	newfishcomp "${T}/merry.fish" merry.fish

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
