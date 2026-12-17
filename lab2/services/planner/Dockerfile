# Build context: lab2/ (docker build -f lab2/services/planner/Dockerfile lab2)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
COPY platform/requirements.lock /tmp/requirements.lock
COPY services/planner/requirements.lock /tmp/requirements-planner.lock
RUN pip install -r /tmp/requirements.lock -r /tmp/requirements-planner.lock
COPY platform /opt/platform
RUN pip install --no-deps /opt/platform
COPY services/planner/app ./app
COPY services/planner/migrations ./migrations
RUN useradd --system --uid 10001 svc
USER svc
# Dependencies (ROUTING_URL, CATALOG_URL, VEHICLE_URL, AUTH_TOKEN_URL, RABBITMQ_URL) and the
# service client secret come from the environment; see services/planner/README.md.
ENV SERVICE_NAME=planner PORT=8005
EXPOSE 8005
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
