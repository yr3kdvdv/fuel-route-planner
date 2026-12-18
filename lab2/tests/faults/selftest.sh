#!/bin/sh
# Self-test of make faults (B7, #8, Codex review of 2ef6924): the harness must not destroy what
# it did not create, and the leak scan must not pass a leak. Runs before the experiments.
#   S0 the self-test itself (Codex review of e949eae, D3): a volume named like its own decoy
#      exists before it starts → it refuses (preflight) and the volume survives
#   S1 prefix conflict: resources named like the stand (<run>-trip, <run>-pgdata, <run>) exist
#      before the run and carry no label of it → run.sh refuses (preflight) and all three survive
#   S2 stand_remove with this run's name but another token → the same-name resources survive
#   S3 stand_remove with the run's own token → its labelled resources are removed (not a no-op)
#   S4 leak scan, 22 synthetic 503 answers, three separate leaks → each makes the scan FAIL:
#      jwt (Bearer + JWT in a header and a body), lower ("bearer <opaque>" in a header),
#      b64 ("Bearer QUFB…QQ==" in a body) — the last two from Codex's review of e949eae
#   S5 the same without a token, plus 401s with "WWW-Authenticate: Bearer" and
#      'Bearer realm="frp", error="invalid_token"' (RFC 6750) → the scan PASSES (no false alarm)
# Creates only its own decoys and images (frp-faults-selftest-<pid>-*, tag frp/*:<that name>), all
# with the label frp.selftest.token=<random>; refuses to start if any name with its prefix exists
# (`docker volume create` of an existing name succeeds silently and returned someone else's volume);
# at exit removes only resources that carry its token. SELFTEST_ID: test-only name for S0.
#   sh lab2/tests/faults/selftest.sh   (needs Docker; ~20 s with a warm build cache)
set -eu
DOCKER="${DOCKER:-docker}"
root="$(cd "$(dirname "$0")/../../.." && pwd)"
self="${SELFTEST_ID:-frp-faults-selftest-$$}"
case "$self" in frp-faults-selftest-*) ;; *) echo "SELFTEST_ID must start with frp-faults-selftest-"; exit 2 ;; esac
case "$self" in *[!a-z0-9-]*) echo "SELFTEST_ID: only a-z, 0-9 and -"; exit 2 ;; esac
tok="$(openssl rand -hex 8)"
# preflight: nothing with this prefix may exist (creates nothing, deletes nothing)
if [ -n "$("$DOCKER" ps -aq --filter "name=^$self")" ] \
   || "$DOCKER" network ls --format '{{.Name}}' | grep -q "^$self" \
   || "$DOCKER" volume ls --format '{{.Name}}' | grep -q "^$self" \
   || [ -n "$("$DOCKER" images -q --filter "reference=frp/*:$self*")" ]; then
  echo "preflight: $self* already exists, refusing to touch it"; exit 1
fi
dir="$(mktemp -d)"
ids="$dir/ids"; : > "$ids"
failed=""
mine() { # kind id → the resource carries this run's token
  case "$1" in
    c) f='{{index .Config.Labels "frp.selftest.token"}}'; t=container ;;
    v) f='{{index .Labels "frp.selftest.token"}}'; t=volume ;;
    n) f='{{index .Labels "frp.selftest.token"}}'; t=network ;;
  esac
  [ "$("$DOCKER" "$t" inspect -f "$f" "$2" 2>/dev/null || true)" = "$tok" ]
}
cleanup() {
  # only what this script created: recorded IDs that carry its token, images by its own label
  while read -r kind id; do
    mine "$kind" "$id" || continue
    case "$kind" in
      c) "$DOCKER" rm -f -v "$id" >/dev/null 2>&1 || true ;;
      v) "$DOCKER" volume rm "$id" >/dev/null 2>&1 || true ;;
      n) "$DOCKER" network rm "$id" >/dev/null 2>&1 || true ;;
    esac
  done < "$ids"
  # S0 control volume: created by this run under its own control label
  [ -z "${control_vol:-}" ] || [ "$("$DOCKER" volume inspect -f '{{index .Labels "frp.selftest.control"}}' \
    "$control_vol" 2>/dev/null || true)" != "$tok" ] || "$DOCKER" volume rm "$control_vol" >/dev/null 2>&1 || true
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

# S0 ----------------------------------------------------------------------------------------
inner="$self-z"
control_vol="$inner-a-pgdata"
"$DOCKER" volume create --label "frp.selftest.control=$tok" "$control_vol" >/dev/null
code=0
out="$(SELFTEST_ID="$inner" DOCKER="$DOCKER" sh "$root/lab2/tests/faults/selftest.sh" 2>&1)" || code=$?
if [ "$code" -ne 0 ] && echo "$out" | grep -q "^preflight:.*refusing" && "$DOCKER" volume inspect "$control_vol" >/dev/null 2>&1; then
  pass "S0 самопроверка: тёзка её тома уже есть" "отказ preflight, том на месте" "код $code, том на месте"
else
  fail "S0 самопроверка: тёзка её тома уже есть" "отказ preflight, том на месте" \
    "код $code; $(echo "$out" | grep -E 'preflight|selftest:' | head -2 | tr '\n' ' ')"
fi

echo "== selftest: build own images (tag :$self)"
"$DOCKER" build -q --label "frp.selftest.token=$tok" -f "$root/lab2/services/catalog/Dockerfile" \
  -t "frp/catalog:$self" "$root/lab2" >/dev/null
"$DOCKER" build -q --label "frp.selftest.token=$tok" --build-arg "BASE=frp/catalog:$self" \
  -f "$root/lab2/tests/contracts/Dockerfile" -t "frp/catalog-test:$self" "$root/lab2" >/dev/null
img="frp/catalog-test:$self"

sl="--label frp.selftest.token=$tok"  # the self-test's own mark; NOT a stand label
vol() { # name [labels…] → creates the volume and proves it is ours (create of an existing name is a no-op)
  v="$1"; shift
  "$DOCKER" volume create $sl "$@" "$v" >/dev/null
  # decoys run in $(…), a subshell: a marker file makes the conflict fatal for the main script
  mine v "$v" || { echo "conflict: volume $v exists and is not ours" >&2; : > "$dir/conflict"; exit 1; }
  echo "v $v" >> "$ids"
}
decoys() { # name → creates <name>-trip, <name>-pgdata, <name> WITHOUT any stand label
  c="$("$DOCKER" create $sl --name "$1-trip" "$img" true)"; echo "c $c" >> "$ids"
  vol "$1-pgdata"
  n="$("$DOCKER" network create $sl "$1")"; echo "n $n" >> "$ids"
  echo "$c $1-pgdata $n"
}
no_conflict() { [ ! -f "$dir/conflict" ] || { echo "selftest: a name of this run is taken, stopping"; exit 1; }; }
survived() { # "c vol n" → how many of the three still exist
  set -- $1; k=0
  exists container "$1" && k=$((k + 1)); exists volume "$2" && k=$((k + 1)); exists network "$3" && k=$((k + 1))
  echo "$k"
}

# S1 ----------------------------------------------------------------------------------------
victim="$self-a"
d="$(decoys "$victim")"; no_conflict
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
d="$(decoys "$victim")"; no_conflict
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
c="$("$DOCKER" create $sl $lab --name "$own-trip" "$img" true)"; echo "c $c" >> "$ids"
vol "$own-pgdata" $lab; no_conflict
n="$("$DOCKER" network create $sl $lab "$own")"; echo "n $n" >> "$ids"
( run="$own"; dir="$dir"; . "$root/lab2/tests/e2e/stand.sh"; STAND_TOKEN="$t2"; STAND_CREATED=1
  stand_remove ) >/dev/null 2>&1 || true
left="$(survived "$c $own-pgdata $n")"
if [ "$left" = 0 ]; then
  pass "S3 stand_remove: свои ресурсы с меткой и токеном" "удалены 3 из 3" "осталось $left"
else
  fail "S3 stand_remove: свои ресурсы с меткой и токеном" "удалены 3 из 3" "осталось $left"
fi

# S4, S5 ------------------------------------------------------------------------------------
leak_state() { # dir kind: clean | jwt (JWT + Bearer) | lower (lowercase scheme, opaque) | b64 (padded)
  mkdir -p "$1/logs"; echo '{"nodes": {}}' > "$1/e2e-graph.json"
  openssl rand -hex 16 > "$1/secrets.txt"
  for s in trip planner routing catalog vehicle auth import; do : > "$1/logs/$s.log"; done
  python3 - "$1" "$2" <<'EOF'
import json, sys
d, kind = sys.argv[1], sys.argv[2]
dirty = kind == "jwt"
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
    if kind == "lower" and i == 5:   # Codex review of e949eae: the scheme is case-insensitive
        headers["x-forwarded-authorization"] = "bearer 7fQ2xK9mLp3RtZ8vNc4WbYd1"
    if kind == "b64" and i == 9:     # Codex: Base64 of 16 bytes "A" with == padding
        body["detail"] = "token Bearer QUFBQUFBQUFBQUFBQUFBQQ=="
    rows.append({"label": f"synthetic {i}", "method": "GET", "url": "trip:8006/x", "status": 503,
                 "headers": headers, "body": json.dumps(body, ensure_ascii=False)})
rows.append({"label": "synthetic 401", "method": "GET", "url": "trip:8006/x", "status": 401,
             "headers": {"content-type": "application/problem+json", "www-authenticate": "Bearer"},
             "body": json.dumps({"status": 401, "code": "token_missing"})})
rows.append({"label": "synthetic 401 realm", "method": "GET", "url": "trip:8006/x", "status": 401,
             "headers": {"content-type": "application/problem+json",
                         "www-authenticate": 'Bearer realm="frp", error="invalid_token"'},
             "body": json.dumps({"status": 401, "code": "token_invalid"})})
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
for kind in jwt lower b64; do
  leak_state "$dir/dirty-$kind" "$kind"
  code=0; out="$(scan "$dir/dirty-$kind")" || code=$?
  line="$(echo "$out" | grep "F4 ответы клиенту без секретов" || true)"
  if [ "$code" -ne 0 ] && echo "$line" | grep -q "^FAIL"; then
    pass "S4 скан, утечка вида $kind" "FAIL проверки ответов" "$(echo "$line" | cut -c1-120)"
  else
    fail "S4 скан, утечка вида $kind" "FAIL проверки ответов" "код $code; $(echo "$line" | cut -c1-120)"
  fi
done
leak_state "$dir/clean" clean
code=0; out="$(scan "$dir/clean")" || code=$?
if [ "$code" -eq 0 ]; then
  pass "S5 скан: чистые ответы, 401 с WWW-Authenticate: Bearer и Bearer realm/error" "PASS, без ложной тревоги" "код 0"
else
  fail "S5 скан: чистые ответы, 401 с WWW-Authenticate: Bearer и Bearer realm/error" "PASS, без ложной тревоги" \
    "код $code; $(echo "$out" | grep '^FAIL' | head -2 | cut -c1-140 | tr '\n' ' ')"
fi

if [ -n "$failed" ]; then echo "selftest: FAILED:$failed"; exit 1; fi
echo "selftest: all cases passed"
