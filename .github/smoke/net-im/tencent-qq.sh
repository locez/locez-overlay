#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"

test -x /usr/bin/qq
bash -n /usr/bin/qq
! grep -qE '__BASE_VER__|__CURRENT_VER__|__BUILD_VER__' /usr/bin/qq

if [[ -f /opt/QQ/workarounds/config.json ]]; then
	! grep -qE '__BASE_VER__|__CURRENT_VER__|__BUILD_VER__' /opt/QQ/workarounds/config.json
fi

bash "${SHARED_DIR}/check-elf.sh" \
	/opt/QQ/qq \
	/opt/QQ/chrome_crashpad_handler

for lib in \
	/opt/QQ/resources/app/wrapper.node \
	/opt/QQ/resources/app/libbugly.so \
	/opt/QQ/resources/app/avsdk/libAVSDKPlugin.so \
	/opt/QQ/resources/app/avsdk/broadcast-core.so \
	/opt/QQ/resources/app/avsdk/librtmp.so; do
	if [[ -f "${lib}" ]]; then
		missing="$(ldd "${lib}" 2>&1 | grep "=> not found" || true)"
		if [[ -n "${missing}" ]]; then
			echo "FAIL: unresolved shared libraries for ${lib}:" >&2
			echo "${missing}" >&2
			exit 1
		fi
	fi
done

test -f /usr/share/applications/qq.desktop
grep -q '^Exec=/usr/bin/qq %U$' /usr/share/applications/qq.desktop
grep -q '^Icon=qq$' /usr/share/applications/qq.desktop
grep -q '^Categories=.*InstantMessaging;' /usr/share/applications/qq.desktop
test -f /usr/share/icons/hicolor/512x512/apps/qq.png

test -z "$(find /opt/QQ -type f -perm /0022 -print -quit)"
