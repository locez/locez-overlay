#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /opt/115life/Life115 /opt/115life/createdump
for lib in \
  /opt/115life/libffcore.so \
  /opt/115life/libSkiaSharp.so \
  /opt/115life/libHarfBuzzSharp.so \
  /opt/115life/libpdfium.so \
  /opt/115life/libcoreclr.so \
  /opt/115life/libhostfxr.so \
  /opt/115life/libhostpolicy.so; do
  test -f "$lib"
  missing="$(LD_LIBRARY_PATH="/opt/115life${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}" ldd "$lib" 2>&1 | grep "=> not found" || true)"
  if [[ -n "$missing" ]]; then
    echo "FAIL: unresolved shared libraries for $lib:" >&2
    echo "$missing" >&2
    exit 1
  fi
done
test -L /usr/bin/115life
test -x /usr/bin/115life
test -f /usr/share/applications/life115.desktop
test -f /usr/share/icons/hicolor/256x256/apps/life115.png
