# Hub image (CPU only): job API, SQLite, worker broker, evaluations, plus the hosted
# MCP server (`resona-mcp http`, run as its own container from this image). No GPU
# dependencies and no torch: transcription runs on approved pull workers; the only
# in-process model is Piper TTS (ONNX) for private /v1/audio/speech.
# ---- build ----
FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1

COPY --from=ghcr.io/astral-sh/uv:0.10.3 /uv /usr/local/bin/uv

WORKDIR /app

# Piper voices for private TTS, pinned by revision and SHA-256 (docs/server/coolify.md).
COPY packages/api/docker/ ./docker/
RUN python docker/fetch_piper_voices.py docker/piper-voices.json /app/piper-voices

COPY pyproject.toml uv.lock* ./
COPY packages/api/ ./packages/api/
COPY packages/asr-core/ ./packages/asr-core/
COPY packages/cloud-stt/ ./packages/cloud-stt/
COPY packages/cloud-tts/ ./packages/cloud-tts/
COPY packages/tts-local/ ./packages/tts-local/
COPY packages/postprocess/ ./packages/postprocess/
COPY packages/eval/ ./packages/eval/
COPY packages/job-core/ ./packages/job-core/
COPY packages/client/ ./packages/client/
COPY apps/resona-mcp/ ./apps/resona-mcp/
RUN uv sync --package resona-api --frozen --no-dev --no-editable --compile-bytecode \
    && uv sync --package resona-mcp --inexact --frozen --no-dev --no-editable --compile-bytecode
# The hub stays torch-free: fail the build when a dependency pulls it in.
RUN .venv/bin/python -c "import importlib.util as u, sys; sys.exit('torch in the hub image' if u.find_spec('torch') else 0)" \
    && .venv/bin/python -c "from resona_tts_local import installed_engines as i; e = i(); assert e == ['piper'], e"

# ---- runtime ----
FROM python:3.12-slim

# The release this image belongs to (tag without the leading "v"); reported by
# GET /v1/version and approved for every (profile, platform) tuple as the bundled release.
ARG RESONA_RELEASE_ID=""

LABEL org.opencontainers.image.title="resona-api"
LABEL org.opencontainers.image.description="Resona hub: org-scoped job API, SQLite, pull-worker broker and evaluations on :7000 (OpenAI-compatible /v1/audio routes); hosted MCP via resona-mcp http"
LABEL org.opencontainers.image.source="https://github.com/ecsplico/resona"
LABEL org.opencontainers.image.documentation="https://ecsplico.github.io/resona/"
# Resona itself is Apache-2.0; the image also bundles piper-tts (GPL-3.0-or-later) for private speech.
LABEL org.opencontainers.image.licenses="Apache-2.0 AND GPL-3.0-or-later"
LABEL org.opencontainers.image.vendor="Resona contributors"
LABEL org.opencontainers.image.version="${RESONA_RELEASE_ID}"

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV RESONA_RELEASE_ID="${RESONA_RELEASE_ID}"
ENV DATA_PATH=/data
# Baked voices only: the container filesystem is read-only, so nothing is downloaded at runtime.
ENV PIPER_VOICES_DIR=/opt/piper-voices
ENV PIPER_DOWNLOAD_VOICES=false

# ffmpeg decodes container audio (WebM/Ogg/MP4 from browsers) streamed to WS /v1/listen.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin resona \
    && mkdir -p /data && chown resona:resona /data

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/piper-voices /opt/piper-voices
ENV PATH="/app/.venv/bin:$PATH"

USER resona
VOLUME ["/data"]
EXPOSE 7000
CMD ["python", "-m", "resona_api.run"]
