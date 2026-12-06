#!/usr/bin/env bash

set -euo pipefail

QQ_HOTUPDATE_VERSION="__CURRENT_VER__"

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
XDG_CACHE_HOME="${XDG_CACHE_HOME:-${HOME}/.cache}"
RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
XAUTHORITY="${XAUTHORITY:-${HOME}/.Xauthority}"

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

version_lt() {
	local a="${1//_/-}" b="${2//_/-}"
	[[ "${a}" != "${b}" ]] && [[ "$(printf '%s\n%s\n' "${a}" "${b}" | sort -V | head -n1)" == "${a}" ]]
}

# Resolve download directory (refuse to expose all of $HOME)
if [[ -z "${QQ_DOWNLOAD_DIR:-}" ]]; then
	if [[ -z "${XDG_DOWNLOAD_DIR:-}" ]] && command -v xdg-user-dir >/dev/null 2>&1; then
		XDG_DOWNLOAD_DIR="$(xdg-user-dir DOWNLOAD 2>/dev/null || true)"
	fi
	QQ_DOWNLOAD_DIR="${XDG_DOWNLOAD_DIR:-${HOME}/Downloads}"
fi
if [[ "${QQ_DOWNLOAD_DIR%/}" == "${HOME%/}" ]]; then
	QQ_DOWNLOAD_DIR="${HOME}/Downloads"
fi

# Link the packaged version into the hotupdate directory
HOTUPDATE_VERSION_DIR="${QQ_HOTUPDATE_DIR}/${QQ_HOTUPDATE_VERSION}"
install -d "${QQ_HOTUPDATE_DIR}"
if [[ ! -d "${HOTUPDATE_VERSION_DIR}" && ! -L "${HOTUPDATE_VERSION_DIR}" ]]; then
	ln -sfn "/opt/QQ/resources/app" "${HOTUPDATE_VERSION_DIR}"
fi

