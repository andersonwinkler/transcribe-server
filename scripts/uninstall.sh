#!/usr/bin/env bash
# Remove transcribe-server systemd unit and install tree.
# Does NOT remove transcribe.cpp itself (/opt/transcribe.cpp/…).
#
# Usage:
#   sudo ./scripts/uninstall.sh            # stop service, remove this VERSION prefix
#   sudo ./scripts/uninstall.sh --all      # remove every /opt/transcribe-server/* version
#   sudo ./scripts/uninstall.sh --purge    # also drop user and state dir
#   sudo ./scripts/uninstall.sh --all --purge
#
# Notes:
#   --all always targets /opt/transcribe-server (not a custom INSTALL_PREFIX).
#   A custom INSTALL_PREFIX must sit under /opt/transcribe-server/ and contain VERSION.
#   Any reverse-proxy drop-in you installed yourself is left alone (remove by hand).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "$ROOT/VERSION")"
PREFIX="${INSTALL_PREFIX:-/opt/transcribe-server/$VERSION}"
TRANSCRIBE_USER="${TRANSCRIBE_USER:-transcribe}"
TRANSCRIBE_STATE_DIR="${TRANSCRIBE_STATE_DIR:-/var/lib/transcribe-server}"
REMOVE_ALL=0
PURGE=0

for arg in "$@"; do
  case "$arg" in
    --all) REMOVE_ALL=1 ;;
    --purge) PURGE=1 ;;
    -h|--help)
      sed -n '2,15p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: $0 [--all] [--purge]" >&2
      exit 2
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "Re-running with sudo…"
  exec sudo env \
    INSTALL_PREFIX="$PREFIX" \
    TRANSCRIBE_USER="$TRANSCRIBE_USER" \
    TRANSCRIBE_STATE_DIR="$TRANSCRIBE_STATE_DIR" \
    bash "$0" "$@"
fi

assert_safe_prefix() {
  local p
  # Resolve .. and symlinks before the allowlist check.
  p="$(realpath -m -- "$1")"
  case "$p" in
    /opt/transcribe-server/*) ;;
    *)
      echo "Refusing to delete INSTALL_PREFIX outside /opt/transcribe-server/: $p" >&2
      exit 1
      ;;
  esac
  if [[ "$p" == "/opt/transcribe-server" || "$p" == "/opt/transcribe-server/" ]]; then
    echo "Refusing to delete the parent /opt/transcribe-server (use --all)." >&2
    exit 1
  fi
  if [[ ! -f "$p/VERSION" ]]; then
    echo "Refusing to delete $p (no VERSION file — not a transcribe-server prefix)." >&2
    exit 1
  fi
}

stop_user_processes() {
  if ! id -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
    return 0
  fi
  if ! pgrep -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
    return 0
  fi
  echo "==> Stopping remaining processes for $TRANSCRIBE_USER"
  pgrep -u "$TRANSCRIBE_USER" -a || true
  pkill -u "$TRANSCRIBE_USER" 2>/dev/null || true
  sleep 1
  if pgrep -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
    pkill -9 -u "$TRANSCRIBE_USER" 2>/dev/null || true
    sleep 1
  fi
  if pgrep -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
    echo "WARNING: processes still running for $TRANSCRIBE_USER:" >&2
    pgrep -u "$TRANSCRIBE_USER" -a >&2 || true
  fi
}

echo "==> Stopping transcribe-server service"
systemctl stop transcribe-server.service 2>/dev/null || true
systemctl disable transcribe-server.service 2>/dev/null || true

echo "==> Removing systemd unit"
rm -f /etc/systemd/system/transcribe-server.service
systemctl daemon-reload
systemctl reset-failed transcribe-server.service 2>/dev/null || true

if [[ "$REMOVE_ALL" -eq 1 ]]; then
  echo "==> Removing all installs under /opt/transcribe-server"
  if [[ -n "${INSTALL_PREFIX:-}" && "$PREFIX" != /opt/transcribe-server/* ]]; then
    echo "NOTE: --all removes /opt/transcribe-server only; custom INSTALL_PREFIX=$PREFIX is not deleted."
  fi
  rm -rf /opt/transcribe-server
else
  assert_safe_prefix "$PREFIX"
  PREFIX="$(realpath -m -- "$PREFIX")"
  echo "==> Removing install prefix $PREFIX"
  rm -rf "$PREFIX"
  if [[ -L /opt/transcribe-server/current ]]; then
    target="$(readlink -f /opt/transcribe-server/current 2>/dev/null || true)"
    if [[ -z "$target" || "$target" == "$PREFIX" || ! -e /opt/transcribe-server/current ]]; then
      rm -f /opt/transcribe-server/current
    fi
  fi
  if [[ -d /opt/transcribe-server ]] && [[ -z "$(find /opt/transcribe-server -mindepth 1 -maxdepth 1 2>/dev/null)" ]]; then
    rmdir /opt/transcribe-server 2>/dev/null || true
  fi
fi

if [[ "$PURGE" -eq 1 ]]; then
  stop_user_processes

  echo "==> Purging state dir $TRANSCRIBE_STATE_DIR"
  rm -rf "$TRANSCRIBE_STATE_DIR"

  if id -u "$TRANSCRIBE_USER" >/dev/null 2>&1; then
    echo "==> Removing system user $TRANSCRIBE_USER"
    if ! userdel "$TRANSCRIBE_USER"; then
      echo "WARNING: userdel $TRANSCRIBE_USER failed; leftover processes:" >&2
      pgrep -u "$TRANSCRIBE_USER" -a >&2 || true
      exit 1
    fi
  fi
else
  echo "==> Keeping user $TRANSCRIBE_USER and state $TRANSCRIBE_STATE_DIR (pass --purge to remove)"
fi

echo
echo "Uninstalled transcribe-server."
echo "  Native install under /opt/transcribe.cpp/… was left untouched."
echo "  Any reverse-proxy drop-in you installed was left untouched."
if [[ "$PURGE" -eq 0 ]]; then
  echo "  Re-install: ./scripts/install.sh"
fi
