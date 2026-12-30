#!/usr/bin/env bash
# One-time setup on a Linux machine: venv, throwaway Postgres with pgvector, CI's own ffmpeg.
# Safe to run again; it also restarts the database if it stopped.
source "$(dirname "${BASH_SOURCE[0]}")/env.sh"
mkdir -p "$W/pg"
[ -x "$PY" ] || python3.11 -m venv "$W/venv"
"$PY" -m pip install -q -r requirements.txt
"$PY" -m pip install -q -e . pytest-xdist pgserver

# cleanup_mode=None: otherwise the server dies with this process
"$PY" - > "$W/pg.log" 2>&1 <<PYEOF
import pgserver
pgserver.get_server("$W/pg", cleanup_mode=None)
PYEOF
"$PY" -c "import psycopg; psycopg.connect('$DSN', autocommit=True).execute('create extension if not exists vector')"

# The render tests are written against the ffmpeg CI pins, so read the pin from ci.yml.
# Ubuntu's 6.1 fails two of them.
if [ ! -x "$W/ffmpeg/ffmpeg" ]; then
  pin() { sed -n "s/^ *$1: *//p" .github/workflows/ci.yml | head -1; }
  tag="$(pin FFMPEG_TAG)"; build="$(pin FFMPEG_BUILD)"; sha="$(pin FFMPEG_SHA256)"
  curl -fsSL --retry 3 --max-time 300 -o "$W/ffmpeg.tar.xz" \
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/$tag/$build.tar.xz"
  echo "$sha  $W/ffmpeg.tar.xz" | sha256sum -c - >/dev/null
  mkdir -p "$W/ffmpeg"
  tar -xJf "$W/ffmpeg.tar.xz" -C "$W/ffmpeg" --strip-components=2 "$build/bin/ffmpeg" "$build/bin/ffprobe"
  rm "$W/ffmpeg.tar.xz"
fi
echo "ready: $W"
