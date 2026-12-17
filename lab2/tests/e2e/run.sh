#!/bin/sh
# make e2e (B6, #7): the missed-stop path between separately started processes, one container
# each, built from each service's own Dockerfile, on a network of its own:
#   postgres (named volume, survives a restart) · rabbitmq · auth (the real access component)
#   catalog · vehicle · routing (fixed-data adapter, graph from lab2/tests/e2e/data/make_graph.py)
#   planner (StopMissed consumer) · trip (GPS, outbox, PlanReady consumer, watchdog)
# A client container (the test tools image) plays the driver and the inspector: HTTP to the
# services, SQL reads of planner_db/trip_db for evidence, AMQP for queue depths and the
# injected messages. Faults are injected here, from outside the processes:
#   1. restart trip and postgres            → the trip and its selected stop are still there
#   2. planner stopped, P1 P1' P2 P3        → StopMissed v2 waits in RabbitMQ, GET "Идёт пересчёт"
#   3. trip relay "crashed" after confirm   → the same StopMissed v2 is in the queue twice
#   4. P4 P5 pass the watched station       → v3, StopMissed v3 (v2 still unanswered)
#   5. planner with PLANNER_FAULT=crash_after_commit: computes v2, COMMITs, exits before ACK;
#      a normal planner then gets v2 again (redelivered), v2 again (duplicate), v3
#   6. a late PlanReady v2 with a new event_id and the v3 PlanReady again
#   7. broken messages → DLQ;  8. routing stopped → 3 attempts → replan_failed → routing back,
#      POST /replan → success;  9. off route → new plan → active
# Everything is removed at the end (containers, network, volume). Passwords and client secrets
# are random per run, kept in a temp dir (one env file per container), never printed.
#   sh lab2/tests/e2e/run.sh        (needs Docker; ~3 min)
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
run="frp-e2e-$$"
dir="$(mktemp -d)"
state="$dir/state"; mkdir -p "$state"; chmod 777 "$state"
SERVICES="trip planner routing vehicle catalog auth mq pg"
cleanup() {
  code=$?
  if [ "$code" -ne 0 ]; then
    echo "--- e2e failed (exit $code): last log lines ---"
    for c in trip planner; do echo "[$c]"; "$DOCKER" logs --tail 25 "$run-$c" 2>&1 || true; done
  fi
  # -v: also anonymous volumes the images declare (rabbitmq: /var/lib/rabbitmq); the named
  # postgres volume is not touched by -v and is removed explicitly below
  for c in $SERVICES; do "$DOCKER" rm -f -v "$run-$c" >/dev/null 2>&1 || true; done
  "$DOCKER" volume rm "$run-pgdata" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -rf "$dir"
  echo "e2e environment removed (containers, network, volume)"
}
# One cleanup, on every way out. A signal ends the script (exit → the EXIT trap): with
# `trap cleanup INT TERM` POSIX sh runs the handler and then CONTINUES with the next step
# (seen in a TERM test: after cleanup it went on to "fault 3").
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "== build images (own Dockerfile per service)"
"$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
"$DOCKER" build -q -f "$root/lab2/auth/Dockerfile" -t frp/auth:dev "$root/lab2" >/dev/null
for s in catalog vehicle routing planner trip; do
  "$DOCKER" build -q -f "$root/lab2/services/$s/Dockerfile" -t "frp/$s:dev" "$root/lab2" >/dev/null
done
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null

umask 077
pw() { openssl rand -hex 16; }
cat_pw="$(pw)"; veh_pw="$(pw)"; pl_pw="$(pw)"; trip_pw="$(pw)"; mq_pw="$(pw)"
planner_secret="$(pw)"; trip_secret="$(pw)"; import_secret="$(pw)"; driver_pw="$(pw)"; driver2_pw="$(pw)"
mq="amqp://frp:$mq_pw@rabbitmq:5672/frp"
{ echo "POSTGRES_USER=frp_admin"; echo "POSTGRES_PASSWORD=$(pw)"; echo "POSTGRES_DB=postgres"
  echo "IMPORT_DB_PASSWORD=$(pw)"; echo "CATALOG_DB_PASSWORD=$cat_pw"; echo "VEHICLE_DB_PASSWORD=$veh_pw"
  echo "PLANNER_DB_PASSWORD=$pl_pw"; echo "TRIP_DB_PASSWORD=$trip_pw"; } > "$dir/pg.env"
{ echo "RABBITMQ_DEFAULT_USER=frp"; echo "RABBITMQ_DEFAULT_PASS=$mq_pw"; echo "RABBITMQ_DEFAULT_VHOST=frp"; } > "$dir/mq.env"
{ echo "AUTH_TEST_USERS=driver:$driver_pw,driver2:$driver2_pw"
  echo "AUTH_SERVICE_CLIENTS=svc:planner:$planner_secret,svc:trip:$trip_secret,svc:import:$import_secret"; } > "$dir/auth.env"
