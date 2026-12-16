#!/bin/sh
# make test (import part): live import AND catalog processes + throwaway PostgreSQL/PostGIS.
# One database server in tmpfs on its own Docker network, with the same init script and roles
# as compose (import_svc owns import_db, catalog_svc owns catalog_db). It does not touch the
# frp project, its containers or volumes. Passwords are random per run and never printed.
# The test container runs: the import from its image (/srv), the catalog from its source
# (/catalog, same platform libraries), a stub access component, a stub "Geofabrik" that
# serves the test sample, and a fault proxy between import and catalog.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../../.." && pwd)"
run="frp-import-test-$$"
envfile="$(mktemp)"
cleanup() {
  "$DOCKER" rm -f "$run-pg" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -f "$envfile"
}
trap cleanup EXIT INT TERM

"$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
"$DOCKER" build -q -f "$root/lab2/services/import/Dockerfile" -t frp/import:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" --build-arg BASE=frp/import:dev \
  -t frp/import-test:dev "$root/lab2" >/dev/null

umask 077
pw() { openssl rand -hex 16; }
import_pw="$(pw)"; catalog_pw="$(pw)"
{
  echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$import_pw"; echo "CATALOG_DB_PASSWORD=$catalog_pw"
  echo "VEHICLE_DB_PASSWORD=$(pw)"; echo "PLANNER_DB_PASSWORD=$(pw)"; echo "TRIP_DB_PASSWORD=$(pw)"
  echo "IMPORT_TEST_DATABASE_URL=postgresql://import_svc:$import_pw@$run-pg:5432/import_db"
  echo "CATALOG_TEST_DATABASE_URL=postgresql://catalog_svc:$catalog_pw@$run-pg:5432/catalog_db"
} > "$envfile"

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run -d --name "$run-pg" --network "$run" --env-file "$envfile" \
  --tmpfs /var/lib/postgresql/data:rw,size=256m frp/postgres:17.12-postgis3.7 >/dev/null
i=0
until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "test database did not start"; "$DOCKER" logs "$run-pg" | tail -20; exit 1; }
  sleep 1
done
echo "test database ready (import_db + catalog_db with PostGIS)"

"$DOCKER" run --rm --network "$run" --env-file "$envfile" \
  -e IMPORT_DIR=/srv -e CATALOG_DIR=/catalog -e TEST_DATA_DIR=/data -e CONTRACTS_DIR=/contracts \
  -v "$root/lab2/services/import/tests:/srv/tests:ro" \
  -v "$root/lab2/services/catalog/app:/catalog/app:ro" \
  -v "$root/lab2/services/catalog/migrations:/catalog/migrations:ro" \
  -v "$root/lab2/tests/data:/data:ro" -v "$root/lab2/contracts:/contracts:ro" \
  frp/import-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} /srv/tests
