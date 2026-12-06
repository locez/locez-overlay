#!/usr/bin/env bash

set -euo pipefail

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
QQ_APP_DIR="${XDG_CONFIG_HOME}/QQ"
QQ_HOTUPDATE_DIR="${QQ_APP_DIR}/versions"

read_flags_file() {
	local file="$1"
	local -n out_arr="$2"
	[[ -f "${file}" ]] || return 0
	mapfile -d '' -t out_arr < <(
		sed -e 's/\r$//' -e '/^[[:space:]]*#/d' "${file}" | xargs -r printf '%s\0'
	)
}

# Remove hotupdated bundled libssh2 when system-libssh2 unbundled it
if [[ ! -e /opt/QQ/resources/app/libssh2.so.1 && -d "${QQ_HOTUPDATE_DIR}" ]]; then
	find "${QQ_HOTUPDATE_DIR}" -type f -name 'libssh2.so.1' -delete 2>/dev/null || true
fi

# Clean up stale crash dumps and logs
if [[ -f "${QQ_APP_DIR}/crash_files" ]]; then
	rm -f "${QQ_APP_DIR}/crash_files"
fi
shopt -s nullglob
rm -rf "${QQ_APP_DIR}"/crash_files/* "${QQ_APP_DIR}"/Crashpad/* "${QQ_APP_DIR}"/log/*
for nt_qq_userdata in "${QQ_APP_DIR}"/nt_qq_*/nt_data; do
	rm -rf "${nt_qq_userdata}"/log/* "${nt_qq_userdata}"/log-cache/*
done
shopt -u nullglob

declare -a qq_user_flags=()
read_flags_file "${XDG_CONFIG_HOME}/qq-flags.conf" qq_user_flags

# Auto-enable Wayland IME when running pure Wayland or explicitly requesting Wayland
declare -a qq_extra_flags=()
want_wayland=0
has_wayland_ime=0
if [[ -n "${WAYLAND_DISPLAY:-}" && -z "${DISPLAY:-}" ]]; then
	want_wayland=1
fi
for flag in "${qq_user_flags[@]}" "$@"; do
	case "${flag}" in
		--ozone-platform=wayland|--ozone-platform-hint=wayland|--ozone-platform-hint=auto)
			[[ -n "${WAYLAND_DISPLAY:-}" ]] && want_wayland=1
			;;
		--enable-wayland-ime|--wayland-text-input-version=*)
			has_wayland_ime=1
			;;
	esac
done
if (( want_wayland && ! has_wayland_ime )); then
	qq_extra_flags+=(--enable-wayland-ime --wayland-text-input-version=3)
fi

exec /opt/QQ/qq "${qq_extra_flags[@]}" "${qq_user_flags[@]}" "$@"
