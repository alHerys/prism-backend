# PRISM backend image. The same image runs on a Mac (docker compose) and on hosting.
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# The Form A5 PDF worker watches its own memory through /bin/ps (procps).
RUN apt-get update \
    && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY alembic.ini .
COPY migrations ./migrations
COPY app ./app

RUN useradd --system --uid 10001 --home-dir /app prism \
    && mkdir -p /app/.runtime/uploads \
    && chown -R prism /app/.runtime
USER prism

ENV PRISM_UPLOAD_ROOT=/app/.runtime/uploads
EXPOSE 8000

# Migrations run before the server starts; a failed migration stops the container.
# Trusted proxy addresses for X-Forwarded-* come from FORWARDED_ALLOW_IPS (uvicorn).
CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000 --proxy-headers"]
