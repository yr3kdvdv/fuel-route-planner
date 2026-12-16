"""Live-process fixtures for the import (make test, lab2/services/import/tests/run.sh).

Nothing is imported from the services: the tests start the real import process and the real
catalog process (uvicorn) against real, empty databases and talk to them over HTTP, exactly
as in compose. Around them run three small stand-ins, each a thread in this test process:

* access component: JWKS + POST /internal/v1/auth/service-token (svc:import only);
* "Geofabrik": serves the test sample (lab2/tests/data/import-sample.osm) converted to
  .osm.pbf, with a 307 from <region>-latest to a dated file name as Geofabrik does;
* fault proxy between import and catalog: pass / down (connection closed) / slow (longer
  than the import's catalog timeout) / reject (422) / fail_after N batches.
Keys, secrets and databases live only for one test run.
"""
from __future__ import annotations

import hashlib
import json
import os
import signal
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
import osmium
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import DRAFT202012

_HERE = Path(__file__).resolve()
_LAB2 = _HERE.parents[min(3, len(_HERE.parents) - 1)]
IMPORT_DIR = Path(os.environ.get("IMPORT_DIR") or _HERE.parents[1])
CATALOG_DIR = Path(os.environ.get("CATALOG_DIR") or _LAB2 / "services" / "catalog")
DATA_DIR = Path(os.environ.get("TEST_DATA_DIR") or _LAB2 / "tests" / "data")
CONTRACTS = Path(os.environ.get("CONTRACTS_DIR") or _LAB2 / "contracts") / "openapi"
IMPORT_DB = os.environ.get("IMPORT_TEST_DATABASE_URL", "")
CATALOG_DB = os.environ.get("CATALOG_TEST_DATABASE_URL", "")
ISSUER, USER_AUD, INTERNAL_AUD = "frp-auth", "frp-api", "frp-internal"
KID = "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CLIENT_SECRET = "import-test-secret-" + uuid.uuid4().hex
REGION = "test-iasi"
DATA_TS = "2026-12-01T00:00:00Z"
DATA_SEQ = "4242"
DATED = f"{REGION}-261201.osm.pbf"
TERMINAL = {"succeeded", "delivery_failed", "failed"}
BATCH_SIZE = 4   # 9 stations → 3 batches: partial delivery can be tested


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_token(sub: str, aud: str, *, exp_in: int = 300, roles=()) -> str:
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": ISSUER, "iat": now, "exp": now + exp_in,
                       "roles": list(roles)}, KEY, algorithm="RS256", headers={"kid": KID})


def _serve(handler) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class _Quiet(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status: int, body: bytes = b"", ctype="application/json", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)


# --- access component stub ---------------------------------------------------------------

class Auth(_Quiet):
    jwks = b""
    issued = 0
    request_ids: list[str] = []

    def do_GET(self):  # noqa: N802
        self.reply(200, self.jwks)

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        Auth.request_ids.append(self.headers.get("X-Request-ID", ""))
        if body.get("client_id") != "svc:import" or body.get("client_secret") != CLIENT_SECRET:
            return self.reply(401, b'{"code":"token_invalid"}')
        Auth.issued += 1
        token = make_token("svc:import", INTERNAL_AUD)
        self.reply(200, json.dumps({"access_token": token, "token_type": "Bearer",
                                    "expires_in": 300}).encode())


# --- "Geofabrik" stub ----------------------------------------------------------------------

def osm_to_pbf(xml: str) -> bytes:
    """Test sample (OSM XML) → .osm.pbf with a replication header like Geofabrik's."""
    header = osmium.io.Header()
    header.set("osmosis_replication_timestamp", DATA_TS)
    header.set("osmosis_replication_sequence_number", DATA_SEQ)
    header.set("generator", "frp-test-fixture (TEST DATA)")
    path = Path(tempfile.mkstemp(suffix=".osm.pbf")[1])
    try:
        buf = osmium.io.FileBuffer(xml.encode(), "osm")
        with osmium.SimpleWriter(str(path), header=header, overwrite=True) as writer:
            for obj in osmium.FileProcessor(buf):
                writer.add(obj)
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


