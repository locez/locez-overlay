#!/usr/bin/env bash

set -euo pipefail

RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
XAUTHORITY="${XAUTHORITY:-${HOME}/.Xauthority}"
export XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-${HOME}/.config}"
export XDG_DATA_HOME="${XDG_DATA_HOME:-${HOME}/.local/share}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-${HOME}/.cache}"

WECHAT_SANDBOX_HOME="${XDG_CONFIG_HOME}/wechat"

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

# Resolve download directory (refuse to expose all of $HOME)
if [[ -z "${XDG_DOWNLOAD_DIR:-}" ]] && command -v xdg-user-dir >/dev/null 2>&1; then
	XDG_DOWNLOAD_DIR="$(xdg-user-dir DOWNLOAD 2>/dev/null || true)"
fi
export XDG_DOWNLOAD_DIR="${XDG_DOWNLOAD_DIR:-${HOME}/Downloads}"
if [[ "${XDG_DOWNLOAD_DIR%/}" == "${HOME%/}" ]]; then
	export XDG_DOWNLOAD_DIR="${HOME}/Downloads"
fi

install -d "${WECHAT_SANDBOX_HOME}"

if [[ ! -e "${WECHAT_SANDBOX_HOME}/.xwechat" && ! -e "${WECHAT_SANDBOX_HOME}/xwechat_files" ]]; then
	if migrate_wechat_data "${XDG_DATA_HOME}/wechat/home" "${WECHAT_SANDBOX_HOME}"; then
		echo "Migrated WeChat data from ${XDG_DATA_HOME}/wechat/home to ${WECHAT_SANDBOX_HOME}"
	elif migrate_wechat_data "${HOME}" "${WECHAT_SANDBOX_HOME}"; then
		echo "Migrated WeChat data from ${HOME} to ${WECHAT_SANDBOX_HOME}"
	fi
fi

if [[ -z "${QT_QPA_PLATFORM:-}" ]]; then
	if [[ -n "${WAYLAND_DISPLAY:-}" ]]; then
		export QT_QPA_PLATFORM="wayland;xcb"
	else
		export QT_QPA_PLATFORM="xcb"
	fi
fi

declare -a user_bwrap_flags=()
read_flags_file "${XDG_CONFIG_HOME}/wechat-bwrap-flags.conf" user_bwrap_flags

declare -a user_wechat_flags=()
read_flags_file "${XDG_CONFIG_HOME}/wechat-flags.conf" user_wechat_flags

shopt -s nullglob

declare -a bwrap_args=(
	--new-session
	--cap-drop ALL
	--unshare-user-try
	--unshare-pid
	--unshare-cgroup-try
	--ro-bind /usr /usr
	--ro-bind /opt/wechat /opt/wechat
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
	--bind "${WECHAT_SANDBOX_HOME}" "${WECHAT_SANDBOX_HOME}"
	--bind-try "${HOME}/.pki" "${WECHAT_SANDBOX_HOME}/.pki"
	--bind-try "${XDG_DOWNLOAD_DIR}" "${XDG_DOWNLOAD_DIR}"
	--ro-bind-try "${XAUTHORITY}" "${XAUTHORITY}"
	--ro-bind-try "${HOME}/.fonts" "${WECHAT_SANDBOX_HOME}/.fonts"
	--ro-bind-try "${HOME}/.icons" "${WECHAT_SANDBOX_HOME}/.icons"
	--ro-bind-try "${XDG_CONFIG_HOME}/dconf" "${XDG_CONFIG_HOME}/dconf"
	--ro-bind-try "${XDG_CONFIG_HOME}/fontconfig" "${XDG_CONFIG_HOME}/fontconfig"
	--ro-bind-try "${XDG_CONFIG_HOME}/gtk-3.0" "${XDG_CONFIG_HOME}/gtk-3.0"
	--ro-bind-try "${XDG_CONFIG_HOME}/pulse" "${XDG_CONFIG_HOME}/pulse"
	--ro-bind-try "${XDG_CONFIG_HOME}/fcitx5/conf/classicui.conf" "${XDG_CONFIG_HOME}/fcitx5/conf/classicui.conf"
	--ro-bind-try "${XDG_DATA_HOME}/icons" "${XDG_DATA_HOME}/icons"
	--ro-bind-try "${XDG_DATA_HOME}/fonts" "${XDG_DATA_HOME}/fonts"
	--ro-bind-try "${XDG_CACHE_HOME}/fontconfig" "${XDG_CACHE_HOME}/fontconfig"
	--setenv HOME "${WECHAT_SANDBOX_HOME}"
	--setenv PATH "/usr/lib/flatpak-xdg-utils:${PATH}"
	--setenv QT_AUTO_SCREEN_SCALE_FACTOR 1
	--setenv QT_QPA_PLATFORMTHEME xdgdesktopportal
	--setenv GTK_USE_PORTAL 1
	--setenv IBUS_USE_PORTAL 1
)

shopt -u nullglob

exec bwrap "${bwrap_args[@]}" "${user_bwrap_flags[@]}" /opt/wechat/wechat "${user_wechat_flags[@]}" "$@"
