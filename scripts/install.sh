#!/usr/bin/env bash
# Install transcribe-server into /opt/transcribe-server/<VERSION>.
# Does NOT build/install transcribe.cpp itself — point TRANSCRIBE_CPP at a
# prefix that already has libtranscribe (e.g. /opt/transcribe.cpp/current).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"
PREFIX="${INSTALL_PREFIX:-/opt/transcribe-server/$VERSION}"
TRANSCRIBE_CPP_DEFAULT="${TRANSCRIBE_CPP:-/opt/transcribe.cpp/current}"
TRANSCRIBE_USER="${TRANSCRIBE_USER:-transcribe}"
TRANSCRIBE_STATE_DIR="${TRANSCRIBE_STATE_DIR:-/var/lib/transcribe-server}"
if [[ -n "${PYTHON_BIN:-}" ]]; then
  PYTHON_BIN="$PYTHON_BIN"
elif command -v python3.12 >/dev/null 2>&1; then
  PYTHON_BIN=python3.12
else
  PYTHON_BIN=python3
fi

echo "Installing transcribe-server $VERSION → $PREFIX"
echo "  (native lib from: $TRANSCRIBE_CPP_DEFAULT)"
echo "  (service user: $TRANSCRIBE_USER, state: $TRANSCRIBE_STATE_DIR)"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Re-running with sudo…"
  exec sudo env \
    INSTALL_PREFIX="$PREFIX" \
    TRANSCRIBE_CPP="$TRANSCRIBE_CPP_DEFAULT" \
    TRANSCRIBE_USER="$TRANSCRIBE_USER" \
    TRANSCRIBE_STATE_DIR="$TRANSCRIBE_STATE_DIR" \
    PYTHON_BIN="$PYTHON_BIN" \
    TRANSCRIBE_LIBRARY="${TRANSCRIBE_LIBRARY:-}" \
    TRANSCRIBE_SERVER_API_KEY="${TRANSCRIBE_SERVER_API_KEY:-}" \
    TRANSCRIBE_BACKEND="${TRANSCRIBE_BACKEND:-}" \
    TRANSCRIBE_DEVICE="${TRANSCRIBE_DEVICE:-}" \
    TRANSCRIBE_MODELS_DIR="${TRANSCRIBE_MODELS_DIR:-}" \
    TRANSCRIBE_CPP_WHEEL="${TRANSCRIBE_CPP_WHEEL:-}" \
    bash "$0" "$@"
fi

TRANSCRIBE_CPP="${TRANSCRIBE_CPP:-$TRANSCRIBE_CPP_DEFAULT}"

# Resolve native shared library.
resolve_library() {
  if [[ -n "${TRANSCRIBE_LIBRARY:-}" && -f "$TRANSCRIBE_LIBRARY" ]]; then
    echo "$TRANSCRIBE_LIBRARY"
    return 0
  fi
  local cand
  for cand in \
    "$TRANSCRIBE_CPP/lib64/libtranscribe.so" \
    "$TRANSCRIBE_CPP/lib/libtranscribe.so"
  do
    if [[ -f "$cand" ]]; then
      echo "$cand"
      return 0
    fi
  done
  echo ""
}

TRANSCRIBE_LIBRARY="$(resolve_library)"
if [[ -z "$TRANSCRIBE_LIBRARY" ]]; then
  echo "WARNING: libtranscribe.so not found under $TRANSCRIBE_CPP" >&2
  echo "         Set TRANSCRIBE_CPP=/opt/transcribe.cpp/current (or TRANSCRIBE_LIBRARY)." >&2
fi

# Binding package version: leading X.Y.Z from the native VERSION file, else PyPI latest pin hint.
binding_base_version() {
  local ver_file="$TRANSCRIBE_CPP/VERSION" line
  if [[ -f "$ver_file" ]]; then
    line="$(head -n1 "$ver_file" | tr -d '[:space:]')"
    if [[ "$line" =~ ^([0-9]+(\.[0-9]+)+) ]]; then
      echo "${BASH_REMATCH[1]}"
      return 0
    fi
  fi
  echo ""
}
BINDING_VERSION="$(binding_base_version)"

mkdir -p "$TRANSCRIBE_STATE_DIR"/{cache,work}
chmod 755 "$TRANSCRIBE_STATE_DIR"

# Dedicated unprivileged account (fixed home across version upgrades).
if ! id -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$TRANSCRIBE_STATE_DIR" --shell /sbin/nologin \
    --comment 'transcribe-server' "$TRANSCRIBE_USER"
  echo "Created system user $TRANSCRIBE_USER"
else
  usermod -d "$TRANSCRIBE_STATE_DIR" "$TRANSCRIBE_USER" 2>/dev/null || true
