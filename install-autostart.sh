#!/bin/bash
# Start the fleet dashboard automatically at login on macOS (launchd user agent), restart it if it dies.
#   bash install-autostart.sh              install / update
#   bash install-autostart.sh uninstall    remove
# Set DRY_RUN=1 to only print the plist.
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
LABEL=com.fleet.dashboard
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/fleet-dashboard.log"
UIDN="$(id -u)"

if [ "${1:-}" = uninstall ]; then
  launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"; echo "Removed $LABEL (logs stay at $LOG)"; exit 0
fi

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "python3 not found - install Xcode command line tools or Homebrew python first." >&2; exit 1; }

PLIST_TEXT=$(cat <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$PY</string><string>$DIR/server.py</string></array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
PLISTEOF
)
if [ "${DRY_RUN:-}" = 1 ]; then echo "$PLIST_TEXT"; exit 0; fi

if curl -s -m 2 http://127.0.0.1:8765/api/status >/dev/null 2>&1; then
  if ! launchctl print "gui/$UIDN/$LABEL" >/dev/null 2>&1; then
    echo "Something already answers on port 8765 (a manual 'python3 server.py'?). Press Ctrl-C in that terminal first, then run this again." >&2
    exit 1
  fi
fi
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
printf '%s\n' "$PLIST_TEXT" > "$PLIST"
plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$UIDN/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$UIDN" "$PLIST"
launchctl kickstart -k "gui/$UIDN/$LABEL"
sleep 3
if curl -s -m 3 http://127.0.0.1:8765/api/status >/dev/null; then
  echo "Running. Dashboard: http://127.0.0.1:8765   (log: $LOG)"
else
  echo "Installed but not answering yet; check: tail -20 $LOG" >&2
fi
