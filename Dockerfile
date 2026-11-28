# --- web UI -----------------------------------------------------------------------------
FROM node:22-alpine AS frontend
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# --- app --------------------------------------------------------------------------------
FROM python:3.13-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SONNENWERK_DATA_DIR=/data \
    PORT=8080
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY sonnenwerk/ ./sonnenwerk/
COPY --from=frontend /build/sonnenwerk/static ./sonnenwerk/static
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin sonnenwerk && mkdir -p /data && chown 1000 /data
USER 1000
VOLUME ["/data"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os,sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('PORT', '8080'), timeout=4).status == 200 else 1)"
# web app + engine; the simulator runs from the same image: python -m sonnenwerk.simulator
CMD ["python", "-m", "sonnenwerk"]
