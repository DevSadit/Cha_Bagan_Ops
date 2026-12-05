#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")/.."
export WORKER_MODE=external
python -m chabagan.worker.service &
worker_pid=$!
trap 'kill "$worker_pid" 2>/dev/null || true' EXIT INT TERM
python -m uvicorn chabagan.api.app:create_app --factory --host 127.0.0.1 --port "${PORT:-8000}"
