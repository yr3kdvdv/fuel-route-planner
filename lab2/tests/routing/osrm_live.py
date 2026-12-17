"""Client of the separate real-OSRM run (make routing-osrm, lab2/tests/routing/osrm-live.sh).

Runs in the test tools image on the run's Docker network. The routing service runs in its
own container (frp/routing:dev, ROUTING_ENGINE=osrm) against a real OSRM container; this
script only sends HTTP requests and checks the answers. Nothing here is a fixed answer:
every number comes from OSRM.

    python osrm_live.py keys  DIR      RSA key (DIR/key.pem) and public JWKS (DIR/pub/jwks.json)
    python osrm_live.py ok        URL  route, detours with real stations, outside the graph
    python osrm_live.py timeout   URL  OSRM paused     -> 504 osrm_timeout, /ready 503
    python osrm_live.py down      URL  OSRM stopped    -> 502 osrm_error,   /ready 503
    python osrm_live.py recovered URL  OSRM back       -> /ready 200 without restarting routing
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from pathlib import Path

import jwt

DATA = Path(__file__).with_name("data") / "osrm-live-iasi.json"
KEYS = Path(os.environ.get("LIVE_KEYS_DIR", "/keys"))
FAILED: list[str] = []


def check(cond: bool, what: str) -> None:
    print(("  ok    " if cond else "  FAIL  ") + what)
    if not cond:
        FAILED.append(what)


def keys(target: str) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    out = Path(target)
    (out / "pub").mkdir(parents=True, exist_ok=True)
    (out / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="live-key", use="sig", alg="RS256")
    (out / "pub" / "jwks.json").write_text(json.dumps({"keys": [jwk]}))


def token() -> str:
    now = int(time.time())
    return jwt.encode({"sub": "svc:planner", "aud": "frp-internal", "iss": "frp-auth",
                       "iat": now, "exp": now + 300}, (KEYS / "key.pem").read_bytes(),
                      algorithm="RS256", headers={"kid": "live-key"})


def call(base: str, method: str, path: str, body=None, timeout: float = 10):
    rid = str(uuid.uuid4())
    hdrs = {"X-Request-ID": rid, "Authorization": "Bearer " + token()}
    data = None
    if body is not None:
        data, hdrs["Content-Type"] = json.dumps(body).encode(), "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=hdrs)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    return status, json.loads(raw), time.monotonic() - started, rid


def to_line_m(p: dict, line: list) -> float:
    """Shortest straight-line distance (m) from {lat, lon} to a [[lon, lat], ...] polyline."""
    lat0 = math.radians(p["lat"])
    kx, ky = 111_320 * math.cos(lat0), 110_574
    px, py, best = p["lon"] * kx, p["lat"] * ky, math.inf
    for (x1, y1), (x2, y2) in zip(line, line[1:]):
        ax, ay, bx, by = x1 * kx, y1 * ky, x2 * kx, y2 * ky
        dx, dy = bx - ax, by - ay
        t = 0 if dx == dy == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return best


def phase_ok(base: str) -> None:
    data = json.loads(DATA.read_text())
    od = {"origin": data["trip"]["origin"], "destination": data["trip"]["destination"]}
    print(f"== {data['trip']['name']}: POST /internal/v1/routes")
    status, route, elapsed, rid = call(base, "POST", "/internal/v1/routes", od)
    check(status == 200, f"routes 200 (факт {status}, {elapsed:.3f} с, request_id {rid})")
    line = route["geometry"]["coordinates"]
    print(f"  base: distance_m={route['distance_m']!r} ({route['distance_m'] / 1000:.1f} км), "
          f"duration_s={route['duration_s']!r} ({route['duration_s'] / 60:.1f} мин), точек линии {len(line)}")

    print("== POST /internal/v1/detours, реальные АЗС OSM")
    stations = [{"station_id": s["station_id"], "location": s["location"]} for s in data["stations"]]
    status, det, elapsed, rid = call(base, "POST", "/internal/v1/detours", {**od, "stations": stations})
    check(status == 200, f"detours 200 (факт {status}, {elapsed:.3f} с, request_id {rid})")
    check(det["base"]["duration_s"] == route["duration_s"], "base в detours = routes")
    names = {s["station_id"]: s["name"] for s in data["stations"]}
    print("  station_id | название | по прямой до линии, м | до АЗС, м | до АЗС, с | через АЗС, с | detour_s | мин")
    rows = []
    for r, s in zip(det["results"], stations):
        straight = to_line_m(s["location"], line)
        check(r["status"] == "ok", f"{r['station_id']} status ok")
        check(r["detour_s"] == float(Decimal(repr(r["duration_via_station_s"]))
                                     - Decimal(repr(det["base"]["duration_s"]))),
              f"{r['station_id']} detour_s = via − base без округления")
        rows.append((straight, r))
        print(f"  {r['station_id']} | {names[r['station_id']]} | {straight!r} | {r['distance_to_station_m']!r} | "
              f"{r['duration_to_station_s']!r} | {r['duration_via_station_s']!r} | {r['detour_s']!r} | "
              f"{r['detour_s'] / 60:.1f}")
    # Straight line vs road, unrounded: a station a bit farther from the line can still cost
    # far more time than its distance suggests (opposite side, divided road, no turn).
    near = min(rows, key=lambda x: x[0])
    worst = max(rows, key=lambda x: x[1]["detour_s"])
    print(f"  сравнение: ближайшая к линии {near[1]['station_id']} {near[0]!r} м → {near[1]['detour_s']!r} с; "
          f"самый долгий заезд {worst[1]['station_id']} {worst[0]!r} м → {worst[1]['detour_s']!r} с")
    check(worst[0] < 300 and worst[1]["detour_s"] > near[1]["detour_s"],
          "станция в пределах 300 м от линии требует заметно большего объезда, чем ближайшая")

    print("== точка вне графа")
    status, prob, _, rid = call(base, "POST", "/internal/v1/routes",
                                {"origin": od["origin"], "destination": data["outside_graph"]["point"]})
    check(status == 404 and prob["code"] == "no_route", f"routes → {status} {prob.get('code')} (request_id {rid})")
    status, prob, _, _ = call(base, "POST", "/internal/v1/detours",
                              {"origin": od["origin"], "destination": data["outside_graph"]["point"],
                               "stations": stations[:1]})
    check(status == 422 and prob["code"] == "no_route", f"detours → {status} {prob.get('code')}")


def _ready(base: str):
    try:
        with urllib.request.urlopen(base + "/ready", timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def phase_fault(base: str, want_status: int, want_code: str, max_s: float) -> None:
    data = json.loads(DATA.read_text())
    od = {"origin": data["trip"]["origin"], "destination": data["trip"]["destination"]}
    status, prob, elapsed, rid = call(base, "POST", "/internal/v1/routes", od)
    check(status == want_status and prob.get("code") == want_code,
          f"routes → {status} {prob.get('code')} за {elapsed:.2f} с (request_id {rid})")
    check(elapsed < max_s, f"ответ быстрее {max_s} с")
    status, body = _ready(base)
    check(status == 503 and body["checks"] == {"osrm": "down"}, f"/ready {status} {body['checks']}")


def phase_recovered(base: str) -> None:
    deadline, status, body = time.monotonic() + 30, 0, {}
    while time.monotonic() < deadline:
        status, body = _ready(base)
        if status == 200:
            break
        time.sleep(0.5)
    check(status == 200 and body["checks"] == {"osrm": "up"}, f"/ready {status} {body.get('checks')}")
    data = json.loads(DATA.read_text())
    od = {"origin": data["trip"]["origin"], "destination": data["trip"]["destination"]}
    status, route, _, _ = call(base, "POST", "/internal/v1/routes", od)
    check(status == 200, f"routes снова 200, duration_s={route.get('duration_s')!r}")


def main() -> int:
    cmd, arg = sys.argv[1], sys.argv[2]
    if cmd == "keys":
        keys(arg)
        return 0
    {"ok": phase_ok,
     "timeout": lambda b: phase_fault(b, 504, "osrm_timeout", 3.0),
     "down": lambda b: phase_fault(b, 502, "osrm_error", 3.0),
     "recovered": phase_recovered}[cmd](arg)
    print(f"phase {cmd}: {'OK' if not FAILED else 'FAIL: ' + '; '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
