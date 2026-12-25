# syntax=docker/dockerfile:1
# Two-stage build, standardised on Python 3.15 (pyproject.toml requires-python,
# CI test matrix):
#   builder — the uv image provides uv + Python 3.15 and creates the venv from the
#             lockfile.
#   runtime — the official slim Python image carries ONLY Python, the finished
#             venv, and the app code: no uv toolchain, no build cache, no compiler.
# The venv stays valid across the stages because both images provide CPython at
# /usr/local/bin/python3.15 (UV_PYTHON below makes that contract explicit — if the
# uv image ever moves its interpreter, the build fails here instead of shipping a
# broken runtime).
#
# Pin BOTH base images by multi-arch (amd64/arm64) index digest — never a floating
# tag. After bumping a tag, re-pin the digest with:
#   docker buildx imagetools inspect <image:tag>

# --- builder ---------------------------------------------------------------
FROM ghcr.io/astral-sh/uv:0.13.6-python3.15-trixie-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.15

WORKDIR /app

# Dependencies first (cached layer), without the project itself.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --no-dev

# Then the application code, and install the project itself.
COPY src ./src
COPY server.py README.md LICENSE ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# --- runtime ---------------------------------------------------------------
FROM python:3.15-slim

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 app

WORKDIR /app
# Only the finished artifacts cross the stage boundary.
COPY --from=builder --chown=app:app /app/.venv /app/.venv
COPY --chown=app:app src ./src
COPY --chown=app:app server.py README.md LICENSE ./

USER app
ENV PATH="/app/.venv/bin:$PATH"

# Inside a container the loopback default is useless — bind to all interfaces and
# let the container's published port (and any reverse proxy) control exposure.
ENV MCP_TRANSPORT=http \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8000 \
    MCP_PATH=/mcp \
    BOOKLORE_URL=http://localhost:6060 \
    LOG_LEVEL=INFO \
    LOG_FORMAT=json

EXPOSE 8000

# Liveness: confirm the MCP server is accepting connections on its port.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os,socket; socket.create_connection(('127.0.0.1', int(os.environ.get('MCP_PORT','8000'))), timeout=3)" || exit 1

# Credentials are supplied at runtime (docker run --env-file .env).
CMD ["booklore-mcp"]
