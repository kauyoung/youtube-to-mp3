#!/bin/bash
# Installs YouTube to MP3 on a Mac. Run it again to update the app.
set -euo pipefail
cd "$(dirname "$0")"

for BREW in "$(command -v brew || true)" /opt/homebrew/bin/brew /usr/local/bin/brew; do
  [ -x "$BREW" ] && break
done
if [ ! -x "$BREW" ]; then
  echo "This needs Homebrew, a free tool that installs Mac software."
  echo "Get it from https://brew.sh, then run this again."
  exit 1
fi

echo "Installing what the app needs. The first time can take several minutes."
"$BREW" install python-tk@3.14 yt-dlp ffmpeg deno
PYTHON="$("$BREW" --prefix python@3.14)/bin/python3.14"
"$PYTHON" -c "import tkinter"

APP="$HOME/Applications/YouTube to MP3.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources" "$HOME/Library/Logs"
cp "YouTube to MP3.pyw" "$APP/Contents/Resources/app.pyw"
cp icon.icns "$APP/Contents/Resources/icon.icns"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>YouTube to MP3</string>
  <key>CFBundleIdentifier</key><string>local.youtubetomp3</string>
  <key>CFBundleExecutable</key><string>launch</string>
  <key>CFBundleIconFile</key><string>icon</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>1.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSDownloadsFolderUsageDescription</key><string>To save your songs.</string>
</dict></plist>
PLIST
cat > "$APP/Contents/MacOS/launch" <<LAUNCH
#!/bin/bash
exec "$PYTHON" "\$(dirname "\$0")/../Resources/app.pyw" 2> "\$HOME/Library/Logs/YouTubeToMP3.log"
LAUNCH
chmod +x "$APP/Contents/MacOS/launch"
codesign --force --sign - "$APP" 2>/dev/null || true
touch "$APP"

echo "Done. YouTube to MP3 is in the Applications folder inside your home folder."
open "$APP"
