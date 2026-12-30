#!/bin/bash
# Installs a macOS LaunchAgent to run Runlingo's Garmin sync every Sunday at 9:00 PM
# Arizona time (America/Phoenix, always UTC-7, no DST).
# Note: launchd uses the Mac's local clock; if your Mac is in Phoenix/MST it fires at 21:00 directly.
set -e
STUDIO="$(cd "$(dirname "$0")/.." && pwd)"
PY="$STUDIO/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"
PLIST="$HOME/Library/LaunchAgents/com.parva.runlingo.weeklysync.plist"
LOG="$STUDIO/data/gold/weekly_sync.log"

mkdir -p "$HOME/Library/LaunchAgents" "$STUDIO/data/gold"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.parva.runlingo.weeklysync</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$STUDIO/desktop/refresh_all.py</string>
    <string>--trigger</string>
    <string>weekly_launchd</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$STUDIO</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key>
    <integer>0</integer>
    <key>Hour</key>
    <integer>21</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>$LOG</string>
  <key>StandardErrorPath</key>
  <string>$LOG</string>
</dict>
</plist>
EOF

launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"
echo "[OK] Installed weekly sync LaunchAgent (Sundays 21:00): $PLIST"
echo "Logs: $LOG"
