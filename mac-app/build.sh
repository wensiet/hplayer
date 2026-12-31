#!/usr/bin/env bash
# Builds hplayer.app (the admin page as a Mac app) with the Swift compiler from the Command Line
# Tools; Xcode is not needed. Usage: mac-app/build.sh [install]
#   build.sh          -> mac-app/build.noindex/hplayer.app (".noindex": Spotlight skips it, so only
#                        the installed copy shows up when you search for hplayer)
#   build.sh install  -> also copies it to ~/Applications (Spotlight, Launchpad, "Open at login") and
#                        restarts the app and the server if they run (this interrupts playback)
# The app remembers which hplayer folder it was built from (it starts that server), so build it
# from the copy of the repository you run.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
OUT="$HERE/build.noindex"
APP="$OUT/hplayer.app"

command -v swiftc >/dev/null || { echo "swiftc not found: run xcode-select --install" >&2; exit 1; }
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

swiftc -O -swift-version 5 -o "$APP/Contents/MacOS/hplayer" "$HERE/main.swift"

# icon: the TV app's 512 px icon, every size macOS asks for
ICONSET="$OUT/hplayer.iconset"
rm -rf "$ICONSET" && mkdir -p "$ICONSET"
for s in 16 32 128 256 512; do
  sips -z $s $s "$ROOT/tv-app/icon.png" --out "$ICONSET/icon_${s}x${s}.png" >/dev/null
  d=$((s * 2)); [[ $d -le 512 ]] && sips -z $d $d "$ROOT/tv-app/icon.png" --out "$ICONSET/icon_${s}x${s}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/hplayer.icns"
rm -rf "$ICONSET"

cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>hplayer</string>
  <key>CFBundleDisplayName</key><string>hplayer</string>
  <key>CFBundleIdentifier</key><string>local.hplayer.mac</string>
  <key>CFBundleExecutable</key><string>hplayer</string>
  <key>CFBundleIconFile</key><string>hplayer</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.video</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSLocalNetworkUsageDescription</key><string>hplayer turns on the TV and opens the player on it, and the TV fetches videos from this Mac.</string>
  <key>NSAppTransportSecurity</key><dict><key>NSAllowsLocalNetworking</key><true/></dict>
  <key>HPlayerRoot</key><string>$ROOT</string>
</dict></plist>
EOF

codesign --force --sign - "$APP" >/dev/null   # ad hoc: enough for this Mac
echo "built $APP"

if [[ "${1:-}" == "install" ]]; then
  INSTALLED="$HOME/Applications/hplayer.app"
  BIN="$INSTALLED/Contents/MacOS/hplayer"
  was_open=0
  if pgrep -f "$BIN" >/dev/null; then
    was_open=1
    pkill -f "$BIN" || true
    for _ in {1..50}; do pgrep -f "$BIN" >/dev/null || break; sleep 0.1; done
  fi
  mkdir -p "$HOME/Applications"
  rm -rf "$INSTALLED"
  ditto "$APP" "$INSTALLED"
  echo "installed $INSTALLED"
  # A server started by the replaced app loses its "Local Network" permission and no longer reaches the TV:
  # stop it, the new app starts it again
  stopped="$("$ROOT/hplayer" stop)"
  if [[ $was_open == 1 || "$stopped" == stopped ]]; then
    open "$INSTALLED"
    echo "restarted the app and the server"
  fi
fi
