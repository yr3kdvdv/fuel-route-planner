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


def test_optional_ready_check_is_shown_but_does_not_fail_ready():
    # B6: the broker of planner and trip is visible in /ready but not required (README §7)
    def client(db_up, broker_up):
        app = create_app(SETTINGS, title="t", database=FakeDb(db_up),
                         verifier=TokenVerifier(SETTINGS, jwk_client=FakeJwks()),
                         optional_ready_checks={"broker": lambda: broker_up})
        return TestClient(app, raise_server_exceptions=False)
    r = client(True, False).get("/ready")
    assert (r.status_code, r.json()["status"], r.json()["checks"]) == \
        (200, "ready", {"database": "up", "broker": "down"})
    r = client(False, True).get("/ready")
    assert (r.status_code, r.json()["checks"]) == (503, {"database": "down", "broker": "up"})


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


# --- regressions from the Codex review of 53e3288 ---------------------------------------
import threading
from contextlib import contextmanager
from pathlib import Path

from frp_platform import db as dbmod
from frp_platform.errors import problem_responses
from frp_platform.types import json_number
from pydantic import BaseModel, Field, ValidationError
from typing import Annotated


class _FakeConn:
    def __init__(self, log):
        self.log = log


class _FakePool:
    """Mimics psycopg_pool: commit on normal exit, rollback on exception."""

    def __init__(self):
        self.log = []

    @contextmanager
    def connection(self, timeout=None):
        try:
            yield _FakeConn(self.log)
        except BaseException:
            self.log.append("rollback")
            raise
        else:
            self.log.append("commit")


def _db(query_timeout=0.3, timeout=0.3):
    d = dbmod.Database("postgresql://unused/x", max_size=2, timeout_s=timeout,
                       query_timeout_s=query_timeout)
    d.pool = _FakePool()
    return d


def test_run_returns_503_at_deadline_and_abandoned_write_rolls_back():
    d = _db()
    wake = threading.Event()
    started = time.monotonic()
    with pytest.raises(ProblemError) as err:
        d.run(lambda conn: wake.wait(5) and "inserted")
    elapsed = time.monotonic() - started
    assert (err.value.status, err.value.code) == (503, "database_unavailable")
    assert elapsed < 1.0, elapsed  # bounded, not "until the DB wakes up"
    wake.set()  # the frozen server answers later ...
    for _ in range(50):
        if d.pool.log:
            break
        time.sleep(0.02)
    assert d.pool.log == ["rollback"]  # ... but the client saw 503, so nothing is committed


def test_run_passes_the_request_id_into_the_worker_thread():
    # B6: events and log lines written inside db.run carry the request's request_id
    from frp_platform.logs import request_id_var
    db = dbmod.Database.__new__(dbmod.Database)
    db.query_timeout_s = 2
    db._workers = __import__("concurrent.futures").futures.ThreadPoolExecutor(max_workers=1)

    class Pool:
        def connection(self):
            import contextlib
            return contextlib.nullcontext("conn")
    db.pool = Pool()
    token = request_id_var.set("0c6e5d2a-4b7f-4e1a-9c3d-2f8b6a1e7d05")
    try:
        assert db.run(lambda conn: request_id_var.get()) == "0c6e5d2a-4b7f-4e1a-9c3d-2f8b6a1e7d05"
    finally:
        request_id_var.reset(token)
        db._workers.shutdown()


def test_run_commits_in_time():
    d = _db()
    assert d.run(lambda conn: "row") == "row"
    assert d.pool.log == ["commit"]


def test_ping_is_bounded_and_shares_a_stuck_probe(monkeypatch):
    # Changed after the Codex review of bdbfd11: a busy probe is no longer an instant
    # False (that made a healthy DB look "down" to the second of two callers). A caller
    # joins the probe in flight and waits at most timeout_s; no new probe while it is young.
    release = threading.Event()
    calls = []

    def frozen_connect(*args, **kwargs):
        calls.append(1)
        release.wait(5)
        raise OSError("server woke up too late")

    monkeypatch.setattr(dbmod.psycopg, "connect", frozen_connect)
    d = _db(timeout=0.3)
    started = time.monotonic()
    assert d.ping() is False
    assert time.monotonic() - started < 1.0
    d._inflight_started = time.monotonic()  # pretend the stuck probe has just started
    started = time.monotonic()
    assert d.ping() is False                # joins it: bounded wait, still False
    assert time.monotonic() - started < 1.0
    assert len(calls) == 1                  # no second probe while the first is young
    release.set()


