#!/usr/bin/env bash
# Remove one ComEx-Worker systemd instance. Keeps its config/state/logs unless PURGE=1.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (sudo ./deploy/linux/uninstall.sh)" >&2
  exit 1
fi

INSTANCE_ID="${INSTANCE_ID:-default}"
if [[ ! "${INSTANCE_ID}" =~ ^[a-z0-9][a-z0-9-]{1,31}$ ]]; then
  echo "INSTANCE_ID must match ^[a-z0-9][a-z0-9-]{1,31}" >&2
  exit 1
fi
if [[ "${INSTANCE_ID}" == "default" ]]; then
  DEFAULT_SERVICE_USER="comex-worker"
else
  DEFAULT_SERVICE_USER="comex-worker-${INSTANCE_ID}"
fi
SERVICE_USER="${SERVICE_USER:-${DEFAULT_SERVICE_USER}}"
INSTALL_DIR="${INSTALL_DIR:-/opt/comex-worker}"
CONFIG_DIR="${CONFIG_DIR:-/etc/comex-worker}"
CONFIG_FILE="${CONFIG_FILE:-${CONFIG_DIR}/${INSTANCE_ID}.yaml}"
ENV_FILE="${ENV_FILE:-${CONFIG_DIR}/${INSTANCE_ID}.env}"
STATE_DIR="${STATE_DIR:-/var/lib/comex-worker/${INSTANCE_ID}}"
LOG_DIR="${LOG_DIR:-/var/log/comex-worker}"
LOG_FILE="${LOG_FILE:-${LOG_DIR}/${INSTANCE_ID}/comex-worker.log}"
UNIT_NAME="comex-worker@${INSTANCE_ID}.service"
PURGE="${PURGE:-0}"

systemctl disable --now "${UNIT_NAME}" || true
rm -f "/etc/systemd/system/${UNIT_NAME}"
systemctl daemon-reload || true

if [[ "${PURGE}" == "1" ]]; then
  rm -f "${CONFIG_FILE}" "${ENV_FILE}" "${LOG_FILE}"
  rm -rf "${STATE_DIR}"
  rmdir "${LOG_DIR}/${INSTANCE_ID}" 2>/dev/null || true
  peer_configs=$(find "${CONFIG_DIR}" -maxdepth 1 -type f \( -name '*.yaml' -o -name '*.yml' \) 2>/dev/null | wc -l)
  if [[ "${peer_configs}" -eq 0 ]]; then
    rm -rf "${INSTALL_DIR}" "${CONFIG_DIR}" "${LOG_DIR}"
    if id "${SERVICE_USER}" >/dev/null 2>&1; then
      userdel "${SERVICE_USER}" || true
    fi
    echo "Purged comex-worker@${INSTANCE_ID}.service and its installation, config, state and logs."
  else
    echo "Purged comex-worker@${INSTANCE_ID}.service config/state/logs; shared install and ${peer_configs} peer instance(s) were kept."
  fi
else
  echo "Removed ${UNIT_NAME}. Configuration, state and logs were kept."
  echo "Set PURGE=1 to remove the instance config, state and logs."
fi
