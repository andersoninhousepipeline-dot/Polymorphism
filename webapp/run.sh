#!/usr/bin/env bash
# Launch the Fertility Genetics Report web service.
#   ./webapp/run.sh                       # serve on 0.0.0.0:8080
#   PORT=9000 ./webapp/run.sh             # custom port
#   FERTILITY_HOST=127.0.0.1 ./webapp/run.sh
#   ./webapp/run.sh --reload              # dev auto-reload
#
# Note: we use FERTILITY_HOST (not HOST) because many shells pre-set $HOST to the
# machine hostname, which uvicorn cannot bind to ("Name or service not known").
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PYTHONPATH="$ROOT:${PYTHONPATH:-}"
cd "$ROOT"
exec uvicorn webapp.main:app \
  --host "${FERTILITY_HOST:-0.0.0.0}" \
  --port "${PORT:-8080}" "$@"
