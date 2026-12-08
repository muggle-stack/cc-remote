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
identity="${CC_REMOTE_COMPUTER_SIGN_IDENTITY:--}"
approvals="$candidate/Contents/XPCServices/io.cc-remote.computer.approvals.xpc"
target="$(uname -m)-apple-macos14.0"

mkdir -p "$candidate/Contents/MacOS" "$approvals/Contents/MacOS"
cp "$plugin/Info.plist" "$candidate/Contents/Info.plist"
cp "$plugin/ApprovalStore.plist" "$approvals/Contents/Info.plist"
xcrun swiftc -target "$target" -j 4 -parse-as-library -D APPROVAL_SERVICE \
  "$plugin/ApprovalStore.swift" "$plugin/AppAccess.swift" "$plugin/ControllerIdentity.swift" \
  -o "$approvals/Contents/MacOS/cc-remote-computer-approvals"
codesign --force --sign "$identity" --options runtime \
  --entitlements "$plugin/ApprovalStore.entitlements" "$approvals"
approval_hash=$(codesign --display --verbose=4 "$approvals" 2>&1 | sed -n 's/^CDHash=//p')
case "$approval_hash" in
  ''|*[!a-fA-F0-9]*) echo 'Cannot determine the approval service code hash.' >&2; exit 1 ;;
esac
[ "${#approval_hash}" -eq 40 ] || exit 1
printf 'let approvalServiceHash = "%s"\n' "$approval_hash" > "$stage/ApprovalServiceHash.swift"

xcrun swiftc -target "$target" -j 4 -parse-as-library \
  "$plugin/Computer.swift" "$plugin/AppAccess.swift" "$plugin/DesktopInput.swift" "$plugin/CursorOverlay.swift" \
  "$plugin/ClipboardPaste.swift" "$plugin/ClickExpectation.swift" \
  "$plugin/ControllerIdentity.swift" "$plugin/ApprovalStore.swift" "$stage/ApprovalServiceHash.swift" \
  -o "$candidate/Contents/MacOS/cc-remote-computer"
codesign --force --sign "$identity" --options runtime "$candidate"
codesign --verify --strict --deep "$candidate"

if [ -e "$app" ]; then
  mv "$app" "$previous"
fi
if ! mv "$candidate" "$app"; then
  if [ -e "$previous" ]; then mv "$previous" "$app"; fi
  exit 1
fi

printf '%s\n' "$app"
