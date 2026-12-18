#!/bin/sh
# Self-test of make faults (B7, #8, Codex review of 2ef6924): the harness must not destroy what
# it did not create, and the leak scan must not pass a leak. Runs before the experiments.
#   S1 prefix conflict: resources named like the stand (<run>-trip, <run>-pgdata, <run>) exist
#      before the run and carry no label of it → run.sh refuses (preflight) and all three survive
#   S2 stand_remove with this run's name but another token → the same-name resources survive
#   S3 stand_remove with the run's own token → its labelled resources are removed (not a no-op)
#   S4 leak scan, synthetic answers with a Bearer token and a JWT in a header and in a body
#      (22 × 503, 2 of them dirty) → the scan FAILS
#   S5 the same without the token, plus a 401 with "WWW-Authenticate: Bearer" (RFC 6750, sent by
#      the platform) → the scan PASSES (no false alarm)
# Creates only its own decoys and images (frp-faults-selftest-<pid>-*, tag frp/*:<that name>)
# and removes them by the recorded ID / its own label at exit.
#   sh lab2/tests/faults/selftest.sh   (needs Docker; ~20 s with a warm build cache)
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
self="frp-faults-selftest-$$"
tok="$(openssl rand -hex 8)"
dir="$(mktemp -d)"
ids="$dir/ids"; : > "$ids"
failed=""
cleanup() {
  # only what this script created: decoys by recorded ID, images by its own label
  while read -r kind id; do
    case "$kind" in
      c) "$DOCKER" rm -f -v "$id" >/dev/null 2>&1 || true ;;
      v) "$DOCKER" volume rm "$id" >/dev/null 2>&1 || true ;;
      n) "$DOCKER" network rm "$id" >/dev/null 2>&1 || true ;;
    esac
  done < "$ids"
  for img in $("$DOCKER" images -q --filter "label=frp.selftest.token=$tok" | sort -u); do
    "$DOCKER" image rm -f "$img" >/dev/null 2>&1 || true
  done
  rm -rf "$dir"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

pass() { echo "PASS $1 | ожидание: $2 | факт: $3"; }
fail() { echo "FAIL $1 | ожидание: $2 | факт: $3"; failed="$failed $1"; }
exists() { "$DOCKER" "$1" inspect "$2" >/dev/null 2>&1; }

echo "== selftest: build own images (tag :$self)"
"$DOCKER" build -q --label "frp.selftest.token=$tok" -f "$root/lab2/services/catalog/Dockerfile" \
  -t "frp/catalog:$self" "$root/lab2" >/dev/null
"$DOCKER" build -q --label "frp.selftest.token=$tok" --build-arg "BASE=frp/catalog:$self" \
  -f "$root/lab2/tests/contracts/Dockerfile" -t "frp/catalog-test:$self" "$root/lab2" >/dev/null
img="frp/catalog-test:$self"

decoys() { # name → creates <name>-trip, <name>-pgdata, <name> WITHOUT any stand label
  c="$("$DOCKER" create --name "$1-trip" "$img" true)"; echo "c $c" >> "$ids"
  "$DOCKER" volume create "$1-pgdata" >/dev/null; echo "v $1-pgdata" >> "$ids"
  n="$("$DOCKER" network create "$1")"; echo "n $n" >> "$ids"
  echo "$c $1-pgdata $n"
}
survived() { # "c vol n" → how many of the three still exist
  set -- $1; k=0
  exists container "$1" && k=$((k + 1)); exists volume "$2" && k=$((k + 1)); exists network "$3" && k=$((k + 1))
  echo "$k"
}

# S1 ----------------------------------------------------------------------------------------
victim="$self-a"
d="$(decoys "$victim")"
code=0
out="$(FAULTS_RUN="$victim" DOCKER="$DOCKER" sh "$root/lab2/tests/faults/run.sh" 2>&1)" || code=$?
left="$(survived "$d")"
if [ "$code" -ne 0 ] && echo "$out" | grep -q "^preflight:.*refusing" && [ "$left" = 3 ]; then
  pass "S1 конфликт префикса" "отказ preflight, 3 чужих ресурса на месте" "код $code, на месте $left из 3"
else
  fail "S1 конфликт префикса" "отказ preflight, 3 чужих ресурса на месте" \
    "код $code, на месте $left из 3; $(echo "$out" | grep -E '^preflight|refus|removed' | head -3 | tr '\n' ' ')"
fi

# S2 ----------------------------------------------------------------------------------------
victim="$self-b"
d="$(decoys "$victim")"
( run="$victim"; dir="$dir"; . "$root/lab2/tests/e2e/stand.sh"; STAND_TOKEN="$(openssl rand -hex 8)"; STAND_CREATED=1
  stand_remove ) >/dev/null 2>&1 || true
left="$(survived "$d")"
if [ "$left" = 3 ]; then
  pass "S2 stand_remove: тёзки без метки прогона" "3 из 3 на месте" "$left из 3"
