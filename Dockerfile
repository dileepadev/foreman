# syntax=docker/dockerfile:1

# Build: uv and its cache stay in this stage.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /bin/
ENV UV_PYTHON_DOWNLOADS=0 UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
WORKDIR /app

# The dependencies first. They change less often than the source, so they are built less often.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --all-groups --no-group dev

COPY README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-editable --all-groups --no-group dev

# Run: Python, the environment and nothing else.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
RUN useradd --system --uid 1001 --home-dir /data foreman \
    && install --directory --owner=foreman --group=nogroup --mode=0750 /data
COPY --from=builder /app/.venv /app/.venv
WORKDIR /data
USER 1001

# Callers must authenticate here: the container cannot tell this machine from another one.
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    FOREMAN_ENV=prod \
    FOREMAN_RUN_STORE_URL=sqlite:////data/foreman.db \
    FOREMAN_TRACE_DIR=/data/traces \
    FOREMAN_WAREHOUSE_DIR=/data/warehouse \
    FOREMAN_AUDIT_LOG=/data/audit.jsonl
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request as r; r.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
CMD ["foreman", "serve", "--host", "0.0.0.0"]
