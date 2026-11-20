#!/usr/bin/env bash
# Wrap ps4_app in a macOS .app bundle with the Info.plist keys that make macOS treat it as a game.
# Usage: scripts/arm64/make_app_bundle.sh <output dir> [path/to/ps4_app] [bundle name]
#
# Produces <output dir>/<bundle name>.app (default name "UC2"):
#   Contents/Info.plist    the keys below
#   Contents/MacOS/ps4_app a copy of the executable (dylibs it needs are absolute system or
#                          Homebrew paths; the GPU library is loaded at run time through
#                          PS4_GOW3GPU_LIBRARY, so nothing else is copied)
# The bundle is ad-hoc signed. The default launch method is unchanged: scripts/arm64/run.sh still
# runs the bare executable; this bundle is an opt-in way to launch it.
#
# Info.plist keys:
#   LSApplicationCategoryType = public.app-category.games   (documented: games category)
#   GCSupportsGameMode        = true                        (documented for game controllers,
#                                                           macOS 14 Game Mode; not tested here)
#   LSSupportsGameMode        = true                        (UNCERTAIN: not verified against Apple
#                                                           docs offline; harmless if ignored)
set -euo pipefail

[[ $# -ge 1 ]] || { echo "usage: $0 <output dir> [ps4_app path] [bundle name]" >&2; exit 2; }
OUT_DIR="$1"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
EXE="${2:-$REPO_ROOT/out/u2-translation/ps4_app}"
NAME="${3:-UC2}"
[[ -x "$EXE" ]] || { echo "not an executable: $EXE" >&2; exit 1; }

APP="$OUT_DIR/$NAME.app"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS"
cp -p "$EXE" "$APP/Contents/MacOS/ps4_app"
chmod +x "$APP/Contents/MacOS/ps4_app"

cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key><string>en</string>
  <key>CFBundleExecutable</key><string>ps4_app</string>
  <key>CFBundleIdentifier</key><string>local.uncharted-arm.$NAME</string>
  <key>CFBundleInfoDictionaryVersion</key><string>6.0</string>
  <key>CFBundleName</key><string>$NAME</string>
  <key>CFBundleDisplayName</key><string>$NAME</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>0.1</string>
  <key>CFBundleVersion</key><string>1</string>
  <key>LSMinimumSystemVersion</key><string>14.0</string>
  <key>LSApplicationCategoryType</key><string>public.app-category.games</string>
  <key>GCSupportsGameMode</key><true/>
  <key>LSSupportsGameMode</key><true/>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
</dict>
</plist>
PLIST

plutil -lint "$APP/Contents/Info.plist" >/dev/null
codesign --force --sign - "$APP" >/dev/null 2>&1 || echo "warning: ad-hoc codesign failed" >&2
echo "$APP"