class Source(_Quiet):
    files: dict[str, bytes] = {}     # path → bytes
    redirects: dict[str, str] = {}   # path → Location
    delay_s = 0.0
    requests: list[str] = []

    def do_GET(self):  # noqa: N802
        Source.requests.append(self.path)
        time.sleep(Source.delay_s)
        if self.path in Source.redirects:
            return self.reply(307, headers={"Location": Source.redirects[self.path]})
        if self.path in Source.files:
            return self.reply(200, Source.files[self.path], "application/octet-stream",
                              {"Last-Modified": "Tue, 01 Dec 2026 02:39:00 GMT"})
        self.reply(404, b"not found", "text/plain")


class SourceControl:
    def __init__(self, server: ThreadingHTTPServer):
        self.base = f"http://127.0.0.1:{server.server_port}/"
        self.sample = (DATA_DIR / "import-sample.osm").read_text()
        self.publish(self.sample)

    def publish(self, xml: str, region: str = REGION) -> bytes:
        """Serve `xml` as the current extract of the region (latest → dated, 307)."""
        data = osm_to_pbf(xml)
        Source.files[f"/{region}/{region}-261201.osm.pbf"] = data
        Source.redirects[f"/{region}/{region}-latest.osm.pbf"] = f"/{region}/{region}-261201.osm.pbf"
        return data

    def current(self, region: str = REGION) -> bytes:
        return Source.files[f"/{region}/{region}-261201.osm.pbf"]


# --- fault proxy in front of the catalog ----------------------------------------------------

class Proxy(_Quiet):
    target = ""
    mode = "pass"          # pass | down | slow | reject | fail_after
    fail_after = 0         # batches still passed in fail_after mode
    slow_s = 3.0
    batches_seen = 0
    lock = threading.Lock()

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        with Proxy.lock:
            Proxy.batches_seen += 1
            mode = Proxy.mode
            if mode == "fail_after":
                if Proxy.fail_after > 0:
                    Proxy.fail_after -= 1
                    mode = "pass"
                else:
                    mode = "down"
        if mode == "down":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)  # like a dead process: no answer
            return
        if mode == "reject":
            return self.reply(422, b'{"code":"validation_failed"}', "application/problem+json")
        if mode == "slow":
            time.sleep(Proxy.slow_s)
        req = urllib.request.Request(Proxy.target + self.path, data=body, method="POST",
                                     headers={k: v for k, v in self.headers.items()
                                              if k.lower() in ("authorization", "content-type",
                                                               "x-request-id")})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.reply(resp.status, resp.read())
        except urllib.error.HTTPError as err:
            self.reply(err.code, err.read())
        except OSError:
            self.reply(502, b'{"code":"proxy_upstream_down"}')
        except Exception:  # noqa: BLE001
            pass


# --- processes -----------------------------------------------------------------------------

class Response:
    def __init__(self, status: int, headers, raw: bytes):
        self.status, self.headers, self.raw = status, headers, raw
        self.text = raw.decode("utf-8", "replace")
        try:
            self.json = json.loads(raw) if raw else None
        except ValueError:
            self.json = None

    @property
    def code(self):
        return self.json.get("code") if isinstance(self.json, dict) else None