echo "DATABASE_URL=postgresql://catalog_svc:$cat_pw@postgres:5432/catalog_db" > "$dir/catalog.env"
echo "DATABASE_URL=postgresql://vehicle_svc:$veh_pw@postgres:5432/vehicle_db" > "$dir/vehicle.env"
{ echo "DATABASE_URL=postgresql://planner_svc:$pl_pw@postgres:5432/planner_db"
  echo "PLANNER_CLIENT_SECRET=$planner_secret"; echo "RABBITMQ_URL=$mq"; } > "$dir/planner.env"
{ echo "DATABASE_URL=postgresql://trip_svc:$trip_pw@postgres:5432/trip_db"
  echo "TRIP_CLIENT_SECRET=$trip_secret"; echo "RABBITMQ_URL=$mq"; } > "$dir/trip.env"
{ echo "E2E_IMPORT_SECRET=$import_secret"; echo "E2E_DRIVER_PASSWORD=$driver_pw"
  echo "E2E_DRIVER2_PASSWORD=$driver2_pw"; echo "E2E_AMQP_URL=$mq"
  echo "E2E_PLANNER_DB=postgresql://planner_svc:$pl_pw@postgres:5432/planner_db"
  echo "E2E_TRIP_DB=postgresql://trip_svc:$trip_pw@postgres:5432/trip_db"; } > "$dir/client.env"
common="-e JWKS_URL=http://auth:8000/.well-known/jwks.json -e JWT_ISSUER=frp-auth -e JWT_USER_AUDIENCE=frp-api -e JWT_INTERNAL_AUDIENCE=frp-internal"

# the road graph (a node every 500 m) is derived from the planner fixtures, not kept in Git
"$DOCKER" run --rm --network none -v "$root/lab2/tests:/tests:ro" -v "$state:/out" frp/catalog-test:dev \
  python /tests/e2e/data/make_graph.py /out/e2e-graph.json
# No chmod here: the file belongs to the container user (svc, uid 10001) and is created 0644
# (umask 022), readable by routing (same user). On Linux the runner user may not change the
# mode of a file it does not own: `chmod` failed with "Operation not permitted" (CI amd64 on
# 058b677); Docker Desktop on the Mac maps the owner to the host user and hid it.

"$DOCKER" network create "$run" >/dev/null
"$DOCKER" volume create "$run-pgdata" >/dev/null

start_pg() {
  "$DOCKER" run -d --name "$run-pg" --network "$run" --network-alias postgres --env-file "$dir/pg.env" \
    -v "$run-pgdata:/var/lib/postgresql/data" frp/postgres:17.12-postgis3.7 >/dev/null
}
wait_pg() {
  i=0
  until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres 2>/dev/null; do
    i=$((i + 1)); [ "$i" -lt 90 ] || { echo "postgres did not start"; exit 1; }; sleep 1
  done
}
start_planner() { # extra docker args (e.g. -e PLANNER_FAULT=crash_after_commit)
  "$DOCKER" run -d --name "$run-planner" --network "$run" --network-alias planner $common \
    -e PORT=8005 -e ON_BEHALF_ALLOWED_CALLERS=svc:trip -e PLANNER_RETRY_DELAYS_S=1,2 \
    -e ROUTING_URL=http://routing:8003 -e CATALOG_URL=http://catalog:8002 -e VEHICLE_URL=http://vehicle:8004 \
    -e AUTH_TOKEN_URL=http://auth:8000/internal/v1/auth/service-token -e PLANNER_CLIENT_ID=svc:planner \
    --env-file "$dir/planner.env" "$@" frp/planner:dev >/dev/null
}
start_trip() {
  "$DOCKER" run -d --name "$run-trip" --network "$run" --network-alias trip $common -e PORT=8006 \
    -e PLANNER_URL=http://planner:8005 -e AUTH_TOKEN_URL=http://auth:8000/internal/v1/auth/service-token \
    -e TRIP_CLIENT_ID=svc:trip --env-file "$dir/trip.env" frp/trip:dev >/dev/null
}
start_routing() {
  "$DOCKER" run -d --name "$run-routing" --network "$run" --network-alias routing $common \
    -e PORT=8003 -e ROUTING_ENGINE=fixture -e ROUTING_FIXTURE_FILE=/srv/test-data/e2e-graph.json \
    -v "$state/e2e-graph.json:/srv/test-data/e2e-graph.json:ro" frp/routing:dev >/dev/null
}
wait_ready() { # name port
  i=0
  until "$DOCKER" exec "$run-$1" python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:$2/ready',timeout=2)" 2>/dev/null; do
    i=$((i + 1)); [ "$i" -lt 90 ] || { echo "$1 not ready"; "$DOCKER" logs "$run-$1" 2>&1 | tail -20; exit 1; }; sleep 1
  done
}
client() { # step
  "$DOCKER" run --rm --network "$run" --env-file "$dir/client.env" -e E2E_STEP="$1" \
    -v "$root/lab2/tests:/tests:ro" -v "$root/lab2/contracts:/contracts:ro" -v "$state:/state" \
    frp/catalog-test:dev python /tests/e2e/e2e_client.py
}

