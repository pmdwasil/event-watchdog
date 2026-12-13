#!/usr/bin/env bash
# Start Event Watchdog. The first run creates .venv and installs dependencies; later runs
# reinstall only when requirements.txt changes.
#
#   ./run.sh                     http://127.0.0.1:8000, auto-reload on code changes
#   PORT=8001 ./run.sh           another port
#   RELOAD=0 ./run.sh            no auto-reload (steadier for long demos)
#   HOST=0.0.0.0 ./run.sh        reachable from other machines on your network
#   WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh    another database
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
HOST="${HOST:-127.0.0.1}"
RELOAD="${RELOAD:-1}"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found. Install Python 3.11 or newer." >&2
  exit 1
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "error: Python 3.11 or newer is needed (found $(python3 -V 2>&1))." >&2
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "Creating virtual environment in .venv ..."
  python3 -m venv .venv
fi

stamp=.venv/.requirements.sha
want=$(shasum requirements.txt | cut -d' ' -f1)
if [ ! -f "$stamp" ] || [ "$(cat "$stamp")" != "$want" ]; then
  echo "Installing dependencies ..."
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
  echo "$want" > "$stamp"
fi

if command -v lsof >/dev/null 2>&1 && lsof -ti "tcp:$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "error: port $PORT is already in use (PID $(lsof -ti "tcp:$PORT" -sTCP:LISTEN | paste -sd' ' -))." >&2
  echo "       Stop that server first, or pick another port: PORT=8002 ./run.sh" >&2
  exit 1
fi

echo "Event Watchdog: dashboard http://$HOST:$PORT/   API docs http://$HOST:$PORT/docs"
args=(app.main:app --host "$HOST" --port "$PORT")
[ "$RELOAD" = "1" ] && args+=(--reload)
exec .venv/bin/uvicorn "${args[@]}"
