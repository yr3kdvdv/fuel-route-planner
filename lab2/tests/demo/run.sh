#!/bin/sh
# make demo (B8, #9): the defence story on fixed data, from a clean state, on a compose project
# of its own (DEMO_PROJECT, default frpdemo) and its own host ports — it never touches the
# working stack of `make up` (project frp, port 8080) or the test stands (frp-e2e-*, frp-faults-*).
#   1. docker compose -p frpdemo down --volumes   (only frpdemo_* volumes: clean catalog/trips)
#   2. docker compose -p frpdemo up --build --wait (six services + postgres, rabbitmq, auth, gateway)
#   3. python3 lab2/tests/demo/demo.py              (through the gateway, writes out/demo-run.json)
#   4. python3 lab2/tests/demo/render.py            (out/demo.html: the scheme of this run)
# The stack stays up for questions (Swagger-free: contracts in lab2/contracts/openapi);
# stop it with `make demo-down`. Secrets come from lab2/.env (make env), never printed.
set -eu
DOCKER="${DOCKER:-docker}"
PYTHON="${PYTHON:-python3}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
cd "$root"
DEMO_PROJECT="${DEMO_PROJECT:-frpdemo}"
# compose reads these from the shell before lab2/.env: own ports, no clash with `make up`
GATEWAY_PORT="${DEMO_PORT:-8090}"
RABBITMQ_UI_PORT="${DEMO_MQ_UI_PORT:-15673}"
export GATEWAY_PORT RABBITMQ_UI_PORT
COMPOSE="$DOCKER compose -f lab2/compose.yaml ${DEMO_COMPOSE_EXTRA:-} --env-file lab2/.env -p $DEMO_PROJECT"
GATEWAY_URL="http://127.0.0.1:$GATEWAY_PORT"
RABBITMQ_UI_URL="http://127.0.0.1:$RABBITMQ_UI_PORT"
export COMPOSE GATEWAY_URL RABBITMQ_UI_URL

echo "== ревизия: $(git rev-parse HEAD) ($(git rev-parse --abbrev-ref HEAD)), изменённых файлов: $(git status --porcelain --untracked-files=no | wc -l | tr -d ' ')"
echo "== $(uname -sm), $("$DOCKER" version --format 'Docker {{.Server.Version}} {{.Server.Arch}}' 2>/dev/null || echo 'Docker недоступен')"
echo "== чистое состояние проекта $DEMO_PROJECT (удаляются только тома ${DEMO_PROJECT}_*)"
$COMPOSE down --remove-orphans --volumes >/dev/null 2>&1 || true
start=$(date +%s)
echo "== сборка и запуск: postgres, rabbitmq, auth, import, catalog, routing, vehicle, planner, trip, gateway"
$COMPOSE up -d --build --wait --wait-timeout 300
echo "   готово за $(( $(date +%s) - start )) с; шлюз $GATEWAY_URL"
$COMPOSE ps --format 'table {{.Service}}\t{{.State}}\t{{.Health}}\t{{.Ports}}'
rc=0
rm -f lab2/tests/demo/out/demo-run.json lab2/tests/demo/out/demo.html   # no stale result of an earlier run
"$PYTHON" lab2/tests/demo/demo.py || rc=$?
# the scheme must be THIS run's: a render error is an error, an old HTML is never shown
"$PYTHON" lab2/tests/demo/render.py lab2/tests/demo/out/demo-run.json lab2/tests/demo/out/demo.html \
  || { echo "ОШИБКА: схема lab2/tests/demo/out/demo.html не создана"; rc=1; }
echo "== стек $DEMO_PROJECT оставлен запущенным для вопросов: $GATEWAY_URL; остановить: make demo-down"
exit "$rc"
