#!/bin/sh
# End-to-end run of B5 (#6) between separately started processes (one container each, built
# from each service's own Dockerfile): postgres, auth (the real access component), catalog,
# vehicle, routing (fixed-data adapter on the planner test graph) and planner.
#   sh lab2/tests/planner/e2e.sh        (needs Docker; ~1 min; leaves nothing behind)
# A client container then: gets tokens from auth (svc:import, a test driver), loads the test
# stations into catalog through its batch API, asks planner for 50 l and 25 l plans, reads a
# plan back, and — after `docker stop` of routing — shows the dependency error. Passwords
# and client secrets are random per run, kept in a temp env file, never printed.
# Not part of compose on purpose: routing needs a graph outside Git in compose (open
# decision for B8), see lab2/services/planner/README.md.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
run="frp-planner-e2e-$$"
dir="$(mktemp -d)"   # one env file per container: each sees only its own secrets
cleanup() {
  for c in planner routing vehicle catalog auth pg; do "$DOCKER" rm -f "$run-$c" >/dev/null 2>&1 || true; done
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -rf "$dir"
}
trap cleanup EXIT INT TERM

echo "build images"
"$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
"$DOCKER" build -q -f "$root/lab2/auth/Dockerfile" -t frp/auth:dev "$root/lab2" >/dev/null
for s in catalog vehicle routing planner; do
  "$DOCKER" build -q -f "$root/lab2/services/$s/Dockerfile" -t "frp/$s:dev" "$root/lab2" >/dev/null
done
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null

umask 077
pw() { openssl rand -hex 16; }
cat_pw="$(pw)"; veh_pw="$(pw)"; pl_pw="$(pw)"; planner_secret="$(pw)"; import_secret="$(pw)"; driver_pw="$(pw)"
{ echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$cat_pw"
  echo "VEHICLE_DB_PASSWORD=$veh_pw"; echo "PLANNER_DB_PASSWORD=$pl_pw"; echo "TRIP_DB_PASSWORD=$(pw)"; } > "$dir/pg.env"
{ echo "AUTH_TEST_USERS=driver:$driver_pw"
  echo "AUTH_SERVICE_CLIENTS=svc:planner:$planner_secret,svc:import:$import_secret"; } > "$dir/auth.env"
echo "DATABASE_URL=postgresql://catalog_svc:$cat_pw@postgres:5432/catalog_db" > "$dir/catalog.env"
echo "DATABASE_URL=postgresql://vehicle_svc:$veh_pw@postgres:5432/vehicle_db" > "$dir/vehicle.env"
{ echo "DATABASE_URL=postgresql://planner_svc:$pl_pw@postgres:5432/planner_db"
  echo "PLANNER_CLIENT_SECRET=$planner_secret"; } > "$dir/planner.env"
{ echo "E2E_IMPORT_SECRET=$import_secret"; echo "E2E_DRIVER_PASSWORD=$driver_pw"; } > "$dir/client.env"
common="-e JWKS_URL=http://auth:8000/.well-known/jwks.json -e JWT_ISSUER=frp-auth -e JWT_USER_AUDIENCE=frp-api -e JWT_INTERNAL_AUDIENCE=frp-internal"

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run -d --name "$run-pg" --network "$run" --network-alias postgres --env-file "$dir/pg.env" \
  --tmpfs /var/lib/postgresql/data:rw,size=256m frp/postgres:17.12-postgis3.7 >/dev/null
i=0
until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "database did not start"; exit 1; }; sleep 1
done

migrate() { # service
  "$DOCKER" run --rm --network "$run" -e SERVICE_NAME="$1" --env-file "$dir/$1.env" "frp/$1:dev" \
    python -m frp_platform.migrate migrations >/dev/null
}
migrate catalog; migrate vehicle; migrate planner

"$DOCKER" run -d --name "$run-auth" --network "$run" --network-alias auth $common -e SERVICE_NAME=auth \
  --env-file "$dir/auth.env" frp/auth:dev >/dev/null
"$DOCKER" run -d --name "$run-catalog" --network "$run" --network-alias catalog $common \
  -e PORT=8002 -e CATALOG_BATCH_CALLERS=svc:import --env-file "$dir/catalog.env" frp/catalog:dev >/dev/null
"$DOCKER" run -d --name "$run-vehicle" --network "$run" --network-alias vehicle $common \
  -e PORT=8004 -e ON_BEHALF_ALLOWED_CALLERS=svc:planner --env-file "$dir/vehicle.env" frp/vehicle:dev >/dev/null
"$DOCKER" run -d --name "$run-routing" --network "$run" --network-alias routing $common \
  -e PORT=8003 -e ROUTING_ENGINE=fixture -e ROUTING_FIXTURE_FILE=/srv/test-data/planner-graph.json \
  -v "$root/lab2/tests/planner/data/planner-graph.json:/srv/test-data/planner-graph.json:ro" \
  frp/routing:dev >/dev/null
"$DOCKER" run -d --name "$run-planner" --network "$run" --network-alias planner $common \
  -e PORT=8005 -e ON_BEHALF_ALLOWED_CALLERS=svc:trip \
  -e ROUTING_URL=http://routing:8003 -e CATALOG_URL=http://catalog:8002 -e VEHICLE_URL=http://vehicle:8004 \
  -e AUTH_TOKEN_URL=http://auth:8000/internal/v1/auth/service-token -e PLANNER_CLIENT_ID=svc:planner \
  -e RABBITMQ_URL=amqp://frp:unused@127.0.0.1:1/frp \
  --env-file "$dir/planner.env" frp/planner:dev >/dev/null

for pair in auth:8000 catalog:8002 vehicle:8004 routing:8003 planner:8005; do
  name="${pair%%:*}"; port="${pair##*:}"; i=0
  until "$DOCKER" exec "$run-$name" python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:$port/ready',timeout=2)" 2>/dev/null; do
    i=$((i + 1)); [ "$i" -lt 60 ] || { echo "$name not ready"; "$DOCKER" logs "$run-$name" | tail -20; exit 1; }; sleep 1
  done
done
echo "six processes ready: postgres auth catalog vehicle routing planner"

client() {
  "$DOCKER" run --rm --network "$run" --env-file "$dir/client.env" -e E2E_STEP="$1" \
    -v "$root/lab2/tests/planner:/tests:ro" frp/catalog-test:dev python /tests/e2e_client.py
}
client plans
echo "stop routing: the planner must answer with a dependency error, not 'no stations'"
"$DOCKER" stop "$run-routing" >/dev/null
client routing-down
echo "planner log lines (JSON):"
"$DOCKER" logs "$run-planner" 2>&1 | grep -E '"(plan_created|routing_error|routing_timeout)' | tail -4
