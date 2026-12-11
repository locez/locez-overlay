#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/magpie
magpie --version
magpie --help >/dev/null
test -f /usr/lib/systemd/system/magpie@.service
if [[ -f /usr/share/applications/magpie.desktop ]]; then
  test -f /usr/share/icons/hicolor/256x256/apps/magpie.png
fi
