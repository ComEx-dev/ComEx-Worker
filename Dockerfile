# syntax=docker/dockerfile:1.7
# Production-shaped image. Pin base images by digest in controlled builds.
ARG PYTHON_IMAGE=python:3.12-slim-bookworm
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.10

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
    PATH="/opt/venv/bin:${PATH}"

# Microsoft ODBC Driver 18 for SQL Server + unixODBC + tini for signal forwarding.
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
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 comex \
    && useradd --uid 10001 --gid comex --no-create-home --shell /usr/sbin/nologin comex \
    && install -d -o comex -g comex -m 0750 \
      /etc/comex-worker /etc/comex-worker/queries \
      /var/lib/comex-worker /var/log/comex-worker

COPY --from=builder /opt/venv /opt/venv

USER 10001:10001
WORKDIR /var/lib/comex-worker
EXPOSE 8765
VOLUME ["/etc/comex-worker", "/var/lib/comex-worker", "/var/log/comex-worker"]

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
  CMD ["comex-worker", "--config", "/etc/comex-worker/comex-worker.yaml", "host", "status", "--check"]

ENTRYPOINT ["tini", "-g", "--"]
CMD ["comex-worker", "--config", "/etc/comex-worker/comex-worker.yaml", "supervisor", "run"]
