#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/mortis
if readelf -lW /usr/bin/mortis | grep -q ' INTERP '; then
  echo "FAIL: /usr/bin/mortis is dynamically linked (expected static musl)" >&2
  exit 1
fi
test "$(command -v mortis)" -ef /usr/bin/mortis
ver_out="$(/usr/bin/mortis --version)"
echo "${ver_out}"
if [[ -n "${CI_PKG_PV:-}" && "${CI_PKG_PV}" != "9999" ]]; then
  grep -Fq "${CI_PKG_PV}" <<< "${ver_out}"
fi
/usr/bin/mortis --help >/dev/null
test -f /usr/share/bash-completion/completions/mortis
test -f /usr/share/zsh/site-functions/_mortis
test -f /usr/share/fish/vendor_completions.d/mortis.fish
/usr/bin/mortis resolve --json --ignore-default-opts sys-libs/zlib | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["status"]=="resolved" and d["stats"]["vdb_pkgs"]>0 and d["stats"]["repo_pkgs"]>0 and any(a["cpv"].startswith("sys-libs/zlib-") for a in d["actions"]), d'
