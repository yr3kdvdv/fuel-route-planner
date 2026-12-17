#!/bin/sh
# make test (planner part, B5 #6): live planner + live catalog, vehicle and routing processes
# + one throwaway PostgreSQL/PostGIS (catalog_db, vehicle_db, planner_db, each with its own
# role, as in compose). Everything runs on its own Docker network and in tmpfs: the frp
# project, its containers and volumes are not touched. Passwords are random per run and
# never printed. The service code is mounted from the checkout and started by the tests as
# real uvicorn processes that talk over HTTP; routing uses the fixed-data adapter with the
# planner test graph (lab2/tests/planner/data), no OSRM.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
run="frp-planner-test-$$"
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
catalog_pw="$(pw)"; vehicle_pw="$(pw)"; planner_pw="$(pw)"
{
  echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$catalog_pw"
  echo "VEHICLE_DB_PASSWORD=$vehicle_pw"; echo "PLANNER_DB_PASSWORD=$planner_pw"; echo "TRIP_DB_PASSWORD=$(pw)"
  echo "CATALOG_TEST_DATABASE_URL=postgresql://catalog_svc:$catalog_pw@$run-pg:5432/catalog_db"
  echo "VEHICLE_TEST_DATABASE_URL=postgresql://vehicle_svc:$vehicle_pw@$run-pg:5432/vehicle_db"
  echo "PLANNER_TEST_DATABASE_URL=postgresql://planner_svc:$planner_pw@$run-pg:5432/planner_db"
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
echo "test database ready (catalog_db, vehicle_db, planner_db)"

"$DOCKER" run --rm --network "$run" --env-file "$envfile" \
  -e PLANNER_DIR=/planner -e CATALOG_DIR=/catalog -e VEHICLE_DIR=/vehicle -e ROUTING_DIR=/routing \
  -e CONTRACTS_DIR=/contracts -e PG_CONTAINER="$run-pg" \
  -v "$root/lab2/services/planner:/planner:ro" \
  -v "$root/lab2/services/catalog:/catalog:ro" \
  -v "$root/lab2/services/vehicle:/vehicle:ro" \
  -v "$root/lab2/services/routing:/routing:ro" \
  -v "$root/lab2/tests/planner:/tests:ro" \
  -v "$root/lab2/contracts:/contracts:ro" \
  frp/catalog-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} /tests
