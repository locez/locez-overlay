#!/usr/bin/env bash

set -euo pipefail

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"

read_flags_file() {
	local file="$1"
	local -n out_arr="$2"
	[[ -f "${file}" ]] || return 0
	mapfile -d '' -t out_arr < <(
		sed -e 's/\r$//' -e '/^[[:space:]]*#/d' "${file}" | xargs -r printf '%s\0'
	)
}

migrate_wechat_data() {
	local src="$1" dst="$2"
	local moved=0
	for item in .xwechat xwechat_files; do
		if [[ -e "${src}/${item}" && ! -e "${dst}/${item}" ]]; then
			mv -v "${src}/${item}" "${dst}/${item}"
			moved=1
		fi
	done
	return $(( moved ? 0 : 1 ))
}

if [[ ! -e "${HOME}/.xwechat" && ! -e "${HOME}/xwechat_files" ]]; then
	if migrate_wechat_data "${XDG_DATA_HOME}/wechat/home" "${HOME}"; then
		echo "Migrated WeChat data from ${XDG_DATA_HOME}/wechat/home to ${HOME}"
	elif migrate_wechat_data "${XDG_CONFIG_HOME}/wechat" "${HOME}"; then
		echo "Migrated WeChat data from ${XDG_CONFIG_HOME}/wechat to ${HOME}"
	fi
fi

export QT_AUTO_SCREEN_SCALE_FACTOR=1
export GTK_USE_PORTAL=1

if [[ -z "${QT_QPA_PLATFORM:-}" ]]; then
	if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
		export QT_QPA_PLATFORM="wayland;xcb"
	else
		export QT_QPA_PLATFORM="xcb"
	fi
fi

declare -a user_wechat_flags=()
read_flags_file "${XDG_CONFIG_HOME}/wechat-flags.conf" user_wechat_flags

exec /opt/wechat/wechat "${user_wechat_flags[@]}" "$@"
