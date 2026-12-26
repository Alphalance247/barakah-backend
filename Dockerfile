FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DJANGO_SETTINGS_MODULE=config.settings.production

# Install ffmpeg/ffprobe for video duration probing, 120s auto-trim, and AI moderation frame/audio extraction
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first for better Docker layer caching
COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install -r requirements.txt

# Copy backend source code
COPY . .

# Build WhiteNoise compressed static asset manifest at image build time
# (inline build-only placeholders are never persisted in image ENV or runtime layers)
RUN DJANGO_SECRET_KEY="build-only-placeholder-secret-key-not-used-at-runtime-00000000" \
    DJANGO_ADMIN_PATH="build-only-admin/" \
    DATABASE_URL="postgresql://build:build@localhost:5432/build" \
    BREVO_API_KEY="build-only-placeholder-brevo-key" \
    python manage.py collectstatic --noinput

# Run as a non-root user
RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# Apply any pending migrations + DB cache table on boot, then start Uvicorn ASGI
CMD ["sh", "-c", "python manage.py migrate --noinput && python manage.py createcachetable && exec uvicorn config.asgi:application --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]
