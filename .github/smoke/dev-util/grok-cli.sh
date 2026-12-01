#!/usr/bin/env bash
set -euo pipefail
SHARED_DIR="$(dirname "${BASH_SOURCE[0]}")/../_shared"
bash "${SHARED_DIR}/check-elf.sh" /usr/bin/grok
grok --version
grok --help >/dev/null
test -f /usr/share/bash-completion/completions/grok
test -f /usr/share/zsh/site-functions/_grok
test -f /usr/share/fish/vendor_completions.d/grok.fish
