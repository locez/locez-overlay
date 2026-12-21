#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/tssh
test "$(command -v tssh)" -ef /usr/bin/tssh
ver_out="$(/usr/bin/tssh -V)"
echo "${ver_out}"
if [[ -n "${CI_PKG_PV:-}" && "${CI_PKG_PV}" != "9999" ]]; then
  grep -Fq "${CI_PKG_PV}" <<< "${ver_out}"
fi
