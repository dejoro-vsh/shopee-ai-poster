#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_PATH="${HOME}/Library/LaunchAgents/com.mac.shopee-dashboard.plist"
LABEL="com.mac.shopee-dashboard"
UID_NUM="$(id -u)"

PORT="8080"
if [ -f "${BASE_DIR}/.env" ]; then
  ENV_PORT="$(grep -E '^DASHBOARD_PORT=' "${BASE_DIR}/.env" | tail -n 1 | cut -d '=' -f2 | tr -d '[:space:]' || true)"
  if [ -n "${ENV_PORT}" ]; then
    PORT="${ENV_PORT}"
  fi
fi

mkdir -p "${HOME}/Library/LaunchAgents"

cat > "${PLIST_PATH}" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>-m</string>
        <string>uvicorn</string>
        <string>dashboard:app</string>
        <string>--host</string>
        <string>0.0.0.0</string>
        <string>--port</string>
        <string>${PORT}</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${BASE_DIR}</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/Users/mac/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
        <key>PYTHONIOENCODING</key>
        <string>utf-8</string>
    </dict>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>${BASE_DIR}/dashboard_log.txt</string>
    <key>StandardErrorPath</key>
    <string>${BASE_DIR}/dashboard_log.txt</string>
</dict>
</plist>
EOF

# Remove any stale non-launchd uvicorn process first
pkill -f "uvicorn dashboard:app" 2>/dev/null || true

if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
else
  launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}" 2>/dev/null || launchctl load "${PLIST_PATH}"
fi

echo "Waiting for dashboard health on http://127.0.0.1:${PORT}/api/health ..."
for i in $(seq 1 15); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
    echo "Dashboard is UP and healthy (attempt ${i}):"
    curl -fsS "http://127.0.0.1:${PORT}/api/health"
    echo ""
    exit 0
  fi
  sleep 1
done

echo "ERROR: Dashboard failed health check on port ${PORT}. Recent logs:"
tail -n 30 "${BASE_DIR}/dashboard_log.txt" || true
exit 1
