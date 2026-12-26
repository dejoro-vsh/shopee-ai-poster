#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_PATH="${HOME}/Library/LaunchAgents/com.mac.shopee-blog-api.plist"
LABEL="com.mac.shopee-blog-api"
UID_NUM="$(id -u)"

PORT="8081"
if [ -f "${BASE_DIR}/.env" ]; then
  ENV_PORT="$(grep -E '^BLOG_API_PORT=' "${BASE_DIR}/.env" | tail -n 1 | cut -d '=' -f2 | tr -d '[:space:]' || true)"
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
        <string>blog_api:app</string>
        <string>--host</string>
        <string>127.0.0.1</string>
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
    <string>${BASE_DIR}/blog_api_log.txt</string>
    <key>StandardErrorPath</key>
    <string>${BASE_DIR}/blog_api_log.txt</string>
</dict>
</plist>
EOF

pkill -f "uvicorn blog_api:app" 2>/dev/null || true

if launchctl print "gui/${UID_NUM}/${LABEL}" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/${UID_NUM}/${LABEL}"
else
  launchctl bootstrap "gui/${UID_NUM}" "${PLIST_PATH}" 2>/dev/null || launchctl load "${PLIST_PATH}"
fi

echo "Waiting for blog_api health on http://127.0.0.1:${PORT}/health ..."
for i in $(seq 1 15); do
  if curl -fsS --max-time 2 "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
    echo "Blog API is UP and healthy (attempt ${i}):"
    curl -fsS "http://127.0.0.1:${PORT}/health"
    echo ""
    exit 0
  fi
  sleep 1
done

echo "ERROR: Blog API failed health check on port ${PORT}. Recent logs:"
tail -n 30 "${BASE_DIR}/blog_api_log.txt" || true
exit 1
