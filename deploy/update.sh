#!/usr/bin/env bash
# Update Fannotate on the server to the latest main, and restart it.
#   ./update-fannotate.sh            stops if a job is running, since restarting would interrupt it
#   ./update-fannotate.sh --force    restarts anyway
#   ./update-fannotate.sh --no-pull  reinstalls and restarts the version already there
set -euo pipefail

APP=/opt/fannotate
DATA=/var/lib/fannotate/data
SERVICES=(fannotate-jobs fannotate-web)

[ "$(id -u)" = 0 ] || exec sudo -- bash "$(readlink -f "$0")" "$@"

busy() {
    python3.12 - "$DATA" <<'PY'
import json, sys
from pathlib import Path
for p in Path(sys.argv[1]).glob("jobs/*/job.json"):
    try:
        job = json.loads(p.read_text())
    except (OSError, ValueError):
        continue
    if job.get("status") not in ("done", "error"):
        print(f"  {job.get('filename') or p.parent.name}: {job.get('message') or job.get('status')}")
PY
}

healthy() {
    # The login page must load, and the job server must answer (403: it wants the shared token).
    [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' -H "Host: $HOST" http://127.0.0.1:8001/login)" = 200 ] &&
    [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8002/jobs)" = 403 ]
}

main() {  # a function, so that bash has read it all before `git pull` can replace this file
    force= pull=1
    for arg in "$@"; do
        case "$arg" in
            --force) force=1 ;;
            --no-pull) pull= ;;
            *) echo "Usage: $0 [--force] [--no-pull]" >&2; exit 2 ;;
        esac
    done
    cd "$APP"
    if [ -z "$force" ]; then
        jobs=$(busy)
        if [ -n "$jobs" ]; then
            printf 'Jobs are still running:\n%s\nTry again later, or use --force to interrupt them.\n' "$jobs" >&2
            exit 1
        fi
    fi

    HOST=$(sed -nE 's|^FANNOTATE_PUBLIC_URL=https?://([^/]+).*|\1|p' .env)
    before=$(git rev-parse --short HEAD)
    if [ -n "$pull" ]; then git pull -q --ff-only; fi
    after=$(git rev-parse --short HEAD)
    if [ "$before" = "$after" ]; then echo "Code: unchanged ($after)"
    else echo "Code: $before -> $after"; git log --oneline "$before..$after"; fi

    # Capped, and on disk rather than in /tmp (which is memory here), so that it can't starve the other sites.
    echo "Installing packages..."
    systemd-run --wait --pipe -q -p MemoryMax=350M -p WorkingDirectory="$APP" -E HOME=/root -E TMPDIR=/var/tmp \
        -E UV_NO_CACHE=1 -E UV_PYTHON=/usr/bin/python3.12 /opt/uv/bin/uv sync -q --frozen --no-dev

    install -m 644 deploy/*.service /etc/systemd/system/
    systemctl daemon-reload
    echo "Restarting..."
    systemctl restart "${SERVICES[@]}"

    for _ in $(seq 30); do
        if healthy; then echo "Fannotate is running: https://$HOST"; exit 0; fi
        sleep 1
    done
    echo "Fannotate did not come back up. Recent logs:" >&2
    journalctl -u fannotate-jobs -u fannotate-web -n 30 --no-pager -o cat >&2
    echo "To go back to the previous version: sudo git -C $APP reset --hard $before && $0 --no-pull" >&2
    exit 1
}
main "$@"