fi
chown -R "$TRANSCRIBE_USER:$TRANSCRIBE_USER" "$TRANSCRIBE_STATE_DIR"
chmod 700 "$TRANSCRIBE_STATE_DIR"

# GPU device nodes (Vulkan/CUDA).
for grp in video render; do
  if getent group "$grp" >/dev/null 2>&1; then
    usermod -aG "$grp" "$TRANSCRIBE_USER" || true
  fi
done

mkdir -p "$PREFIX"/{bin,server,models,apache}
# Code tree (no bytecode / local venvs from the checkout).
rsync -a --delete \
  --exclude '__pycache__/' --exclude '*.py[cod]' --exclude '.venv/' \
  "$ROOT/server/" "$PREFIX/server/"
cp -a "$ROOT/bin/." "$PREFIX/bin/"
chmod 755 "$PREFIX/bin/"*.sh
find "$PREFIX/server" -type f -name '*.py' -exec chmod 644 {} +
# Descriptor templates (weights are NOT shipped).
# Never --delete / overwrite existing descriptors: operators customize
# models_dir in place (absolute gguf paths, extra models). Upgrades only
# add missing template filenames; existing JSON is left untouched.
if [[ -d "$ROOT/models" ]]; then
  rsync -a --ignore-existing --exclude '*.gguf' --exclude '*.gguf.part' \
    "$ROOT/models/" "$PREFIX/models/"
fi

CONFIG="$PREFIX/config.json"
ensure_api_key() {
  # Fill auth.keys[0].token when missing/empty (new install or upgrade).
  "$PYTHON_BIN" - "$1" "${TRANSCRIBE_SERVER_API_KEY:-}" <<'PY'
import json, secrets, sys
path, override = sys.argv[1:3]
with open(path, encoding='utf-8') as fp:
    data = json.load(fp)
auth = data.setdefault('auth', {})
keys = auth.setdefault('keys', [])
if not keys:
    keys.append({'label': 'local', 'token': ''})
changed = False
if override.strip():
    if keys[0].get('token') != override:
        keys[0]['token'] = override
        keys[0].setdefault('label', 'local')
        changed = True
elif not str(keys[0].get('token') or '').strip():
    keys[0]['token'] = secrets.token_urlsafe(32)
    keys[0].setdefault('label', 'local')
    changed = True
if changed:
    with open(path, 'w', encoding='utf-8') as fp:
        json.dump(data, fp, indent=2)
        fp.write('\n')
    print('updated')
else:
    print('unchanged')
PY
}

if [[ ! -f "$CONFIG" ]]; then
  cp "$ROOT/config.example.json" "$CONFIG"
  # The generated API key lands in this file below: keep it owner-only from
  # the moment it exists (mode 640 root:user is set at the end of install).
  chmod 600 "$CONFIG"
  "$PYTHON_BIN" - "$CONFIG" "$PREFIX" "$TRANSCRIBE_STATE_DIR" \
    "${TRANSCRIBE_BACKEND:-}" "${TRANSCRIBE_DEVICE:-}" \
    "${TRANSCRIBE_MODELS_DIR:-}" <<'PY'
import json, sys
path, prefix, state, backend, device, models_dir = sys.argv[1:7]
with open(path, encoding='utf-8') as fp:
    data = json.load(fp)
rt = data.setdefault('runtime', {})
rt['work_dir'] = f'{state}/work'
if backend.strip():
    rt['backend'] = backend.strip()
if device.strip():
    rt['device'] = int(device)
data['models_dir'] = models_dir.strip() or f'{prefix}/models'
data.setdefault('auth', {})
with open(path, 'w', encoding='utf-8') as fp:
    json.dump(data, fp, indent=2)
    fp.write('\n')
PY
  ensure_api_key "$CONFIG" >/dev/null
  echo "Wrote $CONFIG (auth.keys[0].token set; keep config mode 640)"
else
  echo "Keeping existing $CONFIG"
  KEY_STATE="$(ensure_api_key "$CONFIG")"
  if [[ "$KEY_STATE" == "updated" ]]; then
    echo "  Set auth.keys[0].token (was missing/empty, or TRANSCRIBE_SERVER_API_KEY override)"
  fi
fi
cp -f "$ROOT/config.example.json" "$PREFIX/config.example.json"
cp -f "$ROOT/README.md" "$PREFIX/README.md"
[ -d "$ROOT/docs" ] && cp -a "$ROOT/docs" "$PREFIX/docs"
cp -f "$ROOT/VERSION" "$PREFIX/VERSION"
cp -f "$ROOT/LICENSE" "$PREFIX/LICENSE" 2>/dev/null || true
cp -f "$ROOT/requirements.txt" "$PREFIX/requirements.txt"
cp -f "$ROOT/apache/"*.example "$PREFIX/apache/" 2>/dev/null || true