class _Body(BaseModel):
    tank_l: json_number(gt=0, le=500)


@pytest.mark.parametrize("raw,expected", [
    ('{"tank_l": 50}', "ok"), ('{"tank_l": 50.5}', "ok"),
    ('{"tank_l": "50"}', "decimal_type"), ('{"tank_l": "7.0"}', "decimal_type"),
    ('{"tank_l": true}', "decimal_type"), ('{"tank_l": 0}', "greater_than"),
])
def test_json_number_rejects_strings_and_bools(raw, expected):
    try:
        _Body.model_validate_json(raw)
        got = "ok"
    except ValidationError as exc:
        got = exc.errors()[0]["type"]
    assert got == expected
    assert _Body.model_validate({"tank_l": 50}).tank_l == 50
    with pytest.raises(ValidationError):
        _Body.model_validate({"tank_l": "50"})  # FastAPI validates parsed JSON like this


def test_openapi_has_security_and_problem_errors_only():
    app = make_client().app

    @app.get("/v1/doc/{item_id}", responses=problem_responses(401, 404, 503))
    def doc(item_id: str, who: Principal = Depends(user_principal)):
        return {}

    app.openapi_schema = None
    op = app.openapi()["paths"]["/v1/doc/{item_id}"]["get"]
    assert op["security"] == [{"userBearer": []}]
    assert sorted(op["responses"]) == ["200", "401", "404", "503"]  # no automatic 422
    assert all("application/problem+json" in op["responses"][c]["content"]
               for c in ("401", "404", "503"))
    assert "HTTPValidationError" not in str(app.openapi())


def test_every_platform_code_is_in_the_contract():
    contract = Path("/contracts/openapi/common.v1.json")
    if not contract.exists():
        pytest.skip("contracts are mounted by make unit")
    enum = set(json.loads(contract.read_text())["components"]["schemas"]["Problem"]
               ["properties"]["code"]["enum"])
    used = {"internal_error", "route_not_found", "token_missing", "token_invalid",
            "token_expired", "database_unavailable", "not_ready", "bad_request",
            "unknown_field", "owner_id_forbidden", "validation_failed", "on_behalf_not_allowed",
            "vehicle_not_found"}
    assert used - enum == set()


# --- regressions from the Codex review of bdbfd11 ---------------------------------------
def _concurrent_pings(d, n=2):
    barrier = threading.Barrier(n)
    results = [None] * n

    def one(i):
        barrier.wait()
        started = time.monotonic()
        results[i] = (d.ping(), time.monotonic() - started)

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    return results


class _Conn:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql):
        return None


def test_concurrent_ready_on_healthy_db_all_true(monkeypatch):
    calls = []

    def slow_ok(*args, **kwargs):
        calls.append(1)
        time.sleep(0.1)  # a real connect takes a few ms; widen the overlap window
        return _Conn()

    monkeypatch.setattr(dbmod.psycopg, "connect", slow_ok)
    d = _db(timeout=1.0)
    for _ in range(5):
        assert [ok for ok, _ in _concurrent_pings(d)] == [True, True]
    assert len(calls) <= 10  # shared: usually one probe per pair


def test_concurrent_ready_on_frozen_db_all_false_and_bounded(monkeypatch):
    release = threading.Event()
    calls = []

    def frozen(*args, **kwargs):
        calls.append(1)
        release.wait(5)
        raise OSError("too late")

    monkeypatch.setattr(dbmod.psycopg, "connect", frozen)
    d = _db(timeout=0.3)
    results = _concurrent_pings(d, n=3)
    assert [ok for ok, _ in results] == [False, False, False]
    assert max(t for _, t in results) < 1.0
    assert len(calls) == 1  # the three callers shared one probe
    release.set()


