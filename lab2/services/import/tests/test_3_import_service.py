"""Service acceptance (backlog): own launch, env config, OpenAPI, /health, /ready, access,
bad input, missing resource, DB failure, errors without internals, JSON logs with request_id."""
from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid

import pytest

from conftest import (CLIENT_SECRET, IMPORT_DIR, REGION, Service, import_env, import_rows,
                      run_import, start_import)

FIELDS = {"timestamp", "service", "level", "request_id", "message"}


def test_health_and_ready(importer, contract):
    health, ready = importer.request("GET", "/health"), importer.request("GET", "/ready")
    assert (health.status, health.json) == (200, {"status": "ok", "service": "import"})
    assert (ready.status, ready.json) == (200, {"status": "ready", "service": "import",
                                                "checks": {"database": "up"}})
    assert not list(contract("/health", "GET", 200).iter_errors(health.json))
    assert not list(contract("/ready", "GET", 200).iter_errors(ready.json))


def test_openapi_is_served(importer):
    doc = importer.request("GET", "/openapi.json").json
    assert {"/v1/imports", "/v1/imports/{import_id}", "/health", "/ready"} <= set(doc["paths"])


@pytest.mark.parametrize("who, status, code", [
    (None, 401, "token_missing"),
    ("driver", 403, "forbidden_role"),
    ("service", 401, "token_invalid"),        # service token: wrong audience for /v1
    ("expired_admin", 401, "token_expired"),
])
def test_only_admin_may_start_or_read_imports(importer, tokens, contract, who, status, code):
    token = tokens[who] if who else None
    post = start_import(importer, token)
    get = importer.request("GET", f"/v1/imports/{uuid.uuid4()}", token=token)
    for resp, path, method in ((post, "/v1/imports", "POST"), (get, "/v1/imports/{import_id}", "GET")):
        assert (resp.status, resp.code) == (status, code), resp.text
        assert resp.headers["Content-Type"].startswith("application/problem+json")
        assert not list(contract(path, method, status).iter_errors(resp.json))


@pytest.mark.parametrize("body, status, code, field", [
    ({"region": "atlantis", "source": "geofabrik"}, 422, "validation_failed", "region"),
    ({"region": "Romania", "source": "geofabrik"}, 422, "validation_failed", "region"),
    ({"region": REGION, "source": "osm.org"}, 422, "validation_failed", "source"),
    ({"region": REGION}, 422, "validation_failed", "source"),
    ({"region": REGION, "source": "geofabrik", "source_url": "https://evil.example/x.osm.pbf"},
     422, "validation_failed", "source_url"),
    ({"region": REGION, "source": "geofabrik", "source_url": None}, 400, "bad_request", "source_url"),
    ({"region": REGION, "source": "geofabrik", "source_url": ""}, 422, "validation_failed", "source_url"),
    ({"region": REGION, "source": "geofabrik", "extra": 1}, 400, "unknown_field", "extra"),
    ({"region": 5, "source": "geofabrik"}, 400, "bad_request", "region"),
])
def test_bad_input(importer, tokens, contract, body, status, code, field):
    jobs_before = import_rows("SELECT count(*) FROM import_jobs")[0][0]
    resp = importer.request("POST", "/v1/imports", token=tokens["admin"], body=body)
    assert (resp.status, resp.code) == (status, code), resp.text
    assert import_rows("SELECT count(*) FROM import_jobs")[0][0] == jobs_before  # no job created
    assert field in [e["field"] for e in resp.json.get("errors", [])]
    assert not list(contract("/v1/imports", "POST", status).iter_errors(resp.json))


def test_source_url_outside_the_base_is_refused_even_with_the_same_prefix(importer, tokens, stubs):
    base = stubs["source"].base
    jobs_before = import_rows("SELECT count(*) FROM import_jobs")[0][0]
    for url in (base + "../etc/passwd.osm.pbf", base + f"{REGION}/file.txt"):
        resp = start_import(importer, tokens["admin"], source_url=url)
        assert (resp.status, resp.json["errors"][0]["code"]) == (422, "source_not_allowed"), url
    assert import_rows("SELECT count(*) FROM import_jobs")[0][0] == jobs_before


