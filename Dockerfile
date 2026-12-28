FROM python:3.12-slim

# Must match the owner of the mounted .env and of the formularze_tmp volume (docs/P3_OPERATIONS.md).
ARG APP_UID=10001
ARG APP_GID=10001

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV FLASK_ENV=production
ENV FLASK_DEBUG=false
ENV TEMP_DIR=/tmp/formularze
# Outside /root, so the unprivileged user can read it.
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    fonts-dejavu \
    fonts-liberation \
    shared-mime-info \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# Wheels only: no compiler in the image and no build scripts run as root.
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# What is allowed in: .dockerignore. The files stay owned by root, so the application cannot change its code.
COPY . .

# A new formularze_tmp volume takes over the owner of this directory.
RUN groupadd --gid "$APP_GID" app \
    && useradd --uid "$APP_UID" --gid "$APP_GID" --no-create-home --home-dir /tmp --shell /usr/sbin/nologin app \
    && install -d -o "$APP_UID" -g "$APP_GID" -m 0750 /tmp/formularze

ENV HOME=/tmp
USER ${APP_UID}:${APP_GID}

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/live || exit 1

# %(U)s zamiast %(r)s i bez %(f)s: adresy uczestnika mają token w query string (SEC-021).
CMD ["gunicorn", "wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--timeout", "120", "--access-logfile", "-", "--access-logformat", "%(h)s %(t)s \"%(m)s %(U)s %(H)s\" %(s)s %(b)s \"%(a)s\"", "--error-logfile", "-"]
