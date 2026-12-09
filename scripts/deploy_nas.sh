#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
REMOTE_HOST="${1:-${FNOS_SSH_HOST:-}}"
REMOTE_DIR="/tmp/fnos-usb-camera-build"

if [[ -z "${REMOTE_HOST}" ]]; then
  echo "Usage: bash scripts/deploy_nas.sh <user@nas-host>  (or set FNOS_SSH_HOST)" >&2
  exit 1
fi

echo "==> Syncing package source to ${REMOTE_HOST}:${REMOTE_DIR} ..."
ssh "$REMOTE_HOST" "rm -rf '${REMOTE_DIR}' && mkdir -p '${REMOTE_DIR}'"
tar -C "${ROOT_DIR}/usb-camera" --exclude='.DS_Store' --exclude='__pycache__' -cf - . | \
  ssh "$REMOTE_HOST" "tar -C '${REMOTE_DIR}' -xf -"

echo "==> Building .fpk with fnpack and installing via appcenter-cli ..."
ssh "$REMOTE_HOST" "
  set -euo pipefail
  chmod +x '${REMOTE_DIR}/cmd/'*
  cd /tmp
  rm -f /tmp/usb-camera.fpk
  fnpack build --nosign --directory '${REMOTE_DIR}'
  FPK=/tmp/usb-camera.fpk
  echo \"Built package: \$FPK\"
  if sudo -n appcenter-cli status usb-camera >/dev/null 2>&1; then
    sudo -n appcenter-cli stop usb-camera || true
    sudo -n appcenter-cli uninstall usb-camera
  fi
  sudo -n appcenter-cli install-fpk \"\$FPK\"
  if ! sudo -n appcenter-cli status usb-camera | grep -qiE 'running|starting'; then
    sudo -n appcenter-cli start usb-camera
  fi
  sudo -n appcenter-cli status usb-camera
  rm -rf '${REMOTE_DIR}' /tmp/usb-camera.fpk
"
