"""Live-process stand of trip (B6, #7; make test → trip-test).

    test ──HTTP──▶ trip (uvicorn, real process) ──▶ trip_db (throwaway PostgreSQL)
                    │  GET /internal/v1/plans/{id}       ──▶ stub planner (in this test)
                    │  StopMissed.v1 (outbox → confirm)  ──▶ RabbitMQ (real broker) ──▶ the test
                    └◀─ PlanReady.v1 ◀── RabbitMQ ◀── published by the test (playing planner)

The test plays planner on the bus on purpose: it can send a PlanReady for any version at any
moment (duplicate, late, broken) and read every StopMissed exactly. The real planner on the
same broker is make e2e. A tiny in-test access component serves JWKS and service tokens.
Nothing here is a secret: keys, passwords and databases live for one run only.
"""
from __future__ import annotations

import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
import pika
import warnings
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator

_HERE = Path(__file__).resolve()
TRIP_DIR = Path(os.environ.get("TRIP_DIR") or _HERE.parents[1])
CONTRACTS = Path(os.environ.get("CONTRACTS_DIR") or _HERE.parents[3] / "contracts")
DB_URL = os.environ.get("TRIP_TEST_DATABASE_URL", "")
AMQP_URL = os.environ.get("TRIP_TEST_AMQP_URL", "")
ISSUER, USER_AUD, INTERNAL_AUD, KID = "frp-auth", "frp-api", "frp-internal", "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
USER_A, USER_B = "user-a-" + uuid.uuid4().hex[:8], "user-b-" + uuid.uuid4().hex[:8]
TRIP_SECRET = uuid.uuid4().hex
SCHEMAS = {n: json.loads((CONTRACTS / "events" / f"{n}.schema.json").read_text(encoding="utf-8"))
           for n in ("StopMissed.v1", "PlanReady.v1")}
# pika 1.5 marks BlockingConnection deprecated (still supported); keep the test output readable
warnings.filterwarnings("ignore", message="BlockingConnection is deprecated")
R = 6_371_008.8
ORIGIN = (47.1585, 27.6014)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def token(sub: str, aud: str = USER_AUD) -> str:
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": ISSUER, "iat": now, "exp": now + 600},
                      KEY, algorithm="RS256", headers={"kid": KID})


def schema_errors(name: str, event: dict) -> list[str]:
    return [e.message[:200] for e in Draft202012Validator(SCHEMAS[name]).iter_errors(event)]


# --- geometry of the synthetic road (as lab2/tests/planner/data/make_fixtures.py) --------------

def dest(start, bearing_deg, distance_m):
    lat1, lon1 = map(math.radians, start)
    b, d = math.radians(bearing_deg), distance_m / R
    lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(b))
    lon2 = lon1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return round(math.degrees(lat2), 7), round(math.degrees(lon2), 7)


def on_line(offset_m, cross_m=0.0, side=1):
    p = dest(ORIGIN, 200, offset_m)
    return dest(p, 200 + 90 * side, cross_m) if cross_m else p


COORDS = [[on_line(k * 10_000)[1], on_line(k * 10_000)[0]] for k in range(41)]
DESTINATION = {"lat": on_line(400_000)[0], "lon": on_line(400_000)[1]}


def candidate(rank, sid, offset, distance, fuel_at, detour, hours="unknown"):
    lat, lon = on_line(offset, 200, -1)
    return {"rank": rank, "station_id": sid, "name": f"Учебная АЗС {sid[8:]}", "brand": "DemoFuel",
            "location": {"lat": lat, "lon": lon}, "fuel_types": ["petrol"],
            "offset_along_route_m": offset, "distance_from_line_m": 200,
            "distance_to_station_m": distance, "duration_to_station_s": distance * 0.045,
            "arrival_at": "2026-12-15T10:30:00+02:00", "timezone": "Europe/Bucharest",
            "opening_hours": None if hours == "unknown" else "24/7", "hours_status": hours,
            "fuel_at_arrival_l": fuel_at, "base_duration_s": 18000,
            "duration_via_station_s": 18000 + detour, "detour_s": detour,
            "distance_via_station_m": 400_200, "after_refuel_reaches_destination": True,
            "warnings": ["hours_unknown"] if hours == "unknown" else [],
            "explanation": f"Достижима: {sid}.",
            "display": {"distance": f"{distance / 1000:.1f} км", "fuel_at_arrival": f"≈{fuel_at:.1f} л",
                        "detour": f"+{round(detour / 60)} мин", "arrival_local": "10:30",
                        "hours": "график неизвестен" if hours == "unknown" else "круглосуточно"}}


