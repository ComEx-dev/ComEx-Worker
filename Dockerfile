# syntax=docker/dockerfile:1.7
# Production image. Base images are pinned by multi-arch digest; refresh both
# pins deliberately and run the CI build/security gates on every bump.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.10@sha256:2bb3ebca0a796a155094a27773d290c4b074572e6107f171d88d086682fd2500

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS builder
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_NO_PROGRESS=1
COPY --from=uv /uv /uvx /bin/
WORKDIR /build
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM ${PYTHON_IMAGE} AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PATH="/opt/venv/bin:${PATH}" \
    HOME=/var/lib/comex-worker \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    AWS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
    COMEX_WORKER_CREDENTIAL_PATH=/var/lib/comex-worker/credentials/credential.json

# Microsoft ODBC Driver 18 for SQL Server, unixODBC, tini and CA roots.
# curl/gnupg are build-time only and removed after the driver is installed.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      ca-certificates curl gnupg unixodbc tini \
    && install -d -m 0755 /usr/share/keyrings \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
      | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list \
      > /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 \
    && apt-get purge -y --auto-remove curl gnupg \
    && rm -f /etc/apt/sources.list.d/mssql-release.list \
      /usr/share/keyrings/microsoft-prod.gpg \
    && rm -rf /var/lib/apt/lists/*

# Non-root runtime user and writable mountpoints. Empty named volumes inherit
# these ownership/modes; bind mounts must be chowned by the operator.
RUN groupadd --gid 10001 comex \
    && useradd --uid 10001 --gid comex --no-create-home --shell /usr/sbin/nologin comex \
    && install -d -o comex -g comex -m 0750 \
      /etc/comex-worker /etc/comex-worker/queries \
      /var/lib/comex-worker /var/log/comex-worker \
    && install -d -o comex -g comex -m 0700 /var/lib/comex-worker/credentials \
    && install -d -o comex -g comex -m 0750 /var/lib/comex-worker/.comex \
    && install -o comex -g comex -m 0640 /dev/null /var/lib/comex-worker/.comex/config.yaml

COPY --from=builder /opt/venv /opt/venv

USER 10001:10001
WORKDIR /var/lib/comex-worker
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD ["comex-worker", "host", "status", "--check"]

ENTRYPOINT ["tini", "-g", "--"]
CMD ["comex-worker", "supervisor", "run"]
