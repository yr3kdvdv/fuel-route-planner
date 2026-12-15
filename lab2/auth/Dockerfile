# Build context: lab2/ (see compose.yaml)
FROM python:3.12-slim-bookworm
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /srv
COPY platform/requirements.lock /tmp/requirements.lock
RUN pip install -r /tmp/requirements.lock
COPY platform /opt/platform
RUN pip install --no-deps /opt/platform
COPY auth/app ./app
RUN useradd --system --uid 10001 svc
USER svc
ENV SERVICE_NAME=auth PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --no-access-log"]
