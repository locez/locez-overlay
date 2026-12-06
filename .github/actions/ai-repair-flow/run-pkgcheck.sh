#!/usr/bin/env bash
set -euo pipefail

PKG="$1"
LOG_FILE="$2"
TREE_DIR="${3:-}"
STAGE3="${4:-docker.io/gentoo/stage3:systemd}"
WORKSPACE="${GITHUB_WORKSPACE:-$(pwd)}"
ARCH="${RUNNER_ARCH:-$(uname -m)}"

mkdir -p "$(dirname "$LOG_FILE")"
TREE_MOUNT=()
if [ -n "$TREE_DIR" ] && [ -d "${TREE_DIR}/metadata" ]; then
  TREE_MOUNT=(-v "${TREE_DIR}:/var/db/repos/gentoo:ro")
fi

if [ "$ARCH" = "X64" ] || [ "$ARCH" = "x86_64" ]; then
  docker run --rm --entrypoint pkgcheck \
    -v "${WORKSPACE}:/overlay:ro" \
    "${TREE_MOUNT[@]}" \
    -w /overlay \
    ghcr.io/pkgcore/pkgcheck:latest \
    scan --color n --exit error "$PKG" 2>&1 | tee "$LOG_FILE"
else
  # ghcr.io/pkgcore/pkgcheck publishes amd64 only; run native dev-util/pkgcheck from Gentoo ARM64 binhost.
  docker run --rm \
    -v "${WORKSPACE}:/overlay:ro" \
    "${TREE_MOUNT[@]}" \
    -e TARGET_PKG="$PKG" \
    "$STAGE3" \
    bash -ceu '
      if [[ ! -d /var/db/repos/gentoo/metadata ]]; then
        emerge-webrsync -q || { sleep 5; emerge-webrsync -q; }
      fi
      mkdir -p /etc/portage/binrepos.conf
      cat > /etc/portage/binrepos.conf/gentoobinhost.conf <<BINHOST
[gentoobinhost]
priority = 1
sync-uri = https://distfiles.gentoo.org/releases/arm64/binpackages/23.0/arm64/
verify-signature = false
BINHOST
      cat >> /etc/portage/make.conf <<MAKECONF
ACCEPT_LICENSE="*"
FEATURES="${FEATURES} -sandbox -usersandbox -ipc-sandbox -network-sandbox -pid-sandbox -userfetch -merge-sync -binpkg-request-signature binpkg-ignore-signature -gpg-keepalive -parallel-fetch"
MAKECONF
      emerge --quiet --oneshot --usepkg --getbinpkg --usepkgonly dev-util/pkgcheck
      cd /overlay
      pkgcheck scan --color n --exit error "${TARGET_PKG}"
    ' 2>&1 | tee "$LOG_FILE"
fi
