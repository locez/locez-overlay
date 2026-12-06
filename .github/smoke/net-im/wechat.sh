#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"

test -x /usr/bin/wechat
bash -n /usr/bin/wechat

bash "${SHARED_DIR}/check-elf.sh" \
	/opt/wechat/wechat \
	/opt/wechat/wxplayer \
	/opt/wechat/wxocr \
	/opt/wechat/wxutility \
	/opt/wechat/crashpad_handler \
	/opt/wechat/RadiumWMPF/runtime/WeChatAppEx

test -f /usr/share/applications/wechat.desktop
grep -q '^Exec=/usr/bin/wechat %U$' /usr/share/applications/wechat.desktop
grep -q '^Icon=wechat$' /usr/share/applications/wechat.desktop
grep -q '^StartupWMClass=wechat$' /usr/share/applications/wechat.desktop

for size in 16 32 48 64 128 256 512; do
	test -f "/usr/share/icons/hicolor/${size}x${size}/apps/wechat.png"
done

test -z "$(find /opt/wechat -type f -perm /0022 -print -quit)"
