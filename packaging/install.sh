#!/bin/sh
# mwd installer (macOS, Linux). Usage: ./install.sh   — run from the unpacked archive.
set -e
cd "$(dirname "$0")"
WHEEL=$(ls mwd-*.whl 2>/dev/null | head -n 1)
[ -n "$WHEEL" ] || { echo "Could not find mwd-*.whl next to install.sh"; exit 1; }

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required (the Python package manager from Astral)."
  printf "Install it now (curl -LsSf https://astral.sh/uv/install.sh | sh)? [Y/n] "
  read -r a
  case "$a" in n|N|no) echo "Install uv and run install.sh again."; exit 1;; esac
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "Installing $WHEEL ..."
uv tool install --force --python 3.12 "mwd[telegram] @ ./$WHEEL"
uv tool update-shell >/dev/null 2>&1 || true
export PATH="$HOME/.local/bin:$PATH"

echo
for tool in claude gh; do
  command -v "$tool" >/dev/null 2>&1 || echo "⚠️  '$tool' not found — see README.md (section \"Before you start\")"
done

if [ ! -f "$HOME/.config/mwd/personal.yaml" ]; then
  echo "First-time setup:"
  mwd init
else
  echo "Settings already exist: ~/.config/mwd/personal.yaml"
fi
echo
echo "Done. Check: mwd doctor   Today's report: mwd run --open"
