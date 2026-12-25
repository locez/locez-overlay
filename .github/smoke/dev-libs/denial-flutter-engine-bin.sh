#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"

bash "${SHARED_DIR}/check-elf.sh" /usr/lib/denial/flutter/lib/libflutter_engine.so
test -s /usr/lib/denial/flutter/data/icudtl.dat
test -s /usr/share/denial/flutter-engine/manifest.json
test -s /usr/share/denial/flutter-engine/SOURCE_LOCK.json
