#!/usr/bin/env bash
# Regenerate TinyDVD's icons from the two source images in data/icons/source:
#   tinydvd.png        1024x1024, the hand holding a disc
#   tinydvd-small.png  256x256, just the disc, for sizes up to 64 px, where the
#                      hand would be an unreadable smudge
# It writes data/icons/png/tinydvd-<N>.png (Linux's hicolor icon theme) and
# data/icons/tinydvd.icns (TinyDVD.app on macOS). Run it on a Mac after
# changing a source image and commit the results: installing uses the
# committed files, so nothing extra is needed to install.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ICONS="${ROOT_DIR}/data/icons"
BIG="${ICONS}/source/tinydvd.png"
SMALL="${ICONS}/source/tinydvd-small.png"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

command -v sips >/dev/null && command -v iconutil >/dev/null || { echo "Run this on macOS (needs sips and iconutil)" >&2; exit 1; }

# Resize the right source to size x size
render() {
    local size="$1" out="$2" src="$BIG"
    if [[ "$size" -le 64 ]]; then src="$SMALL"; fi
    sips -s format png -z "$size" "$size" "$src" --out "$out" >/dev/null
    strip_png_metadata "$out"
}

# sips writes an eXIf chunk after the image data. Linux image loaders are
# stricter about chunk order than macOS's, and GNOME Shell can show a blank
# box instead of such an icon. Keep only what's needed to draw the image.
strip_png_metadata() {
    python3 - "$1" <<'PY'
import struct, sys
path = sys.argv[1]
data = open(path, "rb").read()
keep = {b"IHDR", b"PLTE", b"tRNS", b"sRGB", b"IDAT", b"IEND"}
out, i = [data[:8]], 8
while i < len(data):
    length, kind = struct.unpack(">I4s", data[i:i + 8])
    end = i + 12 + length
    if kind in keep:
        out.append(data[i:end])
    i = end
open(path, "wb").write(b"".join(out))
PY
}

mkdir -p "${ICONS}/png"
rm -f "${ICONS}"/png/tinydvd-*.png
for size in 16 24 32 48 64 128 256 512; do
    render "$size" "${ICONS}/png/tinydvd-${size}.png"
done

ICONSET="${WORK}/tinydvd.iconset"
mkdir "$ICONSET"
for size in 16 32 128 256 512; do
    render "$size" "${ICONSET}/icon_${size}x${size}.png"
    render "$((size * 2))" "${ICONSET}/icon_${size}x${size}@2x.png"
done
iconutil -c icns "$ICONSET" -o "${ICONS}/tinydvd.icns"
echo "Wrote ${ICONS}/png and ${ICONS}/tinydvd.icns"
