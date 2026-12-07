# syntax=docker/dockerfile:1

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./
COPY packages/shared ./packages/shared
COPY services/mcp-analysis ./services/mcp-analysis

RUN uv sync --frozen --no-dev --package reviewmesh-mcp-analysis

FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /sandbox && chown 10001:10001 /sandbox

COPY --from=builder --chown=10001:10001 /app/.venv /app/.venv
COPY --from=builder --chown=10001:10001 /app/packages/shared /app/packages/shared
COPY --from=builder --chown=10001:10001 /app/services/mcp-analysis /app/services/mcp-analysis

USER 10001

EXPOSE 8010

CMD ["uvicorn", "mcp_analysis.app:app", "--host", "0.0.0.0", "--port", "8010"]
