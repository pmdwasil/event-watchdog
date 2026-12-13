#!/usr/bin/env bash
# Create the virtual environment (first run only), install dependencies, start the server.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install -q -r requirements.txt
exec .venv/bin/uvicorn app.main:app --reload --host 127.0.0.1 --port "${PORT:-8000}"
