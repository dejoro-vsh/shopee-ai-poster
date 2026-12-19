#!/bin/bash
set -e
cd "$(dirname "$0")"

if [ -f .env ]; then
  PORT=$(grep -E '^DASHBOARD_PORT=' .env | cut -d '=' -f2 | tr -d '[:space:]')
fi
PORT=${PORT:-8080}

echo "🚀 Starting Shopee Ads Command Center on http://0.0.0.0:${PORT}"
exec python3 -m uvicorn dashboard:app --host 0.0.0.0 --port "${PORT}"
