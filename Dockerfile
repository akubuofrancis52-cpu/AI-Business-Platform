# Production image for the ELYRO Flask application.
# Build context is the repository root; runtime code is in ./backend.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=80

WORKDIR /app

# PostgreSQL client tools are included for the documented backup/restore
# operations. Verify client/server major-version compatibility before use.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt /app/requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r /app/requirements.txt

COPY backend/ /app/

# The instance directory is the only application-local directory intended
# for a persistent volume. Production database state lives in PostgreSQL.
RUN mkdir -p /app/instance \
    && groupadd --system app \
    && useradd --system --gid app --home-dir /app --shell /usr/sbin/nologin app \
    && chown -R app:app /app

USER app

EXPOSE 80
STOPSIGNAL SIGTERM

# Readiness intentionally checks PostgreSQL as well as process startup.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import os, urllib.request; port = int(os.environ.get('PORT', '80')); urllib.request.urlopen(f'http://127.0.0.1:{port}/health/ready', timeout=4)" || exit 1

CMD ["gunicorn", "--config", "gunicorn.conf.py", "wsgi:app"]
