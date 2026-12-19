# Fuel Route Planner · LR2 commands (B1). Run from the repository root.
#   make doctor   check machine, Docker, limits, arm64 images (installs nothing)
#   make up       create lab2/.env if missing, build and start, wait until healthy
#   make smoke    access, isolation, readiness checks through the real gateway
#   make down     stop and remove containers, keep data volumes
#   make clean    down + delete volumes (clean state for the next `make up`)
#   make unit     platform unit tests inside the service image (no network)
#   make test     unit + catalog, import, vehicle, routing, planner and trip tests on live processes (throwaway DB, no OSRM)
#   make contracts  OpenAPI/event schemas, embedded examples, catalog, import, vehicle, routing and planner code vs. contract
#   make routing-osrm  routing against a real local OSRM graph (prepared by hand, see lab2/docs/routing-graph.md)
#   make e2e      missed stop through RabbitMQ between separate containers: repeated StopMissed, planner crash
#                 after COMMIT before ACK, late PlanReady v2 while v3 waits; DB and API compared (B6)
#   make faults   routing, database and broker stopped one at a time on a stand of its own (frp-faults-*),
#                 restored after each experiment; access, request_id across services, no leaks (B7)
#   make demo     the defence story on fixed data from a clean state (compose project frpdemo, port 8090):
#                 six services, 50/25 l, 10/13 min, trip, GPS, replan via RabbitMQ, repeated event,
#                 restart with data kept, routing stopped; stack left running (B8)
#   make demo-osrm  the same stack with a real local OSRM graph and the real Romanian stations
#                 (project frposrm, port 8091; graph and .osm.pbf outside Git, see lab2/docs/routing-graph.md)
#   make demo-down  stop the demo stacks (frpdemo, frposrm) and delete their volumes
#   make check    kit check (tools/check.py), independent of the application

# Docker Desktop on macOS may not put docker in PATH: fall back to the app bundle.
DOCKER ?= $(shell command -v docker 2>/dev/null || echo /Applications/Docker.app/Contents/Resources/bin/docker)
export PATH := $(dir $(DOCKER)):$(PATH)
COMPOSE := $(DOCKER) compose -f lab2/compose.yaml --env-file lab2/.env -p frp
export COMPOSE
PYTHON ?= python3

.PHONY: demo demo-osrm demo-down doctor env up smoke smoke-fast down clean unit test catalog-test import-test vehicle-test routing-test planner-test trip-test routing-osrm e2e faults contracts check logs ps stats

doctor:
	@DOCKER="$(DOCKER)" sh lab2/scripts/doctor.sh

env:
	@sh lab2/scripts/gen-env.sh

up: env
	$(COMPOSE) up -d --build --wait --wait-timeout 180
	@$(COMPOSE) ps --format 'table {{.Service}}\t{{.State}}\t{{.Health}}'

smoke:
	$(PYTHON) lab2/tests/smoke/smoke.py

smoke-fast:
	$(PYTHON) lab2/tests/smoke/smoke.py --skip-db-fault

# down/clean need the same variables as up (compose checks ${VAR:?}): create .env if absent.
down: env
	$(COMPOSE) down --remove-orphans

clean: env
	$(COMPOSE) down --remove-orphans --volumes

unit:
	$(DOCKER) build -q -f lab2/services/vehicle/Dockerfile -t frp/vehicle:dev lab2 >/dev/null
	$(DOCKER) run --rm --network none -v "$(CURDIR)/lab2/platform/tests:/tests:ro" \
	  -v "$(CURDIR)/lab2/contracts:/contracts:ro" \
	  -e PYTHONDONTWRITEBYTECODE=1 frp/vehicle:dev python -m pytest -q -p no:cacheprovider /tests

test: unit catalog-test import-test vehicle-test routing-test planner-test trip-test

