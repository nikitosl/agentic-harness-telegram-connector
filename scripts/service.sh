#!/bin/bash
# Run the bot as a launchd LaunchAgent: starts at login, restarts when it exits.
# Usage: scripts/service.sh install|uninstall|restart|status
set -euo pipefail

LABEL="dev.agentic-harness.telegram-connector"
PROJECT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/agentic-harness-telegram-connector.log"
DOMAIN="gui/$(id -u)"
UV="$(command -v uv)"

write_plist() {
  # launchd does not inherit the shell environment, so the proxy Telegram needs
  # is copied from the current shell. Secrets stay in .env.
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>$LABEL</string>

    <!-- caffeinate -s keeps the Mac out of idle sleep (on AC power) while the bot runs. -->
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/caffeinate</string>
        <string>-s</string>
        <string>$UV</string>
        <string>run</string>
        <string>--frozen</string>
        <string>--env-file</string>
        <string>.env</string>
        <string>agentic-harness-telegram-connector</string>
    </array>

    <key>WorkingDirectory</key>
    <string>$PROJECT</string>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>HOME</key>
        <string>$HOME</string>
        <key>HTTPS_PROXY</key>
        <string>${HTTPS_PROXY:-}</string>
        <key>HTTP_PROXY</key>
        <string>${HTTP_PROXY:-}</string>
        <key>NO_PROXY</key>
        <string>${NO_PROXY:-localhost,127.0.0.1,::1}</string>
    </dict>

    <!-- Start at login and start again whenever the bot exits (crash or watchdog). -->
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>10</integer>

    <key>StandardOutPath</key>
    <string>$LOG</string>
    <key>StandardErrorPath</key>
    <string>$LOG</string>
</dict>
</plist>
EOF
}

case "${1:-}" in
  install)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    write_plist
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "Installed $LABEL, log: $LOG"
    ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed $LABEL"
    ;;
  restart)
    launchctl kickstart -k "$DOMAIN/$LABEL"
    ;;
  status)
    launchctl print "$DOMAIN/$LABEL" | grep -E "state =|pid =|runs =|last exit code ="
    ;;
  *)
    echo "Usage: $0 install|uninstall|restart|status" >&2
    exit 2
    ;;
esac
