#!/bin/sh
# Builds dist/mwd-<version>-macos.zip: wheel + install.sh + README.md
set -e
cd "$(dirname "$0")/.."
VERSION=$(python3 -c 'import re;print(re.search(r"\"(.+)\"", open("src/mwd/__init__.py").read()).group(1))')
rm -rf dist
uv build >/dev/null
OUT="dist/mwd-$VERSION"
mkdir -p "$OUT"
cp "dist/mwd-$VERSION-py3-none-any.whl" packaging/install.sh README.md "$OUT/"
cp src/mwd/personal.example.yaml "$OUT/"
chmod +x "$OUT/install.sh"
(cd dist && zip -qr "mwd-$VERSION-macos.zip" "mwd-$VERSION")
echo "dist/mwd-$VERSION-macos.zip"
