#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/unroot /usr/bin/unroot-util
test "$(command -v unroot)" -ef /usr/bin/unroot
test "$(command -v unroot-util)" -ef /usr/bin/unroot-util

# unroot must remain statically linked (staged as /.unroot/bin/wrapper inside foreign roots),
# while unroot-util must remain dynamically linked against host libarchive/libsubid.
if readelf -lW /usr/bin/unroot | grep -q ' INTERP '; then
  echo "FAIL: /usr/bin/unroot is dynamically linked (expected static)" >&2
  exit 1
fi
readelf -lW /usr/bin/unroot-util | grep -q ' INTERP '

ver_out="$(/usr/bin/unroot --version)"
echo "unroot --version: ${ver_out}"
if [[ -n "${CI_PKG_PV:-}" && "${CI_PKG_PV}" != "9999" ]]; then
  grep -Fq "${CI_PKG_PV}" <<< "${ver_out}"
fi

util_ver="$(/usr/bin/unroot-util archive --version)"
echo "unroot-util archive --version: ${util_ver}"
[[ "${util_ver}" == unroot-archive-v1\ libarchive\ * ]]

host_json="$(/usr/bin/unroot inspect host --json)"
echo "${host_json}"
python3 - "${host_json}" <<'PYEOF'
import json, sys
data = json.loads(sys.argv[1])
assert data["archives"]["libarchive"]["status"] == "available", data
assert data["helpers"]["unroot_util"]["status"] == "available", data
PYEOF

tmpdir="$(mktemp -d)"
trap 'rm -rf "${tmpdir}"' EXIT
printf 'hello unroot\n' > "${tmpdir}/hello.txt"
tar -czf "${tmpdir}/sample.tar.gz" -C "${tmpdir}" hello.txt
archive_json="$(/usr/bin/unroot inspect archive "${tmpdir}/sample.tar.gz" --json)"
python3 - "${archive_json}" <<'PYEOF'
import json, sys
data = json.loads(sys.argv[1])
assert data["members"] == 1, data
assert "gzip" in data["filters"], data
PYEOF

compgen -G '/usr/share/man/man1/unroot.1*' >/dev/null
