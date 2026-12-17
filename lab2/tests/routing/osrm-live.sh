#!/bin/sh
# make routing-osrm (B4, #5): routing against a REAL local OSRM, separate from make test.
# Needs a graph prepared by hand (lab2/docs/routing-graph.md); the graph is never in Git.
#   OSRM_DATA_DIR  folder with <name>.osrm.* files            (required)
#   OSRM_GRAPH     graph base name inside it                    (default iasi.osrm)
# Containers on their own network (frp-routing-live-*): OSRM, a static JWKS, the routing
# service image (frp/routing:dev, ROUTING_ENGINE=osrm) and the client (osrm_live.py).
# Phases: ok -> OSRM paused (timeout) -> OSRM stopped (down) -> OSRM started (recovered).
# The private test key lives in a temp folder for this run only and is never printed.
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
: "${OSRM_DATA_DIR:?set OSRM_DATA_DIR to the folder with the prepared graph, see lab2/docs/routing-graph.md}"
OSRM_GRAPH="${OSRM_GRAPH:-iasi.osrm}"
OSRM_IMAGE="${OSRM_IMAGE:-ghcr.io/project-osrm/osrm-backend:v26.4.0@sha256:d01fa0c7b74cea5ef89565222840e66c7359e0db1d8a2ff59eb62dec1dc6858e}"
[ -f "$OSRM_DATA_DIR/$OSRM_GRAPH.properties" ] || { echo "no graph $OSRM_DATA_DIR/$OSRM_GRAPH.* (see lab2/docs/routing-graph.md)"; exit 2; }
run="frp-routing-live-$$"
keys="$(mktemp -d)"
cleanup() {
  "$DOCKER" rm -f "$run-osrm" "$run-jwks" "$run-routing" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$run" >/dev/null 2>&1 || true
  rm -rf "$keys"
}
trap cleanup EXIT INT TERM

"$DOCKER" build -q -f "$root/lab2/services/routing/Dockerfile" -t frp/routing:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/services/catalog/Dockerfile" -t frp/catalog:dev "$root/lab2" >/dev/null
"$DOCKER" build -q -f "$root/lab2/tests/contracts/Dockerfile" -t frp/catalog-test:dev "$root/lab2" >/dev/null
client() {
  "$DOCKER" run --rm --network "$run" -e LIVE_KEYS_DIR=/keys -v "$keys:/keys" \
    -v "$root/lab2/tests/routing:/tests:ro" frp/catalog-test:dev python /tests/osrm_live.py "$@"
}
"$DOCKER" network create "$run" >/dev/null
"$DOCKER" run --rm --network none -v "$keys:/keys" -v "$root/lab2/tests/routing:/tests:ro" \
  -u "$(id -u):$(id -g)" frp/catalog-test:dev python /tests/osrm_live.py keys /keys

"$DOCKER" run -d --name "$run-osrm" --network "$run" --memory 1g -v "$OSRM_DATA_DIR:/data:ro" \
  "$OSRM_IMAGE" osrm-routed --algorithm mld "/data/$OSRM_GRAPH" >/dev/null
"$DOCKER" run -d --name "$run-jwks" --network "$run" -v "$keys/pub:/pub:ro" \
  python:3.12-slim-bookworm python -m http.server 8000 -d /pub >/dev/null
"$DOCKER" run -d --name "$run-routing" --network "$run" --memory 256m \
  -e ROUTING_ENGINE=osrm -e OSRM_URL="http://$run-osrm:5000" \
  -e JWKS_URL="http://$run-jwks:8000/jwks.json" -e JWT_ISSUER=frp-auth frp/routing:dev >/dev/null
base="http://$run-routing:8003"

i=0
until "$DOCKER" exec "$run-routing" python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8003/ready',timeout=2)" 2>/dev/null; do
  i=$((i + 1)); [ "$i" -lt 60 ] || { echo "routing not ready"; "$DOCKER" logs "$run-routing" | tail; "$DOCKER" logs "$run-osrm" | tail; exit 1; }
  sleep 1
done
echo "OSRM: $("$DOCKER" exec "$run-osrm" osrm-routed --version), image $OSRM_IMAGE"
echo "graph: $OSRM_GRAPH, $(du -sh "$OSRM_DATA_DIR" | cut -f1) on disk (with source .pbf if kept there)"

status=0
client ok "$base" || status=1
echo "memory after requests: $("$DOCKER" stats --no-stream --format '{{.Name}} {{.MemUsage}}' "$run-osrm" "$run-routing" | tr '\n' ';')"

echo "== OSRM paused (docker pause): connection accepted by the kernel, no answer"
"$DOCKER" pause "$run-osrm" >/dev/null
client timeout "$base" || status=1
"$DOCKER" unpause "$run-osrm" >/dev/null

echo "== OSRM stopped (docker stop): connection refused / name not resolved"
"$DOCKER" stop -t 2 "$run-osrm" >/dev/null
client down "$base" || status=1

echo "== OSRM started again, routing NOT restarted"
"$DOCKER" start "$run-osrm" >/dev/null
client recovered "$base" || status=1

echo "== routing log lines (JSON, no tokens, no coordinates)"
"$DOCKER" logs "$run-routing" 2>&1 | grep -E '"(osrm_timeout|osrm_error|no_route|detours_done)"' | head -6
if "$DOCKER" logs "$run-routing" 2>&1 | grep -qE 'Bearer|eyJ|47\.1585'; then echo "FAIL: token or coordinates in the log"; status=1; fi
echo "routing-osrm: $([ "$status" -eq 0 ] && echo OK || echo FAIL)"
exit "$status"
