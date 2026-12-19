"""Helpers of make demo / make demo-osrm (B8, #9). Standard library only (Python 3.9+), runs on
the host. Talks to the stack through the published gateway and, for operator evidence only,
through `docker compose exec` (a service token issued inside the network, psql as the database
superuser for read-only queries, the RabbitMQ management API on 127.0.0.1).

Tokens, passwords and client secrets are never printed or written: the result JSON keeps
statuses, numbers, station ids of the test data and short aliases of trip/plan/profile ids.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
GATEWAY = os.environ.get("GATEWAY_URL", "http://127.0.0.1:8090").rstrip("/")
ENV_FILE = Path(os.environ.get("ENV_FILE", ROOT / "lab2" / ".env"))
COMPOSE = shlex.split(os.environ.get("COMPOSE", "docker compose -f lab2/compose.yaml --env-file lab2/.env -p frpdemo"))
MQ_UI = os.environ.get("RABBITMQ_UI_URL", "http://127.0.0.1:15673").rstrip("/")

# service, container port, own database (ADR 0001), what it answers
SERVICES = [
    ("import", 8001, "import_db", "POST /v1/imports, GET /v1/imports/{id}"),
    ("catalog", 8002, "catalog_db (PostGIS)", "GET /v1/stations, GET /v1/stations/{id}"),
    ("routing", 8003, "нет (граф в движке)", "только внутренние /internal/v1/routes, /detours"),
    ("vehicle", 8004, "vehicle_db", "GET /v1/vehicle-models, POST/GET/PATCH /v1/vehicles, POST /v1/range"),
    ("planner", 8005, "planner_db", "POST /v1/plans, GET /v1/plans/{id}"),
    ("trip", 8006, "trip_db", "POST /v1/trips, PUT …/selected-stop, POST …/positions, POST …/replan, GET /v1/trips/{id}"),
]

STEPS: list[dict] = []
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def anon(value: str, kind: str) -> str:
    return f"{kind}:" + hashlib.sha256(value.encode()).hexdigest()[:8]


def scrub(text: str) -> str:
    """Replace every UUID (trip, plan, event ids) by a short stable alias."""
    return UUID_RE.sub(lambda m: anon(m.group(0), "id"), text)


def check(sid: str, title: str, given: str, expected: str, actual: str, ok: bool, **extra) -> bool:
    actual = scrub(actual)
    STEPS.append({"id": sid, "title": title, "input": given, "expected": expected, "actual": actual,
                  "ok": bool(ok), **extra})
    print(f"{'PASS' if ok else 'FAIL'} {sid:<4} {title}\n       вход: {given}\n       ожидание: {expected}\n"
          f"       факт: {actual}", flush=True)
    return ok


def read_env(path: Path = ENV_FILE) -> dict:
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def http(method: str, path: str, token: str | None = None, body=None, headers=None, base: str = GATEWAY,
         timeout: float = 20):
    h = {"Accept": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, hdrs, raw = r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        status, hdrs, raw = e.code, e.headers, e.read()
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw.decode(errors="replace")
    return status, {k.lower(): v for k, v in hdrs.items()}, parsed, round(time.monotonic() - t0, 3)


def compose(*args: str, stdin: str | None = None, timeout: float = 600):
    return subprocess.run(COMPOSE + list(args), input=stdin, capture_output=True, text=True, cwd=ROOT,
                          timeout=timeout)


# A request made inside a service container (internal network). The request travels via stdin,
# so a token never appears in process arguments.
IN_NET = r'''
import json, os, sys, urllib.request, urllib.error
r = json.load(sys.stdin)
h = dict(r.get("headers") or {})
if r.get("client"):
    clients = dict(c.rsplit(":", 1) for c in os.environ["AUTH_SERVICE_CLIENTS"].split(","))
    q = urllib.request.Request("http://127.0.0.1:8000/internal/v1/auth/service-token",
        data=json.dumps({"client_id": r["client"], "client_secret": clients[r["client"]]}).encode(),
        headers={"Content-Type": "application/json"})
    h["Authorization"] = "Bearer " + json.load(urllib.request.urlopen(q, timeout=5))["access_token"]
data = json.dumps(r["body"]).encode() if r.get("body") is not None else None
if data is not None:
    h["Content-Type"] = "application/json"
req = urllib.request.Request(r["url"], data=data, method=r["method"], headers=h)
try:
    with urllib.request.urlopen(req, timeout=r.get("timeout", 15)) as resp:
        out = {"status": resp.status, "body": resp.read().decode()}
except urllib.error.HTTPError as e:
    out = {"status": e.code, "body": e.read().decode()}
except Exception as e:
    out = {"status": 0, "body": type(e).__name__}
print(json.dumps(out))
'''


def as_service(client: str, method: str, url: str, body=None, timeout: float = 15):
    """Call an internal endpoint with a service token issued inside the auth container."""
    proc = compose("exec", "-T", "auth", "python", "-c", IN_NET,
                   stdin=json.dumps({"client": client, "method": method, "url": url, "body": body,
                                     "timeout": timeout}))
    if proc.returncode != 0:
        return 0, proc.stderr.strip()[-200:]
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    try:
        return out["status"], (json.loads(out["body"]) if out["body"] else None)
    except ValueError:
        return out["status"], out["body"]


def ready_inside(service: str, port: int):
    code = (f"import json,urllib.request as u,urllib.error as e\n"
            f"try:\n r=u.urlopen('http://127.0.0.1:{port}/ready',timeout=3)\n"
            f"except e.HTTPError as x:\n r=x\n"
            f"print(r.status, json.dumps(json.load(r).get('checks'), sort_keys=True))")
    proc = compose("exec", "-T", service, "python", "-c", code)
    return proc.stdout.strip() if proc.returncode == 0 else f"exec failed: {proc.stderr.strip()[-80:]}"


def psql(db: str, query: str, env: dict) -> list[list[str]]:
    """Read-only evidence query as the PostgreSQL superuser over the container's local socket."""
    proc = compose("exec", "-T", "postgres", "psql", "-U", env.get("POSTGRES_USER", "frp_admin"), "-d", db,
                   "-AtX", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", query)
    if proc.returncode != 0:
        raise RuntimeError(f"psql {db}: {proc.stderr.strip()[-200:]}")
    return [line.split("\t") for line in proc.stdout.splitlines() if line]


def mq_publish(env: dict, routing_key: str, payload: str, message_id: str) -> dict:
    """Publish one message to frp.events through the RabbitMQ management API (operator action)."""
    auth = base64.b64encode(f"{env.get('RABBITMQ_USER', 'frp')}:{env['RABBITMQ_PASSWORD']}".encode()).decode()
    body = {"properties": {"content_type": "application/json", "delivery_mode": 2, "message_id": message_id},
            "routing_key": routing_key, "payload": payload, "payload_encoding": "string"}
    req = urllib.request.Request(f"{MQ_UI}/api/exchanges/frp/frp.events/publish", method="POST",
                                 data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "Authorization": "Basic " + auth})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def log_events(services: list[str]) -> list[dict]:
    """Every JSON log line of these services (current containers), parsed; other lines skipped."""
    out = []
    for line in compose("logs", "--no-color", "--no-log-prefix", *services).stdout.splitlines():
        i = line.find("{")
        if i >= 0:
            try:
                out.append(json.loads(line[i:]))
            except ValueError:
                pass
    return out