def test_stuck_probe_is_replaced_after_timeout(monkeypatch):
    first = threading.Event()
    state = {"n": 0}

    def connect(*args, **kwargs):
        state["n"] += 1
        if state["n"] == 1:
            first.wait(5)  # lost in a black hole
            raise OSError("late")
        return _Conn()     # DB is back

    monkeypatch.setattr(dbmod.psycopg, "connect", connect)
    d = _db(timeout=0.2)
    assert d.ping() is False
    time.sleep(0.25)       # the stuck probe is now older than timeout_s
    assert d.ping() is True
    first.set()


def test_published_number_schema_matches_contract_shape():
    schema = _Body.model_json_schema()["properties"]["tank_l"]
    assert {k: schema[k] for k in ("type", "exclusiveMinimum", "maximum")} == \
        {"type": "number", "exclusiveMinimum": 0, "maximum": 500}
    assert "anyOf" not in schema and "gt" not in schema and "le" not in schema


def test_ready_documents_503():
    responses = make_client().app.openapi()["paths"]["/ready"]["get"]["responses"]
    assert sorted(responses) == ["200", "503"]


# --- pool reconnection after an outage (B2 smoke F6) --------------------------------------
def test_pool_reconnect_retry_is_bounded_to_about_one_second():
    import frp_platform.db  # noqa: F401 - importing the module applies the policy
    from psycopg_pool.base import AttemptWithBackoff

    attempt = AttemptWithBackoff(timeout=300)
    delays = []
    now = 1000.0
    for _ in range(10):  # ten failed reconnects in a row: 1, 2, 4 ... 512 s without the fix
        attempt.update_delay(now)
        delays.append(attempt.delay)
        now += attempt.delay
    assert max(delays) <= 1.0 * (1 + AttemptWithBackoff.DELAY_JITTER), delays


# --- published response schemas = contract (Codex review of b167c08, D4) -----------------
def _common():
    contract = Path("/contracts/openapi/common.v1.json")
    if not contract.exists():
        pytest.skip("contracts are mounted by make unit")
    return json.loads(contract.read_text())["components"]


def test_problem_schema_is_the_contract_problem():
    from frp_platform.errors import PROBLEM_SCHEMA
    assert PROBLEM_SCHEMA == _common()["schemas"]["Problem"]


def test_problem_codes_per_status_are_the_contract_ones():
    from frp_platform.errors import PROBLEM_CODES_BY_STATUS
    want = {}
    for resp in _common()["responses"].values():
        schema = resp.get("content", {}).get("application/problem+json", {}).get("schema")
        if schema:
            extra = schema["allOf"][1]["properties"]
            want[extra["status"]["const"]] = extra["code"]["enum"]
    assert PROBLEM_CODES_BY_STATUS == want
    app = make_client().app

    @app.get("/v1/doc2", responses=problem_responses(404, 503))
    def doc2():
        return {}

    app.openapi_schema = None
    schema = app.openapi()["paths"]["/v1/doc2"]["get"]["responses"]["404"]["content"][
        "application/problem+json"]["schema"]
    assert schema["allOf"][1]["properties"]["code"]["enum"] == want[404]