else
  fail "S2 stand_remove: тёзки без метки прогона" "3 из 3 на месте" "$left из 3"
fi

# S3 ----------------------------------------------------------------------------------------
own="$self-c"; t2="$(openssl rand -hex 8)"
lab="--label frp.stand=$own --label frp.stand.token=$t2"
c="$("$DOCKER" create $lab --name "$own-trip" "$img" true)"; echo "c $c" >> "$ids"
"$DOCKER" volume create $lab "$own-pgdata" >/dev/null; echo "v $own-pgdata" >> "$ids"
n="$("$DOCKER" network create $lab "$own")"; echo "n $n" >> "$ids"
( run="$own"; dir="$dir"; . "$root/lab2/tests/e2e/stand.sh"; STAND_TOKEN="$t2"; STAND_CREATED=1
  stand_remove ) >/dev/null 2>&1 || true
left="$(survived "$c $own-pgdata $n")"
if [ "$left" = 0 ]; then
  pass "S3 stand_remove: свои ресурсы с меткой и токеном" "удалены 3 из 3" "осталось $left"
else
  fail "S3 stand_remove: свои ресурсы с меткой и токеном" "удалены 3 из 3" "осталось $left"
fi

# S4, S5 ------------------------------------------------------------------------------------
leak_state() { # dir dirty(0|1)
  mkdir -p "$1/logs"; echo '{"nodes": {}}' > "$1/e2e-graph.json"
  openssl rand -hex 16 > "$1/secrets.txt"
  for s in trip planner routing catalog vehicle auth import; do : > "$1/logs/$s.log"; done
  python3 - "$1" "$2" <<'EOF'
import json, sys
d, dirty = sys.argv[1], sys.argv[2] == "1"
jwt = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJkcml2ZXIiLCJleHAiOjF9.c2lnbmF0dXJlLXRlc3Q"
rows = []
for i in range(22):
    body = {"type": "/v1/problems/service-unavailable", "title": "Сервис временно недоступен", "status": 503,
            "detail": "Повторите запрос позже.", "instance": f"/v1/trips/{i}", "code": "database_unavailable",
            "request_id": f"00000000-0000-4000-8000-{i:012d}"}
    headers = {"content-type": "application/problem+json", "retry-after": "5"}
    if dirty and i == 3:
        headers["x-debug-auth"] = "Bearer " + jwt          # token in a header
    if dirty and i == 7:
        body["detail"] = "upstream said: Authorization: Bearer " + jwt  # token in a body
    rows.append({"label": f"synthetic {i}", "method": "GET", "url": "trip:8006/x", "status": 503,
                 "headers": headers, "body": json.dumps(body, ensure_ascii=False)})
rows.append({"label": "synthetic 401", "method": "GET", "url": "trip:8006/x", "status": 401,
             "headers": {"content-type": "application/problem+json", "www-authenticate": "Bearer"},
             "body": json.dumps({"status": 401, "code": "token_missing"})})
with open(f"{d}/responses.jsonl", "w", encoding="utf-8") as f:
    for r in rows:
        f.write(json.dumps(r, ensure_ascii=False) + "\n")
EOF
  chmod -R a+rX "$1"
}
scan() { # state dir → output of the real leaks step
  "$DOCKER" run --rm --network none -e E2E_STEP=leaks -v "$root/lab2/tests:/tests:ro" \
    -v "$root/lab2/contracts:/contracts:ro" -v "$1:/state:ro" "$img" python /tests/faults/faults_client.py 2>&1
}
chmod 755 "$dir"
leak_state "$dir/dirty" 1
code=0; out="$(scan "$dir/dirty")" || code=$?
line="$(echo "$out" | grep "F4 ответы клиенту без секретов" || true)"
if [ "$code" -ne 0 ] && echo "$line" | grep -q "^FAIL"; then
  pass "S4 скан: Bearer/JWT в заголовке и теле" "FAIL проверки ответов" "$(echo "$line" | cut -c1-140)"
else
  fail "S4 скан: Bearer/JWT в заголовке и теле" "FAIL проверки ответов" "код $code; $(echo "$line" | cut -c1-140)"
fi
leak_state "$dir/clean" 0
code=0; out="$(scan "$dir/clean")" || code=$?
if [ "$code" -eq 0 ]; then
  pass "S5 скан: чистые ответы и 401 с WWW-Authenticate: Bearer" "PASS, без ложной тревоги" "код 0"
else
  fail "S5 скан: чистые ответы и 401 с WWW-Authenticate: Bearer" "PASS, без ложной тревоги" \
    "код $code; $(echo "$out" | grep '^FAIL' | head -2 | cut -c1-140 | tr '\n' ' ')"
fi

if [ -n "$failed" ]; then echo "selftest: FAILED:$failed"; exit 1; fi
echo "selftest: all cases passed"