def logs_with(rid: str, services: list[str]) -> list[dict]:
    """JSON log lines of these services that carry request_id = rid (timestamp order)."""
    proc = compose("logs", "--no-color", "--no-log-prefix", *services)
    found = []
    for line in proc.stdout.splitlines():
        i = line.find("{")
        if i < 0 or rid not in line:
            continue
        try:
            d = json.loads(line[i:])
        except ValueError:
            continue
        if d.get("request_id") == rid:
            found.append({k: scrub(v) if isinstance(v, str) else v for k, v in d.items()
                          if k in ("timestamp", "service", "level", "message", "code", "status", "path",
                                   "route_version") and v is not None})
    return sorted(found, key=lambda d: str(d.get("timestamp")))


def login(user: str, env: dict) -> str:
    users = dict(item.split(":", 1) for item in env["AUTH_TEST_USERS"].split(","))
    status, _, body, _ = http("POST", "/v1/auth/token", body={"username": user, "password": users[user]})
    if status != 200:
        raise RuntimeError(f"login {user}: {status}")
    return body["access_token"]


def wait_until(pred, timeout: float, step: float = 0.5):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = pred()
        if last:
            return last
        time.sleep(step)
    return last


def new_rid() -> str:
    return str(uuid.uuid4())


def revision() -> dict:
    def git(*a):
        p = subprocess.run(["git", *a], capture_output=True, text=True, cwd=ROOT)
        return p.stdout.strip()
    dirty = git("status", "--porcelain", "--untracked-files=no")
    return {"sha": git("rev-parse", "HEAD"), "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty_tracked_files": len(dirty.splitlines()) if dirty else 0}


def write_result(name: str, data: dict) -> Path:
    out = ROOT / "lab2" / "tests" / "demo" / "out"
    out.mkdir(exist_ok=True)
    p = out / name
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return p


def finish(name: str, data: dict) -> int:
    failed = [s["id"] for s in STEPS if not s["ok"]]
    data["steps"] = STEPS
    data["summary"] = {"passed": len(STEPS) - len(failed), "failed": failed}
    p = write_result(name, data)
    print(f"\nИтого: {len(STEPS) - len(failed)} PASS, {len(failed)} FAIL {failed or ''}\nрезультат: {p.relative_to(ROOT)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit("helpers only")
