#!/usr/bin/env sh
# Start the platform API + UI on http://localhost:8000
cd "$(dirname "$0")/.." && exec python -m uvicorn chabagan.api.app:create_app --factory --host 127.0.0.1 --port "${PORT:-8000}"
