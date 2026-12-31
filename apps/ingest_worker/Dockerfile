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
    uv sync --frozen --no-dev --no-install-workspace --package ambyte-ingest

# ------------------------------------------------------------------------------
# 3. Runtime
# ------------------------------------------------------------------------------
FROM python:3.11-slim-bookworm

# - libmagic1: file type detection
# - poppler-utils: renders PDF pages into images
# - tesseract-ocr: extracts text from scanned documents
RUN apt-get update && apt-get install -y --no-install-recommends \
    libmagic1 \
    poppler-utils \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

# Layout models and tokenizers (~350 MB) are downloaded on first use.
# Mount a volume on /models to keep them when the container is replaced.
ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONPATH="/app/apps/ingest_worker:/app/schemas" \
    HF_HOME=/models/huggingface \
    NLTK_DATA=/models/nltk_data \
    TIKTOKEN_CACHE_DIR=/models/tiktoken
RUN mkdir -p /models/huggingface /models/nltk_data /models/tiktoken

COPY --from=deps /app/.venv /app/.venv

COPY schemas/ /app/schemas/
COPY apps/ingest_worker/ /app/apps/ingest_worker/

WORKDIR /app/apps/ingest_worker

EXPOSE 8000

CMD ["uvicorn", "ingest_worker.main:app", "--host", "0.0.0.0", "--port", "8000"]
