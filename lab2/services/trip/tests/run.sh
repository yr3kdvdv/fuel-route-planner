#!/bin/sh
# make test (trip part, B6 #7): a live trip process + one throwaway PostgreSQL (trip_db with
# its own role, as in compose) + one throwaway RabbitMQ, on their own Docker network, data in
# tmpfs. The frp project, its containers and volumes are not touched. Passwords are random per
# run and never printed. The test plays the access component and planner (HTTP stubs) and
# planner's side of the bus; the real planner on the same broker is `make e2e`.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../../.." && pwd)"
run="frp-trip-test-$$"
envfile="$(mktemp)"
cleanup() {
  # -v: also the anonymous volume the rabbitmq image declares for /var/lib/rabbitmq
  "$DOCKER" rm -f -v "$run-pg" "$run-mq" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -f "$envfile"
}
trap cleanup EXIT INT TERM

"$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
"$DOCKER" build -q -f "$root/lab2/services/catalog/Dockerfile" -t frp/catalog:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null

umask 077
pw() { openssl rand -hex 16; }
trip_pw="$(pw)"; mq_pw="$(pw)"
{
  echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$(pw)"; echo "VEHICLE_DB_PASSWORD=$(pw)"
  echo "PLANNER_DB_PASSWORD=$(pw)"; echo "TRIP_DB_PASSWORD=$trip_pw"
  echo "RABBITMQ_DEFAULT_USER=frp"; echo "RABBITMQ_DEFAULT_PASS=$mq_pw"; echo "RABBITMQ_DEFAULT_VHOST=frp"
  echo "TRIP_TEST_DATABASE_URL=postgresql://trip_svc:$trip_pw@$run-pg:5432/trip_db"
  echo "TRIP_TEST_UPGRADE_DATABASE_URL=postgresql://trip_svc:$trip_pw@$run-pg:5432/trip_upgrade_db"
  echo "TRIP_TEST_UPGRADE2_DATABASE_URL=postgresql://trip_svc:$trip_pw@$run-pg:5432/trip_upgrade2_db"
  echo "TRIP_TEST_AMQP_URL=amqp://frp:$mq_pw@$run-mq:5672/frp"
} > "$envfile"

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run -d --name "$run-pg" --network "$run" --env-file "$envfile" \
  --tmpfs /var/lib/postgresql/data:rw,size=256m frp/postgres:17.12-postgis3.7 >/dev/null
# No tmpfs for the broker: on Linux a tmpfs mount is owned by root and RabbitMQ (its own user)
# cannot read .erlang.cookie ("eacces", CI amd64 on a4c887f); Docker Desktop on the Mac allowed
# it. The data lives in the container's anonymous volume, removed with -v by cleanup.
"$DOCKER" run -d --name "$run-mq" --hostname frp-trip-mq --network "$run" --env-file "$envfile" \
  rabbitmq:4.1-management-alpine >/dev/null
i=0
until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "test database did not start"; exit 1; }; sleep 1
done
i=0
until "$DOCKER" exec "$run-mq" rabbitmq-diagnostics -q check_port_connectivity >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -lt 90 ] || { echo "test broker did not start"; "$DOCKER" logs "$run-mq" | tail -20; exit 1; }; sleep 1
done
# a second database of the same role for the upgrade test (rows written before migration 0002)
"$DOCKER" exec "$run-pg" psql -q -v ON_ERROR_STOP=1 -U frp_admin -d postgres \
  -c "CREATE DATABASE trip_upgrade_db OWNER trip_svc" >/dev/null
"$DOCKER" exec "$run-pg" psql -q -v ON_ERROR_STOP=1 -U frp_admin -d postgres \
  -c "CREATE DATABASE trip_upgrade2_db OWNER trip_svc" >/dev/null
echo "test databases (trip_db, trip_upgrade_db, trip_upgrade2_db) and broker ready"

"$DOCKER" run --rm --network "$run" --env-file "$envfile" \
  -e TRIP_DIR=/trip -e CONTRACTS_DIR=/contracts -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$root/lab2/services/trip:/trip:ro" -v "$root/lab2/contracts:/contracts:ro" \
  -w /trip frp/catalog-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} tests
