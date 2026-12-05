# Stage 1: сборка нативного TypeScript-фронтенда (Vite)
FROM node:22-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package.json frontend/tsconfig.json frontend/vite.config.ts frontend/index.html ./
RUN npm install
COPY frontend/src ./src
RUN npm run build

# Stage 2: Python-бэкенд (FastAPI + Uvicorn + FinOps Agent + MCP)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY data ./data
COPY tests/fixtures ./tests/fixtures
COPY --from=frontend-builder /frontend/dist ./frontend/dist

RUN pip install --upgrade pip \
    && pip install .

# Запускаем приложение от непривилегированного пользователя
RUN useradd --create-home --shell /bin/bash finops \
    && chown -R finops:finops /app
USER finops

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["uvicorn", "finops.api.server:app", "--host", "0.0.0.0", "--port", "8000"]