def excluded(sid, offset, reasons):
    lat, lon = on_line(offset, 300, -1)
    return {"station_id": sid, "offset_along_route_m": offset, "location": {"lat": lat, "lon": lon},
            "reasons": reasons, "explanation": "Исключена."}


def plan(status="stop_required", fuel_l=25, plan_id=None, origin=None, start_offset=0,
         destination=None) -> dict:
    """An InternalPlan as planner GET /internal/v1/plans/{id} answers it. With `origin` (lat, lon)
    the plan starts there (POST /v1/plans from the current position) and joins the road after
    `start_offset`; station offsets are then counted from that start."""
    cands = [candidate(1, "st-node-170", 169_900, 170_000, 13.1, 240, "open"),
             candidate(2, "st-node-2001", 199_900, 200_000, 11.0, 240),
             candidate(3, "st-node-240", 239_800, 240_200, 8.2, 360)]
    excl = [excluded("st-node-100", 99_900, ["fuel_type_mismatch"]),
            excluded("st-node-120", 117_750, ["detour_exceeds_limit"]),
            excluded("st-node-2858", 285_700, ["below_reserve_at_arrival"])]
    body = {"plan_id": plan_id or str(uuid.uuid4()), "created_at": "2026-12-15T08:00:00+02:00",
            "status": status, "reason": None, "completeness": "complete", "unchecked_station_ids": [],
            "timezone": "Europe/Bucharest",
            "route": {"distance_m": 400_000, "duration_s": 18_000,
                      "geometry": {"type": "LineString", "coordinates": COORDS}},
            "fuel": {"fuel_l": fuel_l, "reserve_l": 5, "range_m": 285714.29, "fuel_at_destination_l": -3,
                     "estimate": True},
            "display": {"range": "≈286 км", "summary": "…"},
            "candidates": cands, "excluded": excl,
            "constraints": {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7,
                            "reserve_l": 5, "max_detour_min": 10, "timezone": "Europe/Bucharest"},
            "destination": destination or DESTINATION}
    if origin is not None:
        cut = on_line(start_offset)[0]
        body["route"]["geometry"]["coordinates"] = [[origin[1], origin[0]]] + [c for c in COORDS if c[1] < cut]
        body["route"]["distance_m"] = 400_000 - start_offset
        for key in ("candidates", "excluded"):
            body[key] = [{**x, "offset_along_route_m": x["offset_along_route_m"] - start_offset,
                          **({"distance_to_station_m": x["distance_to_station_m"] - start_offset}
                             if "distance_to_station_m" in x else {})}
                         for x in body[key] if x["offset_along_route_m"] > start_offset]
        for rank, c in enumerate(body["candidates"], 1):
            c["rank"] = rank
    if status == "reachable_without_stop":
        body["fuel"]["fuel_l"] = 50
    if status == "no_suitable_stations":
        body["candidates"] = []
        body["reason"] = {"code": "all_beyond_range", "message": "Все станции дальше запаса хода."}
    return body


# --- in-test access component and planner -----------------------------------------------------

class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Auth(_Quiet):
    jwks = b""

    def do_GET(self):  # noqa: N802
        self.reply(200, self.jwks)

    def do_POST(self):  # noqa: N802
        req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if req.get("client_id") != "svc:trip" or req.get("client_secret") != TRIP_SECRET:
            return self.reply(401, b'{"code":"token_invalid"}')
        self.reply(200, json.dumps({"access_token": token("svc:trip", INTERNAL_AUD),
                                    "expires_in": 600}).encode())


class Planner(_Quiet):
    """GET /internal/v1/plans/{id}: the plan of its owner (X-On-Behalf-Of), else 404."""
    plans: dict[str, tuple[str, dict]] = {}
    mode = "pass"  # pass | down (500) | slow (sleep 5 s)
    seen: list[dict] = []

    def do_GET(self):  # noqa: N802
        Planner.seen.append({k.lower(): v for k, v in self.headers.items()})
        if Planner.mode == "down":
            return self.reply(500, b'{"code":"internal_error"}')
        if Planner.mode == "slow":
            time.sleep(5)
        try:
            claims = jwt.decode(self.headers.get("Authorization", "")[7:], KEY.public_key(),
                                algorithms=["RS256"], audience=INTERNAL_AUD)
        except jwt.InvalidTokenError:
            return self.reply(401, b'{"code":"token_invalid"}')
        owner, body = Planner.plans.get(self.path.rsplit("/", 1)[-1], (None, None))
        if claims["sub"] != "svc:trip" or body is None or owner != self.headers.get("X-On-Behalf-Of"):
            return self.reply(404, b'{"code":"plan_not_found"}')
        self.reply(200, json.dumps(body).encode())


