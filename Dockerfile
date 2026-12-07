# Stage 1: Build React + TypeScript frontend
FROM node:20-alpine AS frontend-builder
WORKDIR /ui
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Hardened Python + FastAPI server
FROM python:3.11-slim
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir --default-timeout=300 --retries 10 -r requirements.txt
COPY engine.py app.py ./
COPY --from=frontend-builder /ui/dist ./frontend/dist

RUN useradd --create-home --shell /usr/sbin/nologin svuser \
    && mkdir -p /data \
    && chown -R svuser:svuser /data /app

USER svuser

ENV SPLITVAULT_DATA_DIR=/data
ENV NUMBA_CACHE_DIR=/tmp/numba_cache
EXPOSE 8000

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]