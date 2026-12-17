"""Live-process fixtures for routing (B4, #5; make test).

The tests never import the service: they start real routing processes (uvicorn) and talk
to them over HTTP. Three kinds of process:

* fixture - ROUTING_ENGINE=fixture with the fixed graph services/routing/fixtures/demo-graph.json
            (no network, no OSRM);
* stub    - ROUTING_ENGINE=osrm against a tiny fake OSRM in this test process, which can
            answer Ok, NoRoute, NoSegment, HTTP 500, non-JSON, a far snap, or answer too late;
* dead    - ROUTING_ENGINE=osrm against a closed port (engine down).

The real OSRM is checked separately (lab2/tests/routing/osrm-live.sh), never here.
JWT keys come from an in-test JWKS server; nothing here is a secret.
"""
from __future__ import annotations

import json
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
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

_HERE = Path(__file__).resolve()
_LAB2 = _HERE.parents[min(2, len(_HERE.parents) - 1)]  # /tests in Docker has fewer parents
SERVICE_DIR = Path(os.environ.get("ROUTING_DIR") or _LAB2 / "services" / "routing")
CONTRACTS_DIR = Path(os.environ.get("CONTRACTS_DIR") or _LAB2 / "contracts")
FIXTURE_GRAPH = SERVICE_DIR / "fixtures" / "demo-graph.json"
ISSUER, USER_AUD, INTERNAL_AUD = "frp-auth", "frp-api", "frp-internal"
KID = "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_token(sub: str, aud: str, *, exp_in: int = 300) -> str:
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": ISSUER, "iat": now, "exp": now + exp_in},
                      KEY, algorithm="RS256", headers={"kid": KID})


class _Jwks(BaseHTTPRequestHandler):
    body = b""

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="session")
def jwks_url():
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    jwk.update(kid=KID, use="sig", alg="RS256")
    _Jwks.body = json.dumps({"keys": [jwk]}).encode()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Jwks)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/jwks.json"
    server.shutdown()


@pytest.fixture(scope="session")
def tokens():
    return {"planner": make_token("svc:planner", INTERNAL_AUD),
            "user": make_token("user-a", USER_AUD),
            "expired": make_token("svc:planner", INTERNAL_AUD, exp_in=-60)}


# --- fake OSRM ----------------------------------------------------------------------------
# A coordinate "lon,lat" listed in FakeOsrm.modes changes the answer for any request that
# contains it. Otherwise: 2 points -> base 200000.4 m / 10800.1 s; 3 points -> legs
# 130000.2 m / 6120.1 s and 76500.3 m / 5460.2 s, total 206500.5 m / 11580.3 s.
# 11580.3 - 10800.1 in binary floats is 780.1999999999989; the service must return 780.2.

class FakeOsrm(BaseHTTPRequestHandler):
    modes: dict[str, str] = {}
    calls: list[str] = []
    slow_s = 3.5
    # Answer to /nearest (the /ready probe): (HTTP status, OSRM code).
    nearest: tuple = (400, "NoSegment")

    def _send(self, status: int, body, content_type="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass  # the client gave up (timeout test)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        FakeOsrm.calls.append(self.path)
        if path.startswith("/nearest/"):
            # nearest = (status, code); code may be a list or dict to test a broken body
            return self._send(self.nearest[0], {"code": self.nearest[1]})
        coords = path.rsplit("/", 1)[-1].split(";")
        mode = next((self.modes[c] for c in coords if c in self.modes), "ok")
        if mode == "slow":
            time.sleep(self.slow_s)
        if mode == "noroute":
            return self._send(400, {"code": "NoRoute", "message": "Impossible route between points"})
        if mode == "nosegment":
            return self._send(400, {"code": "NoSegment", "message": "Could not find a matching segment"})
        if mode == "error500":
            return self._send(500, {"code": "InternalError"})
        if mode == "notjson":
            return self._send(502, b"<html>bad gateway</html>", "text/html")
        if mode in ("codelist", "codedict"):  # D4: code is not a string
            return self._send(500, {"code": [] if mode == "codelist" else {}})
        snap = 5000.0 if mode == "far" else 3.6
        if len(coords) == 2:
            legs = [{"distance": 200000.4, "duration": 10800.1}]
            total = (200000.4, 10800.1)
        else:
            legs = [{"distance": 130000.2, "duration": 6120.1},
                    {"distance": 76500.3, "duration": 5460.2}]
            total = (206500.5, 11580.3)
        pts = [[float(v) for v in c.split(",")] for c in coords]
        legs = [{**l, "steps": [], "summary": "", "weight": l["duration"]} for l in legs]
        geometry = {"type": "LineString", "coordinates": pts}
        # code=Ok, but the body is broken (D1): the adapter must say "error", not crash.
        if mode == "nolegs":
            legs = []
        elif mode == "onelegs":
            legs = legs[:1]
        elif mode == "negleg":
            legs[0]["distance"] = -1.0
        elif mode == "strleg":
            legs[0]["duration"] = "6120.1"
        elif mode == "nogeom":
            geometry = {"type": "LineString", "coordinates": []}
        self._send(200, {"code": "Ok", "routes": [{
            "distance": total[0], "duration": total[1], "weight": total[1], "weight_name": "routability",
            "legs": legs, "geometry": geometry}],
            "waypoints": [{"location": p, "distance": snap, "name": "", "hint": "x"} for p in pts]})

    def log_message(self, *args):
        pass


class _WideServer(ThreadingHTTPServer):
    # The default listen backlog (5) drops some of 26 simultaneous connections; the client
    # then retries SYN after 1 s and the call looks like an engine timeout.
    request_queue_size = 128
    daemon_threads = True


@pytest.fixture(scope="session")
def fake_osrm():
    server = _WideServer(("127.0.0.1", 0), FakeOsrm)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


# --- HTTP helper and service process -------------------------------------------------------

class Response:
    def __init__(self, status: int, headers, raw: bytes, elapsed: float):
        self.status, self.headers, self.raw, self.elapsed = status, headers, raw, elapsed
        self.text = raw.decode("utf-8", "replace")
        try:
            self.json = json.loads(raw) if raw else None
        except ValueError:
            self.json = None

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None


class Routing:
    """One real routing process (uvicorn) with its own log file."""

    def __init__(self, jwks: str, **env):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.mkstemp(prefix="routing-", suffix=".log")[1])
        self.env = {**os.environ, "SERVICE_NAME": "routing", "PORT": str(self.port),
                    "JWKS_URL": jwks, "JWT_ISSUER": ISSUER, "JWT_USER_AUDIENCE": USER_AUD,
                    "JWT_INTERNAL_AUDIENCE": INTERNAL_AUD, "LOG_LEVEL": "INFO", **env}
        self.proc = None

    def start(self, wait_path: str = "/health") -> "Routing":
        self.log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--no-access-log"],
            cwd=SERVICE_DIR, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("routing exited: " + self.log_path.read_text()[-2000:])
            try:
                if self.request("GET", wait_path).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"routing did not answer {wait_path} in 20 s")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(10)
        if self.proc:
            self.log.close()

    def request(self, method: str, path: str, *, token: str | None = None, body=None,
                raw: bytes | None = None, headers: dict | None = None,
                timeout: float = 10) -> Response:
        hdrs = {"Accept": "application/json", **(headers or {})}
        if token:
            hdrs["Authorization"] = "Bearer " + token
        data = raw if body is None else json.dumps(body).encode()
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        started = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, resp.headers, resp.read(), time.monotonic() - started)
        except urllib.error.HTTPError as err:
            return Response(err.code, err.headers, err.read(), time.monotonic() - started)

    def log_lines(self) -> list[dict]:
        out = []
        for line in self.log_path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"_raw": line})
        return out


