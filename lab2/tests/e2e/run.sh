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
. "$root/lab2/tests/e2e/stand.sh"
# Docker resources: only if this run created them, only those with its token (stand.sh);
# the temp dir: always.
cleanup() {
  code=$?
  if [ "$STAND_CREATED" = 1 ]; then
    if [ "$code" -ne 0 ]; then
      echo "--- e2e failed (exit $code): last log lines ---"
      for c in trip planner; do echo "[$c]"; "$DOCKER" logs --tail 25 "$run-$c" 2>&1 || true; done
    fi
    stand_remove
    echo "e2e environment removed (containers, network, volume, images of this run)"
  fi
  rm -rf "$dir"
}
# One cleanup, on every way out. A signal ends the script (exit → the EXIT trap): with
# `trap cleanup INT TERM` POSIX sh runs the handler and then CONTINUES with the next step
# (seen in a TERM test: after cleanup it went on to "fault 3").
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

stand_preflight
echo "== build images (own Dockerfile per service, tag :$run)"
stand_build
stand_env
stand_graph

echo "== start: postgres, rabbitmq, auth, catalog, vehicle, routing, planner, trip"
stand_start
echo "8 processes ready (each its own container): postgres rabbitmq auth catalog vehicle routing planner trip"
client() { stand_client e2e/e2e_client.py "$1"; }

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
