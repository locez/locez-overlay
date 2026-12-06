# Copyright 2019-2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop optfeature unpacker xdg

BUILD="55173"

qq_src_uri() {
	printf "${1}? ( https://overlay.locez.com/"
	printf "https://qqdl.gtimg.cn/qqfile/QQNTV2/9.9.38/release/94678ac2/QQ_${PV/p/}_${2:-$1}_01.deb"
	printf " -> ${P}_${1}.deb )"
}

DESCRIPTION="Official Tencent QQ desktop client for Linux"
HOMEPAGE="https://im.qq.com/index/#/linux"
SRC_URI="
	$(qq_src_uri amd64)
	$(qq_src_uri arm64)
"
S="${WORKDIR}"

LICENSE="Tencent-QQ"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
IUSE="bwrap gnome system-fdk-aac +system-libssh2 system-openh264 +system-zlib"

RESTRICT="bindist mirror strip"

RDEPEND="
	app-accessibility/at-spi2-core:2
	app-crypt/libsecret
	dev-libs/expat
	dev-libs/glib:2
	dev-libs/gmp
	dev-libs/nettle
	dev-libs/nspr
	dev-libs/nss
	dev-libs/wayland
	media-libs/alsa-lib
	media-libs/libglvnd
	media-libs/libpulse
	media-libs/mesa
	net-libs/gnutls
	net-print/cups
	sys-apps/dbus
	sys-apps/util-linux
	sys-apps/xdg-desktop-portal
	virtual/krb5
	virtual/libudev
	x11-libs/cairo
	x11-libs/gtk+:3
	x11-libs/libX11
	x11-libs/libXScrnSaver
	x11-libs/libXcomposite
	x11-libs/libXdamage
	x11-libs/libXext
	x11-libs/libXfixes
	x11-libs/libXft
	x11-libs/libXrandr
	x11-libs/libXtst
	x11-libs/libnotify
	x11-libs/libxcb
	x11-libs/libxkbcommon
	x11-libs/pango
	bwrap? (
		sys-apps/bubblewrap
		x11-misc/flatpak-xdg-utils
		x11-misc/xdg-user-dirs
	)
	!bwrap? ( x11-misc/xdg-utils )
	gnome? ( dev-libs/gjs )
	system-fdk-aac? ( media-libs/fdk-aac )
	system-libssh2? ( net-libs/libssh2 )
	!system-libssh2? ( dev-libs/libgcrypt )
	system-openh264? ( media-libs/openh264 )
	system-zlib? ( virtual/zlib )
"

QA_PREBUILT="opt/QQ/*"

src_prepare() {
	default

	rm -rv usr/share/doc || die

	if use system-fdk-aac; then
		rm -v opt/QQ/resources/app/avsdk/libfdk-aac.so || die
	fi
	if use system-libssh2; then
		rm -v opt/QQ/resources/app/libssh2.so.1 opt/QQ/resources/app/avsdk/bugly/libssh2.so.1 || die
	fi
	if use system-openh264; then
		rm -v opt/QQ/resources/app/avsdk/libopenh264.so || die
	fi
	if use system-zlib; then
		rm -v opt/QQ/libz.so.1 || die
	fi

	chmod -R go-w opt/QQ || die

	sed -i \
		-e 's:^Exec=.*$:Exec=/usr/bin/qq %U:' \
		-e 's:^Icon=.*$:Icon=qq:' \
		-e 's:^Categories=.*$:Categories=Network;InstantMessaging;Chat;:' \
		usr/share/applications/qq.desktop || die
}

src_install() {
	dodir /opt
	cp -a --no-preserve=ownership opt/QQ "${ED}/opt/" || die

	insinto /usr/share/icons
	doins -r usr/share/icons/hicolor
	domenu usr/share/applications/qq.desktop

	if use bwrap; then
		newbin "${FILESDIR}/bwrap.sh" qq

		insinto /opt/QQ/workarounds
		doins "${FILESDIR}/config.json"

		local qq_ver="${PV%_*}-${BUILD}"
		sed -i \
			-e "s|__BASE_VER__|${qq_ver}|g" \
			-e "s|__CURRENT_VER__|${qq_ver}|g" \
			-e "s|__BUILD_VER__|${BUILD}|g" \
			"${ED}/opt/QQ/workarounds/config.json" \
			"${ED}/usr/bin/qq" || die
	else
		newbin "${FILESDIR}/qq.sh" qq
	fi
}

pkg_postinst() {
	xdg_pkg_postinst

	if use bwrap; then
		elog "Bubblewrap sandboxing is enabled for Tencent QQ."
		elog "QQ is isolated to ~/.config/QQ, your XDG Downloads directory, and XDG Desktop Portal file picks."
		elog "Customize QQ flags in ~/.config/qq-flags.conf and bwrap flags in ~/.config/qq-bwrap-flags.conf."
		elog "已启用 Bubblewrap 沙盒隔离：QQ 仅可访问 ~/.config/QQ、XDG 下载目录及通过 XDG Desktop Portal 选择的文件。"
		elog "可在 ~/.config/qq-flags.conf 设置 QQ 启动参数，在 ~/.config/qq-bwrap-flags.conf 设置额外 bwrap 参数。"
	else
		elog "Customize QQ launch flags in ~/.config/qq-flags.conf."
	fi

	optfeature "CJK font rendering" media-fonts/noto-cjk
}
