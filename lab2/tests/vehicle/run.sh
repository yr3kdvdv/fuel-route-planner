#!/bin/sh
# make test (vehicle part, B3 #4): live vehicle processes + throwaway PostgreSQL.
# The database runs in tmpfs on its own Docker network with the same init script and roles
# as compose (vehicle_svc owns vehicle_db). It does not touch the frp project, its
# containers or volumes. Passwords are random per run and never printed.
# The vehicle code is mounted from the checkout (/vehicle) and started by the tests as real
# uvicorn processes; the expected answers (lab2/tests/range-cases.json) are mounted only
# into the test container, never into the service directory.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
run="frp-vehicle-test-$$"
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
vehicle_pw="$(pw)"
{
  echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$(pw)"
  echo "VEHICLE_DB_PASSWORD=$vehicle_pw"; echo "PLANNER_DB_PASSWORD=$(pw)"; echo "TRIP_DB_PASSWORD=$(pw)"
  echo "VEHICLE_TEST_DATABASE_URL=postgresql://vehicle_svc:$vehicle_pw@$run-pg:5432/vehicle_db"
} > "$envfile"

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run -d --name "$run-pg" --network "$run" --env-file "$envfile" \
  --tmpfs /var/lib/postgresql/data:rw,size=256m frp/postgres:17.12-postgis3.7 >/dev/null
i=0
until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "test database did not start"; "$DOCKER" logs "$run-pg" | tail -20; exit 1; }
  sleep 1
done
echo "test database ready (vehicle_db)"

"$DOCKER" run --rm --network "$run" --env-file "$envfile" \
  -e VEHICLE_DIR=/vehicle -e RANGE_CASES=/cases/range-cases.json -e CONTRACTS_DIR=/contracts \
  -v "$root/lab2/services/vehicle:/vehicle:ro" \
  -v "$root/lab2/tests/vehicle:/tests:ro" \
  -v "$root/lab2/tests/range-cases.json:/cases/range-cases.json:ro" \
  -v "$root/lab2/contracts:/contracts:ro" \
  frp/catalog-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} /tests
