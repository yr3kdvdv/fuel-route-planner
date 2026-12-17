# Shared test stand of make e2e (B6) and make faults (B7): one container per process, built from
# each service's own Dockerfile, on a network of its own. Sourced (". stand.sh") by
# lab2/tests/e2e/run.sh and lab2/tests/faults/run.sh, which set before sourcing:
#   DOCKER  docker binary          root   repository root
#   run     name prefix, unique per run (frp-e2e-$$, frp-faults-$$): every container, the network
#           and the volume carry it, so a stand never touches another stand or `make up` (-p frp)
#   dir     private temp dir (env files with the random secrets, 0600)
#   state   dir shared with the client container (/state): graph, ids, dumped logs
# Passwords and client secrets are random per run, kept in "$dir" (one env file per container),
# never printed. Containers get the label frp.stand=$run (used by the faults isolation check).

SERVICES="trip planner routing vehicle catalog auth mq pg"

stand_build() {
  "$DOCKER" build -q -t frp/postgres:17.12-postgis3.7 "$root/lab2/infra/postgres" >/dev/null
  "$DOCKER" build -q -f "$root/lab2/auth/Dockerfile" -t frp/auth:dev "$root/lab2" >/dev/null
  for s in catalog vehicle routing planner trip; do
    "$DOCKER" build -q -f "$root/lab2/services/$s/Dockerfile" -t "frp/$s:dev" "$root/lab2" >/dev/null
  done
  "$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null
}

stand_env() {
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
  # every secret of this run, one per line: the faults client looks for them in responses and logs
  cut -d= -f2- "$dir"/pg.env "$dir"/mq.env | grep -E '^[0-9a-f]{32}$' > "$dir/secrets.txt"
  printf '%s\n' "$planner_secret" "$trip_secret" "$import_secret" "$driver_pw" "$driver2_pw" >> "$dir/secrets.txt"
  common="-e JWKS_URL=http://auth:8000/.well-known/jwks.json -e JWT_ISSUER=frp-auth -e JWT_USER_AUDIENCE=frp-api -e JWT_INTERNAL_AUDIENCE=frp-internal"
}

stand_graph() {
  # the road graph (a node every 500 m) is derived from the planner fixtures, not kept in Git
  "$DOCKER" run --rm --network none -v "$root/lab2/tests:/tests:ro" -v "$state:/out" frp/catalog-test:dev \
    python /tests/e2e/data/make_graph.py /out/e2e-graph.json
  # No chmod here: the file belongs to the container user (svc, uid 10001) and is created 0644
  # (umask 022), readable by routing (same user). On Linux the runner user may not change the
  # mode of a file it does not own: `chmod` failed with "Operation not permitted" (CI amd64 on
  # 058b677); Docker Desktop on the Mac maps the owner to the host user and hid it.
}

