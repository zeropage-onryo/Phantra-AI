#!/usr/bin/env bash
# Start the API on :8000 (VERIFY_PORT) with a signed-in test user.
# The session cookie is written to $W/cookie, the log to $W/api.log, the pid to $W/api.pid.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
port="${VERIFY_PORT:-8000}"
# Its own database: a user seeded where the tests run makes
# test_mcp_server's Create-gate test fail on every later run.
"$PY" - <<PYEOF
import psycopg
with psycopg.connect("$DSN", autocommit=True) as c:
    if not c.execute("SELECT 1 FROM pg_database WHERE datname = 'studio'").fetchone():
        c.execute("CREATE DATABASE studio")
PYEOF
export DATABASE_URL="postgresql://postgres:@/studio?host=$W/pg"
export RAG_DATABASE_URL="$DATABASE_URL"
"$PY" -c "import psycopg; psycopg.connect('$DATABASE_URL', autocommit=True).execute('create extension if not exists vector')"
"$PY" - 2>"$W/seed.log" <<'PYEOF' | tail -1 > "$W/cookie"
from app import auth
from src import accounts
accounts.seed("verify@example.test", "Verify")
user = accounts.get_user_by_email("verify@example.test")
print(auth._serializer().dumps({"uid": str(user["id"])}))
PYEOF
nohup "$PY" -m uvicorn app.main:app --port "$port" --timeout-graceful-shutdown 3 > "$W/api.log" 2>&1 &
pid=$!
echo "$pid" > "$W/api.pid"
for _ in $(seq 60); do
  if ! kill -0 "$pid" 2>/dev/null; then echo "the API stopped while starting:" >&2; tail -20 "$W/api.log" >&2; exit 1; fi
  if curl -fsS "localhost:$port/healthz" >/dev/null 2>&1; then
    echo "API up on :$port (pid $pid)"; exit 0
  fi
  sleep 1
done
echo "the API did not answer in 60s" >&2; tail -20 "$W/api.log" >&2; exit 1
