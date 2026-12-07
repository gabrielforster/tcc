# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.12-slim-trixie

# Pinned image keeps the uv version next to the lockfile it reads.
FROM ghcr.io/astral-sh/uv:0.13.4 AS uv


FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv

# copy: the cache mount is another filesystem. Base interpreter only, so the venv's
# `python` symlink still resolves in the runtime stage.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12 \
    UV_FROZEN=1 \
    UV_NO_DEV=1

WORKDIR /app

# `ml` is required to unpickle the champion. Excluded: nvidia-nccl (multi-GPU only) and
# shap/numba/llvmlite (only `collection explain`, run from a checkout).
ARG UV_SYNC_ARGS="--extra api --extra call --extra voice --extra llm --extra rag --extra ml \
    --extra otel \
    --no-install-package nvidia-nccl-cu13 \
    --no-install-package shap --no-install-package numba --no-install-package llvmlite"

# Dependencies first, so this layer changes with uv.lock, not with source.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --no-install-project ${UV_SYNC_ARGS}

# Editable so `config.ROOT` stays /app, where knowledge/, migrations/ and data/ live.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync ${UV_SYNC_ARGS}


FROM build AS weights
# Models baked in so startup needs no network; cache mounts avoid refetching on lockfile changes.
RUN --mount=type=cache,target=/cache/huggingface \
    --mount=type=cache,target=/cache/voices \
    HF_HOME=/cache/huggingface /app/.venv/bin/python -c "\
from faster_whisper import download_model; \
from sentence_transformers import SentenceTransformer; \
from collection.config import settings; \
SentenceTransformer(settings.embedding_model); \
download_model('small')" \
    && /app/.venv/bin/python -m piper.download_voices \
        --download-dir /cache/voices pt_BR-faber-medium \
    && mkdir -p /opt/models/voices \
    && cp -a /cache/huggingface /opt/models/huggingface \
    && cp -a /cache/voices/pt_BR-faber-medium.onnx /cache/voices/pt_BR-faber-medium.onnx.json \
        /opt/models/voices/


FROM ${PYTHON_IMAGE} AS runtime

# libgomp: OpenMP runtime for LightGBM and XGBoost, missing from the slim base.
# upgrade: the base image's own packages (openssl, zstd) trail Debian's security fixes.
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# Fixed UID so a bind-mounted directory can be chowned to it from the host.
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --create-home --home-dir /home/app app

WORKDIR /app
COPY --from=weights /opt/models /opt/models
COPY --from=build /app/.venv /app/.venv
COPY alembic.ini pyproject.toml ./
COPY migrations ./migrations
COPY knowledge ./knowledge
COPY src ./src
RUN mkdir -p data/calls && chown -R app:app data

# HF_HUB_OFFLINE: a cache miss is a bug, not a download at request time.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/opt/models/huggingface \
    HF_HUB_OFFLINE=1 \
    DIR_VOICES=/opt/models/voices \
    COLLECTION_HOST=0.0.0.0

USER app
EXPOSE 8000 8100

# Last, so a new commit reuses every layer above.
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

CMD ["collection", "serve"]
