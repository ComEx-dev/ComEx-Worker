#!/usr/bin/env bash
# Install one ComEx-Worker systemd instance with a dedicated least-privilege account.
# Run as root after preparing configuration, environment values and CA trust.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (sudo ./deploy/linux/install.sh)" >&2
  exit 1
fi

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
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
SERVICE_GROUP="${SERVICE_GROUP:-${SERVICE_USER}}"
if [[ "${#SERVICE_USER}" -gt 32 ]]; then
  echo "SERVICE_USER must be at most 32 characters; set SERVICE_USER explicitly for this instance" >&2
  exit 1
fi
INSTALL_DIR="${INSTALL_DIR:-/opt/comex-worker}"
CONFIG_DIR="${CONFIG_DIR:-/etc/comex-worker}"
ENV_FILE="${ENV_FILE:-${CONFIG_DIR}/${INSTANCE_ID}.env}"
STATE_DIR="${STATE_DIR:-/var/lib/comex-worker/${INSTANCE_ID}}"
HOME_CONFIG_DIR="${STATE_DIR}/.comex"
CONFIG_FILE="${CONFIG_FILE:-${HOME_CONFIG_DIR}/config.yaml}"
LOG_DIR="${LOG_DIR:-/var/log/comex-worker}"
LOG_FILE="${LOG_FILE:-${LOG_DIR}/${INSTANCE_ID}/comex-worker.log}"
ARTIFACTS_DIR="${ARTIFACTS_DIR:-${STATE_DIR}/artifacts}"
QUERIES_DIR="${QUERIES_DIR:-${CONFIG_DIR}/queries}"
CONFIG_SRC="${CONFIG_SRC:-${REPO_DIR}/config/examples/production.yaml}"
QUERIES_SRC="${QUERIES_SRC:-${REPO_DIR}/config/queries}"
WHEEL_PATH="${WHEEL_PATH:-}"
SKIP_START="${SKIP_START:-0}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.12 || command -v python3)}"

"${PYTHON_BIN}" - <<'PY'
import sys
if not (3, 12) <= sys.version_info[:2] < (3, 15):
    raise SystemExit("ComEx-Worker requires Python 3.12-3.14 (pyarrow wheels unavailable on 3.15)")
PY

if ! getent group "${SERVICE_GROUP}" >/dev/null 2>&1; then
  groupadd --system "${SERVICE_GROUP}"
fi
if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --gid "${SERVICE_GROUP}" --home-dir "${STATE_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

install -d -m 0755 -o root -g root "${CONFIG_DIR}" "${QUERIES_DIR}" "${CONFIG_DIR}/trust"
install -d -m 0700 -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" "${STATE_DIR}" "${HOME_CONFIG_DIR}/credentials" "${ARTIFACTS_DIR}"
install -d -m 0755 -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" "${HOME_CONFIG_DIR}"
install -d -m 0750 -o "${SERVICE_USER}" -g "${SERVICE_GROUP}" "${LOG_DIR}/${INSTANCE_ID}"
install -d -m 0755 "${INSTALL_DIR}"

if [[ ! -f "${CONFIG_FILE}" ]]; then
  install -m 0640 -o root -g "${SERVICE_GROUP}" "${CONFIG_SRC}" "${CONFIG_FILE}"
  echo "Installed example config ${CONFIG_FILE}; edit host.instance_id, paths, SQL host/objects before starting."