def _serve(handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# --- HTTP + processes -------------------------------------------------------------------------

class Response:
    def __init__(self, status, headers, raw):
        self.status, self.headers, self.raw = status, headers, raw
        try:
            self.json = json.loads(raw) if raw else None
        except ValueError:
            self.json = None

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None


class Service:
    def __init__(self, env: dict):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.mkstemp(prefix="trip-", suffix=".log")[1])
        keep = {k: v for k, v in os.environ.items() if not k.startswith("TRIP_TEST_") and not k.endswith("_DIR")}
        self.env = {**keep, "SERVICE_NAME": "trip", "PORT": str(self.port), "JWT_ISSUER": ISSUER,
                    "LOG_LEVEL": "INFO", **env}
        self.proc = None

    def start(self, wait: str = "/health") -> "Service":
        self.log = open(self.log_path, "ab")
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                                      "--port", str(self.port), "--no-access-log"],
                                     cwd=TRIP_DIR, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("trip exited: " + self.log_path.read_text()[-2000:])
            try:
                if self.request("GET", wait, timeout=2).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError("trip did not start: " + self.log_path.read_text()[-2000:])

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)
            self.log.close()

    def request(self, method, path, *, tok=None, body=None, raw=None, headers=None, timeout=30) -> Response:
        hdrs = {"Accept": "application/json", **(headers or {})}
        if tok:
            hdrs["Authorization"] = "Bearer " + tok
        data = raw if body is None else json.dumps(body).encode()
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, resp.headers, resp.read())
        except urllib.error.HTTPError as err:
            return Response(err.code, err.headers, err.read())

    def log_lines(self) -> list[dict]:
        out = []
        for line in self.log_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"_raw": line})
        return out


# --- the bus as planner sees it ---------------------------------------------------------------

