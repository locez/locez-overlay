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
IUSE="test"
RESTRICT="!test? ( test )"

RDEPEND="
	!app-portage/mortis-bin
	app-misc/ca-certificates
	sys-apps/portage
"
BDEPEND="
	test? ( dev-vcs/git )
"

QA_FLAGS_IGNORED="usr/bin/mortis"

DOCS=(
	README.md
	docs/ARCHITECTURE.md
	docs/BENCHMARKS.md
	docs/COMPATIBILITY.md
	docs/HOOKS.md
)

src_unpack() {
	if [[ ${PV} == *9999* ]]; then
		git-r3_src_unpack
		cargo_live_src_unpack
	else
		cargo_src_unpack
	fi
}

src_configure() {
	# Work around rust-lang/rust#165741 (LLVM 23.1 SelectionDAG::Combine SIGILL
	# on AVX-512 when compiling RustCrypto elliptic-curve crates; fixed in 1.100.0).
	if use amd64 && [[ -n ${RUST_SLOT} ]] && ver_test "${RUST_SLOT}" -lt 1.100.0 &&
		[[ ${RUSTFLAGS:-} =~ (native|znver[45]|x86-64-v4|avx512) ]]
	then
		einfo "Workaround rust-lang/rust#165741 (rustc ${RUST_SLOT}): appending -C target-feature=-avx512f to RUSTFLAGS"
		export RUSTFLAGS+=" -C target-feature=-avx512f"
	fi

	cargo_src_configure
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
	# startup_tests.rs calls SolverEngine::new(cfg).load_data() without
	# .with_host_env(false), so an exported host PORTAGE_REPOSITORIES pulls
	# in ::gentoo's app-text/delta and makes bare "delta" ambiguous.
	(
		local unexport_vars=( PORTAGE_REPOSITORIES )
		export -n "${unexport_vars[@]}"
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
	optfeature "native git repository syncing (mortis sync)" dev-vcs/git
	optfeature "native rsync repository syncing (mortis sync)" net-misc/rsync
}