def test_health_and_ready_schemas_are_the_contract_ones():
    common = _common()["schemas"]
    paths = make_client().app.openapi()["paths"]
    health = paths["/health"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    assert {k: v for k, v in health.items() if k != "description"} == \
        {k: v for k, v in common["Health"].items() if k != "description"}
    for code, status in (("200", "ready"), ("503", "not_ready")):
        ready = paths["/ready"]["get"]["responses"][code]["content"]["application/json"]["schema"]
        base, extra = ready["allOf"]
        assert {k: v for k, v in base.items() if k != "description"} == \
            {k: v for k, v in common["Ready"].items() if k not in ("description",)} | \
            {"properties": {**common["Ready"]["properties"],
                            "checks": {k: v for k, v in common["Ready"]["properties"]["checks"].items()
                                       if k != "description"}}}
        assert extra == {"properties": {"status": {"const": status}}}


# --- outbox relay (B7 #8): ids in the outage log (Codex D1); no publish inside a DB transaction (D5)
class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


class _OutboxConn:
    """Unpublished outbox rows; answers the relay's claim and records every other statement."""

    def __init__(self, rows):
        self.rows, self.statements = rows, []

    def execute(self, sql, params=()):
        self.statements.append((" ".join(sql.split()), params))
        head = " ".join(sql.split())
        if head.startswith("SELECT") or head.startswith("UPDATE outbox SET claimed_until = now()"):
            rows, self.rows = self.rows, []
            return _Rows(rows)
        return _Rows([])


class _OutboxDb:
    """db.run(fn): fn runs inside one transaction; `in_tx` is True only while it runs."""

    def __init__(self, conn):
        self.conn, self.in_tx, self.calls = conn, False, 0

    def run(self, fn, timeout_s=None):
        self.calls += 1
        self.in_tx = True
        try:
            return fn(self.conn)
        finally:
            self.in_tx = False


class _RecordingPublisher:
    def __init__(self, db, fail=False):
        self.db, self.fail, self.seen = db, fail, []

    def publish(self, key, body, *, message_id, event_type):
        import threading
        self.seen.append((message_id, self.db.in_tx, threading.current_thread().name))
        if self.fail:
            from frp_platform.bus import BrokerDown
            raise BrokerDown("AMQPHeartbeatTimeout")

    def close(self):
        pass

    def pump(self, seconds):
        pass


ROW_A = ("6f1c2a9e-3b4d-4e5f-8a7b-9c0d1e2f3a4b", "StopMissed.v1", "trip.stop_missed.v1",
         "3b1f9c2e-8d47-4a6b-b0e1-5c2d7f9a6e13", 2, "0c6e5d2a-4b7f-4e1a-9c3d-2f8b6a1e7d05", "{}",
         "2026-12-18T10:00:00+00:00")
ROW_B = ("7a2d3b0f-4c5e-4f60-9b8c-0d1e2f3a4b5c", "StopMissed.v1", "trip.stop_missed.v1",
         "3b1f9c2e-8d47-4a6b-b0e1-5c2d7f9a6e13", 3, "1d7f6e3b-5c80-4f2b-8d4e-3a9c7b2f8e16", "{}",
         "2026-12-18T10:00:01+00:00")


def _relay(rows, fail=False):
    from frp_platform.bus import OutboxRelay
    conn = _OutboxConn(list(rows))
    db = _OutboxDb(conn)
    relay = OutboxRelay(db, "amqp://unused")
    relay.publisher = _RecordingPublisher(db, fail)
    return relay, db, conn


def _capture(fn):
    seen = []
    handler = logging.Handler()
    handler.emit = lambda record: seen.append(json.loads(JsonFormatter().format(record)))
    bus_log = logging.getLogger("frp.bus")
    bus_log.addHandler(handler)
    try:
        fn()
    finally:
        bus_log.removeHandler(handler)
    return seen


def test_event_not_published_keeps_trip_id_route_version_and_request_id():
    """The broker is down: the outage line must still link the event to the trip and to the
    driver's request, like event_published does (a relay thread has no request context)."""
    from frp_platform.bus import BrokerDown
    relay, _, conn = _relay([ROW_A], fail=True)

    def once():
        with pytest.raises(BrokerDown):
            relay.once()
    lines = [line for line in _capture(once) if line["message"] == "event_not_published"]
    assert len(lines) == 1, lines
    line = lines[0]
    assert line["event_id"] == ROW_A[0] and line["error_type"] == "BrokerDown"
    assert line["trip_id"] == ROW_A[3]
    assert line["route_version"] == 2
    assert line["request_id"] == ROW_A[5]
    assert any("last_error" in sql for sql, _ in conn.statements)  # the row stays unpublished


def test_relay_publishes_outside_any_db_transaction_from_its_own_thread():
    """Codex D5: the relay published INSIDE db.run, in a DB pool thread. A frozen broker held the
    transaction open (idle in transaction), db.run gave up after 10 s with a false
    database_unavailable, and the relay thread closed the Publisher while the pool thread was
    still publishing on it. Now: claim (short tx) → publish (no tx, relay thread) → mark (short tx)."""
    import threading
    relay, db, conn = _relay([ROW_A, ROW_B])
    assert relay.once() == 2
    me = threading.current_thread().name
    assert [(mid, in_tx) for mid, in_tx, _ in relay.publisher.seen] == [(ROW_A[0], False), (ROW_B[0], False)]
    assert {name for _, _, name in relay.publisher.seen} == {me}
    assert db.calls == 2  # claim, then mark
    claim, mark = conn.statements[0][0], conn.statements[-1][0]
    assert claim.startswith("UPDATE outbox SET claimed_until = now()") and "FOR UPDATE SKIP LOCKED" in claim
    assert "published_at IS NULL" in claim and "claimed_until < now()" in claim
    assert mark.startswith("UPDATE outbox SET published_at = now()") and "claimed_until = NULL" in mark
    assert "published_at IS NULL" in mark  # conditional: a row published by someone else stays as is
    claim_id = conn.statements[0][1][1]
    assert "claim_id = %s" in claim and "claim_id = %s" in mark and conn.statements[-1][1][-1] == claim_id


def test_relay_failure_releases_the_claim_and_keeps_the_row():
    from frp_platform.bus import BrokerDown
    relay, db, conn = _relay([ROW_A, ROW_B], fail=True)
    with pytest.raises(BrokerDown):
        relay.once()
    assert [in_tx for _, in_tx, _ in relay.publisher.seen] == [False]  # stops at the first failure
    failed = [sql for sql, params in conn.statements if "last_error = %s" in sql]
    assert failed and "claimed_until = NULL" in failed[0]
    released = [params for sql, params in conn.statements if sql.startswith("UPDATE outbox SET claimed_until = NULL")]
    assert released and ROW_B[0] in released[0][0]  # the unsent rest is released for the next round


# --- problem titles of dependency failures (B7 #8, found by make faults) ----------------------
@pytest.mark.parametrize("status, code, ptype, title", [
    (504, "routing_timeout", "/v1/problems/dependency-timeout", "Сервис маршрутов не ответил вовремя"),
    (504, "vehicle_timeout", "/v1/problems/dependency-timeout", "Сервис автомобилей не ответил вовремя"),
    (504, "partial_dependency_timeout", "/v1/problems/dependency-timeout", "Часть проверок не завершилась вовремя"),
    (502, "routing_error", "/v1/problems/dependency-error", "Сервис маршрутов ответил ошибкой"),
    (502, "partial_dependency_failure", "/v1/problems/dependency-error", "Часть проверок завершилась ошибкой"),
    (409, "version_conflict", "/v1/problems/conflict", "Конфликт состояния"),
])
def test_dependency_and_conflict_problems_are_not_internal_errors(status, code, ptype, title):
    """contracts/README.md section 4 and the OpenAPI example plans-post-routing-timeout-504:
    /v1/problems/internal ("Внутренняя ошибка") is only 500 internal_error. A routing timeout
    shown to the driver as an internal error hides that a dependency is down."""
    from frp_platform.errors import problem_response
    body = json.loads(problem_response(status, code, "detail", "/v1/plans").body)
    assert (body["type"], body["title"], body["status"], body["code"]) == (ptype, title, status, code)


def test_contract_example_504_matches_the_platform_problem():
    from frp_platform.errors import problem_response
    example = json.load(open("/contracts/examples/plans-post-routing-timeout-504.json", encoding="utf-8"))
    want = example["response"]["body"]
    body = json.loads(problem_response(504, want["code"], want["detail"], want["instance"]).body)
    assert {k: body[k] for k in ("type", "title", "status", "detail", "instance", "code")} == \
        {k: want[k] for k in ("type", "title", "status", "detail", "instance", "code")}


def test_relay_any_publish_error_is_recorded_and_releases_the_claim():
    """make faults F3c on the first D5 fix: connecting to a frozen broker raised pika's
    AMQPConnectorStackTimeout, which is not an AMQPError; it escaped the relay round, the mark
    step never ran and the claimed rows waited for the 60 s lease with publish_attempts = 0."""
    from frp_platform.bus import BrokerDown

    class StackTimeout(Exception):  # stands for pika's AMQPConnectorStackTimeout
        pass

    relay, db, conn = _relay([ROW_A, ROW_B])

    def boom(*a, **kw):
        raise StackTimeout("connection stack timeout")
    relay.publisher.publish = boom
    with pytest.raises(BrokerDown):
        relay.once()
    failed = [(sql, params) for sql, params in conn.statements if "last_error = %s" in sql]
    assert failed and failed[0][1][0] == "StackTimeout" and "claimed_until = NULL" in failed[0][0]
    released = [params for sql, params in conn.statements if sql.startswith("UPDATE outbox SET claimed_until = NULL")]
    assert released and ROW_B[0] in released[0][0]
