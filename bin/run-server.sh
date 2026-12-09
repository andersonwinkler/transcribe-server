#!/usr/bin/env bash
# Launch transcribe-server with the local venv and native lib from config/env.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CONFIG="${TRANSCRIBE_SERVER_CONFIG:-$ROOT/config.json}"
export TRANSCRIBE_SERVER_CONFIG="$CONFIG"

if [[ ! -f "$CONFIG" ]]; then
  echo "Missing config: $CONFIG" >&2
  echo "Copy config.example.json to config.json (or run scripts/install.sh)." >&2
  exit 1
fi

# Prefer an explicit override, then the usual /opt layout, then leave unset
# (pip-installed transcribe-cpp-native provider, if any).
if [[ -z "${TRANSCRIBE_LIBRARY:-}" ]]; then
  for cand in \
    /opt/transcribe.cpp/current/lib64/libtranscribe.so \
    /opt/transcribe.cpp/current/lib/libtranscribe.so
  do
    if [[ -f "$cand" ]]; then
      export TRANSCRIBE_LIBRARY="$cand"
      break
    fi
  done
fi

export HOME="${HOME:-/var/lib/transcribe-server}"
export XDG_CACHE_HOME="${XDG_CACHE_HOME:-$HOME/cache}"

PY=""
for cand in "$ROOT/venv/bin/python" "$ROOT/.venv/bin/python"; do
  if [[ -x "$cand" ]]; then
    PY="$cand"
    break
  fi
done
if [[ -z "$PY" ]]; then
  echo "Missing venv python under $ROOT/venv or $ROOT/.venv" >&2
  echo "Run scripts/install.sh (or create the venv and pip install -r requirements.txt)." >&2
  exit 1
fi

# WorkingDirectory matters: `python -m server` resolves the package here.
# Put the venv first on PATH so ingest finds venv yt-dlp (not a system binary).
export PATH="$(dirname "$PY"):${PATH}"
cd "$ROOT"
exec "$PY" -m server --config "$CONFIG" "$@"
