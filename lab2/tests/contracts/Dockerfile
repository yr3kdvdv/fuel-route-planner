# Test tools image (make test, make contracts): the catalog image plus pinned validators.
# Build context: lab2/. The base is built first by the Makefile (frp/catalog:dev).
ARG BASE=frp/catalog:dev
FROM ${BASE}
USER root
COPY tests/contracts/requirements.lock /tmp/requirements-contracts.lock
RUN pip install --no-deps -r /tmp/requirements-contracts.lock
USER svc
