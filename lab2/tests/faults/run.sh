#!/bin/sh
# make faults (B7, #8): one dependency at a time is stopped or frozen on a stand of its own, the
# services are observed while it is down, then it is brought back and the recovery is observed.
#   F1 routing   pause (hangs) → 504 routing_timeout within the budget; stop → 502 routing_error;
#                back → plans again, planner never restarted
#   F2 database  stop and pause → /ready 503 of catalog, vehicle, planner, trip (routing, auth 200),
#                503 database_unavailable to the driver; back → ready, same trip, no restart
#   F3 broker    stop → GPS still accepted, StopMissed waits in trip's outbox, the log line keeps
#                trip_id, route_version, request_id (Codex D1); back → the plan applied ONCE
#   F3b broker   stopped while planner computes (routing frozen, planner with a 30 s routing timeout):
#                the result is stored, PlanReady waits in planner's outbox; back → applied ONCE
#   F3c broker   frozen (docker pause) after it served traffic: no DB transaction waits for it, no
#                false database_unavailable, the failed attempt is recorded, API answers; → ONCE
#   F3d watchdog trip with an 8 s replan timeout, planner stopped → replan_failed; the late
#                PlanReady after planner returns is NOT applied; POST /replan → v3 applied once
#   F4 access    owner 200; no token / broken token 401; another driver: read and write → hiding 404
#                (same as a missing id), nothing changed; request_id of one GPS point found across
#                trip → broker → planner → broker → trip; no secrets or traces in answers and logs
# Isolation: the stand is the one of make e2e (lab2/tests/e2e/stand.sh) under its own prefix
# frp-faults-<pid>; every container carries the label frp.stand=<prefix>. Before the first fault
# the script checks that nothing with that prefix exists; every stop/pause/start goes through
# fault(), which refuses a container without this run's label; after every experiment the
# containers that are not test stands (no frp.stand label, e.g. `make up` -p frp) must be in
# the same state as before. After every experiment all stand containers are restored (unpause,
# start) and must be ready before the next one. On any exit the stand is removed.
#   sh lab2/tests/faults/run.sh        (needs Docker; ~3 min)
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
run="${FAULTS_RUN:-frp-faults-$$}"  # FAULTS_RUN: only for selftest.sh (prefix conflict case)
case "$run" in
  frp-faults-*) ;;
  *) echo "FAULTS_RUN must start with frp-faults-"; exit 2 ;;
esac
case "$run" in *[!a-z0-9-]*) echo "FAULTS_RUN: only a-z, 0-9 and -"; exit 2 ;; esac
dir="$(mktemp -d)"
state="$dir/state"; mkdir -p "$state/logs"; chmod 777 "$state" "$state/logs"
STAND_IMPORT=1  # five DB-backed services in F2 (import included)
. "$root/lab2/tests/e2e/stand.sh"
failed=""
# Two separate clean-ups (Codex review of 2ef6924, D3): the temp dir is always ours and always
# removed; Docker resources only if this run created them, and only those with its token
# (stand_remove). A preflight refusal therefore deletes nothing and prints no foreign logs.
cleanup() {
  code=$?
  if [ "$STAND_CREATED" = 1 ]; then
    if [ "$code" -ne 0 ]; then
      echo "--- faults failed (exit $code): last log lines ---"
      for c in trip planner; do echo "[$c]"; own_container "$c" && "$DOCKER" logs --tail 25 "$run-$c" 2>&1 || true; done
    fi
    stand_remove
    echo "faults environment removed (only resources with this run's token)"
  fi
  rm -rf "$dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

now() { python3 -c 'import time; print(time.time())'; }

# Containers that are not test stands: id, name, state, start time. They must never change.
foreign() {
  "$DOCKER" ps -a --format '{{.ID}} {{.Names}} {{.State}} {{.Label "frp.stand"}}' | while read -r id name st label; do
    [ -z "$label" ] || continue
    echo "$id $name $st $("$DOCKER" inspect -f '{{.State.StartedAt}}' "$id" 2>/dev/null || echo gone)"
  done | sort
}

preflight() {
  stand_preflight  # exits if any name of this run is taken; nothing is created before it
  foreign > "$dir/foreign.before"
  echo "preflight: prefix $run is free; $(wc -l < "$dir/foreign.before" | tr -d ' ') other containers recorded, will not be touched"
}

isolation_check() {
  foreign > "$dir/foreign.now"
  if cmp -s "$dir/foreign.before" "$dir/foreign.now"; then
    echo "PASS изоляция после $1 | ожидание: чужие контейнеры не изменились | факт: без изменений"
  else
    echo "FAIL изоляция после $1 | ожидание: чужие контейнеры не изменились | факт:"
    diff "$dir/foreign.before" "$dir/foreign.now" || true
    failed="$failed isolation:$1"
  fi
}

# fault <stop|pause|unpause|start> <service>: only containers of this run
own_container() { # <service>: the container carries this run's label AND token
  [ "$("$DOCKER" inspect -f '{{index .Config.Labels "frp.stand"}} {{index .Config.Labels "frp.stand.token"}}' \
        "$run-$1" 2>/dev/null || true)" = "$run $STAND_TOKEN" ]
}
fault() {
  own_container "$2" || { echo "refused: $run-$2 is not a container of this run"; exit 1; }
  # explicit exit: inside `experiment` (an `||` context) POSIX sh ignores set -e
  "$DOCKER" "$1" "$run-$2" >/dev/null || { echo "docker $1 $run-$2 failed"; exit 1; }
}

# Bring every stand container back (paused → unpause, stopped → start) and wait until ready.
restore_all() {
  for c in pg mq auth catalog vehicle routing planner trip import; do
    st="$("$DOCKER" inspect -f '{{.State.Status}}' "$run-$c")"
    case "$st" in
      paused) fault unpause "$c" ;;
      exited|created) fault start "$c" ;;
    esac
  done
  wait_pg; wait_mq
  for pair in auth:8000 catalog:8002 vehicle:8004 routing:8003 planner:8005 trip:8006 import:8001; do
    wait_ready "${pair%%:*}" "${pair##*:}"
  done
}

