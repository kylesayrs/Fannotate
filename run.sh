#!/usr/bin/env bash
# Start the job server (8001) and the web server (8000). Ctrl-C stops both.
set -euo pipefail
cd "$(dirname "$0")"

JOB_PORT="${JOB_PORT:-8001}"
WEB_PORT="${WEB_PORT:-8000}"
export FANNOTATE_JOB_SERVER="${FANNOTATE_JOB_SERVER:-http://127.0.0.1:$JOB_PORT}"

# --locked: refuse to run if uv.lock is out of date, so dependencies are never re-resolved silently.
# --host 127.0.0.1: never listen on the network; the servers spend your Claude and GCP credentials.
uv run --locked uvicorn fannotate.jobserver.app:app --host 127.0.0.1 --port "$JOB_PORT" &
JOB_PID=$!
uv run --locked uvicorn fannotate.webserver.app:app --host 127.0.0.1 --port "$WEB_PORT" &
WEB_PID=$!
trap 'kill $JOB_PID $WEB_PID 2>/dev/null' EXIT INT TERM

echo "Fannotate: http://127.0.0.1:$WEB_PORT"
wait