# Prune stale hotupdate archives and versions older than the packaged version
shopt -s nullglob
rm -f "${QQ_HOTUPDATE_DIR}"/*.zip
has_newer_hotupdate=0
for path in "${QQ_HOTUPDATE_DIR}"/*[-_]*; do
	[[ -d "${path}" || -L "${path}" ]] || continue
	this_version="$(basename "${path}")"
	if version_lt "${this_version}" "${QQ_HOTUPDATE_VERSION}"; then
		echo "Removing outdated QQ version: ${this_version}"
		rm -rf "${path}"
	elif version_lt "${QQ_HOTUPDATE_VERSION}" "${this_version}"; then
		has_newer_hotupdate=1
	fi
done

if (( ! has_newer_hotupdate )); then
	cp -f "/opt/QQ/workarounds/config.json" "${QQ_HOTUPDATE_DIR}/config.json"
fi

# Remove hotupdated bundled libssh2 when system-libssh2 unbundled it
if [[ ! -e /opt/QQ/resources/app/libssh2.so.1 ]]; then
	find "${QQ_HOTUPDATE_DIR}" -type f -name 'libssh2.so.1' -delete 2>/dev/null || true
fi

# Clean up stale crash dumps and logs
if [[ -f "${QQ_APP_DIR}/crash_files" ]]; then
	rm -f "${QQ_APP_DIR}/crash_files"
fi
rm -rf "${QQ_APP_DIR}"/crash_files/* "${QQ_APP_DIR}"/Crashpad/* "${QQ_APP_DIR}"/log/*
for nt_qq_userdata in "${QQ_APP_DIR}"/nt_qq_*/nt_data; do
	rm -rf "${nt_qq_userdata}"/log/* "${nt_qq_userdata}"/log-cache/*
done

declare -a user_bwrap_flags=()
read_flags_file "${XDG_CONFIG_HOME}/qq-bwrap-flags.conf" user_bwrap_flags

declare -a user_qq_flags=()
read_flags_file "${XDG_CONFIG_HOME}/qq-flags.conf" user_qq_flags

# Auto-enable Wayland IME when running pure Wayland or explicitly requesting Wayland
declare -a qq_extra_flags=()
want_wayland=0
has_wayland_ime=0
if [[ -n "${WAYLAND_DISPLAY:-}" && -z "${DISPLAY:-}" ]]; then
	want_wayland=1
fi
for flag in "${user_qq_flags[@]}" "$@"; do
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

declare -a bwrap_args=(
	--new-session
	--cap-drop ALL
	--unshare-user-try
	--unshare-ipc
	--unshare-pid
	--unshare-cgroup-try
	--ro-bind /usr /usr
	--ro-bind /opt/QQ /opt/QQ
)

# Handle both merged-usr symlinks and split-usr directories cleanly
for sysdir in /bin /sbin /lib /lib64; do
	if [[ -L "${sysdir}" ]]; then
		bwrap_args+=(--symlink "$(readlink "${sysdir}")" "${sysdir}")
	elif [[ -d "${sysdir}" ]]; then
		bwrap_args+=(--ro-bind "${sysdir}" "${sysdir}")
	fi
done

bwrap_args+=(
	--proc /proc
	--dev /dev
	--tmpfs /dev/shm --chmod 1777 /dev/shm
	--dev-bind-try /dev/dri /dev/dri
	--dev-bind-try /dev/snd /dev/snd
)

# Expose GPU (NVIDIA) and camera (V4L2) device nodes without exposing /dev/input or disks
for dev in /dev/nvidia* /dev/video* /dev/media*; do
	bwrap_args+=(--dev-bind "${dev}" "${dev}")
done

bwrap_args+=(
	--ro-bind /sys /sys
	--tmpfs /sys/devices/virtual
)
if [[ -d /sys/firmware ]]; then
	bwrap_args+=(--tmpfs /sys/firmware)
fi

bwrap_args+=(
	--ro-bind /etc/ld.so.cache /etc/ld.so.cache
	--ro-bind-try /etc/ld.so.conf /etc/ld.so.conf
	--ro-bind-try /etc/ld.so.conf.d /etc/ld.so.conf.d
	--ro-bind-try /etc/localtime /etc/localtime
	--ro-bind-try /etc/timezone /etc/timezone
	--ro-bind /etc/passwd /etc/passwd
	--ro-bind-try /etc/group /etc/group
	--ro-bind-try /etc/nsswitch.conf /etc/nsswitch.conf
	--ro-bind-try /etc/resolv.conf /etc/resolv.conf
	--ro-bind-try /etc/hosts /etc/hosts
	--ro-bind-try /etc/gai.conf /etc/gai.conf
	--ro-bind-try /etc/machine-id /etc/machine-id
	--ro-bind-try /var/lib/dbus/machine-id /var/lib/dbus/machine-id
	--ro-bind-try /etc/os-release /etc/os-release
	--ro-bind-try /etc/ssl /etc/ssl
	--ro-bind-try /etc/ca-certificates /etc/ca-certificates
	--ro-bind-try /etc/fonts /etc/fonts
	--ro-bind-try /etc/xdg /etc/xdg
	--ro-bind-try /etc/gtk-3.0 /etc/gtk-3.0
	--ro-bind-try /etc/alsa /etc/alsa
	--ro-bind-try /etc/asound.conf /etc/asound.conf
	--ro-bind-try /etc/pulse /etc/pulse
	--ro-bind-try /etc/pipewire /etc/pipewire
	--ro-bind-try /etc/vulkan /etc/vulkan
	--ro-bind-try /etc/egl /etc/egl
	--ro-bind-try /etc/glvnd /etc/glvnd
	--ro-bind-try /etc/drirc /etc/drirc
	--ro-bind-try /etc/drirc.d /etc/drirc.d
	--ro-bind-try /run/dbus/system_bus_socket /run/dbus/system_bus_socket
	--ro-bind-try /run/systemd/userdb /run/systemd/userdb
	--tmpfs /tmp
)

# Bind only the active X11 display socket if present
if [[ "${DISPLAY:-}" =~ ^:([0-9]+) ]]; then
	x11_sock="/tmp/.X11-unix/X${BASH_REMATCH[1]}"
	[[ -S "${x11_sock}" ]] && bwrap_args+=(--ro-bind "${x11_sock}" "${x11_sock}")
fi

# Isolate XDG_RUNTIME_DIR and expose only desktop sockets (never systemd/private, ssh-agent, gpg-agent)
bwrap_args+=(
	--tmpfs "${RUNTIME_DIR}" --chmod 0700 "${RUNTIME_DIR}"
	--ro-bind-try "${RUNTIME_DIR}/bus" "${RUNTIME_DIR}/bus"
	--ro-bind-try "${RUNTIME_DIR}/pipewire-0" "${RUNTIME_DIR}/pipewire-0"
	--ro-bind-try "${RUNTIME_DIR}/pulse" "${RUNTIME_DIR}/pulse"
	--ro-bind-try "${RUNTIME_DIR}/at-spi" "${RUNTIME_DIR}/at-spi"
	--bind-try "${RUNTIME_DIR}/doc" "${RUNTIME_DIR}/doc"
	--bind-try "${RUNTIME_DIR}/dconf" "${RUNTIME_DIR}/dconf"
)

if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
	wl_sock="${WAYLAND_DISPLAY}"
	[[ "${wl_sock}" != /* ]] && wl_sock="${RUNTIME_DIR}/${wl_sock}"
	bwrap_args+=(--ro-bind-try "${wl_sock}" "${wl_sock}")
fi

if [[ -n "${PIPEWIRE_REMOTE:-}" && "${PIPEWIRE_REMOTE}" != "pipewire-0" ]]; then
	pw_sock="${PIPEWIRE_REMOTE}"
	[[ "${pw_sock}" != /* ]] && pw_sock="${RUNTIME_DIR}/${pw_sock}"
	bwrap_args+=(--ro-bind-try "${pw_sock}" "${pw_sock}")
fi

if [[ "${DBUS_SESSION_BUS_ADDRESS:-}" =~ ^unix:path=([^,;]+) ]] && [[ -S "${BASH_REMATCH[1]}" ]]; then
	if [[ "${BASH_REMATCH[1]}" != "${RUNTIME_DIR}/bus" ]]; then
		bwrap_args+=(--ro-bind "${BASH_REMATCH[1]}" "${BASH_REMATCH[1]}")
	fi
fi

if [[ "${PULSE_SERVER:-}" =~ ^unix:(.+)$ ]] && [[ -S "${BASH_REMATCH[1]}" ]]; then
	bwrap_args+=(--ro-bind "${BASH_REMATCH[1]}" "${BASH_REMATCH[1]}")
fi

# Route xdg-open through flatpak-xdg-utils portal without failing if host lacks /usr/bin/xdg-open
if [[ -e /usr/bin/xdg-open ]]; then
	bwrap_args+=(--ro-bind /usr/lib/flatpak-xdg-utils/xdg-open /usr/bin/xdg-open)
fi

bwrap_args+=(
	--bind "${QQ_APP_DIR}" "${QQ_APP_DIR}"
	--bind-try "${QQ_DOWNLOAD_DIR}" "${QQ_DOWNLOAD_DIR}"
	--bind-try "${HOME}/.pki" "${HOME}/.pki"
	--ro-bind-try "${XAUTHORITY}" "${XAUTHORITY}"
	--ro-bind-try "${HOME}/.fonts" "${HOME}/.fonts"
	--ro-bind-try "${HOME}/.icons" "${HOME}/.icons"
	--ro-bind-try "${XDG_DATA_HOME}/fonts" "${XDG_DATA_HOME}/fonts"
	--ro-bind-try "${XDG_DATA_HOME}/icons" "${XDG_DATA_HOME}/icons"
	--ro-bind-try "${XDG_DATA_HOME}/themes" "${XDG_DATA_HOME}/themes"
	--ro-bind-try "${XDG_CONFIG_HOME}/gtk-3.0" "${XDG_CONFIG_HOME}/gtk-3.0"
	--ro-bind-try "${XDG_CONFIG_HOME}/gtk-4.0" "${XDG_CONFIG_HOME}/gtk-4.0"
	--ro-bind-try "${XDG_CONFIG_HOME}/dconf" "${XDG_CONFIG_HOME}/dconf"
	--ro-bind-try "${XDG_CONFIG_HOME}/fontconfig" "${XDG_CONFIG_HOME}/fontconfig"
	--ro-bind-try "${XDG_CONFIG_HOME}/pulse" "${XDG_CONFIG_HOME}/pulse"
	--ro-bind-try "${XDG_CACHE_HOME}/fontconfig" "${XDG_CACHE_HOME}/fontconfig"
	--setenv PATH "/usr/lib/flatpak-xdg-utils:${PATH}"
	--setenv GTK_USE_PORTAL 1
	--setenv IBUS_USE_PORTAL 1
)

shopt -u nullglob

exec bwrap "${bwrap_args[@]}" "${user_bwrap_flags[@]}" /opt/QQ/qq "${qq_extra_flags[@]}" "${user_qq_flags[@]}" "$@"
