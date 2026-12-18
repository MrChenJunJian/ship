#!/usr/bin/env bash
# macOS / Linux launcher: start the server in the background, wait until it answers, open the page.
# Run:  bash start.sh        (stop with: bash start.sh stop)
cd "$(dirname "$0")" || exit 1
PORT=5010
URL="http://127.0.0.1:$PORT"
DIR="$HOME/.ship-assistant"
LOG="$DIR/server.log"
PIDF="$DIR/server.pid"
PY="$(command -v python3 || command -v python)"
mkdir -p "$DIR"

if [ "$1" = "stop" ]; then
  [ -f "$PIDF" ] && kill "$(cat "$PIDF")" 2>/dev/null && rm -f "$PIDF" && echo "stopped" || echo "not running"
  exit 0
fi

up() { curl -fs -m 2 "$URL/api/envs" >/dev/null 2>&1; }

if ! up; then
  "$PY" -c "import fastapi, uvicorn, requests" 2>/dev/null || "$PY" -m pip install -r requirements.txt || exit 1
  nohup "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" >>"$LOG" 2>&1 &
  echo $! >"$PIDF"
  for _ in $(seq 1 60); do up && break; sleep 0.5; done
  up || { echo "start failed, see $LOG"; tail -n 20 "$LOG"; exit 1; }
fi

echo "$URL"
if command -v open >/dev/null 2>&1; then open "$URL"
elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1
fi