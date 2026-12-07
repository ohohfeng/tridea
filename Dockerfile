FROM node:22-alpine AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.13-slim AS runtime
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 10001 --create-home tridea \
 && mkdir -p /data/inbox /data/generated /data/derived /data/archive /data/pending-delete \
 && chown -R tridea:tridea /data
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TRIDEA_DB_PATH=/data/tridea.db \
    DOCS_OUTPUT_DIR=/data/generated \
    TRIDEA_REQ_STORE_DIR=/data/derived \
    TRIDEA_SCAN_ROOT=/data/inbox \
    TRIDEA_ARCHIVE_ROOT=/data/archive \
    TRIDEA_PENDING_DELETE_DIR=/data/pending-delete \
    TRIDEA_BACKGROUND_TASKS=0 \
    TRIDEA_FILE_EXECUTOR=0 \
    TRIDEA_ISSUE_INDEX_REFRESH=0 \
    TRIDEA_REQ_DERIVATION_SYNC=0
COPY backend/requirements.txt ./backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt
COPY backend/ ./backend/
COPY --from=frontend-build /app/frontend/dist ./frontend/dist
ENV TRIDEA_FRONTEND_DIST=/app/frontend/dist
USER tridea
EXPOSE 8010
HEALTHCHECK --interval=30s --timeout=3s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8010/api/health/ready', timeout=2)"
WORKDIR /app/backend
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8010"]
