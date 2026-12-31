# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit flag-o-matic linux-info optfeature toolchain-funcs

DESCRIPTION="Daemonless Linux rootfs and cross-architecture toolkit"
HOMEPAGE="https://kernel-seeds.org/projects/unroot/ https://github.com/danielrobbins/unroot"
SRC_URI="https://github.com/danielrobbins/${PN}/releases/download/${PV}/${P}.tar.xz"

LICENSE="GPL-3 MIT"
SLOT="0"
KEYWORDS="~amd64 ~arm64"
IUSE="test"
RESTRICT="!test? ( test )"

RDEPEND="
	app-arch/libarchive:=[acl,xattr]
	sys-apps/shadow:=
"
DEPEND="
	${RDEPEND}
	elibc_glibc? ( sys-libs/glibc[static-libs(+)] )
"

CONFIG_CHECK="
	~USER_NS
	~PID_NS
	~BINFMT_MISC
"
WARNING_USER_NS="CONFIG_USER_NS: required for unprivileged rich and single-ID rootfs modes"
WARNING_PID_NS="CONFIG_PID_NS: required for isolated process namespaces when entering a rootfs"
WARNING_BINFMT_MISC="CONFIG_BINFMT_MISC: required for cross-architecture foreign execution via QEMU"

pkg_setup() {
	if [[ ${MERGE_TYPE} != buildonly ]] && use kernel_linux; then
		linux-info_pkg_setup
	fi
}

src_prepare() {
	default

	# Portage enforces app-arch/libarchive:=[acl,xattr] directly; the upstream
	# runtime filesystem probe breaks on tmpfs/ZFS PORTAGE_TMPDIR, restricted
	# user namespaces, and cross-compilation.
	sed -i '/^\$(UTIL_BIN): | check-libarchive-metadata$/d' Makefile || die
}

src_configure() {
	append-cxxflags -std=c++17
}

src_compile() {
	emake \
		UNROOT_PARALLEL=1 \
		CC="$(tc-getCC)" \
		CXX="$(tc-getCXX)" \
		LTO=0 \
		STRIP_BINARY=0 \
		UNROOT_UTIL_LIBSUBID=1 \
		cli
}

src_test() {
	emake \
		UNROOT_PARALLEL=1 \
		CC="$(tc-getCC)" \
		CXX="$(tc-getCXX)" \
		LTO=0 \
		STRIP_BINARY=0 \
		UNROOT_UTIL_LIBSUBID=1 \
		test
}

src_install() {
	dobin bin/unroot bin/unroot-util
	doman docs/unroot.1
	dodoc README.md RELEASE_NOTES.md docs/unroot.md
}

pkg_postinst() {
	optfeature "cross-architecture foreign execution" "app-emulation/qemu[static-user]"

	if [[ -z ${REPLACING_VERSIONS} ]]; then
		elog "For unprivileged managed rich roots (the default mode), ensure your user"
		elog "has subordinate UID and GID ranges configured in /etc/subuid and /etc/subgid,"
		elog "for example: <user>:100000:65536"
	fi
}
