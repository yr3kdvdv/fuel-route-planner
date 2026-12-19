#!/bin/sh
# make demo-osrm (B8, #9): the six services with a REAL local OSRM graph and the real Romanian
# stations, on a compose project of its own (frposrm, gateway 127.0.0.1:8091, RabbitMQ UI 15674).
# Prepared beforehand, outside Git (lab2/docs/routing-graph.md, section "Граф Яссы–Бухарест"):
#   OSRM_DATA_DIR  folder with <OSRM_GRAPH>.* (default ~/frp-osrm/graph, graph iasi-bucuresti.osrm)
#   OSM_DIR        folder with romania.osm.pbf  (default ~/frp-osrm/osm)
# No network is needed during the run: import reads the file from a server inside the compose
# network, routing asks the local osrm-routed. The stack stays up; make demo-down removes it.
set -eu
DOCKER="${DOCKER:-docker}"
PYTHON="${PYTHON:-python3}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
cd "$root"
OSRM_DATA_DIR="${OSRM_DATA_DIR:-$HOME/frp-osrm/graph}"
OSRM_GRAPH="${OSRM_GRAPH:-iasi-bucuresti.osrm}"
OSM_DIR="${OSM_DIR:-$HOME/frp-osrm/osm}"
[ -f "$OSRM_DATA_DIR/$OSRM_GRAPH.properties" ] || { echo "нет графа $OSRM_DATA_DIR/$OSRM_GRAPH.* — см. lab2/docs/routing-graph.md"; exit 2; }
[ -f "$OSM_DIR/romania.osm.pbf" ] || { echo "нет $OSM_DIR/romania.osm.pbf — см. lab2/docs/routing-graph.md"; exit 2; }
export OSRM_DATA_DIR OSRM_GRAPH OSM_DIR
GATEWAY_PORT="${DEMO_OSRM_PORT:-8091}"
RABBITMQ_UI_PORT="${DEMO_OSRM_MQ_UI_PORT:-15674}"
export GATEWAY_PORT RABBITMQ_UI_PORT
COMPOSE="$DOCKER compose -f lab2/compose.yaml -f lab2/tests/demo/compose-osrm.yaml --env-file lab2/.env -p frposrm"
GATEWAY_URL="http://127.0.0.1:$GATEWAY_PORT"
RABBITMQ_UI_URL="http://127.0.0.1:$RABBITMQ_UI_PORT"
export COMPOSE GATEWAY_URL RABBITMQ_UI_URL

echo "== ревизия: $(git rev-parse HEAD) ($(git rev-parse --abbrev-ref HEAD)), изменённых файлов: $(git status --porcelain --untracked-files=no | wc -l | tr -d ' ')"
echo "== граф: $OSRM_DATA_DIR/$OSRM_GRAPH; выгрузка: $OSM_DIR/romania.osm.pbf ($(wc -c < "$OSM_DIR/romania.osm.pbf" | tr -d ' ') байт)"
$COMPOSE down --remove-orphans --volumes >/dev/null 2>&1 || true
start=$(date +%s)
$COMPOSE up -d --build --wait --wait-timeout 300
echo "   готово за $(( $(date +%s) - start )) с; шлюз $GATEWAY_URL"
rc=0
rm -f lab2/tests/demo/out/osrm-run.json lab2/tests/demo/out/osrm.html   # no stale result of an earlier run
"$PYTHON" lab2/tests/demo/demo_osrm.py || rc=$?
# the scheme must be THIS run's: a render error is an error, an old HTML is never shown
"$PYTHON" lab2/tests/demo/render.py lab2/tests/demo/out/osrm-run.json lab2/tests/demo/out/osrm.html \
  || { echo "ОШИБКА: схема lab2/tests/demo/out/osrm.html не создана"; rc=1; }
echo "memory: $("$DOCKER" stats --no-stream --format '{{.Name}} {{.MemUsage}}' frposrm-osrm-1 frposrm-routing-1 frposrm-import-1 2>/dev/null | tr '\n' ';')"
echo "== стек frposrm оставлен запущенным: $GATEWAY_URL; остановить: make demo-down"
exit "$rc"
