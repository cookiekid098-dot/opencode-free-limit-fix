#!/usr/bin/env bash
# Install the `ocweb` CLI into ~/.local/bin (or $OCWEB_BIN).
#
#   curl -fsSL https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main/install.sh | bash
#
# Works both from a cloned repo (uses the local ./ocweb) and from a pipe
# (downloads ocweb from the repo).
set -euo pipefail

REPO_RAW="${OCWEB_RAW:-https://raw.githubusercontent.com/cvic67722-cpu/ocweb/main}"
BIN="${OCWEB_BIN:-$HOME/.local/bin}"
mkdir -p "$BIN"

SRC=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
  DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [ -f "$DIR/ocweb" ] && SRC="$DIR/ocweb"
fi
if [ -z "$SRC" ] && [ -f "./ocweb" ]; then
  SRC="./ocweb"
fi

if [ -n "$SRC" ]; then
  install -m 755 "$SRC" "$BIN/ocweb"
else
  curl -fsSL "$REPO_RAW/ocweb" -o "$BIN/ocweb"
  chmod 755 "$BIN/ocweb"
fi

echo "Installed: $BIN/ocweb"
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) echo "Add it to PATH: export PATH=\"$BIN:\$PATH\"" ;;
esac
echo "Try: ocweb --help"
