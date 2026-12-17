#!/usr/bin/env bash
set -euo pipefail
merry --version
test -f /usr/share/merry/config.toml
test -f /usr/share/bash-completion/completions/merry
test -f /usr/share/zsh/site-functions/_merry
test -f /usr/share/fish/vendor_completions.d/merry.fish