def test_absent_source_url_means_the_default_address(importer, tokens, stubs):
    resp = start_import(importer, tokens["admin"])
    assert resp.status == 202
    (url,) = import_rows("SELECT source_url FROM import_jobs WHERE import_id = %s",
                         (resp.json["import_id"],))[0]
    assert url == f"{stubs['source'].base}{REGION}/{REGION}-latest.osm.pbf"
    from conftest import wait_job
    assert wait_job(importer, tokens["admin"], resp.json["import_id"])["status"] == "succeeded"


def test_malformed_json_is_400(importer, tokens):
    resp = importer.request("POST", "/v1/imports", token=tokens["admin"], raw=b"{not json")
    assert (resp.status, resp.code) == (400, "bad_request")


def test_missing_job_is_404(importer, tokens, contract):
    for job_id in (str(uuid.uuid4()), "not-a-uuid", str(uuid.uuid4()).upper()):
        resp = importer.request("GET", f"/v1/imports/{job_id}", token=tokens["admin"])
        assert (resp.status, resp.code) == (404, "import_not_found"), job_id
        assert not list(contract("/v1/imports/{import_id}", "GET", 404).iter_errors(resp.json))


def test_202_body_matches_the_contract(importer, tokens, contract):
    resp = start_import(importer, tokens["admin"])
    assert resp.status == 202
    assert not list(contract("/v1/imports", "POST", 202).iter_errors(resp.json))
    assert (resp.json["status"], resp.json["dataset"], resp.json["finished_at"]) == ("queued", None, None)
    from conftest import wait_job
    assert wait_job(importer, tokens["admin"], resp.json["import_id"])["status"] == "succeeded"


def test_request_id_goes_from_the_post_to_the_worker_and_the_catalog(importer, catalog, tokens):
    rid = str(uuid.uuid4())
    resp = importer.request("POST", "/v1/imports", token=tokens["admin"],
                            body={"region": REGION, "source": "geofabrik"},
                            headers={"X-Request-ID": rid})
    assert resp.headers["X-Request-ID"] == rid
    from conftest import wait_job
    wait_job(importer, tokens["admin"], resp.json["import_id"])
    time.sleep(0.3)
    mine = [l["message"].split(" ")[0] for l in importer.log_lines() if l.get("request_id") == rid]
    assert {"import_queued", "download_done", "parsed", "batch_delivered", "import_succeeded"} <= set(mine), mine
    assert any(l.get("request_id") == rid and l["message"].startswith("batch_applied")
               for l in catalog.log_lines())


def test_logs_are_json_with_required_fields_and_no_secrets(importer, tokens):
    run_import(importer, tokens["admin"])
    text = importer.log_path.read_text()
    for line in importer.log_lines():
        assert FIELDS <= line.keys(), line
        assert line["service"] == "import"
    assert CLIENT_SECRET not in text
    for token in tokens.values():
        assert token not in text
    assert "Bearer " not in text and "password" not in text.lower()


def test_ready_and_requests_are_503_when_import_db_is_down(stubs, tokens):
    dead = Service("import", IMPORT_DIR, import_env(
        stubs, DATABASE_URL="postgresql://import_svc:x@127.0.0.1:1/import_db"))
    dead.start(wait="/health")
    try:
        ready = dead.request("GET", "/ready")
        assert (ready.status, ready.json["checks"]) == (503, {"database": "down"})
        post = start_import(dead, tokens["admin"])
        assert (post.status, post.code) == (503, "database_unavailable")
        assert post.headers.get("Retry-After") == "5"
        for leak in ("127.0.0.1:1", "psycopg", "Traceback", "postgresql://"):
            assert leak not in post.text
    finally:
        dead.stop()


@pytest.mark.parametrize("missing", ["IMPORT_CLIENT_SECRET", "CATALOG_URL", "IMPORT_REGIONS",
                                     "DATABASE_URL"])
def test_missing_config_stops_the_process_and_names_only_the_variable(stubs, missing):
    env = {**os.environ, **import_env(stubs), "SERVICE_NAME": "import", "JWT_ISSUER": "frp-auth"}
    env.pop(missing)
    proc = subprocess.run([sys.executable, "-c", "import app.main"], cwd=IMPORT_DIR, env=env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode != 0
    assert f"missing required environment variable {missing}" in proc.stderr
    assert CLIENT_SECRET not in proc.stderr + proc.stdout
