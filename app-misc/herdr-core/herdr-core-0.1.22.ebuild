# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

RUST_MIN_VER="1.95.0"
ZIG_SLOT="0.16"
ZIG_NEEDS_LLVM=1
ZIG_OPTIONAL=1

inherit cargo zig-utils

DESCRIPTION="Headless persistent terminal runtime for AI coding agents"
HOMEPAGE="https://herdr.dev/core https://github.com/herdrdev/herdr-core"
SRC_URI="
	https://github.com/herdrdev/${PN}/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	https://github.com/locez/locez-overlay-distfiles/releases/download/${CATEGORY}-${PN}-${PV}/${P}-deps.tar.xz
"

LICENSE="Apache-2.0"
# Dependent crates and vendored libghostty-vt licenses
LICENSE+=" Apache-2.0-with-LLVM-exceptions BSD MIT Unicode-3.0 Unlicense ZLIB"
SLOT="0"
KEYWORDS="~amd64 ~arm64"

RDEPEND="!app-misc/herdr-core-bin"
BDEPEND+="
	|| (
		dev-lang/zig-bin:${ZIG_SLOT}
		dev-lang/zig:${ZIG_SLOT}[llvm(+)]
	)
"

QA_FLAGS_IGNORED="usr/bin/herdr-core"

DOCS=(
	CHANGELOG.md
	README.md
)

pkg_setup() {
	rust_pkg_setup
	zig-utils_setup
}

_herdr_core_zig_env() {
	local wrapper="${T}/zig-wrapper"
	cat > "${wrapper}" <<-EOF || die
		#!/bin/sh
		if [ "\${1:-}" = "build" ]; then
			shift
			exec "${ZIG_EXE}" build --system "${WORKDIR}/zig_packages" "\$@"
		fi
		exec "${ZIG_EXE}" "\$@"
	EOF
	chmod +x "${wrapper}" || die

	export ZIG="${wrapper}"
	export ZIG_GLOBAL_CACHE_DIR="${T}/zig-global-cache"
	export ZIG_LOCAL_CACHE_DIR="${T}/zig-local-cache"
}

src_compile() {
	_herdr_core_zig_env
	cargo_src_compile -p herdr-core
}

src_test() {
	_herdr_core_zig_env
	local -x HC_TEST_SLOW_RUNNER=1
	cargo_src_test
}

src_install() {
	dobin "$(cargo_target_dir)/herdr-core"
	dosym herdr-core /usr/bin/hc
	einstalldocs
}
