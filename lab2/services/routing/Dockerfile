# Build context: lab2/ (docker build -f lab2/services/routing/Dockerfile lab2)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
COPY platform/requirements.lock /tmp/requirements.lock
RUN pip install -r /tmp/requirements.lock
COPY platform /opt/platform
RUN pip install --no-deps /opt/platform
COPY services/routing/app ./app
COPY services/routing/fixtures ./fixtures
RUN useradd --system --uid 10001 svc
USER svc
# No database. ROUTING_ENGINE (osrm|fixture) and OSRM_URL or ROUTING_FIXTURE_FILE come from
# the environment; see services/routing/README.md.
ENV SERVICE_NAME=routing PORT=8003
EXPOSE 8003
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
