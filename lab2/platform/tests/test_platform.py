"""Unit tests of the service template. No network, no database (make unit)."""
import json
import logging
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient

from frp_platform.app import _valid_request_id, create_app
from frp_platform.auth import (Principal, TokenVerifier, resolve_owner, user_or_service_principal,
                               user_principal)
from frp_platform.config import ConfigError, Settings
from frp_platform.errors import ProblemError, classify_validation
from frp_platform.logs import JsonFormatter

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
SETTINGS = Settings(service_name="vehicle", port=0, jwks_url="unused", jwt_issuer="frp-auth",
                    on_behalf_allowed_callers=frozenset({"svc:planner"}))


class FakeJwks:
    def get_signing_key_from_jwt(self, token):
        return type("K", (), {"key": KEY.public_key()})()


def token(sub, aud="frp-api", key=KEY, exp_in=60, iss="frp-auth"):
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": iss, "iat": now, "exp": now + exp_in},
                      key, algorithm="RS256")


class FakeDb:
    def __init__(self, up):
        self.up = up

    def open(self):
        pass

    def close(self):
        pass

    def ping(self):
        return self.up


def make_client(db_up=True):
    app = create_app(SETTINGS, title="t", database=FakeDb(db_up),
                     verifier=TokenVerifier(SETTINGS, jwk_client=FakeJwks()),
                     not_found_code="vehicle_not_found")

    @app.get("/v1/me")
    def me(who: Principal = Depends(user_principal)):
        return {"sub": who.sub}

    @app.post("/v1/range")
    def rng(auth=Depends(user_or_service_principal)):
        principal, owner = auth
        return {"kind": principal.kind, "owner": owner}

    @app.get("/v1/boom")
    def boom():
        raise RuntimeError("secret detail postgres://user:pw@db")

    return TestClient(app, raise_server_exceptions=False)


# --- owner rule (contracts/README.md, section 5) ----------------------------------------
ALLOWED = frozenset({"svc:planner"})


def test_user_token_ignores_on_behalf_of():
    assert resolve_owner("user", "user-b", "user-a", ALLOWED) == "user-b"


def test_allowlisted_service_acts_for_user():
    assert resolve_owner("service", "svc:planner", "user-a", ALLOWED) == "user-a"


def test_service_not_in_allowlist_gets_403():
    with pytest.raises(ProblemError) as err:
        resolve_owner("service", "svc:trip", "user-a", ALLOWED)
    assert (err.value.status, err.value.code) == (403, "on_behalf_not_allowed")


def test_service_without_header_acts_for_itself():
    assert resolve_owner("service", "svc:trip", None, ALLOWED) is None


# --- HTTP behaviour of the template --------------------------------------------------------
def test_health_and_ready():
    assert make_client().get("/health").json() == {"status": "ok", "service": "vehicle"}
    r = make_client(db_up=True).get("/ready")
    assert (r.status_code, r.json()["checks"]) == (200, {"database": "up"})
    r = make_client(db_up=False).get("/ready")
    assert r.status_code == 503
    assert r.json() == {"status": "not_ready", "service": "vehicle",
                        "checks": {"database": "down"}}


@pytest.mark.parametrize("headers,code", [
    ({}, "token_missing"),
    ({"Authorization": "Basic abc"}, "token_invalid"),
    ({"Authorization": "Bearer not.a.jwt"}, "token_invalid"),
    ({"Authorization": "Bearer " + token("u", key=OTHER_KEY)}, "token_invalid"),
    ({"Authorization": "Bearer " + token("u", iss="evil")}, "token_invalid"),
    ({"Authorization": "Bearer " + token("svc:planner", aud="frp-internal")}, "token_invalid"),
    ({"Authorization": "Bearer " + token("u", exp_in=-120)}, "token_expired"),
])
def test_user_endpoint_rejects(headers, code):
    r = make_client().get("/v1/me", headers=headers)
    assert r.status_code == 401
    assert r.headers["content-type"] == "application/problem+json"
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["code"] == code


def test_user_endpoint_owner_from_token_only():
    r = make_client().get("/v1/me", headers={"Authorization": "Bearer " + token("user-b"),
                                             "X-On-Behalf-Of": "user-a"})
    assert (r.status_code, r.json()) == (200, {"sub": "user-b"})


def test_range_service_token_with_allowlist():
    c = make_client()
    planner = {"Authorization": "Bearer " + token("svc:planner", aud="frp-internal")}
    r = c.post("/v1/range", headers={**planner, "X-On-Behalf-Of": "user-a"})
    assert r.json() == {"kind": "service", "owner": "user-a"}
    trip = {"Authorization": "Bearer " + token("svc:trip", aud="frp-internal"),
            "X-On-Behalf-Of": "user-a"}
    r = c.post("/v1/range", headers=trip)
    assert (r.status_code, r.json()["code"]) == (403, "on_behalf_not_allowed")
    r = c.post("/v1/range", headers={"Authorization": "Bearer " + token("user-b"),
                                     "X-On-Behalf-Of": "user-a"})
    assert r.json() == {"kind": "user", "owner": "user-b"}


def test_request_id_kept_or_generated():
    c = make_client()
    rid = "0c6e5d2a-4b7f-4e1a-9c3d-2f8b6a1e7d05"
    assert c.get("/health", headers={"X-Request-ID": rid}).headers["x-request-id"] == rid
    generated = c.get("/health", headers={"X-Request-ID": "x; drop"}).headers["x-request-id"]
    assert generated != "x; drop" and _valid_request_id(generated)
    assert not _valid_request_id("0C6E5D2A-4B7F-4E1A-9C3D-2F8B6A1E7D05")


def test_unhandled_error_hides_details():
    r = make_client().get("/v1/boom")
    assert r.status_code == 500
    body = r.json()
    assert body["code"] == "internal_error" and "postgres" not in json.dumps(body)
    assert "Traceback" not in json.dumps(body)


def test_unknown_path_is_problem_404():
    r = make_client().get("/v1/nothing")
    assert (r.status_code, r.json()["code"]) == (404, "vehicle_not_found")


# --- validation classification ----------------------------------------------------------
def test_validation_classes():
    assert classify_validation([{"type": "extra_forbidden", "loc": ("body", "owner_id")}])[:2] \
        == (400, "owner_id_forbidden")
    assert classify_validation([{"type": "extra_forbidden", "loc": ("body", "x")}])[:2] \
        == (400, "unknown_field")
    assert classify_validation([{"type": "json_invalid", "loc": ("body", 0)}])[:2] \
        == (400, "bad_request")
    assert classify_validation([{"type": "decimal_parsing", "loc": ("body", "tank_l")}])[:2] \
        == (400, "bad_request")
    assert classify_validation([{"type": "greater_than", "loc": ("body", "tank_l")}]) \
        == (422, "validation_failed", [{"field": "tank_l", "code": "greater_than"}])


# --- logs ------------------------------------------------------------------------------------
def test_log_line_has_required_fields_and_drops_unknown_extras():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "request", None, None)
    record.status = 200
    record.authorization = "Bearer secret-token"  # not in the allowlist of extras
    line = json.loads(JsonFormatter().format(record))
    assert {"timestamp", "service", "level", "request_id", "message"} <= line.keys()
    assert line["status"] == 200 and "secret-token" not in json.dumps(line)


def test_config_requires_variables(monkeypatch):
    for name in ("SERVICE_NAME", "JWKS_URL", "JWT_ISSUER", "DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="SERVICE_NAME"):
        Settings.from_env(needs_database=True)
