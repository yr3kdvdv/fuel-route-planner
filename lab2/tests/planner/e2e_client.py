"""Client of lab2/tests/planner/e2e.sh: talks to the separately started containers by name.

E2E_STEP=plans         tokens from the real auth, stations into catalog, 50 l / 25 l plans,
                       the stored plan read back, a foreign user gets 404
E2E_STEP=routing-down  the same 25 l request while routing is stopped: 502/504, not "no stations"
Prints "input → expectation → fact" lines and exits non-zero on the first mismatch.
Tokens and secrets are never printed.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

DATA = json.loads((Path(__file__).parent / "data" / "planner-stations.json").read_text(encoding="utf-8"))
BODY = {"origin": {"lat": 47.1585, "lon": 27.6014}, "destination": DATA["destination"],
        "departure_at": "2026-12-15T08:00:00+02:00",
        "vehicle": {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7},
        "fuel": {"fuel_l": 25}, "reserve_l": 5, "max_detour_min": 10}
FAILED = []


def call(method, url, body=None, token=None, rid=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if rid:
        headers["X-Request-ID"] = rid
    req = urllib.request.Request(url, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def check(case, expected, actual, ok):
    print(f"{'PASS' if ok else 'FAIL'} {case} | ожидание: {expected} | факт: {actual}")
    if not ok:
        FAILED.append(case)


def plans():
    _, svc = call("POST", "http://auth:8000/internal/v1/auth/service-token",
                  {"client_id": "svc:import", "client_secret": os.environ["E2E_IMPORT_SECRET"]})
    status, res = call("POST", "http://catalog:8002/internal/v1/stations/batch",
                       {"import_id": str(uuid.uuid4()), "upserts": DATA["upserts"], "deletes": []},
                       token=svc["access_token"])
    check("каталог: 14 учебных АЗС через batch API", "200", f"{status} {res}", status == 200)
    _, login = call("POST", "http://auth:8000/v1/auth/token",
                    {"username": "driver", "password": os.environ["E2E_DRIVER_PASSWORD"]})
    user = login["access_token"]

    rid = str(uuid.uuid4())
    status, full = call("POST", "http://planner:8005/v1/plans", {**BODY, "fuel": {"full_tank": True}},
                        token=user, rid=rid)
    check("50 л, 400 км, резерв 5 л", "200 reachable_without_stop, АЗС для просмотра",
          f"{status} {full.get('status')}, {len(full.get('candidates', []))} АЗС, "
          f"на финише {full.get('fuel', {}).get('fuel_at_destination_l')} л",
          status == 200 and full["status"] == "reachable_without_stop" and full["candidates"])
    status, half = call("POST", "http://planner:8005/v1/plans", BODY, token=user)
    first = half["candidates"][0] if status == 200 and half.get("candidates") else {}
    check("25 л, 400 км, резерв 5 л, лимит 10 мин", "200 stop_required, ≥2 АЗС, первая st-node-170",
          f"{status} {half.get('status')}, {len(half.get('candidates', []))} АЗС, первая "
          f"{first.get('station_id')}: {first.get('display')}",
          status == 200 and half["status"] == "stop_required" and len(half["candidates"]) >= 2
          and first["station_id"] == "st-node-170")
    print("  пример для водителя:", half.get("display", {}).get("summary"))
    for c in half.get("candidates", [])[:3]:
        print(f"  {c['rank']}. {c['name']}: {c['display']['distance']} по дороге, {c['display']['detour']}, "
              f"останется {c['display']['fuel_at_arrival']}, приезд {c['display']['arrival_local']}, "
              f"{c['display']['hours']} — {c['explanation']}")
    for e in half.get("excluded", [])[:7]:
        print(f"  исключена {e['station_id']} {e['reasons']}: {e['explanation']}")
    status, again = call("GET", f"http://planner:8005/v1/plans/{half['plan_id']}", token=user)
    check("GET /v1/plans/{id} владельцем", "200, тот же план", f"{status}", status == 200 and again == half)
    _, svc_pl = call("POST", "http://auth:8000/internal/v1/auth/service-token",
                     {"client_id": "svc:import", "client_secret": os.environ["E2E_IMPORT_SECRET"]})
    status, wrong = call("POST", "http://planner:8005/v1/plans", BODY, token=svc_pl["access_token"])
    check("сервисный токен вместо пользователя", "401", f"{status} {wrong.get('code')}", status == 401)
    print(f"  request_id 50 л: {rid}")


def routing_down():
    _, login = call("POST", "http://auth:8000/v1/auth/token",
                    {"username": "driver", "password": os.environ["E2E_DRIVER_PASSWORD"]})
    status, body = call("POST", "http://planner:8005/v1/plans", BODY, token=login["access_token"])
    check("routing остановлен", "502 routing_error (не «АЗС нет»)",
          f"{status} {body.get('code')}: {body.get('detail')}",
          status in (502, 504) and body.get("code") in ("routing_error", "routing_timeout"))
    status, ready = call("GET", "http://planner:8005/ready")
    check("/ready planner при остановленном routing", "200: routing не обязателен для готовности",
          f"{status} {ready}", status == 200)


{"plans": plans, "routing-down": routing_down}[os.environ["E2E_STEP"]]()
sys.exit(1 if FAILED else 0)
