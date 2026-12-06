FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 TZ=Asia/Bangkok \
    UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
 && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
COPY config.yaml ./
RUN uv sync --frozen --no-dev

# no secrets in the image: .env is passed at runtime by compose (env_file) and never copied
RUN useradd --create-home --uid 10001 bot && mkdir -p /app/data /app/reports && chown -R bot /app/data /app/reports
USER bot
ENV PATH="/app/.venv/bin:$PATH" HOST=0.0.0.0 PORT=8000 DB_PATH=/app/data/meme_agents.db REPORTS_DIR=/app/reports
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health',timeout=4).status==200 else 1)"
CMD ["python", "-m", "meme_agents", "serve"]
