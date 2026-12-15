"""Live-process fixtures for the catalog (make test).

The tests do not import the app: they start the real catalog process (uvicorn) against
a real, empty PostgreSQL + PostGIS test database (CATALOG_TEST_DATABASE_URL, created by
lab2/services/catalog/tests/run.sh) and talk to it over HTTP. JWT keys come from a tiny
in-test JWKS server, so the access component is not needed. Nothing here is a secret:
keys and the database live only for one test run.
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

# Defaults fit a checkout (lab2/services/catalog/tests); run.sh overrides them in Docker.
_HERE = Path(__file__).resolve()
_LAB2 = _HERE.parents[min(3, len(_HERE.parents) - 1)]  # /srv/tests in Docker has fewer parents
SERVICE_DIR = Path(os.environ.get("CATALOG_DIR") or Path(__file__).resolve().parents[1])
DATA_DIR = Path(os.environ.get("TEST_DATA_DIR") or _LAB2 / "tests" / "data")
CONTRACTS = Path(os.environ.get("CONTRACTS_DIR") or _LAB2 / "contracts") / "openapi"
DB_URL = os.environ.get("CATALOG_TEST_DATABASE_URL", "")
ISSUER, USER_AUD, INTERNAL_AUD = "frp-auth", "frp-api", "frp-internal"
KID = "test-key"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
FOREIGN_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_token(sub: str, aud: str, *, key=KEY, exp_in: int = 300, roles=()) -> str:
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": ISSUER, "iat": now, "exp": now + exp_in,
                       "roles": list(roles)}, key, algorithm="RS256", headers={"kid": KID})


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
    return {
        "user": make_token(str(uuid.uuid4()), USER_AUD),
        "planner": make_token("svc:planner", INTERNAL_AUD),
        "import": make_token("svc:import", INTERNAL_AUD),
        "trip": make_token("svc:trip", INTERNAL_AUD),
        "expired": make_token(str(uuid.uuid4()), USER_AUD, exp_in=-60),
        "foreign": make_token(str(uuid.uuid4()), USER_AUD, key=FOREIGN_KEY),
        "import_as_user_aud": make_token("svc:import", USER_AUD),
    }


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
        return (self.json or {}).get("code") if isinstance(self.json, dict) else None


class Catalog:
    """One real catalog process (uvicorn) with its own log file."""

    def __init__(self, jwks: str, database_url: str, *, batch_callers: str = "svc:import"):
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(tempfile.mkstemp(prefix="catalog-", suffix=".log")[1])
        self.env = {**os.environ, "SERVICE_NAME": "catalog", "PORT": str(self.port),
                    "DATABASE_URL": database_url, "JWKS_URL": jwks, "JWT_ISSUER": ISSUER,
                    "JWT_USER_AUDIENCE": USER_AUD, "JWT_INTERNAL_AUDIENCE": INTERNAL_AUD,
                    "CATALOG_BATCH_CALLERS": batch_callers, "DB_TIMEOUT_S": "2",
                    "DB_QUERY_TIMEOUT_S": "3", "LOG_LEVEL": "INFO"}
        self.env.pop("CATALOG_TEST_DATABASE_URL", None)
        self.proc = None

    def start(self, wait_ready: bool = True) -> "Catalog":
        self.log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--no-access-log"],
            cwd=SERVICE_DIR, env=self.env, stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 20
        path = "/ready" if wait_ready else "/health"
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError("catalog exited: " + self.log_path.read_text()[-2000:])
            try:
                if self.request("GET", path).status == 200:
                    return self
            except OSError:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"catalog did not answer {path} in 20 s")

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
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
        if data is not None:
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, resp.headers, resp.read())
        except urllib.error.HTTPError as err:
            return Response(err.code, err.headers, err.read())

    def log_lines(self) -> list[dict]:
        lines = []
        for line in self.log_path.read_text().splitlines():
            try:
                lines.append(json.loads(line))
            except ValueError:
                lines.append({"_raw": line})
        return lines


@pytest.fixture(scope="session")
def migrated():
    if not DB_URL:
        pytest.exit("CATALOG_TEST_DATABASE_URL is not set: run `make test`", returncode=2)
    env = {**os.environ, "SERVICE_NAME": "catalog", "DATABASE_URL": DB_URL}
    proc = subprocess.run([sys.executable, "-m", "frp_platform.migrate", "migrations"],
                          cwd=SERVICE_DIR, env=env, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


@pytest.fixture(scope="session")
def dataset():
    return json.loads((DATA_DIR / "catalog-stations.json").read_text())


@pytest.fixture(scope="session")
def catalog(migrated, jwks_url, tokens, dataset):
    """The catalog under test, loaded with catalog-stations.json through its own API."""
    svc = Catalog(jwks_url, DB_URL).start()
    body = {k: dataset[k] for k in ("import_id", "upserts", "deletes")}
    resp = svc.request("POST", "/internal/v1/stations/batch", token=tokens["import"], body=body)
    assert resp.status == 200, resp.text
    yield svc
    svc.stop()


# --- contract schemas --------------------------------------------------------------------

@pytest.fixture(scope="session")
def contract():
    """validator(path, method, status): JSON Schema of that response in catalog.v1.json.

    The schema is referenced in place ("catalog.v1.json#/paths/..."), so its relative
    $ref to common.v1.json resolves exactly as in the contract.
    """
    docs = {name: json.loads((CONTRACTS / name).read_text())
            for name in ("common.v1.json", "catalog.v1.json")}
    registry = Registry().with_resources(
        (name, DRAFT202012.create_resource(doc)) for name, doc in docs.items())

    def esc(part: str) -> str:
        return part.replace("~", "~0").replace("/", "~1")

    def node(base: str, pointer: str):
        obj = docs[base]
        for part in [p for p in pointer.split("/") if p]:
            obj = obj[part.replace("~1", "/").replace("~0", "~")]
        return obj

    def validator(path: str, method: str, status: int) -> Draft202012Validator:
        base, pointer = "catalog.v1.json", f"/paths/{esc(path)}/{method.lower()}/responses"
        assert str(status) in node(base, pointer), f"{method} {path}: {status} not in contract"
        pointer += f"/{status}"
        while "$ref" in node(base, pointer):  # responses may live in common.v1.json
            target, _, pointer = node(base, pointer)["$ref"].partition("#")
            base = target or base
        content = node(base, pointer)["content"]
        media = "application/problem+json" if "application/problem+json" in content else "application/json"
        ref = f"{base}#{pointer}/content/{esc(media)}/schema"
        return Draft202012Validator({"$ref": ref}, registry=registry)

    return validator