start_pg() {
  "$DOCKER" run -d --name "$run-pg" --label "frp.stand=$run" --network "$run" --network-alias postgres \
    --env-file "$dir/pg.env" -v "$run-pgdata:/var/lib/postgresql/data" frp/postgres:17.12-postgis3.7 >/dev/null
}
wait_pg() {
  i=0
  until "$DOCKER" exec "$run-pg" pg_isready -q -h 127.0.0.1 -U frp_admin -d postgres 2>/dev/null; do
    i=$((i + 1)); [ "$i" -lt 90 ] || { echo "postgres did not start"; exit 1; }; sleep 1
  done
}
start_mq() {
  "$DOCKER" run -d --name "$run-mq" --label "frp.stand=$run" --hostname "$run-mq" --network "$run" \
    --network-alias rabbitmq --env-file "$dir/mq.env" rabbitmq:4.1-management-alpine >/dev/null
}
wait_mq() {
  i=0
  # As the rabbitmq user: a root probe that beats the server would create .erlang.cookie owned by
  # root (HOME=/var/lib/rabbitmq in the image) and the broker would fail with eacces.
  until "$DOCKER" exec -u rabbitmq "$run-mq" rabbitmq-diagnostics -q check_port_connectivity >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 120 ] || { echo "rabbitmq did not start"; exit 1; }; sleep 1
  done
}
start_planner() { # extra docker args (e.g. -e PLANNER_FAULT=crash_after_commit)
  "$DOCKER" run -d --name "$run-planner" --label "frp.stand=$run" --network "$run" --network-alias planner $common \
    -e PORT=8005 -e ON_BEHALF_ALLOWED_CALLERS=svc:trip -e PLANNER_RETRY_DELAYS_S=1,2 \
    -e ROUTING_URL=http://routing:8003 -e CATALOG_URL=http://catalog:8002 -e VEHICLE_URL=http://vehicle:8004 \
    -e AUTH_TOKEN_URL=http://auth:8000/internal/v1/auth/service-token -e PLANNER_CLIENT_ID=svc:planner \
    --env-file "$dir/planner.env" "$@" frp/planner:dev >/dev/null
}
start_trip() {
  "$DOCKER" run -d --name "$run-trip" --label "frp.stand=$run" --network "$run" --network-alias trip $common -e PORT=8006 \
    -e PLANNER_URL=http://planner:8005 -e AUTH_TOKEN_URL=http://auth:8000/internal/v1/auth/service-token \
    -e TRIP_CLIENT_ID=svc:trip --env-file "$dir/trip.env" frp/trip:dev >/dev/null
}
start_routing() {
  "$DOCKER" run -d --name "$run-routing" --label "frp.stand=$run" --network "$run" --network-alias routing $common \
    -e PORT=8003 -e ROUTING_ENGINE=fixture -e ROUTING_FIXTURE_FILE=/srv/test-data/e2e-graph.json \
    -v "$state/e2e-graph.json:/srv/test-data/e2e-graph.json:ro" frp/routing:dev >/dev/null
}
wait_ready() { # name port
  i=0
  until "$DOCKER" exec "$run-$1" python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:$2/ready',timeout=2)" 2>/dev/null; do
    i=$((i + 1)); [ "$i" -lt 90 ] || { echo "$1 not ready"; "$DOCKER" logs "$run-$1" 2>&1 | tail -20; exit 1; }; sleep 1
  done
}

# postgres, rabbitmq, migrations, auth, catalog, vehicle, routing, planner, trip — all ready
stand_start() {
  "$DOCKER" network create --label "frp.stand=$run" "$run" >/dev/null
  "$DOCKER" volume create --label "frp.stand=$run" "$run-pgdata" >/dev/null
  start_pg
  start_mq
  wait_pg
  for s in catalog vehicle planner trip; do
    "$DOCKER" run --rm --network "$run" -e SERVICE_NAME="$s" --env-file "$dir/$s.env" "frp/$s:dev" \
      python -m frp_platform.migrate migrations >/dev/null
  done
  wait_mq
  "$DOCKER" run -d --name "$run-auth" --label "frp.stand=$run" --network "$run" --network-alias auth $common \
    -e SERVICE_NAME=auth --env-file "$dir/auth.env" frp/auth:dev >/dev/null
  "$DOCKER" run -d --name "$run-catalog" --label "frp.stand=$run" --network "$run" --network-alias catalog $common \
    -e PORT=8002 -e CATALOG_BATCH_CALLERS=svc:import --env-file "$dir/catalog.env" frp/catalog:dev >/dev/null
  "$DOCKER" run -d --name "$run-vehicle" --label "frp.stand=$run" --network "$run" --network-alias vehicle $common \
    -e PORT=8004 -e ON_BEHALF_ALLOWED_CALLERS=svc:planner --env-file "$dir/vehicle.env" frp/vehicle:dev >/dev/null
  start_routing
  start_planner
  start_trip
  for pair in auth:8000 catalog:8002 vehicle:8004 routing:8003 planner:8005 trip:8006; do
    wait_ready "${pair%%:*}" "${pair##*:}"
  done
}

# Removes only what this run created: the containers by name, the volume, the network.
stand_remove() {
  # -v: also anonymous volumes the images declare (rabbitmq: /var/lib/rabbitmq); the named
  # postgres volume is not touched by -v and is removed explicitly below
  for c in $SERVICES; do "$DOCKER" rm -f -v "$run-$c" >/dev/null 2>&1 || true; done
  "$DOCKER" volume rm "$run-pgdata" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
}

# client <script> <step>: the test tools image as driver and inspector, on the stand's network
stand_client() {
  "$DOCKER" run --rm --network "$run" --env-file "$dir/client.env" -e E2E_STEP="$2" \
    -v "$root/lab2/tests:/tests:ro" -v "$root/lab2/contracts:/contracts:ro" -v "$state:/state" \
    frp/catalog-test:dev python "/tests/$1"
}