class Service:
    """One real service process (uvicorn) with its own log file."""

    def __init__(self, name: str, cwd: Path, env: dict):
        self.name, self.cwd = name, cwd
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.mkstemp(prefix=f"{name}-", suffix=".log")[1])
        self.env = {k: v for k, v in os.environ.items()
                    if not k.endswith("_TEST_DATABASE_URL")}
        self.env.update(env, SERVICE_NAME=name, PORT=str(self.port), JWT_ISSUER=ISSUER,
                        JWT_USER_AUDIENCE=USER_AUD, JWT_INTERNAL_AUDIENCE=INTERNAL_AUD,
                        DB_TIMEOUT_S="2", DB_QUERY_TIMEOUT_S="3", LOG_LEVEL="INFO",
                        JWKS_REFRESH_COOLDOWN_S="1")
        self.proc = None

    def start(self, wait: str | None = "/ready") -> "Service":
        self.log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--no-access-log"],
            cwd=self.cwd, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        if wait is None:
            return self
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"{self.name} exited: " + self.log_path.read_text()[-2000:])
            try:
                if self.request("GET", wait).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"{self.name} did not answer {wait} in 30 s")

    def stop(self, kill: bool = False) -> None:
        if self.proc and self.proc.poll() is None:
            if kill:
                self.proc.send_signal(signal.SIGKILL)
            else:
                self.proc.terminate()
            self.proc.wait(10)
        if self.proc:
            self.log.close()

    def restart(self) -> "Service":
        self.stop()
        return self.start()

    def request(self, method: str, path: str, *, token: str | None = None, body=None,
                raw: bytes | None = None, headers: dict | None = None, timeout: float = 10) -> Response:
        hdrs = {"Accept": "application/json", **(headers or {})}
        if token:
            hdrs["Authorization"] = "Bearer " + token
        data = raw if body is None else json.dumps(body).encode()
        if data is not None:
            hdrs["Content-Type"] = "application/json"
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


def migrate(cwd: Path, name: str, url: str) -> None:
    env = {**os.environ, "SERVICE_NAME": name, "DATABASE_URL": url}
    proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", "migrations"],
                          cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- session fixtures --------------------------------------------------------------------

@pytest.fixture(scope="session")
def stubs():
    if not IMPORT_DB or not CATALOG_DB:
        pytest.exit("IMPORT_/CATALOG_TEST_DATABASE_URL are not set: run `make test`", returncode=2)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key()))
    jwk.update(kid=KID, use="sig", alg="RS256")
    Auth.jwks = json.dumps({"keys": [jwk]}).encode()
    auth, source, proxy = _serve(Auth), _serve(Source), _serve(Proxy)
    yield {"auth": f"http://127.0.0.1:{auth.server_port}", "source": SourceControl(source),
           "proxy": f"http://127.0.0.1:{proxy.server_port}"}
    for server in (auth, source, proxy):
        server.shutdown()


@pytest.fixture(scope="session")
def tokens():
    return {
        "admin": make_token(str(uuid.uuid4()), USER_AUD, roles=["admin"]),
        "driver": make_token(str(uuid.uuid4()), USER_AUD),
        "service": make_token("svc:import", INTERNAL_AUD),
        "expired_admin": make_token(str(uuid.uuid4()), USER_AUD, exp_in=-60, roles=["admin"]),
    }


def import_env(stubs, **overrides) -> dict:
    env = {
        "DATABASE_URL": IMPORT_DB, "JWKS_URL": stubs["auth"] + "/jwks.json",
        "IMPORT_REGIONS": f"{REGION}=Europe/Bucharest,test-other=Europe/Bucharest,"
                          "test-neg=Europe/Bucharest",
        "IMPORT_SOURCE_BASE": stubs["source"].base, "CATALOG_URL": stubs["proxy"],
        "AUTH_TOKEN_URL": stubs["auth"] + "/internal/v1/auth/service-token",
        "IMPORT_CLIENT_ID": "svc:import", "IMPORT_CLIENT_SECRET": CLIENT_SECRET,
        "IMPORT_BATCH_SIZE": str(BATCH_SIZE), "IMPORT_CATALOG_TIMEOUT_S": "1",
        "IMPORT_RETRY_BASE_S": "0.5", "IMPORT_RETRY_MAX_S": "1",
        "IMPORT_MAX_DELIVERY_ATTEMPTS": "100", "IMPORT_LEASE_S": "3", "IMPORT_POLL_S": "0.2",
        "IMPORT_WORK_DIR": tempfile.mkdtemp(prefix="import-work-"),
    }
    env.update(overrides)
    return env