class Bus:
    """The test's side of RabbitMQ: reads StopMissed.v1 like planner, sends PlanReady.v1."""

    def __init__(self):
        sys.path.insert(0, str(TRIP_DIR))
        from frp_platform import bus  # noqa: PLC0415
        self.bus = bus
        self.conn = pika.BlockingConnection(pika.URLParameters(AMQP_URL))
        self.ch = self.conn.channel()
        bus.declare_queue(self.ch, "planner.stop_missed.v1", "trip.stop_missed.v1")
        self.ch.confirm_delivery()

    def purge(self):
        self.ch.queue_purge("planner.stop_missed.v1")

    def stop_missed(self, timeout=10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            method, props, body = self.ch.basic_get("planner.stop_missed.v1", auto_ack=True)
            if method:
                ev = json.loads(body)
                assert props.message_id == ev["event_id"] and props.delivery_mode == 2
                return ev
            time.sleep(0.1)
        raise AssertionError("no StopMissed.v1 within %s s" % timeout)

    def count(self, queue: str) -> int:
        return self.ch.queue_declare(queue, passive=True).method.message_count

    def publish(self, event, key="planner.plan_ready.v1", raw: bytes | None = None):
        body = raw if raw is not None else json.dumps(event).encode()
        self.ch.basic_publish("frp.events", key, body, mandatory=True,
                              properties=pika.BasicProperties(content_type="application/json",
                                                              delivery_mode=2,
                                                              message_id=(event or {}).get("event_id", "x")))

    def unbind(self):
        self.ch.queue_unbind("planner.stop_missed.v1", "frp.events", "trip.stop_missed.v1")

    def bind(self):
        self.ch.queue_bind("planner.stop_missed.v1", "frp.events", "trip.stop_missed.v1")


def plan_ready(sm: dict, status="ready", plan_status="stop_required", attempt=1, event_id=None,
               start_offset=None) -> dict:
    """A PlanReady.v1 answer to a StopMissed.v1 (what planner would send)."""
    from app.geo import encode_polyline  # noqa: PLC0415
    base = {"event_id": event_id or str(uuid.uuid4()), "event_type": "PlanReady.v1",
            "occurred_at": "2026-12-15T10:36:05+02:00", "trip_id": sm["trip_id"],
            "route_version": sm["route_version"], "request_id": sm["request_id"],
            "causation_event_id": sm["event_id"], "attempt": attempt}
    if status == "failed":
        return {**base, "status": "failed", "completeness": None, "plan_id": None, "result": None,
                "reason": {"code": "routing_error", "message": "Сервис маршрутов недоступен."}}
    start = sm["position"]["along_m"] if start_offset is None else start_offset
    coords = [[on_line(start)[1], on_line(start)[0]]] + [c for c in COORDS if c[1] < on_line(start)[0] - 1e-9]
    cands = [] if plan_status == "no_suitable_stations" else [
        {"rank": 1, "station_id": "st-node-240", "name": "Учебная АЗС 240",
         "location": {"lat": on_line(239_800, 200, -1)[0], "lon": on_line(239_800, 200, -1)[1]},
         "offset_along_route_m": 239_800 - start, "distance_to_station_m": 240_000 - start,
         "arrival_at": "2026-12-15T11:05:00+02:00", "timezone": "Europe/Bucharest",
         "hours_status": "unknown", "hours_text": "график неизвестен", "fuel_at_arrival_l": 8.2,
         "detour_s": 360, "warnings": ["hours_unknown"], "explanation": "Ближайшая впереди."}]
    ev = {**base, "status": "no_suitable_stations" if plan_status == "no_suitable_stations" else status,
          "completeness": "complete", "plan_id": str(uuid.uuid4()),
          "result": {"plan_status": plan_status, "fuel_l": sm["fuel"]["fuel_l"], "reserve_l": 5,
                     "range_m": max(0, (sm["fuel"]["fuel_l"] - 5) * 100_000 / 7),
                     "route": {"geometry_polyline": encode_polyline(coords), "distance_m": 400_000 - start,
                               "duration_s": (400_000 - start) * 0.045},
                     "candidates": cands,
                     "excluded": [{"station_id": s, "reasons": ["behind_position"], "offset_along_route_m": 0,
                                   "explanation": "Позади."} for s in sm["behind_station_ids"]],
                     "unchecked_station_ids": []},
          "reason": None}
    if plan_status == "no_suitable_stations":
        ev["reason"] = {"code": "all_beyond_range", "message": "Все станции впереди дальше запаса хода."}
    return ev


class Stand:
    def __init__(self):
        if not DB_URL or not AMQP_URL:
            pytest.exit("TRIP_TEST_DATABASE_URL / TRIP_TEST_AMQP_URL are not set: run `make test`", returncode=2)
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
        jwk.update(kid=KID, use="sig", alg="RS256")
        Auth.jwks = json.dumps({"keys": [jwk]}).encode()
        self.auth, self.planner = _serve(Auth), _serve(Planner)
        auth = f"http://127.0.0.1:{self.auth.server_port}"
        proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", "migrations"], cwd=TRIP_DIR,
                              env={**os.environ, "SERVICE_NAME": "trip", "DATABASE_URL": DB_URL},
                              capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        self.env = {"JWKS_URL": auth + "/jwks.json", "DATABASE_URL": DB_URL, "RABBITMQ_URL": AMQP_URL,
                    "PLANNER_URL": f"http://127.0.0.1:{self.planner.server_port}",
                    "AUTH_TOKEN_URL": auth + "/token", "TRIP_CLIENT_SECRET": TRIP_SECRET,
                    "PLANNER_TIMEOUT_S": "1", "TRIP_WATCHDOG_INTERVAL_S": "0.5"}
        self.bus = Bus()
        self.trip = Service(self.env).start()
        wait_ready(self.trip)
        self.a, self.b = token(USER_A), token(USER_B)

    def new_plan(self, owner=None, **kw) -> str:
        body = plan(**kw)
        Planner.plans[body["plan_id"]] = (owner or USER_A, body)
        return body["plan_id"]

    def sql(self, query, params=()):
        with psycopg.connect(DB_URL, autocommit=True) as conn:
            return conn.execute(query, params).fetchall()

    def close(self):
        self.trip.stop()
        self.bus.conn.close()


def wait_ready(svc: Service, broker="up", timeout=20):
    deadline = time.monotonic() + timeout
    r = None
    while time.monotonic() < deadline:
        r = svc.request("GET", "/ready")
        if r.json and r.json.get("checks", {}).get("broker") == broker:
            return r
        time.sleep(0.2)
    raise AssertionError(f"/ready never showed broker={broker}: {r.status if r else None} {r.json if r else None}")


def wait_for(fn, timeout=10.0, step=0.1):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(step)
    return last


@pytest.fixture(scope="session")
def stand():
    s = Stand()
    yield s
    s.close()


def fact(case: str, expected: str, actual: str) -> None:
    print(f"\nФАКТ {case} | ожидание: {expected} | факт: {actual}")
