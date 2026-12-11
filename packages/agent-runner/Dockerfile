ARG WORKDIR="/opt/app"

FROM docker.rcplus.io/python:3.13-slim AS agent-runner-build
ARG WORKDIR

ENV DEBIAN_FRONTEND=noninteractive
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONPYCACHEPREFIX="/tmp"

# Install uv package manager
COPY --from=ghcr.io/astral-sh/uv:0.7.15 /uv /uvx /bin/

WORKDIR ${WORKDIR}
COPY . .

# Clean any Python cache that might have been copied
RUN find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true && \
    find . -name "*.pyc" -delete 2>/dev/null || true && \
    find . -name "*.pyo" -delete 2>/dev/null || true

# Copy shared packages from named build contexts
COPY --from=ringier-a2a-sdk . ../ringier-a2a-sdk
COPY --from=agent-common . ../agent-common
COPY --from=object-storage . ../object-storage
# Gatana packages are an optional extra (ADR-0018). Installed by default; build with
# --build-arg GATANA_EXTRA= for an image without them.
ARG GATANA_EXTRA=gatana
# Install dependencies
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev ${GATANA_EXTRA:+--extra ${GATANA_EXTRA}}

FROM docker.rcplus.io/python:3.13-slim AS agent-runner-runtime
LABEL org.opencontainers.image.source=https://github.com/ringier-data/nannos
ARG WORKDIR
ARG API_PORT
ENV API_PORT=${API_PORT}

WORKDIR ${WORKDIR}
COPY --from=agent-runner-build ${WORKDIR}/../ringier-a2a-sdk ../ringier-a2a-sdk
COPY --from=agent-runner-build ${WORKDIR}/../agent-common ../agent-common
COPY --from=agent-runner-build ${WORKDIR}/../object-storage ../object-storage
COPY --from=agent-runner-build ${WORKDIR} .

CMD ["/bin/sh", "-c", "./.venv/bin/python -m main --port ${API_PORT}"]
