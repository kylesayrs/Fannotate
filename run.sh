#!/usr/bin/env bash
# Start the job server (8001) and the web server (8000). Ctrl-C stops both.
set -euo pipefail
cd "$(dirname "$0")"

JOB_PORT="${JOB_PORT:-8001}"
WEB_PORT="${WEB_PORT:-8000}"
export FANNOTATE_JOB_SERVER="${FANNOTATE_JOB_SERVER:-http://127.0.0.1:$JOB_PORT}"

# Loopback only: the reverse proxy (or tunnel) on this machine is what faces the internet.
uv run uvicorn fannotate.jobserver.app:app --host 127.0.0.1 --port "$JOB_PORT" &
JOB_PID=$!
uv run uvicorn fannotate.webserver.app:app --host 127.0.0.1 --port "$WEB_PORT" --no-proxy-headers --no-server-header &
WEB_PID=$!
trap 'kill $JOB_PID $WEB_PID 2>/dev/null' EXIT INT TERM

echo "Fannotate: http://127.0.0.1:$WEB_PORT"
wait
