#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/merry
test "$(command -v merry)" = "/usr/bin/merry"
ver_out="$(/usr/bin/merry --version)"
echo "${ver_out}"
if [[ -n "${CI_PKG_PV:-}" && "${CI_PKG_PV}" != "9999" ]]; then
  grep -Fq "${CI_PKG_PV}" <<< "${ver_out}"
fi
test -f /usr/share/merry/config.toml
test -f /usr/share/bash-completion/completions/merry
test -f /usr/share/zsh/site-functions/_merry
test -f /usr/share/fish/vendor_completions.d/merry.fish
