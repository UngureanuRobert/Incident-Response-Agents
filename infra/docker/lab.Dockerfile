# One image for every lab component (services, lab platform, load generator).
# Each release tag differs only by the APP_VERSION baked in at build time.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.12.22 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY lab/pyproject.toml lab/uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY lab/ ./

ARG APP_VERSION=0.0.0
ENV APP_VERSION=${APP_VERSION}
EXPOSE 8000
CMD ["python", "-m", "services.run"]
