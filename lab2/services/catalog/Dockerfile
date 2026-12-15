# Build context: lab2/ (see compose.yaml)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
COPY platform/requirements.lock /tmp/requirements.lock
RUN pip install -r /tmp/requirements.lock
COPY platform /opt/platform
RUN pip install --no-deps /opt/platform
COPY services/catalog/app ./app
COPY services/catalog/migrations ./migrations
RUN useradd --system --uid 10001 svc
USER svc
ENV SERVICE_NAME=catalog PORT=8002
EXPOSE 8002
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
