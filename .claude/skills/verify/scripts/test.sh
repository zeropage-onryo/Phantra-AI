#!/usr/bin/env bash
# ruff + pytest as CI runs them, spread over the cores. Extra arguments go to pytest.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
"$PY" -m ruff check .
if [ $# -eq 0 ]; then set -- tests/ -n auto; fi
exec "$PY" -m pytest -q "$@"
