# Logforge API, ingest worker and receivers (one image; LOGFORGE_ROLE and the command choose).
#
#   production (default): no compiler, non-root (uid 10001), the code read-only to the process,
#                         no reload. Runs with a read-only root filesystem: only /tmp and
#                         /var/lib/logforge (the dead-letter queue) are written, the chart mounts
#                         an emptyDir on each. docs/deployment.md#hardened-images
#   development:          the dependencies plus a compiler, code mounted from the host and reloaded
#                         (infra/docker/compose.yml)

FROM python:3.12-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc \
    && rm -rf /var/lib/apt/lists/*
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
COPY requirements.txt .
# Into a prefix the production stage copies to /usr/local, where a plain pip install puts them: the
# image's layout stays that of a standard Python image.
RUN pip install --prefix=/install -r requirements.txt && cp -a /install/. /usr/local/

FROM build AS development
WORKDIR /app
COPY . .
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--lifespan", "on", "--reload"]

FROM python:3.12-slim AS production
# Security updates for the base image's packages, nothing else installed.
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 logforge \
    && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin logforge \
    && mkdir -p /var/lib/logforge/dlq && chown -R 10001:10001 /var/lib/logforge
COPY --from=build /install /usr/local
WORKDIR /app
# Owned by root: the process can read the code but not change it.
COPY --chown=root:root . .
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    LOGFORGE_DLQ_DIR=/var/lib/logforge/dlq
USER 10001:10001
EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080", "--lifespan", "on"]