@pytest.fixture(scope="session")
def fixture_svc(jwks_url):
    svc = Routing(jwks_url, ROUTING_ENGINE="fixture", ROUTING_FIXTURE_FILE=str(FIXTURE_GRAPH)).start("/ready")
    yield svc
    svc.stop()


@pytest.fixture(scope="session")
def stub_svc(jwks_url, fake_osrm):
    svc = Routing(jwks_url, ROUTING_ENGINE="osrm", OSRM_URL=fake_osrm, OSRM_TIMEOUT_S="1.0").start("/ready")
    yield svc
    svc.stop()


@pytest.fixture(scope="session")
def dead_svc(jwks_url):
    svc = Routing(jwks_url, ROUTING_ENGINE="osrm", OSRM_URL=f"http://127.0.0.1:{free_port()}").start()
    yield svc
    svc.stop()


@pytest.fixture(autouse=True)
def _reset_fake():
    FakeOsrm.modes = {}
    FakeOsrm.calls = []
    FakeOsrm.nearest = (400, "NoSegment")
    yield
    FakeOsrm.nearest = (400, "NoSegment")


# --- contract ----------------------------------------------------------------------------

def _load(name: str):
    return json.loads((CONTRACTS_DIR / "openapi" / name).read_text())


@pytest.fixture(scope="session")
def contract():
    """validator(path, method, status): JSON Schema of that response in routing.v1.json."""
    docs = {name: _load(name) for name in ("common.v1.json", "routing.v1.json")}
    registry = Registry().with_resources(
        (name, DRAFT202012.create_resource(doc)) for name, doc in docs.items())

    def esc(part: str) -> str:
        return part.replace("~", "~0").replace("/", "~1")

    def node(base: str, pointer: str):
        obj = docs[base]
        for part in [p for p in pointer.split("/") if p]:
            obj = obj[part.replace("~1", "/").replace("~0", "~")]
        return obj

    def validator(path: str, method: str, status: int, *, request: bool = False):
        base = "routing.v1.json"
        pointer = f"/paths/{esc(path)}/{method.lower()}"
        if request:
            ref = f"{base}#{pointer}/requestBody/content/application~1json/schema"
            return Draft202012Validator({"$ref": ref}, registry=registry)
        pointer += "/responses"
        assert str(status) in node(base, pointer), f"{method} {path}: {status} not in contract"
        pointer += f"/{status}"
        while "$ref" in node(base, pointer):
            target, _, pointer = node(base, pointer)["$ref"].partition("#")
            base = target or base
        content = node(base, pointer)["content"]
        media = "application/problem+json" if "application/problem+json" in content else "application/json"
        return Draft202012Validator({"$ref": f"{base}#{pointer}/content/{esc(media)}/schema"},
                                    registry=registry)

    return validator


def assert_contract(contract, path: str, method: str, resp: Response) -> None:
    errors = list(contract(path, method, resp.status).iter_errors(resp.json))
    assert not errors, f"{method} {path} {resp.status}: not the contract: {errors[0].message}"


@pytest.fixture(scope="session")
def example_180_193():
    return json.loads((CONTRACTS_DIR / "examples" / "detours-post-180-193.json").read_text())


def new_request_id() -> str:
    return str(uuid.uuid4())


# --- table "adapter | case | expected | actual" printed after the run --------------------
RESULTS: list[tuple[str, str, str, str]] = []


def record(adapter: str, case: str, expected: str, actual: str) -> None:
    RESULTS.append((adapter, case, expected, actual))


def pytest_terminal_summary(terminalreporter):
    if not RESULTS:
        return
    tr = terminalreporter
    tr.section("routing: ожидание и факт по адаптерам (реальные HTTP-ответы процессов routing)")
    for row in RESULTS:
        tr.write_line(" | ".join(row))
