#!/bin/sh
set -eu
SRC="$(cd "$(dirname "$0")" && pwd)"
OUT="$SRC/build"
APP="$OUT/AYO.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp "$SRC/Info.plist" "$APP/Contents/"
swift "$SRC/make_icon.swift" "$OUT/AYO.iconset"
iconutil -c icns "$OUT/AYO.iconset" -o "$APP/Contents/Resources/AYO.icns"
swiftc -O -framework Cocoa -framework WebKit "$SRC/main.swift" -o "$APP/Contents/MacOS/AYO"
codesign --force --sign - "$APP"
printf 'Built %s\n' "$APP"
