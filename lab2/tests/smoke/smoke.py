#!/usr/bin/env python3
"""B1 + B2 smoke: access, isolation, readiness, the station catalog and the import API through
the real gateway and processes. A real OSM download is not started here (335 MB from
Geofabrik on every CI run); the import itself is tested by make test and by hand (README).
Precondition: a clean state (make clean && make up, as in CI). CT5, CT6 and CT16 compare exact
lists of the ten test stations around Iasi; after a real OSM import real stations are there too
and those checks fail by design: run the smoke on a fresh compose project instead.

Runs on the host with the standard library only (Python 3.9+). Prints statuses and
anonymised IDs, never tokens or passwords. Exit code 1 if any check fails.

Usage (normally via `make smoke`):
    python3 lab2/tests/smoke/smoke.py [--skip-db-fault]
Environment:
    GATEWAY_URL   default http://localhost:8080
    COMPOSE       command prefix for docker compose (set by the Makefile)
    ENV_FILE      default lab2/.env
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:8080").rstrip("/")
ENV_FILE = Path(os.environ.get("ENV_FILE", ROOT / "lab2" / ".env"))
COMPOSE = shlex.split(os.environ.get(
    "COMPOSE", "docker compose -f lab2/compose.yaml --env-file lab2/.env -p frp"))
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

RESULTS = []  # (id, title, expected, actual, ok)
# Every gateway response: (method, path, status, number of X-Request-ID headers).
# Counted on the raw header list, not on a dict that would merge duplicates.
RID_HEADERS = []
PROBLEM_CODES = set()  # every problem+json "code" the smoke has seen
CONTRACT_COMMON = ROOT / "lab2" / "contracts" / "openapi" / "common.v1.json"
CONTRACT_VEHICLE = ROOT / "lab2" / "contracts" / "openapi" / "vehicle.v1.json"
CONTRACT_IMPORT = ROOT / "lab2" / "contracts" / "openapi" / "import.v1.json"


def anon(value: str) -> str:
    """Stable short alias: never print a raw subject or full resource id."""
    return "id:" + hashlib.sha256(value.encode()).hexdigest()[:8]


def check(cid: str, title: str, expected, actual, ok: bool | None = None) -> bool:
    ok = (expected == actual) if ok is None else ok
    RESULTS.append((cid, title, str(expected), str(actual), ok))
    print(("PASS " if ok else "FAIL ") + f"{cid:<5} {title}: ожидание={expected} факт={actual}",
          flush=True)
    return ok


def read_env(path: Path) -> dict:
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()
    return env


def http(method: str, path: str, token: str | None = None, body=None, headers=None,
         raw: bytes | None = None, base: str = GATEWAY):
    req_headers = {"Accept": "application/json"}
    if token:
        req_headers["Authorization"] = "Bearer " + token
    data = raw
    if body is not None:
        data = json.dumps(body).encode()
        req_headers["Content-Type"] = "application/json"
    elif raw is not None:
        req_headers["Content-Type"] = "application/json"
    req_headers.update(headers or {})
    req = urllib.request.Request(base + path, data=data, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status, raw_hdrs, payload = resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as err:
        status, raw_hdrs, payload = err.code, err.headers, err.read()
    try:
        parsed = json.loads(payload) if payload else None
    except ValueError:
        parsed = payload.decode(errors="replace")
    if base == GATEWAY:
        RID_HEADERS.append((method, path.split("?")[0], status,
                            len(raw_hdrs.get_all("X-Request-ID") or [])))
    if isinstance(parsed, dict) and isinstance(parsed.get("code"), str) and status >= 400:
        PROBLEM_CODES.add(parsed["code"])
    hdrs = {k.lower(): v for k, v in raw_hdrs.items()}
    return status, hdrs, parsed


# Runs inside a container of the compose network. The request travels via stdin, so
# tokens never appear in process arguments on the host.
IN_NET = r'''
import json, sys, urllib.request, urllib.error
r = json.load(sys.stdin)
data = json.dumps(r["body"]).encode() if r.get("body") is not None else None
h = dict(r.get("headers") or {})
if data is not None:
    h["Content-Type"] = "application/json"
req = urllib.request.Request(r["url"], data=data, method=r["method"], headers=h)
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        out = {"status": resp.status, "body": resp.read().decode()}
except urllib.error.HTTPError as e:
    out = {"status": e.code, "body": e.read().decode()}
except Exception as e:
    out = {"status": 0, "body": type(e).__name__}
print(json.dumps(out))
'''


def compose(*args: str, stdin: str | None = None, check_rc: bool = False):
    proc = subprocess.run(COMPOSE + list(args), input=stdin, capture_output=True, text=True,
                          cwd=ROOT)
    if check_rc and proc.returncode != 0:
        raise RuntimeError(f"compose {' '.join(args)} failed: {proc.stderr.strip()[:300]}")
    return proc


def in_net(container: str, method: str, url: str, headers=None, body=None):
    proc = compose("exec", "-T", container, "python", "-c", IN_NET,
                   stdin=json.dumps({"method": method, "url": url, "headers": headers,
                                     "body": body}))
    if proc.returncode != 0:
        return 0, proc.stderr.strip()[-200:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    try:
        return out["status"], json.loads(out["body"]) if out["body"] else None
    except ValueError:
        return out["status"], out["body"]


# Pairs of simultaneous GET /ready inside the vehicle container (Codex counterexample).
PARALLEL_READY = r'''
import concurrent.futures as f, json, sys, threading, time, urllib.request as u, urllib.error
pairs = int(sys.argv[1])
def probe(barrier):
    barrier.wait()
    t = time.monotonic()
    try:
        r = u.urlopen("http://127.0.0.1:8004/ready", timeout=10)
    except urllib.error.HTTPError as e:
        r = e
    return r.status, json.load(r)["checks"]["database"], round(time.monotonic() - t, 2)
out = []
with f.ThreadPoolExecutor(2) as pool:
    for _ in range(pairs):
        b = threading.Barrier(2)
        out.append(list(pool.map(probe, [b, b])))
print(json.dumps(out))
'''


def parallel_ready(pairs: int):
    proc = compose("exec", "-T", "vehicle", "python", "-c", PARALLEL_READY, str(pairs))
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return [[[0, proc.stderr.strip()[-80:], 0]]]


SERVICE_TOKEN = r'''
import json, os, sys, urllib.request as u
want = sys.stdin.read().strip()
clients = dict(c.rsplit(":", 1) for c in os.environ["AUTH_SERVICE_CLIENTS"].split(","))
r = u.Request("http://127.0.0.1:8000/internal/v1/auth/service-token",
              data=json.dumps({"client_id": want, "client_secret": clients[want]}).encode(),
              headers={"Content-Type": "application/json"})
print(json.load(u.urlopen(r))["access_token"])
'''


def service_token(client_id: str) -> str:
    """Service token issued inside the network; the client id travels via stdin."""
    proc = compose("exec", "-T", "auth", "python", "-c", SERVICE_TOKEN, stdin=client_id)
    return proc.stdout.strip()


def ids_of(body) -> list:
    return [s.get("station_id") for s in body.get("stations", [])] if isinstance(body, dict) else []


def code_of(body) -> str | None:
    return body.get("code") if isinstance(body, dict) else None


def wait_for(predicate, timeout_s: float, step_s: float = 0.5):
    start = time.monotonic()
    while time.monotonic() - start < timeout_s:
        if predicate():
            return time.monotonic() - start
        time.sleep(step_s)
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-db-fault", action="store_true",
                        help="не останавливать PostgreSQL (для быстрого прогона)")
    args = parser.parse_args()
    env = read_env(ENV_FILE)
    users = dict(item.split(":", 1) for item in env["AUTH_TEST_USERS"].split(","))
    (name_a, pass_a), (name_b, pass_b) = list(users.items())[:2]
    t0 = time.monotonic()
    new_tokens = []

    # --- gateway and login ----------------------------------------------------------
    status, _, body = http("GET", "/health")
    check("G1", "шлюз /health", 200, status)

    status, _, body = http("POST", "/v1/auth/token", body={"username": name_a, "password": "wrong"})
    check("A1", "вход с неверным паролем", 401, status)
    status, _, tok_a = http("POST", "/v1/auth/token", body={"username": name_a, "password": pass_a})
    check("A2", "вход пользователя A", 200, status)
    status, _, tok_b = http("POST", "/v1/auth/token", body={"username": name_b, "password": pass_b})
    check("A3", "вход пользователя B", 200, status)
    token_a, token_b = tok_a["access_token"], tok_b["access_token"]
    sub_a = json.loads(_b64(token_a.split(".")[1]))["sub"]
    print(f"      пользователь A={anon(sub_a)}  пользователь B="
          f"{anon(json.loads(_b64(token_b.split('.')[1]))['sub'])}")

    # --- the real stored resource ---------------------------------------------------
    rid = str(uuid.uuid4())
    vehicle = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7,
               "label": "smoke B1"}
    status, hdrs, created = http("POST", "/v1/vehicles", token_a, vehicle,
                                 headers={"X-Request-ID": rid})
    check("R1", "A создаёт профиль авто", 201, status)
    check("R2", "X-Request-ID вернулся тем же", True, hdrs.get("x-request-id") == rid)
    vid = created["vehicle_id"]
    print(f"      vehicle_id={anon(vid)} source={created.get('source')}")
    path = "/v1/vehicles/" + vid

    status, _, got = http("GET", path, token_a)
    check("R3", "владелец читает свой профиль", 200, status)
    check("R4", "сохранённые поля совпадают", True,
          got == created and got["tank_l"] == 50 and got["consumption_l_per_100km"] == 7)

    # --- access -------------------------------------------------------------------------
    status, hdrs, body = http("GET", path)
    check("D1", "без токена", "401 token_missing", f"{status} {code_of(body)}")
    check("D2", "401 с WWW-Authenticate и request_id", True,
          hdrs.get("www-authenticate", "").startswith("Bearer")
          and bool(UUID_RE.match(str(body.get("request_id") if isinstance(body, dict) else ""))))
    status, _, body = http("GET", path, "not.a.jwt")
    check("D3", "мусорный токен", "401 token_invalid", f"{status} {code_of(body)}")
    forged = token_a.rsplit(".", 1)[0] + ".AAAA"
    status, _, body = http("GET", path, forged)
    check("D4", "токен с подменённой подписью", 401, status)

    status, _, foreign = http("GET", path, token_b)
    check("D5", "B читает профиль A", "404 vehicle_not_found", f"{status} {code_of(foreign)}")
    status, _, missing = http("GET", "/v1/vehicles/" + str(uuid.uuid4()), token_b)
    strip = lambda b: {k: v for k, v in b.items() if k not in ("request_id", "instance")}
    check("D6", "чужой и несуществующий 404 неразличимы", True,
          status == 404 and strip(foreign) == strip(missing))

    # --- owner spoofing -------------------------------------------------------------
    status, _, body = http("POST", "/v1/vehicles", token_b, dict(vehicle, owner_id=sub_a))
    check("S1", "B передаёт owner_id в теле", "400 owner_id_forbidden",
          f"{status} {code_of(body)}")
    status, _, body = http("GET", path, token_b, headers={"X-On-Behalf-Of": sub_a})
    check("S2", "B через шлюз с X-On-Behalf-Of=A", 404, status)
    status, body = in_net("auth", "GET", "http://vehicle:8004" + path,
                          {"Authorization": "Bearer " + token_b, "X-On-Behalf-Of": sub_a})
    check("S3", "B напрямую в vehicle с X-On-Behalf-Of=A (минуя шлюз)", 404, status)
    status, _, body = http("POST", "/v1/vehicles", token_b, vehicle,
                           headers={"X-On-Behalf-Of": sub_a})
    vid_b = body.get("vehicle_id") if isinstance(body, dict) else None
    status_a, _, _ = http("GET", "/v1/vehicles/" + str(vid_b), token_a)
    status_b, _, _ = http("GET", "/v1/vehicles/" + str(vid_b), token_b)
    check("S4", "профиль B с X-On-Behalf-Of=A принадлежит B (A/B)", "404/200",
          f"{status_a}/{status_b}")

    # --- internal API is not reachable from outside ---------------------------------
    for cid, p in (("I1", "/internal/v1/stations/batch"), ("I2", "/ready"),
                   ("I3", "/.well-known/jwks.json"), ("I4", "/internal/v1/auth/verify")):
        status, _, _ = http("GET", p, token_a)
        check(cid, f"шлюз не публикует {p}", 404, status)
    for cid, p in (("I9a", "/v1/vehicles/../../ready"), ("I9b", "/v1/vehicles/..%2F..%2Fready"),
                   ("I9c", "/v1/vehicles/%2e%2e/%2e%2e/internal/v1/auth/verify")):
        status, _, body = http("GET", p, token_a)
        check(cid, f"обход пути {p}", "404 без /ready",
              f"{status} {'без /ready' if 'checks' not in json.dumps(body) else 'ОТКРЫТ /ready'}")
    try:
        socket.create_connection(("127.0.0.1", 8004), timeout=1).close()
        exposed = True
    except OSError:
        exposed = False
    check("I5", "порт vehicle 8004 закрыт на хосте", False, exposed)

    proc = compose("exec", "-T", "auth", "python", "-c",
                   "import os,json,urllib.request as u;"
                   "cid,sec=os.environ['AUTH_SERVICE_CLIENTS'].split(',')[0].rsplit(':',1);"
                   "r=u.Request('http://127.0.0.1:8000/internal/v1/auth/service-token',"
                   "data=json.dumps({'client_id':cid,'client_secret':sec}).encode(),"
                   "headers={'Content-Type':'application/json'});"
                   "print(json.load(u.urlopen(r))['access_token'])")
    svc_token = proc.stdout.strip()
    check("I6", "сервисный токен получен во внутренней сети", True, svc_token.count(".") == 2)
    status, _, body = http("GET", path, svc_token)
    check("I7", "сервисный токен снаружи через шлюз", 401, status)
    status, body = in_net("auth", "GET", "http://vehicle:8004" + path,
                          {"Authorization": "Bearer " + svc_token, "X-On-Behalf-Of": sub_a})
    check("I8", "GET /v1/vehicles сервисным токеном напрямую закрыт", 401, status)

    # --- catalog (B2, #3): search through the gateway, internal update by OSM key ----------
    dataset = json.loads((ROOT / "lab2" / "tests" / "data" / "catalog-stations.json").read_text())
    batch_body = {k: dataset[k] for k in ("import_id", "upserts", "deletes")}
    import_token, planner_token = service_token("svc:import"), service_token("svc:planner")
    check("CT1", "сервисные токены svc:import и svc:planner", True,
          import_token.count(".") == 2 and planner_token.count(".") == 2)
    batch_url = "http://catalog:8002/internal/v1/stations/batch"
    status, body = in_net("auth", "POST", batch_url, {"Authorization": "Bearer " + import_token},
                          batch_body)
    first = body if isinstance(body, dict) else {}
    check("CT2", "svc:import загружает 10 станций", "200, created+unchanged=10, updated=0",
          f"{status}, created+unchanged={first.get('created', 0) + first.get('unchanged', 0)},"
          f" updated={first.get('updated')}")
    status, body = in_net("auth", "POST", batch_url, {"Authorization": "Bearer " + import_token},
                          batch_body)
    check("CT3", "повтор той же пачки ничего не меняет", "200 0/0/10/0",
          f"{status} {'/'.join(str((body or {}).get(k)) for k in ('created', 'updated', 'unchanged', 'deleted'))}")
    status, body = in_net("auth", "POST", batch_url, {"Authorization": "Bearer " + planner_token},
                          batch_body)
    check("CT4", "svc:planner пишет в каталог", "403 forbidden_role", f"{status} {code_of(body)}")
    cat_rid = str(uuid.uuid4())
    radius = "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000"
    status, hdrs, body = http("GET", radius, token_a, headers={"X-Request-ID": cat_rid})
    check("CT5", "водитель: АЗС в 1000 м от центра Ясс через шлюз",
          "200 st-node-1004,st-node-1001,st-node-1002", f"{status} {','.join(ids_of(body))}")
    status, _, body = http("GET", "/v1/stations?bbox=27.58,47.15,27.62,47.168&fuel_type=diesel", token_a)
    check("CT6", "водитель: дизель в видимой области карты", "200 st-node-1001",
          f"{status} {','.join(ids_of(body))}")
    status, _, body = http("GET", "/v1/stations?bbox=27.62,47.15,27.58,47.168", token_a)
    check("CT7", "перевёрнутый bbox", "422 validation_failed", f"{status} {code_of(body)}")
    status, _, body = http("GET", radius)
    check("CT8", "поиск без токена", "401 token_missing", f"{status} {code_of(body)}")
    status, _, body = http("POST", "/internal/v1/stations/corridor", token_a, {})
    check("CT9", "шлюз не публикует коридор", "404 route_not_found", f"{status} {code_of(body)}")
    corridor = {"geometry": {"type": "LineString", "coordinates": [[27.70, 47.00], [27.70, 46.70]]},
                "buffer_m": 1000}
    status, body = in_net("auth", "POST", "http://catalog:8002/internal/v1/stations/corridor",
                          {"Authorization": "Bearer " + planner_token}, corridor)
    check("CT10", "svc:planner: коридор 1000 м", "200 st-node-2001,st-node-2003",
          f"{status} {','.join(ids_of(body))}")
    status, _, node42 = http("GET", "/v1/stations/st-node-42", token_a)
    status_w, _, way42 = http("GET", "/v1/stations/st-way-42", token_a)
    check("CT11", "node/42 и way/42 — разные станции", "200/200 MOL Nicolina/Lukoil Pacurari",
          f"{status}/{status_w} {(node42 or {}).get('name')}/{(way42 or {}).get('name')}")
    compose("restart", "catalog", check_rc=True)
    cat_ready = lambda: in_net("catalog", "GET", "http://127.0.0.1:8002/ready")
    wait_for(lambda: cat_ready()[0] == 200, 60)
    status, _, after = http("GET", "/v1/stations/st-way-42", token_a)
    check("CT12", "после restart catalog way/42 на месте", "200 same",
          f"{status} {'same' if after == way42 else 'different'}")
    try:
        socket.create_connection(("127.0.0.1", 8002), timeout=1).close()
        cat_exposed = True
    except OSError:
        cat_exposed = False
    check("CT13", "порт catalog 8002 закрыт на хосте", False, cat_exposed)

    # --- import (B2, #3 part 2): admin-only API, its own readiness ------------------------
    admin_name = env.get("AUTH_ADMIN_USERS", "").split(",")[0].strip()
    status, _, tok_adm = http("POST", "/v1/auth/token",
                              body={"username": admin_name, "password": users.get(admin_name, "")})
    token_adm = (tok_adm or {}).get("access_token", "") if isinstance(tok_adm, dict) else ""
    roles = json.loads(_b64(token_adm.split(".")[1])).get("roles") if token_adm.count(".") == 2 else None
    check("IM1", "вход администратора импорта", "200 roles=['admin']", f"{status} roles={roles}")
    imports = "/v1/imports"
    status, _, body = http("POST", imports, body={"region": "romania", "source": "geofabrik"})
    check("IM2", "запуск импорта без токена", "401 token_missing", f"{status} {code_of(body)}")
    status, _, body = http("POST", imports, token_a, {"region": "romania", "source": "geofabrik"})
    check("IM3", "водитель запускает импорт", "403 forbidden_role", f"{status} {code_of(body)}")
    status, _, body = http("POST", imports, token_adm, {"region": "atlantis", "source": "geofabrik"})
    check("IM4", "admin: неизвестный регион", "422 validation_failed region",
          f"{status} {code_of(body)} {','.join(e.get('field', '') for e in (body or {}).get('errors', []))}")
    status, _, body = http("POST", imports, token_adm, {"region": "romania", "source": "geofabrik",
                                                         "source_url": "http://evil.example/x.osm.pbf"})
    check("IM5", "admin: адрес выгрузки вне источника", "422 validation_failed",
          f"{status} {code_of(body)}")
    imp_rid = str(uuid.uuid4())
    status, _, body = http("GET", f"{imports}/{uuid.uuid4()}", token_adm, headers={"X-Request-ID": imp_rid})
    check("IM6", "admin: несуществующее задание", "404 import_not_found", f"{status} {code_of(body)}")
    imp_ready = lambda: in_net("import", "GET", "http://127.0.0.1:8001/ready")
    status, body = imp_ready()
    check("IM7", "import /ready во внутренней сети", "200 up",
          f"{status} {(body or {}).get('checks', {}).get('database')}")
    compose("stop", "catalog", check_rc=True)
    status, body = imp_ready()
    check("IM8", "catalog остановлен: import /ready не зависит от него", "200 up",
          f"{status} {(body or {}).get('checks', {}).get('database')}")
    compose("start", "catalog", check_rc=True)
    wait_for(lambda: cat_ready()[0] == 200, 60)
    try:
        socket.create_connection(("127.0.0.1", 8001), timeout=1).close()
        imp_exposed = True
    except OSError:
        imp_exposed = False
    check("IM9", "порт import 8001 закрыт на хосте", False, imp_exposed)
    status, live_imp = in_net("import", "GET", "http://127.0.0.1:8001/openapi.json")
    want_imp = json.loads(CONTRACT_IMPORT.read_text())["paths"]
    shape = lambda paths: {(p_, m_, tuple(sorted(op.get("responses", {}))))
                           for p_, ops in paths.items() for m_, op in ops.items()
                           if m_ in ("get", "post")}
    check("IM10", "OpenAPI import: пути, методы и коды как в контракте", "совпадает",
          "совпадает" if status == 200 and shape(live_imp.get("paths", {})) == shape(want_imp)
          else str(sorted(shape(live_imp.get("paths", {})) ^ shape(want_imp)))[:300])

    # --- input errors -----------------------------------------------------------------
    status, _, body = http("POST", "/v1/vehicles", token_a, dict(vehicle, tank_l=0))
    check("E1", "tank_l=0", "422 validation_failed", f"{status} {code_of(body)}")
    status, _, body = http("POST", "/v1/vehicles", token_a,
                           dict(vehicle, consumption_l_per_100km=-1))
    check("E2", "расход -1", "422 validation_failed", f"{status} {code_of(body)}")
    status, _, body = http("POST", "/v1/vehicles", token_a, raw=b"{not json")
    check("E3", "тело не JSON", "400 bad_request", f"{status} {code_of(body)}")
    status, _, body = http("POST", "/v1/vehicles", token_a, dict(vehicle, colour="red"))
    check("E4", "неизвестное поле", "400 unknown_field", f"{status} {code_of(body)}")
    status, _, body = http("POST", "/v1/vehicles", token_a, {"tank_l": "много"})
    check("E5", "неверный тип поля", "400 bad_request", f"{status} {code_of(body)}")
    for cid, field, value in (("E5a", "tank_l", "50"), ("E5b", "consumption_l_per_100km", "7"),
                              ("E5c", "tank_l", True), ("E5d", "consumption_l_per_100km", "7.0")):
        status, _, body = http("POST", "/v1/vehicles", token_a, dict(vehicle, **{field: value}))
        check(cid, f"{field}={json.dumps(value)} (строка/логическое вместо числа)",
              "400 bad_request", f"{status} {code_of(body)}")
    status, _, body = http("GET", "/v1/vehicles/not-a-uuid", token_a)
    check("E6", "некорректный id", "404 vehicle_not_found", f"{status} {code_of(body)}")
    leaked = any(word in json.dumps(body) for word in ("Traceback", "psycopg", "postgres:"))
    check("E7", "в ответе нет stack trace и адресов", False, leaked)

    # --- database isolation -----------------------------------------------------------
    proc = compose("exec", "-T", "vehicle", "python", "-c",
                   "import os,psycopg\n"
                   "from psycopg.conninfo import conninfo_to_dict, make_conninfo\n"
                   "d=conninfo_to_dict(os.environ['DATABASE_URL']);d['dbname']='trip_db'\n"
                   "try:\n psycopg.connect(make_conninfo(**d),connect_timeout=3);print('CONNECTED')\n"
                   "except psycopg.OperationalError as e:\n"
                   " print('DENIED' if 'permission denied for database' in str(e) else 'OTHER')")
    check("B1", "vehicle_svc подключается к trip_db", "DENIED", proc.stdout.strip())
    proc = compose("exec", "-T", "postgres", "sh", "-c",
                   'PGPASSWORD="$TRIP_DB_PASSWORD" psql -h 127.0.0.1 -U trip_svc -d vehicle_db '
                   '-tAc "select count(*) from vehicles" 2>&1 | head -1')
    check("B2", "trip_svc читает vehicles из vehicle_db", True,
          "permission denied for database" in proc.stdout, ok=None)
    proc = compose("exec", "-T", "postgres", "sh", "-c",
                   'psql -U "$POSTGRES_USER" -d postgres -tAc "select string_agg(r||'
                   "'>'||d, ' ' order by r, d) from (select rolname r, datname d from pg_roles,"
                   " pg_database where rolname like '%\\_svc' and not datistemplate and"
                   " has_database_privilege(rolname, datname, 'CONNECT')) x\"")
    check("B3", "CONNECT роли только к своей БД",
          "catalog_svc>catalog_db import_svc>import_db planner_svc>planner_db "
          "trip_svc>trip_db vehicle_svc>vehicle_db", proc.stdout.strip())

    # --- readiness under database loss ----------------------------------------------------
    ready = lambda: in_net("vehicle", "GET", "http://127.0.0.1:8004/ready")
    status, body = ready()
    check("H1", "vehicle /ready до сбоя", "200 up",
          f"{status} {(body or {}).get('checks', {}).get('database')}")
    status, body = in_net("vehicle", "GET", "http://127.0.0.1:8004/health")
    check("H2", "vehicle /health", 200, status)
    pairs = parallel_ready(5)
    flat = [tuple(r[:2]) for pair in pairs for r in pair]
    check("H3", "5 пар одновременных /ready при исправной БД", "10×(200, up)",
          "10×(200, up)" if flat == [(200, "up")] * 10 else str(flat))
    if not args.skip_db_fault:
        t_stop = time.monotonic()
        compose("stop", "postgres", check_rc=True)
        stop_s = time.monotonic() - t_stop
        to_down = wait_for(lambda: ready()[0] == 503, 30)
        status, body = ready()
        check("F1", "после остановки БД /ready", "503 down",
              f"{status} {(body or {}).get('checks', {}).get('database')}")
        status, body = in_net("vehicle", "GET", "http://127.0.0.1:8004/health")
        check("F2", "процесс жив: /health", 200, status)
        status, hdrs, body = http("GET", path, token_a)
        check("F3", "GET профиля без БД", "503 database_unavailable", f"{status} {code_of(body)}")
        check("F4", "в 503 нет деталей подключения", False,
              any(w in json.dumps(body) for w in ("psycopg", "5432", "vehicle_svc", "Traceback")))
        status, body = cat_ready()
        check("CT14", "БД остановлена: catalog /ready", "503 down",
              f"{status} {(body or {}).get('checks', {}).get('database')}")
        status, _, body = http("GET", radius, token_a)
        check("CT15", "БД остановлена: поиск АЗС", "503 database_unavailable", f"{status} {code_of(body)}")
        status, body = imp_ready()
        check("IM11", "БД остановлена: import /ready", "503 down",
              f"{status} {(body or {}).get('checks', {}).get('database')}")
        status, _, body = http("GET", f"{imports}/{uuid.uuid4()}", token_adm)
        check("IM12", "БД остановлена: статус задания", "503 database_unavailable",
              f"{status} {code_of(body)}")
        t_start = time.monotonic()
        compose("start", "postgres", check_rc=True)
        to_ready = wait_for(lambda: ready()[0] == 200, 60)
        check("F5", "после старта БД /ready снова 200", True, to_ready is not None)
        status, _, again = http("GET", path, token_a)
        check("F6", "повтор GET после восстановления", "200 same",
              f"{status} {'same' if again == created else 'different'}")
        wait_for(lambda: cat_ready()[0] == 200, 60)
        status, _, body = http("GET", radius, token_a)
        check("CT16", "после перезапуска PostgreSQL каталог сохранён", "200 st-node-1004,st-node-1001,st-node-1002",
              f"{status} {','.join(ids_of(body))}")
        print(f"      замеры: compose stop postgres {stop_s:.1f} с; /ready→503 через "
              f"{to_down if to_down is None else round(to_down, 1)} с; start→/ready 200 через "
              f"{to_ready if to_ready is None else round(to_ready, 1)} с")

        # --- database frozen (compose pause): TCP alive, no answers ----------------------
        try:
            compose("pause", "postgres", check_rc=True)
            t_ready = time.monotonic()
            status, body = ready()
            ready_s = time.monotonic() - t_ready
            check("P1", "postgres на паузе: /ready отвечает ≤ 3 с", "503 down ≤3с",
                  f"{status} {(body or {}).get('checks', {}).get('database') if isinstance(body, dict) else body} "
                  f"{'≤3с' if ready_s <= 3 else f'{ready_s:.1f}с'}")
            t_get = time.monotonic()
            status, _, body = http("GET", path, token_a)
            get_s = time.monotonic() - t_get
            check("P2", "postgres на паузе: GET профиля ≤ 5 с", "503 database_unavailable ≤5с",
                  f"{status} {code_of(body)} {'≤5с' if get_s <= 5 else f'{get_s:.1f}с'}")
            pause_label = "pause-" + uuid.uuid4().hex[:8]
            status, _, body = http("POST", "/v1/vehicles", token_a,
                                   dict(vehicle, label=pause_label))
            check("P2b", "postgres на паузе: POST профиля", "503 database_unavailable",
                  f"{status} {code_of(body)}")
            pairs = parallel_ready(2)
            flat = [r for pair in pairs for r in pair]
            slowest = max(r[2] for r in flat) if flat and isinstance(flat[0][2], (int, float)) else 0
            check("P1b", "пауза: 2 пары одновременных /ready", "4×(503, down) ≤3с",
                  f"{len(flat)}×{sorted({tuple(r[:2]) for r in flat})} "
                  f"{'≤3с' if slowest <= 3 else f'{slowest}с'}"
                  .replace(f"4×[(503, 'down')]", "4×(503, down)"))
            print(f"      замеры паузы: /ready {ready_s:.1f} с, GET {get_s:.1f} с, "
                  f"параллельные /ready до {slowest} с")
        finally:
            compose("unpause", "postgres")  # always, even if a check above raised
        to_back = wait_for(lambda: ready()[0] == 200, 60)
        status, _, again = http("GET", path, token_a)
        check("P3", "после unpause: /ready 200 и GET тех же данных", "200 same",
              f"{status if to_back is not None else 'ready-timeout'} "
              f"{'same' if again == created else 'different'}")
        time.sleep(1)  # let the abandoned worker finish (it must roll back)
        proc = compose("exec", "-T", "postgres", "sh", "-c",
                       'psql -U "$POSTGRES_USER" -d vehicle_db -tAc '
                       f'"select count(*) from vehicles where label = \'{pause_label}\'"')
        check("P4", "после unpause запись из POST с ответом 503 не появилась", "0",
              proc.stdout.strip())

        # --- access component outage and key rotation ---------------------------------
        compose("stop", "auth", check_rc=True)
        status, hdrs, body = http("GET", path, token_a)
        check("K1", "auth остановлен: шлюз отвечает", "503 not_ready", f"{status} {code_of(body)}")
        compose("start", "auth", check_rc=True)
        to_auth = wait_for(lambda: http("POST", "/v1/auth/token", body={
            "username": name_a, "password": pass_a})[0] == 200, 60)
        status, _, body = http("GET", path, token_a)
        check("K2", "старый токен после перезапуска auth (новый ключ)", "401 token_invalid",
              f"{status} {code_of(body)}")
        status, _, fresh = http("POST", "/v1/auth/token", body={"username": name_a,
                                                                 "password": pass_a})
        new_tokens.append(fresh["access_token"])
        status, _, again = http("GET", path, fresh["access_token"])
        check("K3", "новый токен: vehicle сам обновил JWKS", "200 same",
              f"{status} {'same' if again == created else 'different'}")
        print(f"      замеры: auth start→выдача токена через "
              f"{to_auth if to_auth is None else round(to_auth, 1)} с")

    # --- logs: required fields, request_id trace, no secrets ------------------------------
    parsed, not_json, nginx_errors = [], 0, 0
    for svc in ("vehicle", "auth", "gateway", "catalog", "import"):
        for line in compose("logs", "--no-color", "--no-log-prefix", svc).stdout.splitlines():
            try:
                parsed.append(json.loads(line))
            except ValueError:
                # nginx cannot write its error_log as JSON: "YYYY/MM/DD hh:mm:ss [level] ..."
                if svc == "gateway" and re.match(r"^\d{4}/\d\d/\d\d \S+ \[\w+\]", line):
                    nginx_errors += 1
                else:
                    not_json += 1
    fields_ok = bool(parsed) and all(
        all(k in rec for k in ("timestamp", "service", "level", "request_id", "message"))
        for rec in parsed)
    check("L1", f"vehicle/auth/catalog/import и access-лог шлюза — JSON с 5 полями ({len(parsed)} строк)",
          "0 не-JSON, поля есть", f"{not_json} не-JSON, поля {'есть' if fields_ok else 'нет'}")
    print(f"      error_log nginx (не JSON, формат nginx): {nginx_errors} строк, проверены в L4")
    traced = sorted({r["service"] for r in parsed if r.get("request_id") == rid})
    check("L2", "request_id A1 виден в шлюзе, auth и vehicle", "auth,gateway,vehicle",
          ",".join(traced))
    traced = sorted({r["service"] for r in parsed if r.get("request_id") == cat_rid})
    check("CT17", "request_id поиска АЗС виден в шлюзе, auth и catalog", "auth,catalog,gateway",
          ",".join(traced))
    traced = sorted({r["service"] for r in parsed if r.get("request_id") == imp_rid})
    check("IM13", "request_id запроса задания виден в шлюзе, auth и import", "auth,gateway,import",
          ",".join(traced))
    check("CT18", "координаты водителя не попали в логи", False,
          any("47.1585" in json.dumps(r) for r in parsed))  # the query string is never logged
    check("L3", "owner_mismatch записан в лог vehicle", True,
          any(r.get("message") == "owner_mismatch" for r in parsed))
    secrets = new_tokens + [token_a, token_b, svc_token, import_token, planner_token, pass_a, pass_b,
               "Bearer ey", env["POSTGRES_PASSWORD"], env["VEHICLE_DB_PASSWORD"],
               env["CATALOG_DB_PASSWORD"], env["IMPORT_DB_PASSWORD"], env["IMPORT_CLIENT_SECRET"],
               token_adm, users.get(admin_name)]
    all_logs = compose("logs", "--no-color").stdout
    check("L4", "в логах нет токенов и паролей", False, any(s and s in all_logs for s in secrets))

    # --- OpenAPI of the running service vs. the contract ----------------------------------
    status, live = in_net("vehicle", "GET", "http://127.0.0.1:8004/openapi.json")
    contract = json.loads(CONTRACT_VEHICLE.read_text())
    diffs = []
    for p_, ops in (live or {}).get("paths", {}).items():
        for m_, op in ops.items():
            if m_ not in ("get", "post", "put", "patch", "delete"):
                continue
            ref = contract["paths"].get(p_, {}).get(m_)
            if ref is None:
                diffs.append(f"{m_.upper()} {p_}: нет в контракте")
                continue
            want, got = set(ref["responses"]), set(op.get("responses", {}))
            # Contract codes that cannot occur in B1, each with a reason (B3 adds them).
            not_in_b1 = {("post", "/v1/vehicles"): {"404"}}.get((m_, p_), set())  # model_id
            if not got <= want or want - got != not_in_b1:
                diffs.append(f"{m_.upper()} {p_}: ответы {sorted(got)}, контракт {sorted(want)},"
                             f" допустимо без {sorted(not_in_b1)}")
            ref_sec = sorted(k for r in ref.get("security", []) for k in r)
            got_sec = sorted(k for r in op.get("security", []) for k in r)
            if ref_sec != got_sec:
                diffs.append(f"{m_.upper()} {p_}: security {got_sec} ≠ {ref_sec}")
            common = json.loads(CONTRACT_COMMON.read_text())
            for code_, resp_ in op.get("responses", {}).items():
                ref_resp = ref["responses"].get(code_, {})
                if "$ref" in ref_resp:  # common.v1.json#/components/responses/<Name>
                    ref_resp = common["components"]["responses"][ref_resp["$ref"].rsplit("/", 1)[-1]]
                want_ct = sorted(ref_resp.get("content", {}))
                got_ct = sorted(resp_.get("content", {}))
                if want_ct and got_ct != want_ct:
                    diffs.append(f"{m_.upper()} {p_} {code_}: content {got_ct} ≠ {want_ct}")
    # Numeric fields of request bodies: published constraints must equal the contract.
    def resolve(node, spec):
        while isinstance(node, dict) and "$ref" in node:
            node = spec["components"]["schemas"][node["$ref"].rsplit("/", 1)[-1]]
        return node
    keys = ("type", "exclusiveMinimum", "maximum", "minimum", "exclusiveMaximum")
    for p_, ops in contract["paths"].items():
        for m_, ref in ops.items():
            body = (ref.get("requestBody") or {}).get("content", {}).get("application/json")
            live_op = ((live or {}).get("paths", {}).get(p_) or {}).get(m_)
            if not body or not live_op:
                continue
            want_props = body["schema"].get("properties", {})
            got_schema = resolve(live_op["requestBody"]["content"]["application/json"]["schema"],
                                 live)
            for name, want in want_props.items():
                if want.get("type") not in ("number", "integer"):
                    continue
                got = resolve(got_schema.get("properties", {}).get(name, {}), live)
                if {k: got.get(k) for k in keys} != {k: want.get(k) for k in keys}:
                    diffs.append(f"{m_.upper()} {p_} {name}: схема "
                                 f"{ {k: got.get(k) for k in keys if k in got} } ≠ "
                                 f"{ {k: want[k] for k in keys if k in want} }")
    check("O1", "OpenAPI vehicle: коды, security, /ready и числовые схемы как в контракте",
          "совпадает",
          "совпадает" if status == 200 and not diffs else "; ".join(diffs)[:300] or str(status))

    # auth is outside the six and has no contract file: its documented error codes must
    # equal the codes the login really returns.
    observed = set()
    for bad in ({"username": "nobody", "password": "wrong"}, {}, {"username": 2, "password": "x"}):
        st, hd, _ = http("POST", "/v1/auth/token", body=bad)
        observed.add((str(st), hd.get("content-type")))
    st, auth_spec = in_net("auth", "GET", "http://127.0.0.1:8000/openapi.json")
    login = ((auth_spec or {}).get("paths", {}).get("/v1/auth/token") or {}).get("post", {})
    documented = {c: r for c, r in login.get("responses", {}).items()}
    problems = []
    for code_, ctype in sorted(observed):
        if code_ not in documented:
            problems.append(f"{code_} не описан")
        elif ctype not in documented[code_].get("content", {}):
            problems.append(f"{code_}: {ctype} не описан")
    if "200" not in documented:
        problems.append("200 не описан")
    extra = set(documented) - {c for c, _ in observed} - {"200"}
    if extra:
        problems.append(f"описаны, но не возникают: {sorted(extra)}")
    check("O2", f"OpenAPI auth: вход описывает фактические ответы {sorted(c for c, _ in observed)}",
          "совпадает", "; ".join(problems) or "совпадает")

    multi = sorted({f"{m} {p} {s}={n}" for m, p, s, n in RID_HEADERS if n != 1})
    check("X1", f"ровно один X-Request-ID в каждом ответе шлюза ({len(RID_HEADERS)} ответов)",
          "нарушений нет", "нарушений нет" if not multi else ", ".join(multi)[:300])

    enum = set(json.loads(CONTRACT_COMMON.read_text())["components"]["schemas"]["Problem"]
               ["properties"]["code"]["enum"])
    gateway_404 = http("GET", "/no-such-route")[2]
    PROBLEM_CODES.add(code_of(gateway_404))
    check("C1", f"все коды problem+json есть в common.v1.json ({len(PROBLEM_CODES)})",
          "вне контракта: нет", "вне контракта: " + (", ".join(sorted(PROBLEM_CODES - enum)) or "нет"))

    failed = [r for r in RESULTS if not r[4]]
    print(f"\nИтог: {len(RESULTS) - len(failed)}/{len(RESULTS)} PASS за "
          f"{time.monotonic() - t0:.1f} с")
    return 1 if failed else 0


def _b64(segment: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


if __name__ == "__main__":
    sys.exit(main())
