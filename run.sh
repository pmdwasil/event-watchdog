#!/usr/bin/env bash
# Start Event Watchdog. The first run creates .venv and installs dependencies; later runs
# reinstall only when requirements.txt changes.
#
#   ./run.sh                     http://127.0.0.1:8000, auto-reload on code changes
#   PORT=8001 ./run.sh           another port
#   RELOAD=0 ./run.sh            no auto-reload (steadier for long demos)
#   HOST=0.0.0.0 ./run.sh        reachable from other machines on your network
#   WATCHDOG_DATABASE_URL=sqlite:///./data/demo.db ./run.sh    another database
#   PYTHON=python3.13 ./run.sh   build .venv with a specific Python (3.11+)
set -euo pipefail
cd "$(dirname "$0")"

PORT="${PORT:-8000}"
HOST="${HOST:-127.0.0.1}"
RELOAD="${RELOAD:-1}"

# Pick an interpreter: $PYTHON if set, else the first of these that is 3.11 or newer.
# (A bare python3 can be an old system Python, e.g. Xcode's 3.9 on macOS.)
ok() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; }
PY=""
for cand in ${PYTHON:-} python3 python3.14 python3.13 python3.12 python3.11; do
  if command -v "$cand" >/dev/null 2>&1 && ok "$cand"; then PY="$cand"; break; fi
done
if [ -z "$PY" ]; then
  echo "error: Python 3.11 or newer is needed (python3 is $(python3 -V 2>&1 || echo missing))." >&2
  echo "       Install one (e.g. brew install python@3.13), or point PYTHON at it." >&2
  exit 1
fi

# A venv stops working when the Python it was built from is removed or upgraded
# (Homebrew cleanup does this). Rebuild it instead of failing with a cryptic error.
if [ -e .venv ] && ! .venv/bin/python -c 'pass' >/dev/null 2>&1; then
  echo "The virtual environment's Python is gone (removed or upgraded); rebuilding .venv ..."
  rm -rf .venv
fi
if [ ! -x .venv/bin/python ]; then
  echo "Creating virtual environment in .venv with $("$PY" -V 2>&1) ..."
  "$PY" -m venv .venv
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
