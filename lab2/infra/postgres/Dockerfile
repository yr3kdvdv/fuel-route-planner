# postgis/postgis publishes amd64 only (checked 2026-12-15), which would run under
# emulation on Apple Silicon. Official postgres has linux/arm64; PostGIS comes from PGDG.
# The PGDG PostGIS build must match the server minor: postgis 3.7.0 needs 17.12
# (with 17.7: "undefined symbol: heap_datum_check"). Bump both together.
FROM postgres:17.12-bookworm
ARG POSTGIS_VERSION=3.7.0+dfsg-3.pgdg12+1
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-17-postgis-3=${POSTGIS_VERSION} \
 && apt-get clean \
 && find /var/lib/apt/lists -type f -delete
COPY initdb/ /docker-entrypoint-initdb.d/
