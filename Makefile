# Fuel Route Planner · LR2 commands (B1). Run from the repository root.
#   make doctor   check machine, Docker, limits, arm64 images (installs nothing)
#   make up       create lab2/.env if missing, build and start, wait until healthy
#   make smoke    access, isolation, readiness checks through the real gateway
#   make down     stop and remove containers, keep data volumes
#   make clean    down + delete volumes (clean state for the next `make up`)
#   make unit     platform unit tests inside the service image (no network)
#   make check    kit check (tools/check.py), independent of the application

# Docker Desktop on macOS may not put docker in PATH: fall back to the app bundle.
DOCKER ?= $(shell command -v docker 2>/dev/null || echo /Applications/Docker.app/Contents/Resources/bin/docker)
export PATH := $(dir $(DOCKER)):$(PATH)
COMPOSE := $(DOCKER) compose -f lab2/compose.yaml --env-file lab2/.env -p frp
export COMPOSE
PYTHON ?= python3

.PHONY: doctor env up smoke smoke-fast down clean unit check logs ps stats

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

check:
	$(PYTHON) tools/check.py

logs:
	$(COMPOSE) logs --no-color --tail 200

ps:
	$(COMPOSE) ps

stats:
	$(DOCKER) stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}'
