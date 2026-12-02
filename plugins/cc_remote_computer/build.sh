#!/bin/sh
set -eu

plugin=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
build="${1:-$plugin/.build}"
app="$build/cc-remote Computer.app"
mkdir -p "$build"
stage=$(mktemp -d "$build/stage.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
candidate="$stage/cc-remote Computer.app"
previous="$stage/previous.app"

mkdir -p "$candidate/Contents/MacOS"
cp "$plugin/Info.plist" "$candidate/Contents/Info.plist"
xcrun swiftc -target "$(uname -m)-apple-macos14.0" -j 4 -parse-as-library \
  "$plugin/Computer.swift" "$plugin/AppAccess.swift" "$plugin/DesktopInput.swift" "$plugin/CursorOverlay.swift" \
  -o "$candidate/Contents/MacOS/cc-remote-computer"
codesign --force --sign "${CC_REMOTE_COMPUTER_SIGN_IDENTITY:--}" "$candidate"
codesign --verify "$candidate"

if [ -e "$app" ]; then
  mv "$app" "$previous"
fi
if ! mv "$candidate" "$app"; then
  if [ -e "$previous" ]; then mv "$previous" "$app"; fi
  exit 1
fi

printf '%s\n' "$app"