client() { stand_client faults/faults_client.py "$1" || failed="$failed $1"; }
started() { # start times of the service containers (a restart would change them)
  for c in auth catalog vehicle routing planner trip import; do "$DOCKER" inspect -f '{{.State.StartedAt}}' "$run-$c"; done
}
# stand_env leaves umask 077 for private files. On Linux the client (uid 10001)
# reads these non-secret timestamps through a bind mount owned by the runner.
write_marker() { # file name, producer (now or started)
  "$2" > "$state/$1" || exit 1
  chmod 644 "$state/$1" || exit 1
}
mark_restore() { write_marker restore_t0 now; }
dump_logs() {
  for c in trip planner routing catalog vehicle auth import; do
    "$DOCKER" logs "$run-$c" > "$dir/now.log" 2>&1
    # lines of containers replaced earlier in this run (F3b planner, F3d trip) come first
    cat $( [ -f "$dir/$c-history.log" ] && echo "$dir/$c-history.log") "$dir/now.log" > "$state/logs/$c.log"
  done
  chmod 644 "$state"/logs/*.log
}
# replace_svc <planner|trip> [docker args]: the same service of this run with other settings;
# its earlier log lines are kept for the log checks
replace_svc() {
  svc="$1"; shift
  own_container "$svc" || { echo "refused: $run-$svc is not a container of this run"; exit 1; }
  "$DOCKER" logs "$run-$svc" >> "$dir/$svc-history.log" 2>&1 || true
  "$DOCKER" rm -f "$run-$svc" >/dev/null || { echo "docker rm $run-$svc failed"; exit 1; }
  "start_$svc" "$@"
  case "$svc" in planner) wait_ready planner 8005 ;; trip) wait_ready trip 8006 ;; esac
}
# experiment <name> <function>: run, then ALWAYS restore and check isolation
experiment() {
  echo "== $1"
  "$2" || failed="$failed $1"
  restore_all
  echo "   restored: all 9 stand containers running and ready"
  isolation_check "$1"
}

exp_routing() {
  fault pause routing
  client routing_hang
  fault unpause routing; mark_restore
  client routing_back
  fault stop routing
  client routing_down
  fault start routing; mark_restore
  client routing_back
}
exp_db() {
  write_marker started_before started
  fault stop pg
  client db_down
  fault start pg; mark_restore
  write_marker started_after started
  client db_back
  fault pause pg
  client db_frozen
  fault unpause pg; mark_restore
  write_marker started_after started
  client db_back
}
exp_broker() {
  fault stop mq
  client mq_down
  dump_logs
  client mq_logs
  fault start mq; mark_restore
  client mq_back
}
exp_broker_compute() {
  replace_svc planner -e ROUTING_TIMEOUT_S=30  # the frozen routing must not time out while the broker goes
  client compute_trip
  fault pause routing
  client compute_miss
  fault stop mq
  fault unpause routing
  client compute_stored
  fault start mq; mark_restore
  client compute_back
  replace_svc planner                      # back to the stand's settings (ROUTING_TIMEOUT_S=3)
}
exp_broker_pause() {
  client pause_trip
  fault pause mq; write_marker pause_t0 now
  client pause_during
  dump_logs
  client pause_logs
  fault unpause mq; mark_restore
  client pause_back
}
exp_watchdog() {
  replace_svc trip -e TRIP_REPLAN_TIMEOUT_S=8 -e TRIP_WATCHDOG_INTERVAL_S=1  # 120 s → 8 s for the test
  client wd_trip
  fault stop planner
  client wd_miss
  fault start planner; wait_ready planner 8005
  client wd_late
  client wd_replan
  replace_svc trip                         # back to TRIP_REPLAN_TIMEOUT_S=120
}
exp_access() {
  dump_logs
  client access
  client ids
  dump_logs
  client leaks
}

preflight
echo "== build images (own Dockerfile per service, tag :$run)"
stand_build
stand_env
cp "$dir/secrets.txt" "$state/secrets.txt"; chmod 644 "$state/secrets.txt"  # for the leak scan only
stand_graph
echo "== start the stand $run: postgres, rabbitmq, auth, catalog, vehicle, routing, planner, trip"
stand_start
client setup
[ -z "$failed" ] || { echo "setup failed"; exit 1; }

experiment "F1 routing" exp_routing
experiment "F2 database" exp_db
experiment "F3 broker" exp_broker
experiment "F3b broker lost while planner computes" exp_broker_compute
experiment "F3c warm broker frozen (pause)" exp_broker_pause
experiment "F3d watchdog and a late PlanReady" exp_watchdog
experiment "F4 access, ids, leaks" exp_access

echo "== table (no ids, no secrets)"
python3 - "$state/facts.jsonl" <<'EOF'
import json, sys
rows = [json.loads(x) for x in open(sys.argv[1], encoding="utf-8")]
print("| Опыт | Что | Предел | Факт, с | Код | Готовность | Восстановление |")
print("|---|---|---|---:|---|---|---|")
for r in rows:
    print(f"| {r['experiment']} | {r['what']} | {r['limit']} | {r['seconds']} | {r['code']} | {r['ready']} | {r['recovery']} |")
EOF
if [ -n "$failed" ]; then echo "faults: FAILED:$failed"; exit 1; fi
echo "faults: all experiments passed, every fault restored"
