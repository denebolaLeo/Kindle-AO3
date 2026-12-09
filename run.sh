#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
PORT="${PORT:-8080}"
echo "Iniciando Kindle-AO3 Translator em http://127.0.0.1:${PORT}"

if command -v xdg-open >/dev/null 2>&1; then
  (sleep 1 && xdg-open "http://127.0.0.1:${PORT}" >/dev/null 2>&1 || true) &
fi

exec python3 app.py

