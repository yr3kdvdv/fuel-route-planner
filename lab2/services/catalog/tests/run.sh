#!/bin/sh
# make test (catalog part): live catalog process + throwaway PostgreSQL/PostGIS.
# The database runs in tmpfs on its own Docker network, with the same init script and
# roles as compose (catalog_svc owns catalog_db). It does not touch the frp project,
# its containers or volumes. Passwords are random per run and never printed.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../../.." && pwd)"
run="frp-catalog-test-$$"
envfile="$(mktemp)"
cleanup() {
  "$DOCKER" rm -f "$run-pg" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -f "$envfile"
}
trap cleanup EXIT INT TERM

"$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
"$DOCKER" build -q -f "$root/lab2/services/catalog/Dockerfile" -t frp/catalog:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null

umask 077
pw() { openssl rand -hex 16; }
catalog_pw="$(pw)"
{
  echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$catalog_pw"
  echo "VEHICLE_DB_PASSWORD=$(pw)"; echo "PLANNER_DB_PASSWORD=$(pw)"; echo "TRIP_DB_PASSWORD=$(pw)"
  echo "CATALOG_TEST_DATABASE_URL=postgresql://catalog_svc:$catalog_pw@$run-pg:5432/catalog_db"
} > "$envfile"

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run -d --name "$run-pg" --network "$run" --env-file "$envfile" \
  --tmpfs /var/lib/postgresql/data:rw,size=256m frp/postgres:17.12-postgis3.7 >/dev/null
# During initdb the temporary server listens on the Unix socket only, so a TCP answer
# means init scripts (roles, PostGIS) are done and the real server is up.
i=0
until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "test database did not start"; "$DOCKER" logs "$run-pg" | tail -20; exit 1; }
  sleep 1
done
echo "test database ready (PostGIS $("$DOCKER" exec "$run-pg" psql -qtA -U frp_admin -d catalog_db -c 'SELECT postgis_lib_version()'))"

"$DOCKER" run --rm --network "$run" --env-file "$envfile" \
  -e CATALOG_DIR=/srv -e TEST_DATA_DIR=/data -e CONTRACTS_DIR=/contracts \
  -v "$root/lab2/services/catalog/tests:/srv/tests:ro" \
  -v "$root/lab2/tests/data:/data:ro" -v "$root/lab2/contracts:/contracts:ro" \
  frp/catalog-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} /srv/tests
