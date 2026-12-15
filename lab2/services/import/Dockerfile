# Build context: lab2/ (see compose.yaml)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
# libosmium (inside the osmium wheel) links against the system expat library.
RUN apt-get update && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*
COPY platform/requirements.lock /tmp/requirements.lock
COPY services/import/requirements.lock /tmp/requirements-import.lock
RUN pip install -r /tmp/requirements.lock -r /tmp/requirements-import.lock
COPY platform /opt/platform
RUN pip install --no-deps /opt/platform
COPY services/import/app ./app
COPY services/import/migrations ./migrations
RUN useradd --system --uid 10001 svc && mkdir -p /tmp/import && chown svc /tmp/import
USER svc
ENV SERVICE_NAME=import PORT=8001 IMPORT_WORK_DIR=/tmp/import
EXPOSE 8001
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