fi
for template in "${QUERIES_SRC}"/*.yaml; do
  [[ -e "${template}" ]] || continue
  if [[ ! -f "${QUERIES_DIR}/$(basename "${template}")" ]]; then
    install -m 0644 -o root -g root "${template}" "${QUERIES_DIR}/"
  fi
done

if [[ ! -f "${ENV_FILE}" ]]; then
  install -m 0600 -o root -g "${SERVICE_GROUP}" /dev/null "${ENV_FILE}"
  cat >"${ENV_FILE}" <<EOF
# Non-secret environment for comex-worker@${INSTANCE_ID}.service.
# Store the worker API key via 'comex-worker register'; never put it here or in the unit.
COMEX_INSTANCE=${INSTANCE_ID}
COMEX_WORKER_STATE_DIR=${STATE_DIR}
COMEX_WORKER_QUERIES_DIR=${QUERIES_DIR}
COMEX_WORKER_ARTIFACTS_DIR=${ARTIFACTS_DIR}
COMEX_WORKER_LOG_FILE=${LOG_FILE}
COMEX_WORKER_SERVICE_ACCOUNT=${SERVICE_USER}
COMEX_WORKER_SERVICE_GROUP=${SERVICE_GROUP}
HTTP_PROXY=
HTTPS_PROXY=
NO_PROXY=127.0.0.1,localhost
# SSL_CERT_FILE=/etc/comex-worker/trust/approved-ca-bundle.pem
COMEX_SQL_PASSWORD=
EOF
  echo "Created ${ENV_FILE}; set proxy/CA values and SQL secret, then enroll and start comex-worker@${INSTANCE_ID}."
fi

if [[ ! -x "${INSTALL_DIR}/venv/bin/python" ]]; then
  "${PYTHON_BIN}" -m venv "${INSTALL_DIR}/venv"
fi
if [[ -n "${WHEEL_PATH}" ]]; then
  "${INSTALL_DIR}/venv/bin/pip" install --no-cache-dir --upgrade "${WHEEL_PATH}"
else
  "${INSTALL_DIR}/venv/bin/pip" install --no-cache-dir --upgrade "${REPO_DIR}"
fi
chown -R root:root "${INSTALL_DIR}/venv"
chmod -R go-w "${INSTALL_DIR}/venv"

export COMEX_INSTANCE="${INSTANCE_ID}"
export COMEX_WORKER_STATE_DIR="${STATE_DIR}"
export COMEX_WORKER_QUERIES_DIR="${QUERIES_DIR}"
export COMEX_WORKER_ARTIFACTS_DIR="${ARTIFACTS_DIR}"
export COMEX_WORKER_LOG_FILE="${LOG_FILE}"
export COMEX_WORKER_SERVICE_ACCOUNT="${SERVICE_USER}"
export COMEX_WORKER_SERVICE_GROUP="${SERVICE_GROUP}"

"${INSTALL_DIR}/venv/bin/python" - "${CONFIG_FILE}" "${INSTANCE_ID}" <<'PY'
import sys
from comex_worker.core.config import load_config

config = load_config(sys.argv[1])
if config.host.instance_id != sys.argv[2]:
    raise SystemExit(
        f"config host.instance_id={config.host.instance_id!r} does not match INSTANCE_ID={sys.argv[2]!r}"
    )
PY
HOME="${STATE_DIR}" "${INSTALL_DIR}/venv/bin/comex-worker" config validate

if [[ ! -f "${CONFIG_DIR}/trust/approved-ca-bundle.pem" && ! -f /etc/ssl/certs/ca-certificates.crt ]]; then
  echo "WARNING: no approved corporate CA bundle was found; configure conductor.ca_bundle or SSL_CERT_FILE." >&2
fi

if [[ "${SKIP_START}" == "1" ]]; then
  HOME="${STATE_DIR}" "${INSTALL_DIR}/venv/bin/comex-worker" \
    service install --no-start \
    --env-file "${ENV_FILE}"
else
  HOME="${STATE_DIR}" "${INSTALL_DIR}/venv/bin/comex-worker" \
    service install \
    --env-file "${ENV_FILE}"
fi

echo "Installed comex-worker@${INSTANCE_ID}.service"
echo "Inspect with: systemctl status comex-worker@${INSTANCE_ID}.service"
echo "Logs: journalctl -u comex-worker@${INSTANCE_ID}.service -o cat"