echo "== start: postgres, rabbitmq, auth, catalog, vehicle, routing, planner, trip"
start_pg
"$DOCKER" run -d --name "$run-mq" --hostname frp-e2e-mq --network "$run" --network-alias rabbitmq \
  --env-file "$dir/mq.env" rabbitmq:4.1-management-alpine >/dev/null
wait_pg
for s in catalog vehicle planner trip; do
  "$DOCKER" run --rm --network "$run" -e SERVICE_NAME="$s" --env-file "$dir/$s.env" "frp/$s:dev" \
    python -m frp_platform.migrate migrations >/dev/null
done
i=0
# As the rabbitmq user: a root probe that beats the server would create .erlang.cookie owned by
# root (HOME=/var/lib/rabbitmq in the image) and the broker would fail with eacces.
until "$DOCKER" exec -u rabbitmq "$run-mq" rabbitmq-diagnostics -q check_port_connectivity >/dev/null 2>&1; do
  i=$((i + 1)); [ "$i" -lt 120 ] || { echo "rabbitmq did not start"; exit 1; }; sleep 1
done
"$DOCKER" run -d --name "$run-auth" --network "$run" --network-alias auth $common -e SERVICE_NAME=auth \
  --env-file "$dir/auth.env" frp/auth:dev >/dev/null
"$DOCKER" run -d --name "$run-catalog" --network "$run" --network-alias catalog $common \
  -e PORT=8002 -e CATALOG_BATCH_CALLERS=svc:import --env-file "$dir/catalog.env" frp/catalog:dev >/dev/null
"$DOCKER" run -d --name "$run-vehicle" --network "$run" --network-alias vehicle $common \
  -e PORT=8004 -e ON_BEHALF_ALLOWED_CALLERS=svc:planner --env-file "$dir/vehicle.env" frp/vehicle:dev >/dev/null
start_routing
start_planner
start_trip
for pair in auth:8000 catalog:8002 vehicle:8004 routing:8003 planner:8005 trip:8006; do
  wait_ready "${pair%%:*}" "${pair##*:}"
done
echo "8 processes ready (each its own container): postgres rabbitmq auth catalog vehicle routing planner trip"

client setup

echo "== fault 1: restart trip and postgres (storage)"
"$DOCKER" restart "$run-trip" >/dev/null
"$DOCKER" restart "$run-pg" >/dev/null
wait_pg; wait_ready trip 8006
client persist

echo "== fault 2: planner stopped; the driver passes the selected station"
"$DOCKER" stop "$run-planner" >/dev/null
client miss_v2
echo "== fault 3: trip relay crashed after the broker confirm, before published_at (simulated in trip_db)"
client duplicate_v2
echo "== the driver passes the watched station while v2 is still unanswered"
client miss_v3

echo "== fault 4: planner with PLANNER_FAULT=crash_after_commit (exit after COMMIT, before ACK)"
"$DOCKER" rm -f "$run-planner" >/dev/null
start_planner -e PLANNER_FAULT=crash_after_commit
i=0
until [ "$("$DOCKER" inspect -f '{{.State.Status}}' "$run-planner")" = "exited" ]; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "planner did not crash at the fault point"; exit 1; }; sleep 1
done
echo "planner exit code: $("$DOCKER" inspect -f '{{.State.ExitCode}}' "$run-planner")"
"$DOCKER" logs "$run-planner" 2>&1 | grep -E 'replan_started|replan_stored|fault_injected' | cut -c1-260
client after_crash
"$DOCKER" rm -f "$run-planner" >/dev/null
start_planner
wait_ready planner 8005
client converge

echo "== fault 5: a late PlanReady v2 (new event_id) and the v3 PlanReady again"
client late
echo "== fault 6: broken messages"
client dlq

echo "== fault 7: routing stopped → three attempts → replan_failed; routing back → POST /replan"
"$DOCKER" stop "$run-routing" >/dev/null
client fail_v4
"$DOCKER" rm -f "$run-routing" >/dev/null
start_routing
wait_ready routing 8003
client retry_v5
echo "== review D1/D2: fuel corrected and driven on while PlanReady is pending (planner stopped)"
client manual_create
"$DOCKER" stop "$run-planner" >/dev/null
client manual_wait
"$DOCKER" start "$run-planner" >/dev/null
wait_ready planner 8005
client manual_apply
client manual_order_a
echo "== review 5865e25: the moment PlanReady arrives (A, B, C) must not change the fuel"
client race_create
"$DOCKER" stop "$run-planner" >/dev/null
client race_before
"$DOCKER" start "$run-planner" >/dev/null
wait_ready planner 8005
client race_after
client off_route

echo "== one request across trip → broker → planner → broker → trip (JSON log lines, request_id of P3)"
rid="$(cat "$state/rid_p3")"
for c in trip planner; do
  "$DOCKER" logs "$run-$c" 2>&1 | grep "\"request_id\": \"$rid\"" | \
    python3 -c "import sys,json
for l in sys.stdin:
    d=json.loads(l); print('  ', d['timestamp'], d['service'], d['level'], d['message'][:70], d.get('route_version',''), d.get('event_id','')[:8])" | head -8
done
client summary
