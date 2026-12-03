#!/bin/sh
# Build the laptop bundle: install.sh, uninstall.sh, the unit, server.txt and payload/ (the agent plus the
# pure-Python websockets 15.0.1 from its PyPI sdist, so the laptop needs no pip or network to install).
#   agent/install/build_bundle.sh OUT_DIR https://HOST websockets-15.0.1.tar.gz
set -eu
OUT=${1:?out dir}; SERVER=${2:?server URL}; SDIST=${3:?websockets sdist}
HERE=$(cd "$(dirname "$0")" && pwd)
echo "82544de02076bafba038ce055ee6412d68da13ab47f0c60cab827346de828dee  $SDIST" | sha256sum -c - >/dev/null
TMP=$(mktemp -d); trap 'rm -rf "$TMP"' EXIT
tar -xzf "$SDIST" -C "$TMP"
rm -rf "$OUT/payload"; mkdir -p "$OUT/payload"
cp -R "$TMP/websockets-15.0.1/src/websockets" "$OUT/payload/"
cp "$TMP/websockets-15.0.1/LICENSE" "$OUT/payload/websockets/LICENSE"
rm -f "$OUT/payload/websockets/"*.c
cp -R "$HERE/../src/botoffice_agent" "$OUT/payload/"
cp "$HERE/../LICENSE" "$OUT/payload/botoffice_agent/LICENSE"
find "$OUT/payload" -name __pycache__ -prune -exec rm -rf {} +
cp "$HERE/install.sh" "$HERE/uninstall.sh" "$HERE/botoffice-agent.service" "$OUT/"
cp "$HERE/README-laptop.md" "$OUT/README.md"
chmod 755 "$OUT/install.sh" "$OUT/uninstall.sh"
printf '%s\n' "$SERVER" > "$OUT/server.txt"
(cd "$OUT" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
echo "bundle in $OUT"