# Own containers and network (frp-catalog-test-*), tmpfs database: does not touch `make up`.
catalog-test:
	DOCKER="$(DOCKER)" sh lab2/services/catalog/tests/run.sh

# Own containers and network (frp-import-test-*): live import + catalog, stub access
# component, stub source and a fault proxy; tmpfs database. Does not touch `make up`.
import-test:
	DOCKER="$(DOCKER)" sh lab2/services/import/tests/run.sh

# Own containers and network (frp-vehicle-test-*): live vehicle processes, tmpfs database,
# real HTTP against lab2/tests/range-cases.json. Does not touch `make up`.
vehicle-test:
	DOCKER="$(DOCKER)" sh lab2/tests/vehicle/run.sh

# No database, no network (--network none): fixed-data adapter, fake OSRM, dead OSRM.
routing-test:
	DOCKER="$(DOCKER)" sh lab2/tests/routing/run.sh

# Own containers and network (frp-planner-test-*): live planner + catalog, vehicle and routing
# (fixed planner graph), stub access component, fault proxies; tmpfs database. Does not touch `make up`.
planner-test:
	DOCKER="$(DOCKER)" sh lab2/tests/planner/run.sh

# Own containers and network (frp-trip-test-*): a live trip process, throwaway trip_db and RabbitMQ;
# the test plays the access component and planner (HTTP and the bus). Does not touch `make up`.
trip-test:
	DOCKER="$(DOCKER)" sh lab2/services/trip/tests/run.sh

# Own containers, network and volume (frp-e2e-*): postgres, rabbitmq, auth, catalog, vehicle, routing
# (fixed e2e graph), planner, trip — each from its own Dockerfile; faults injected from outside. ~3 min.
e2e:
	DOCKER="$(DOCKER)" sh lab2/tests/e2e/run.sh

# Own stand (frp-faults-*, the same containers as e2e): one dependency down at a time, restored and
# checked after every experiment; containers outside test stands are recorded and must not change. ~4 min.
# selftest first: prefix conflict must delete nothing foreign, the leak scan must catch a token.
faults:
	DOCKER="$(DOCKER)" sh lab2/tests/faults/selftest.sh
	DOCKER="$(DOCKER)" sh lab2/tests/faults/run.sh

# Real local OSRM on a graph outside Git (OSRM_DATA_DIR, see lab2/docs/routing-graph.md).
routing-osrm:
	DOCKER="$(DOCKER)" sh lab2/tests/routing/osrm-live.sh

# Own compose project (frpdemo, 127.0.0.1:8090, RabbitMQ UI 127.0.0.1:15673): `make up` is not touched.
demo: env
	DOCKER="$(DOCKER)" PYTHON="$(PYTHON)" sh lab2/tests/demo/run.sh

# Real OSRM (OSRM_DATA_DIR/OSRM_GRAPH) and the regional .osm.pbf for import (OSM_DIR), both outside Git.
demo-osrm: env
	DOCKER="$(DOCKER)" PYTHON="$(PYTHON)" sh lab2/tests/demo/osrm.sh

demo-down: env
	GATEWAY_PORT=8090 RABBITMQ_UI_PORT=15673 $(DOCKER) compose -f lab2/compose.yaml --env-file lab2/.env -p frpdemo down --remove-orphans --volumes
	OSRM_DATA_DIR=/nonexistent OSM_DIR=/nonexistent GATEWAY_PORT=8091 RABBITMQ_UI_PORT=15674 $(DOCKER) compose -f lab2/compose.yaml \
	  -f lab2/tests/demo/compose-osrm.yaml --env-file lab2/.env -p frposrm down --remove-orphans --volumes

contracts:
	DOCKER="$(DOCKER)" sh lab2/tests/contracts/run.sh

check:
	$(PYTHON) tools/check.py

logs:
	$(COMPOSE) logs --no-color --tail 200

ps:
	$(COMPOSE) ps

stats:
	$(DOCKER) stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}'
