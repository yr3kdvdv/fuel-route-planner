#!/bin/sh
# make test (routing part, B4 #5): live routing processes, no database, no network.
# The routing code is mounted from the checkout (/routing) and started by the tests as real
# uvicorn processes with the fixed-data adapter, a fake OSRM and a dead OSRM address.
# The real OSRM run is separate: lab2/tests/routing/osrm-live.sh (needs a prepared graph).
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
"$DOCKER" build -q -f "$root/lab2/services/catalog/Dockerfile" -t frp/catalog:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null
exec "$DOCKER" run --rm --network none \
  -e ROUTING_DIR=/routing -e CONTRACTS_DIR=/contracts \
  -v "$root/lab2/services/routing:/routing:ro" \
  -v "$root/lab2/tests/routing:/tests:ro" \
  -v "$root/lab2/contracts:/contracts:ro" \
  frp/catalog-test:dev python -m pytest -q -p no:cacheprovider -rs --tb=short ${PYTEST_ARGS:-} \
  /tests/test_1_fixture_example.py /tests/test_2_osrm_adapter.py /tests/test_3_service.py
