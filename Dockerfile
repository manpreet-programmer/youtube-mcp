FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    YT_MCP_TOKEN_FILE=/data/token.json \
    YT_MCP_HTTP_HOST=0.0.0.0 \
    YT_MCP_HTTP_PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY yt_mcp ./yt_mcp

# Persist the token here (mount a volume, or use YT_MCP_TOKEN_JSON instead).
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status==200 else 1)"

CMD ["python", "-m", "yt_mcp", "--transport", "http"]
