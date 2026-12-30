# Sourced by the other scripts. A throwaway database and no provider keys, or nothing.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../.." && pwd)"
W="${VERIFY_DIR:-/tmp/phantra-verify}"
PY="$W/venv/bin/python"
DSN="postgresql://postgres:@/postgres?host=$W/pg"

# app.main's load_dotenv searches PARENT folders, so a checkout beside Mike's .env would boot
# on the live database with live provider keys. Refuse rather than trust the overrides below.
d="$ROOT"
while :; do
  if [ -e "$d/.env" ]; then
    echo "refusing: found $d/.env (live keys). Run this from a clean clone outside that folder." >&2
    exit 2
  fi
  [ "$d" = / ] && break
  d="$(dirname "$d")"
done
for k in FAL_KEY GEMINI_API_KEY GOOGLE_API_KEY REPLICATE_API_TOKEN STRIPE_SECRET_KEY \
         ANTHROPIC_API_KEY ELEVENLABS_API_KEY R2_ACCESS_KEY_ID R2_SECRET_ACCESS_KEY; do unset "$k"; done

export TEST_DATABASE_URL="$DSN" DATABASE_URL="$DSN" RAG_DATABASE_URL="$DSN"
export SESSION_SECRET=local-verify-only PHANTRA_WHATS_NEW_SYNC=0 FAL_RECOVER=0
[ -d "$W/ffmpeg" ] && export PATH="$W/ffmpeg:$PATH"
cd "$ROOT"
