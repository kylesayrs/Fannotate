#!/usr/bin/env bash
# Start the job server (8001) and the web server (8000). Ctrl-C stops both.
set -euo pipefail
cd "$(dirname "$0")"

JOB_PORT="${JOB_PORT:-8001}"
WEB_PORT="${WEB_PORT:-8000}"
export FANNOTATE_JOB_SERVER="${FANNOTATE_JOB_SERVER:-http://127.0.0.1:$JOB_PORT}"
# An open event stream (any tab showing a job) never finishes on its own, so without a limit uvicorn's
# graceful shutdown waits for it forever and Ctrl-C hangs.
STOP=(--timeout-graceful-shutdown 3)

uv run uvicorn fannotate.jobserver.app:app --port "$JOB_PORT" "${STOP[@]}" &
JOB_PID=$!
uv run uvicorn fannotate.webserver.app:app --port "$WEB_PORT" "${STOP[@]}" &
WEB_PID=$!
trap 'kill $JOB_PID $WEB_PID 2>/dev/null' EXIT INT TERM

echo "Fannotate: http://127.0.0.1:$WEB_PORT"
wait
