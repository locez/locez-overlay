#!/usr/bin/env bash
# Pre-push secret-leak & tool-hygiene audit for the multi-arch Gentoo CI base image.
set -euo pipefail

IMG="${1:?usage: audit-ci-base.sh <image-tag>}"
FORBIDDEN_RE='GITHUB_TOKEN|GH_TOKEN|MERRY_API_KEY|DISTFILES_TOKEN|TELEGRAM_BOT_TOKEN|AI_REPAIR_API_KEY|PRIVATE KEY|ghp_|ghs_|github_pat_|sk-[A-Za-z0-9]{16,}'

echo "=== Auditing image config & layer history for secret leaks (${IMG}) ==="
if docker inspect --format '{{json .Config.Env}}' "$IMG" | grep -Eiq "$FORBIDDEN_RE"; then
  echo "::error::Forbidden secret/token pattern detected in image Config.Env!" >&2
  exit 1
fi
if docker history --no-trunc "$IMG" | grep -Eiq "$FORBIDDEN_RE"; then
  echo "::error::Forbidden secret/token pattern detected in image layer history!" >&2
  exit 1
fi

echo "=== Auditing container filesystem & pre-baked tools (${IMG}) ==="
docker run --rm "$IMG" bash -ceu '
  for forbidden in /root/.docker /root/.netrc /root/.git-credentials /run/secrets /overlay/.git; do
    if [ -e "$forbidden" ]; then
      echo "Forbidden path exists inside image: $forbidden" >&2
      exit 1
    fi
  done
  if [ -d /var/db/repos/gentoo/metadata ]; then
    echo "Portage tree was not purged from base image!" >&2
    exit 1
  fi
  PROFILE_TARGET="$(readlink /etc/portage/make.profile 2>/dev/null || true)"
  case "${PROFILE_TARGET}" in
    *desktop/systemd*) ;;
    *)
      echo "Expected /etc/portage/make.profile to point to desktop/systemd, got: ${PROFILE_TARGET:-<missing>}" >&2
      exit 1
      ;;
  esac
  cat /etc/gentoo-ci-base-release
  pkgcheck --version
  git --version
  ccache --version | head -n1
  /usr/local/bin/merry --version
  if [ -x /usr/local/bin/sccache ]; then
    /usr/local/bin/sccache --version
  fi
'
echo "CI_BASE_AUDIT_PASSED: ${IMG}"
