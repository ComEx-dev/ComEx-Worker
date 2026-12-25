#!/usr/bin/env bash
# Remove the systemd unit. Keeps configuration, state and logs unless PURGE=1.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (sudo ./deploy/linux/uninstall.sh)" >&2
  exit 1
fi

SERVICE_USER="${SERVICE_USER:-comex-worker}"
INSTALL_DIR="${INSTALL_DIR:-/opt/comex-worker}"
CONFIG_DIR="${CONFIG_DIR:-/etc/comex-worker}"
STATE_DIR="${STATE_DIR:-/var/lib/comex-worker}"
LOG_DIR="${LOG_DIR:-/var/log/comex-worker}"
PURGE="${PURGE:-0}"

systemctl disable --now comex-worker.service || true
rm -f /etc/systemd/system/comex-worker.service
systemctl daemon-reload || true

if [[ "${PURGE}" == "1" ]]; then
  # Destructive: removes config, environment secrets, state, logs and venv.
  rm -rf "${INSTALL_DIR}" "${CONFIG_DIR}" "${STATE_DIR}" "${LOG_DIR}"
  if id "${SERVICE_USER}" >/dev/null 2>&1; then
    userdel "${SERVICE_USER}" || true
  fi
  echo "Purged ComEx-Worker installation, configuration, state and logs."
else
  echo "Removed comex-worker.service. Configuration, state and logs were kept."
  echo "Set PURGE=1 to remove ${INSTALL_DIR}, ${CONFIG_DIR}, ${STATE_DIR} and ${LOG_DIR}."
fi
