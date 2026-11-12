# Incident Response Agents control plane image (api / orchestrator / worker / executor share it; the command selects the role).
FROM node:22-alpine AS dashboard
WORKDIR /dashboard
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/ ./
RUN npm run build

FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.12.22 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev
COPY src/ ./src/
RUN uv sync --frozen --no-dev
COPY evals/ ./evals/
COPY lab/scenarios/ ./lab/scenarios/
COPY --from=dashboard /dashboard/dist ./dashboard/dist

ENV INCIDENT_AGENTS_DASHBOARD_DIR=/app/dashboard/dist
RUN useradd --system --uid 10001 incident-agents
USER incident-agents
EXPOSE 8000 9100
CMD ["incident-agents", "api"]
