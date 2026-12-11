#!/usr/bin/env bash
set -e

alembic upgrade head

uvicorn apps.api.app:app --host 0.0.0.0 --port 8000 &
api_pid=$!
osfabricum-worker --worker-id worker-01 &
worker_pid=$!

stop_children() {
    trap '' INT TERM
    kill -TERM "$api_pid" "$worker_pid" 2>/dev/null || true
    wait "$api_pid" "$worker_pid" 2>/dev/null || true
}

trap 'stop_children; exit 0' INT TERM

status=0
wait -n "$api_pid" "$worker_pid" || status=$?
stop_children
exit "$status"
