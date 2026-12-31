# Dependencies and application code are kept in separate layers, so that upgrading
# to a release with the same dependencies only downloads the (tiny) code layer.

# ------------------------------------------------------------------------------
# 1. Workspace manifests only, so that code changes don't invalidate the dependencies
# ------------------------------------------------------------------------------
FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim AS manifests
WORKDIR /src
COPY . .
RUN mkdir /out && cp uv.lock /out/ \
    && find . -name pyproject.toml -exec install -D {} /out/{} \;

# ------------------------------------------------------------------------------
# 2. Third-party dependencies
# ------------------------------------------------------------------------------
FROM ghcr.io/astral-sh/uv:python3.11-bookworm-slim AS deps
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_HTTP_TIMEOUT=300
WORKDIR /app
COPY --from=manifests /out/ ./
# The cache speeds up rebuilds and is not part of the image
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package ambyte-audit

# ------------------------------------------------------------------------------
# 3. Runtime
# ------------------------------------------------------------------------------
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH="/app/apps/audit-log:/app/schemas"

COPY --from=deps /app/.venv /app/.venv

COPY schemas/ /app/schemas/
COPY apps/audit-log/ /app/apps/audit-log/
# The database models are owned by the control plane
COPY apps/control_plane_api/src/db/ /app/apps/audit-log/src/db/

WORKDIR /app/apps/audit-log

# Health check port
EXPOSE 8002

CMD ["python", "-m", "src.main"]
