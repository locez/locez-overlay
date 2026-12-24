# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

RUST_MIN_VER="1.99.0"

inherit cargo optfeature shell-completion toolchain-funcs

DESCRIPTION="Fast, modern Gentoo Portage frontend in Rust compatible with native emerge"
HOMEPAGE="https://github.com/locez/mortis"

if [[ ${PV} == *9999* ]]; then
	inherit git-r3
	EGIT_REPO_URI="https://github.com/locez/mortis.git"
else
	SRC_URI="
		https://github.com/locez/${PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
		https://github.com/locez/locez-overlay-distfiles/releases/download/${CATEGORY}-${PN}-${PV}/${P}-deps.tar.xz
	"
	KEYWORDS="~amd64 ~arm64"
fi

LICENSE="|| ( Apache-2.0 MIT )"
# Dependent crate licenses
LICENSE+="
	Apache-2.0 BSD BSD-2 BZIP2 ISC MIT Unicode-3.0 ZLIB
"
SLOT="0"

RDEPEND="
	!app-portage/mortis-bin
	app-misc/ca-certificates
	sys-apps/portage
"

QA_FLAGS_IGNORED="usr/bin/mortis"

DOCS=(
	README.md
	docs/ARCHITECTURE.md
)

src_unpack() {
	if [[ ${PV} == *9999* ]]; then
		git-r3_src_unpack
		cargo_live_src_unpack
	else
		cargo_src_unpack
	fi
}

src_compile() {
	cargo_src_compile -p mortis --bin mortis

	if ! tc-is-cross-compiler; then
		local mortis
		mortis="$(cargo_target_dir)/mortis"
		"${mortis}" completions bash > "${T}/mortis.bash" || die
		"${mortis}" completions zsh > "${T}/_mortis" || die
		"${mortis}" completions fish > "${T}/mortis.fish" || die
	fi
}

src_test() {
	# Unexport outer Portage configuration variables from child processes while
	# keeping shell variables intact for eclass helpers (e.g. `usex debug`).
	# Otherwise mortis's probe tests inherit the host Portage config (including
	# host CHOST/ARCH on arm64 and ANSI color output) instead of their isolated
	# PORTAGE_OVERRIDE_EPREFIX fixtures.
	(
		local unexport_vars=(
			ABI ACCEPT_KEYWORDS ACCEPT_LICENSE ACCEPT_PROPERTIES ACCEPT_RESTRICT
			ARCH BINPKG_FORMAT BINPKG_GPG_VERIFY_GPG_HOME BROOT
			CBUILD CHOST CONFIG_PROTECT CONFIG_PROTECT_MASK DEFAULT_ABI
			DISTDIR ELIBC EMERGE_DEFAULT_OPTS EPREFIX EROOT ESYSROOT
			FEATURES GENTOO_MIRRORS KERNEL MULTILIB_ABIS PKGDIR
			PORTAGE_ACTUAL_DISTDIR PORTAGE_BINHOST PORTAGE_CONFIGROOT
			PORTAGE_REPOSITORIES PORTAGE_TMPDIR PORTDIR PORTDIR_OVERLAY
			ROOT SYSROOT USE USERLAND
		)
		export -n "${unexport_vars[@]}"
		# Portage's `havecolor` defaults to on and is only disabled once emerge
		# checks `sys.stdout.isatty()`: mortis's probe rebinds stdout to stderr,
		# so under a CI tty Portage colorizes atoms (`green("app-misc/nope")`)
		# and the probe's plain-text error assertions miss. NO_COLOR/NOCOLOR
		# merely stop Portage from turning color on, they never turn it off, so
		# force a dumb terminal to keep the fixture output byte-exact.
		export NOCOLOR=true NO_COLOR=1 TERM=dumb
		cargo_src_test --workspace
	) || die
}

src_install() {
	dobin "$(cargo_target_dir)/mortis"
	einstalldocs

	if ! tc-is-cross-compiler; then
		newbashcomp "${T}/mortis.bash" mortis
		newzshcomp "${T}/_mortis" _mortis
		newfishcomp "${T}/mortis.fish" mortis.fish
	fi
}

pkg_postinst() {
	optfeature "emerge.log build timing and history queries (qlop)" app-portage/portage-utils
}
