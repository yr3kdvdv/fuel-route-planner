# Fuel Route Planner · LR2 commands (B1). Run from the repository root.
#   make doctor   check machine, Docker, limits, arm64 images (installs nothing)
#   make up       create lab2/.env if missing, build and start, wait until healthy
#   make smoke    access, isolation, readiness checks through the real gateway
#   make down     stop and remove containers, keep data volumes
#   make clean    down + delete volumes (clean state for the next `make up`)
#   make unit     platform unit tests inside the service image (no network)
#   make test     unit + catalog, import, vehicle, routing and planner tests on live processes (throwaway DB, no OSRM)
#   make contracts  OpenAPI/event schemas, embedded examples, catalog, import, vehicle, routing and planner code vs. contract
#   make routing-osrm  routing against a real local OSRM graph (prepared by hand, see lab2/docs/routing-graph.md)
#   make check    kit check (tools/check.py), independent of the application

# Docker Desktop on macOS may not put docker in PATH: fall back to the app bundle.
DOCKER ?= $(shell command -v docker 2>/dev/null || echo /Applications/Docker.app/Contents/Resources/bin/docker)
export PATH := $(dir $(DOCKER)):$(PATH)
COMPOSE := $(DOCKER) compose -f lab2/compose.yaml --env-file lab2/.env -p frp
export COMPOSE
PYTHON ?= python3

.PHONY: doctor env up smoke smoke-fast down clean unit test catalog-test import-test vehicle-test routing-test planner-test routing-osrm contracts check logs ps stats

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

test: unit catalog-test import-test vehicle-test routing-test planner-test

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

# Real local OSRM on a graph outside Git (OSRM_DATA_DIR, see lab2/docs/routing-graph.md).
routing-osrm:
	DOCKER="$(DOCKER)" sh lab2/tests/routing/osrm-live.sh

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
