# Copyright 2026 Gentoo Authors
# Distributed under the terms of the GNU General Public License v2

EAPI=8

inherit desktop optfeature unpacker xdg

DESCRIPTION="Official WeChat (Weixin) desktop client for Linux"
HOMEPAGE="https://linux.weixin.qq.com/"
SRC_URI="
	amd64? ( https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.deb -> ${P}_x86_64.deb )
	arm64? ( https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_arm64.deb -> ${P}_arm64.deb )
"
S="${WORKDIR}"

LICENSE="Tencent-Weixin"
SLOT="0"
KEYWORDS="-* ~amd64 ~arm64"
IUSE="bwrap jack"

RESTRICT="bindist mirror strip"

RDEPEND="
	app-accessibility/at-spi2-core:2
	dev-libs/expat
	dev-libs/glib:2
	dev-libs/nspr
	dev-libs/nss
	dev-libs/wayland
	media-libs/alsa-lib
	media-libs/fontconfig
	media-libs/libglvnd
	media-libs/libpulse
	media-libs/mesa
	net-print/cups
	sys-apps/dbus
	sys-apps/xdg-desktop-portal
	virtual/krb5
	virtual/libudev
	virtual/zlib
	x11-libs/cairo
	x11-libs/libICE
	x11-libs/libSM
	x11-libs/libX11
	x11-libs/libXcomposite
	x11-libs/libXcursor
	x11-libs/libXdamage
	x11-libs/libXext
	x11-libs/libXfixes
	x11-libs/libXrandr
	x11-libs/libxcb
	x11-libs/libxkbcommon[X]
	x11-libs/pango
	x11-libs/xcb-util-keysyms
	bwrap? (
		sys-apps/bubblewrap
		x11-misc/flatpak-xdg-utils
		x11-misc/xdg-user-dirs
	)
	!bwrap? ( x11-misc/xdg-utils )
	jack? ( virtual/jack )
"

QA_PREBUILT="opt/wechat/*"

src_prepare() {
	default

	if ! use jack; then
		rm -v opt/wechat/vlc_plugins/audio_output/libjack_plugin.so || die
	fi

	chmod -R go-w opt/wechat || die

	sed \
		-e 's|^Name=wechat$|Name=WeChat|' \
		-e 's|^Icon=.*|Icon=wechat|' \
		-e 's|^Categories=.*|Categories=Network;InstantMessaging;Chat;|' \
		-e 's|^Exec=.*|Exec=/usr/bin/wechat %U|' \
		usr/share/applications/wechat.desktop > wechat.desktop || die

	if ! grep -q '^StartupWMClass=' wechat.desktop; then
		echo 'StartupWMClass=wechat' >> wechat.desktop || die
	fi
}

src_install() {
	dodir /opt/wechat
	cp -a --no-preserve=ownership opt/wechat/. "${ED}/opt/wechat/" || die

	if use bwrap; then
		newbin "${FILESDIR}/bwrap.sh" wechat
	else
		newbin "${FILESDIR}/wechat.sh" wechat
	fi

	domenu wechat.desktop
	if [[ -f usr/share/applications/com.tencent.wechatappex.desktop ]]; then
		domenu usr/share/applications/com.tencent.wechatappex.desktop
	fi

	insinto /usr/share/icons
	doins -r usr/share/icons/hicolor
}

pkg_postinst() {
	xdg_pkg_postinst

	if use bwrap; then
		elog "Bubblewrap sandboxing is enabled for WeChat."
		elog "WeChat is isolated to ~/.config/wechat, your XDG Downloads directory, and XDG Desktop Portal file picks."
		elog "Customize WeChat flags in ~/.config/wechat-flags.conf and bwrap flags in ~/.config/wechat-bwrap-flags.conf."
		elog "已启用 Bubblewrap 沙盒隔离：微信仅可访问 ~/.config/wechat、XDG 下载目录及通过 XDG Desktop Portal 选择的文件。"
		elog "可在 ~/.config/wechat-flags.conf 设置微信启动参数，在 ~/.config/wechat-bwrap-flags.conf 设置额外 bwrap 参数。"
	else
		elog "Customize WeChat launch flags in ~/.config/wechat-flags.conf."
	fi

	optfeature "CJK font rendering" media-fonts/noto-cjk
}
