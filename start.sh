#!/usr/bin/env bash
set -e

echo "→ checking dependencies…"
command -v python3 >/dev/null || { echo "python3 missing"; exit 1; }
command -v ffmpeg  >/dev/null || { echo "ffmpeg missing — apt install ffmpeg"; exit 1; }

echo "→ checking local bot api server…"
LOCAL_URL="${LOCAL_API_URL:-http://127.0.0.1:8081/bot}"
TOKEN_VAL=$(grep -E '^BOT_TOKEN=' .env 2>/dev/null | cut -d= -f2-)
if [ -n "$TOKEN_VAL" ]; then
  if ! curl -sSf "${LOCAL_URL}${TOKEN_VAL}/getMe" >/dev/null 2>&1; then
    echo "⚠️  local bot api server not reachable at ${LOCAL_URL}"
    echo "    start telegram-bot-api first (docker or source)"
    echo "    continuing anyway — bot will fail on first api call"
  fi
fi

echo "→ installing python deps…"
pip install -r requirements.txt --quiet

echo "→ starting bot…"
exec python3 main.py
