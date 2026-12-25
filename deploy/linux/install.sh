#!/usr/bin/env bash
# Install ComEx-Worker as a dedicated least-privilege systemd service.
# Run as root after preparing configuration, environment secrets and CA trust.
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run as root (sudo ./deploy/linux/install.sh)" >&2
  exit 1
fi

REPO_DIR="${REPO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
SERVICE_USER="${SERVICE_USER:-comex-worker}"
INSTALL_DIR="${INSTALL_DIR:-/opt/comex-worker}"
CONFIG_DIR="${CONFIG_DIR:-/etc/comex-worker}"
STATE_DIR="${STATE_DIR:-/var/lib/comex-worker}"
LOG_DIR="${LOG_DIR:-/var/log/comex-worker}"
ENV_FILE="${ENV_FILE:-${CONFIG_DIR}/comex-worker.env}"
CONFIG_SRC="${CONFIG_SRC:-${REPO_DIR}/config/examples/production.yaml}"
QUERIES_SRC="${QUERIES_SRC:-${REPO_DIR}/config/queries}"
WHEEL_PATH="${WHEEL_PATH:-}"
SKIP_START="${SKIP_START:-0}"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3.12 || command -v python3)}"

"${PYTHON_BIN}" - <<'PY'
import sys
if sys.version_info < (3, 12):
    raise SystemExit("ComEx-Worker requires Python 3.12 or newer")
PY

if ! id "${SERVICE_USER}" >/dev/null 2>&1; then
  useradd --system --home-dir "${STATE_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"
fi

install -d -m 0750 -o root -g "${SERVICE_USER}" "${CONFIG_DIR}" "${CONFIG_DIR}/queries" "${CONFIG_DIR}/trust"
install -d -m 0750 -o "${SERVICE_USER}" -g "${SERVICE_USER}" "${STATE_DIR}" "${LOG_DIR}" "${STATE_DIR}/artifacts"
install -d -m 0755 "${INSTALL_DIR}"

if [[ ! -f "${CONFIG_DIR}/comex-worker.yaml" ]]; then
  install -m 0640 -o root -g "${SERVICE_USER}" "${CONFIG_SRC}" "${CONFIG_DIR}/comex-worker.yaml"
  echo "Installed example config ${CONFIG_DIR}/comex-worker.yaml; edit SQL host/objects before starting."
fi
for template in "${QUERIES_SRC}"/*.yaml; do
  [[ -e "${template}" ]] || continue
  if [[ ! -f "${CONFIG_DIR}/queries/$(basename "${template}")" ]]; then
    install -m 0640 -o root -g "${SERVICE_USER}" "${template}" "${CONFIG_DIR}/queries/"
  fi
done

if [[ ! -f "${ENV_FILE}" ]]; then
  install -m 0640 -o root -g "${SERVICE_USER}" /dev/null "${ENV_FILE}"
  cat >"${ENV_FILE}" <<'EOF'
# Fill these values before starting the service. Never commit this file.
COMEX_WORKER_PASSWORD=
COMEX_SQL_PASSWORD=
HTTP_PROXY=
HTTPS_PROXY=
NO_PROXY=127.0.0.1,localhost
# SSL_CERT_FILE=/etc/comex-worker/trust/approved-ca-bundle.pem
EOF
  echo "Created ${ENV_FILE}; set secrets and proxy values, then restart comex-worker."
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

"${INSTALL_DIR}/venv/bin/comex-worker" \
  --config "${CONFIG_DIR}/comex-worker.yaml" \
  config validate

if [[ ! -f "${CONFIG_DIR}/trust/approved-ca-bundle.pem" ]]; then
  echo "WARNING: ${CONFIG_DIR}/trust/approved-ca-bundle.pem is missing." >&2
  echo "Install the approved corporate CA bundle before starting the service." >&2
fi

if [[ "${SKIP_START}" == "1" ]]; then
  "${INSTALL_DIR}/venv/bin/comex-worker" \
    --config "${CONFIG_DIR}/comex-worker.yaml" \
    service install --no-start \
    --env-file "${ENV_FILE}"
else
  "${INSTALL_DIR}/venv/bin/comex-worker" \
    --config "${CONFIG_DIR}/comex-worker.yaml" \
    service install \
    --env-file "${ENV_FILE}"
fi

echo "Installed comex-worker. Inspect with: systemctl status comex-worker"
echo "Logs: journalctl -u comex-worker -o cat"
