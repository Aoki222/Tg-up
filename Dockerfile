# --- 前端 ---
FROM node:22-alpine AS frontend
WORKDIR /web
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm run build

# --- Go 上传引擎 ---
FROM golang:1.24-alpine AS go-engine
WORKDIR /engine
COPY engine/ ./
RUN go mod tidy && CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o /tgup-engine ./cmd/tgup-engine

# --- 运行镜像 ---
FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
COPY upload.toml.example docker-entrypoint.sh ./
COPY --from=frontend /web/dist ./frontend/dist
COPY --from=go-engine /tgup-engine /usr/local/bin/tgup-engine

RUN chmod +x /usr/local/bin/tgup-engine /app/docker-entrypoint.sh \
    && uv sync --frozen --no-dev

ARG BUILD_SHA="local_dev"

ENV PYTHONUNBUFFERED=1 \
    API_HOST=0.0.0.0 \
    API_PORT=8421 \
    APP_VERSION=${BUILD_SHA} \
    PATH="/app/.venv/bin:$PATH"

EXPOSE 8421
ENTRYPOINT ["/app/docker-entrypoint.sh"]

