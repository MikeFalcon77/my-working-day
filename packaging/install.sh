#!/bin/sh
# mwd installer (macOS, Linux). Usage: ./install.sh   — run from the unpacked archive.
set -e
cd "$(dirname "$0")"
WHEEL=$(ls mwd-*.whl 2>/dev/null | head -n 1)
[ -n "$WHEEL" ] || { echo "Could not find mwd-*.whl next to install.sh"; exit 1; }

if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required (the Python package manager from Astral)."
  printf "Install it now (curl -LsSf https://astral.sh/uv/install.sh | sh)? [Y/n] "
  read -r a || a=
  case "$a" in n|N|no) echo "Install uv and run install.sh again."; exit 1;; esac
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

echo "Installing $WHEEL ..."
uv tool install --force --python 3.12 "mwd[telegram,zulip] @ ./$WHEEL"
uv tool update-shell >/dev/null 2>&1 || true
export PATH="$HOME/.local/bin:$PATH"

# YouTrack is read through JetBrains' CLI (it keeps the sign-in in the OS keychain).
if ! command -v youtrack >/dev/null 2>&1; then
  a=n
  if [ -t 0 ]; then
    printf "Install the YouTrack CLI (needed only for YouTrack)? [y/N] "
    read -r a || a=n
  fi
  case "$a" in
    y|Y|yes)
      if command -v brew >/dev/null 2>&1; then
        brew install jetbrains/utils/youtrack || echo "⚠️  YouTrack CLI was not installed"
      else
        # official installer into ~/.local/bin; it checks checksums.txt (and the GPG signature if gpg is present)
        yt_script=$(mktemp)
        if curl -fsSL https://jb.gg/youtrack-cli/install -o "$yt_script"; then
          bash "$yt_script" || echo "⚠️  YouTrack CLI was not installed"
        else
          echo "⚠️  could not download the YouTrack CLI installer"
        fi
        rm -f "$yt_script"
      fi;;
    *) echo "YouTrack CLI: skipped (for YouTrack later: brew install jetbrains/utils/youtrack)";;
  esac
fi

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
