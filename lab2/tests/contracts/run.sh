#!/bin/sh
# make contracts: static contract checks in the test tools image (no DB, no network).
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
"$DOCKER" build -q -f "$root/lab2/services/catalog/Dockerfile" -t frp/catalog:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null
exec "$DOCKER" run --rm --network none -e CATALOG_DIR=/srv -e IMPORT_DIR=/import -e VEHICLE_DIR=/vehicle -e ROUTING_DIR=/routing -e PLANNER_DIR=/planner -e TRIP_DIR=/trip \
  -e CONTRACTS_DIR=/contracts -e TEST_DATA_DIR=/data \
  -v "$root/lab2/services/import/app:/import/app:ro" \
  -v "$root/lab2/services/vehicle/app:/vehicle/app:ro" \
  -v "$root/lab2/services/routing/app:/routing/app:ro" \
  -v "$root/lab2/services/planner/app:/planner/app:ro" \
  -v "$root/lab2/services/trip/app:/trip/app:ro" \
  -v "$root/lab2/contracts:/contracts:ro" -v "$root/lab2/tests/data:/data:ro" \
  -v "$root/lab2/tests/contracts/check_contracts.py:/tools/check_contracts.py:ro" \
  frp/catalog-test:dev python /tools/check_contracts.py