# Local venv with HTTP stack + pure-Python binding (native via TRANSCRIBE_LIBRARY).
if [[ ! -x "$PREFIX/venv/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$PREFIX/venv"
fi
# shellcheck disable=SC1091
source "$PREFIX/venv/bin/activate"
pip install -U pip setuptools wheel
pip install -r "$PREFIX/requirements.txt"
if [[ -n "${TRANSCRIBE_CPP_WHEEL:-}" && -f "$TRANSCRIBE_CPP_WHEEL" ]]; then
  pip install --no-deps "$TRANSCRIBE_CPP_WHEEL"
elif [[ -n "$BINDING_VERSION" ]]; then
  pip install --no-deps "transcribe-cpp==${BINDING_VERSION}" || {
    echo "WARNING: pip could not install transcribe-cpp==${BINDING_VERSION}" >&2
    echo "         Place a wheel and set TRANSCRIBE_CPP_WHEEL=…, or install the binding by hand." >&2
  }
else
  echo "WARNING: could not infer binding version from $TRANSCRIBE_CPP/VERSION" >&2
  echo "         Install transcribe-cpp into $PREFIX/venv by hand (matching the native lib)." >&2
fi
deactivate

# --- permissions: root owns code; service owns runtime dirs only ---
chown -R root:root "$PREFIX"
chmod -R u=rwX,go=rX "$PREFIX"
# Config readable by service, not writable.
chown root:"$TRANSCRIBE_USER" "$CONFIG"
chmod 640 "$CONFIG"
chown -R "$TRANSCRIBE_USER:$TRANSCRIBE_USER" "$TRANSCRIBE_STATE_DIR"
chmod 700 "$TRANSCRIBE_STATE_DIR"

# Models dir (descriptors): world-readable by default; grant ACL if operators
# point models_dir at a tighter tree later.
if [[ -d "$PREFIX/models" ]]; then
  chmod -R u=rwX,go=rX "$PREFIX/models"
fi

UNIT_DIR=/etc/systemd/system
LIB_ENV="${TRANSCRIBE_LIBRARY:-/opt/transcribe.cpp/current/lib64/libtranscribe.so}"
sed -e "s|/opt/transcribe-server/0.1.1|$PREFIX|g" \
    -e "s|^User=transcribe$|User=$TRANSCRIBE_USER|" \
    -e "s|^Group=transcribe$|Group=$TRANSCRIBE_USER|" \
    -e "s|/var/lib/transcribe-server|$TRANSCRIBE_STATE_DIR|g" \
    -e "s|/opt/transcribe.cpp/current/lib64/libtranscribe.so|$LIB_ENV|g" \
  "$ROOT/systemd/transcribe-server.service" > "$UNIT_DIR/transcribe-server.service"

ln -sfn "$PREFIX" /opt/transcribe-server/current
systemctl daemon-reload

AUTH_SET="$("$PYTHON_BIN" - "$CONFIG" <<'PY'
import json, sys
with open(sys.argv[1], encoding='utf-8') as fp:
    data = json.load(fp)
keys = ((data.get('auth') or {}).get('keys') or [])
token = str((keys[0].get('token') if keys else '') or '').strip()
print('yes' if token else 'no')
PY
)"

echo
echo "Installed transcribe-server $VERSION"
echo "  Prefix:  $PREFIX"
echo "  Config:  $CONFIG (root:$TRANSCRIBE_USER mode 640)"
if [[ "$AUTH_SET" == "yes" ]]; then
  echo "  Auth:    API key enabled (config.json → auth.keys[0].token)"
  echo "           Clients / UI: Authorization: Bearer <key>"
  echo "           Off localhost: serve over HTTPS"
  echo "           Show key: sudo python3 -c \"import json;print(json.load(open('$CONFIG'))['auth']['keys'][0]['token'])\""
else
  echo "  Auth:    WARNING — auth.keys[0].token is empty; API rejects authenticated routes"
fi
echo "  User:    $TRANSCRIBE_USER (home $TRANSCRIBE_STATE_DIR)"
echo "  Native:  TRANSCRIBE_LIBRARY → ${TRANSCRIBE_LIBRARY:-<unset>}"
if [[ -z "$TRANSCRIBE_LIBRARY" || ! -f "$TRANSCRIBE_LIBRARY" ]]; then
  echo "  WARNING: native library missing; install transcribe.cpp first, then re-run."
fi
echo "  Models:  descriptors in $PREFIX/models (place/link .gguf weights; see README)"
echo "  Proxy:   optional — see $PREFIX/apache/transcribe-proxy.conf.example"
echo "           (copy into your httpd conf.d, adjust Require rules, reload)"
echo "  Edit runtime.backend / runtime.device (and models) in config.json, then:"
echo "    sudo systemctl enable --now transcribe-server.service"