@pytest.fixture(scope="session")
def catalog(stubs):
    migrate(CATALOG_DIR, "catalog", CATALOG_DB)
    svc = Service("catalog", CATALOG_DIR, {"DATABASE_URL": CATALOG_DB,
                                           "JWKS_URL": stubs["auth"] + "/jwks.json",
                                           "CATALOG_BATCH_CALLERS": "svc:import"})
    Proxy.target = svc.base
    svc.start()
    yield svc
    svc.stop()


@pytest.fixture(scope="session")
def importer(stubs, catalog):
    migrate(IMPORT_DIR, "import", IMPORT_DB)
    svc = Service("import", IMPORT_DIR, import_env(stubs)).start()
    yield svc
    svc.stop()


@pytest.fixture(autouse=True)
def _reset_stubs(stubs):
    """Every test starts with a healthy catalog path and the original sample."""
    Proxy.mode, Proxy.fail_after, Proxy.slow_s = "pass", 0, 3.0
    Source.delay_s = 0.0
    stubs["source"].publish(stubs["source"].sample)
    yield
    Proxy.mode, Source.delay_s = "pass", 0.0


# --- helpers -------------------------------------------------------------------------------

def catalog_count(where: str = "", params=()) -> int:
    with psycopg.connect(CATALOG_DB) as conn:
        return conn.execute("SELECT count(*) FROM stations " + where, params).fetchone()[0]


def catalog_rows(sql: str, params=()):
    with psycopg.connect(CATALOG_DB) as conn:
        return conn.execute(sql, params).fetchall()


def import_rows(sql: str, params=()):
    with psycopg.connect(IMPORT_DB) as conn:
        return conn.execute(sql, params).fetchall()


def start_import(importer: Service, token: str, region: str = REGION, **body) -> Response:
    return importer.request("POST", "/v1/imports", token=token,
                            body={"region": region, "source": "geofabrik", **body})


def wait_job(importer: Service, token: str, import_id: str, until=TERMINAL, timeout: float = 30,
             history: list | None = None) -> dict:
    """Poll GET /v1/imports/{id} until the status is in `until`; every status seen is kept."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = importer.request("GET", f"/v1/imports/{import_id}", token=token)
        assert resp.status == 200, resp.text
        if history is not None and (not history or history[-1] != resp.json["status"]):
            history.append(resp.json["status"])
        if callable(until) and until(resp.json) or not callable(until) and resp.json["status"] in until:
            return resp.json
        time.sleep(0.1)
    raise AssertionError(f"job {import_id} did not reach {until} in {timeout} s: {resp.json}")


def run_import(importer: Service, token: str, **kw) -> dict:
    resp = start_import(importer, token, **kw)
    assert resp.status == 202, resp.text
    return wait_job(importer, token, resp.json["import_id"])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="session")
def expected():
    return json.loads((DATA_DIR / "import-expected.json").read_text())


@pytest.fixture(scope="session")
def contract():
    """validator(path, method, status): JSON Schema of that response in import.v1.json."""
    docs = {n: json.loads((CONTRACTS / n).read_text()) for n in ("common.v1.json", "import.v1.json")}
    registry = Registry().with_resources((n, DRAFT202012.create_resource(d)) for n, d in docs.items())

    def esc(part: str) -> str:
        return part.replace("~", "~0").replace("/", "~1")

    def node(base: str, pointer: str):
        obj = docs[base]
        for part in [p for p in pointer.split("/") if p]:
            obj = obj[part.replace("~1", "/").replace("~0", "~")]
        return obj

    def validator(path: str, method: str, status: int) -> Draft202012Validator:
        base, pointer = "import.v1.json", f"/paths/{esc(path)}/{method.lower()}/responses"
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
