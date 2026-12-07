ARG WORKDIR="/opt/app"

FROM zhaowde/rambler:5.4.0-rag2 AS rambler-source

# Build: the service and its dependencies (ringier-a2a-sdk from the named build context).
FROM docker.rcplus.io/python:3.13-slim AS builder
ARG WORKDIR

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPYCACHEPREFIX="/tmp"

COPY --from=ghcr.io/astral-sh/uv:0.7.15 /uv /uvx /bin/

WORKDIR ${WORKDIR}
COPY . .
RUN find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true && \
    find . -name "*.pyc" -delete 2>/dev/null || true && \
    find . -name "*.pyo" -delete 2>/dev/null || true
COPY --from=ringier-a2a-sdk . ../ringier-a2a-sdk
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev

# Runtime: migrations (rambler, in the service's own schema) then uvicorn on API_PORT (8080).
FROM docker.rcplus.io/python:3.13-slim AS runtime
LABEL org.opencontainers.image.source=https://github.com/ringier-data/nannos
ARG WORKDIR
ENV API_PORT=8080
ENV PYTHONUNBUFFERED=1

# psql: migrate.sh creates the schema before rambler runs.
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/*

COPY --from=rambler-source /rambler /usr/local/bin/rambler
RUN chmod +x /usr/local/bin/rambler

WORKDIR ${WORKDIR}
COPY --from=builder ${WORKDIR}/../ringier-a2a-sdk ../ringier-a2a-sdk
COPY --from=builder ${WORKDIR} .

COPY sqlmigrations/ddl /migrations
COPY sqlmigrations/migrate.sh ./migrate.sh
RUN chmod +x ./migrate.sh ./entrypoint.sh

ENV RAMBLER_DRIVER=postgresql
ENV RAMBLER_PROTOCOL=tcp
ENV RAMBLER_DIRECTORY=/migrations
ENV RAMBLER_TABLE=migrations
ENV RAMBLER_SSLMODE=require

USER 1000
EXPOSE 8080
ENTRYPOINT ["./entrypoint.sh"]
