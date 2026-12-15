"""Issue #3: catalog outage, partial delivery, timeouts, crashes, bad sources.

Rule checked everywhere: the job never says "succeeded" before the catalog accepted every
batch of the attempt, and a repeated delivery never creates a duplicate. Every test starts
from a successful baseline import, so it does not depend on the order of the test files.
"""
from __future__ import annotations

import time

import pytest

from conftest import (BATCH_SIZE, IMPORT_DIR, REGION, Proxy, Service, Source, catalog_count,
                      import_env, import_rows, run_import, start_import, wait_job)

SAMPLE_KEYS = 9


@pytest.fixture
def baseline(importer, tokens):
    job = run_import(importer, tokens["admin"])
    assert job["status"] == "succeeded", job
    assert catalog_count() == SAMPLE_KEYS
    return job


def change_hours(stubs, hours: str) -> None:
    stubs["source"].publish(stubs["source"].sample.replace("Mo-Su 06:00-22:00", hours))


def way_hours(catalog, tokens) -> str:
    return catalog.request("GET", "/v1/stations/st-way-42", token=tokens["driver"]).json["opening_hours"]


def test_catalog_down_gives_delivery_failed_then_retry_delivers(importer, catalog, tokens,
                                                              stubs, baseline):
    old = way_hours(catalog, tokens)
    change_hours(stubs, "Mo-Su 05:00-23:00")
    Proxy.mode = "down"
    resp = start_import(importer, tokens["admin"])
    assert resp.status == 202 and resp.json["status"] == "queued"
    history: list[str] = []
    job = wait_job(importer, tokens["admin"], resp.json["import_id"], history=history,
                   until=lambda j: j["status"] == "delivery_failed" and j["delivery_attempts"] >= 3)
    # Parsed and stored, but not delivered: no false success, catalog unchanged.
    assert "succeeded" not in history
    assert job["last_error"]["code"] == "catalog_error"
    assert job["stats"]["updated"] == 1 and job["stats"]["delivered"] == 0
    assert job["finished_at"] is not None
    assert (catalog_count(), way_hours(catalog, tokens)) == (SAMPLE_KEYS, old)
    (row,) = import_rows("SELECT stage, next_attempt_at IS NOT NULL FROM import_jobs"
                         " WHERE import_id = %s", (job["import_id"],))
    assert row == ("deliver", True)
    # /ready of the import depends only on import_db.
    assert importer.request("GET", "/ready").status == 200

    Proxy.mode = "pass"
    job = wait_job(importer, tokens["admin"], job["import_id"], history=history,
                   until={"succeeded"})
    assert job["delivery_attempts"] >= 4 and job["last_error"] is None
    assert job["stats"]["delivered"] == SAMPLE_KEYS
    assert (catalog_count(), way_hours(catalog, tokens)) == (SAMPLE_KEYS, "Mo-Su 05:00-23:00")
    assert history[0] in ("queued", "running") and history[-1] == "succeeded"
    assert history.count("succeeded") == 1


def test_partial_delivery_then_retry_has_no_duplicates(importer, catalog, tokens, stubs, baseline):
    change_hours(stubs, "Mo-Su 04:00-23:30")
    Proxy.mode, Proxy.fail_after = "fail_after", 1   # first batch passes, then the catalog dies
    resp = start_import(importer, tokens["admin"])
    job = wait_job(importer, tokens["admin"], resp.json["import_id"], until={"delivery_failed"})
    assert job["stats"]["delivered"] == BATCH_SIZE          # one batch of 4 was accepted
    assert catalog_count() == SAMPLE_KEYS
    Proxy.mode = "pass"
    job = wait_job(importer, tokens["admin"], job["import_id"], until={"succeeded"})
    # The retry sent all 9 again; the first 4 were "unchanged" in the catalog.
    assert job["stats"]["delivered"] == SAMPLE_KEYS
    assert catalog_count() == SAMPLE_KEYS
    assert catalog_count("WHERE osm_id = 42") == 2
    assert way_hours(catalog, tokens) == "Mo-Su 04:00-23:30"


def test_catalog_timeout_is_reported_and_retried(importer, catalog, tokens, stubs, baseline):
    Proxy.mode, Proxy.slow_s = "slow", 2.5   # import waits 1 s
    resp = start_import(importer, tokens["admin"])
    job = wait_job(importer, tokens["admin"], resp.json["import_id"], until={"delivery_failed"})
    assert job["last_error"]["code"] == "catalog_timeout"
    assert "1 с" in job["last_error"]["message"]
    Proxy.mode = "pass"
    job = wait_job(importer, tokens["admin"], job["import_id"], until={"succeeded"})
    assert catalog_count() == SAMPLE_KEYS


def test_catalog_rejection_is_not_retried(importer, tokens, stubs, baseline):
    Proxy.mode = "reject"
    resp = start_import(importer, tokens["admin"])
    job = wait_job(importer, tokens["admin"], resp.json["import_id"], until={"delivery_failed"})
    assert job["last_error"]["code"] == "catalog_rejected"
    time.sleep(2.5)   # several retry periods
    again = importer.request("GET", f"/v1/imports/{job['import_id']}", token=tokens["admin"]).json
    assert (again["status"], again["delivery_attempts"]) == ("delivery_failed", 1)
    (row,) = import_rows("SELECT next_attempt_at FROM import_jobs WHERE import_id = %s",
                         (job["import_id"],))
    assert row == (None,)
    # A new import of the region supersedes it and delivers.
    Proxy.mode = "pass"
    new = run_import(importer, tokens["admin"])
    assert new["status"] == "succeeded"
    old = importer.request("GET", f"/v1/imports/{job['import_id']}", token=tokens["admin"]).json
    assert (old["status"], old["last_error"]["code"]) == ("delivery_failed", "superseded")


def test_retries_stop_after_the_limit_and_status_stays_failed(importer, stubs, tokens, baseline):
    importer.stop()
    limited = Service("import", IMPORT_DIR, import_env(stubs, IMPORT_MAX_DELIVERY_ATTEMPTS="2")).start()
    try:
        Proxy.mode = "down"
        resp = start_import(limited, tokens["admin"])
        job = wait_job(limited, tokens["admin"], resp.json["import_id"],
                       until=lambda j: j["delivery_attempts"] == 2 and j["status"] == "delivery_failed")
        time.sleep(2)
        job = limited.request("GET", f"/v1/imports/{job['import_id']}", token=tokens["admin"]).json
        assert (job["status"], job["delivery_attempts"]) == ("delivery_failed", 2)
        assert "Повторы остановлены после 2 попыток" in job["last_error"]["message"]
    finally:
        limited.stop()
        Proxy.mode = "pass"
        importer.start()


def test_worker_killed_mid_delivery_is_recovered_by_lease(importer, catalog, tokens, stubs, baseline):
    change_hours(stubs, "Mo-Su 06:30-21:30")
    Proxy.mode, Proxy.slow_s = "slow", 0.8   # under the 1 s timeout: slow but successful
    resp = start_import(importer, tokens["admin"])
    wait_job(importer, tokens["admin"], resp.json["import_id"],
             until=lambda j: j["status"] == "running" and j["stats"]["delivered"] >= BATCH_SIZE)
    importer.stop(kill=True)                  # SIGKILL: no clean shutdown
    (status,) = import_rows("SELECT status FROM import_jobs WHERE import_id = %s",
                            (resp.json["import_id"],))[0]
    assert status == "running"                # not marked as success by anybody
    Proxy.mode = "pass"
    importer.start()
    job = wait_job(importer, tokens["admin"], resp.json["import_id"], until={"succeeded"}, timeout=20)
    assert job["stats"]["delivered"] == SAMPLE_KEYS
    assert catalog_count() == SAMPLE_KEYS and way_hours(catalog, tokens) == "Mo-Su 06:30-21:30"


def test_second_import_of_an_active_region_is_409(importer, tokens, baseline, contract):
    Source.delay_s = 1.5
    first = start_import(importer, tokens["admin"])
    second = start_import(importer, tokens["admin"])
    assert first.status == 202
    assert (second.status, second.code) == (409, "import_in_progress")
    assert not list(contract("/v1/imports", "POST", 409).iter_errors(second.json))
    other = start_import(importer, tokens["admin"], region="test-other")  # another region is fine
    assert other.status == 202
    Source.delay_s = 0
    assert wait_job(importer, tokens["admin"], first.json["import_id"])["status"] == "succeeded"
    # test-other has no file on the stub: failed, not hanging, not "succeeded".
    assert wait_job(importer, tokens["admin"], other.json["import_id"])["status"] == "failed"


@pytest.mark.parametrize("case, code", [
    ("redirect_outside", "source_not_allowed"),
    ("corrupt", "source_invalid"),
    ("missing", "download_failed"),
])
def test_bad_source_fails_without_touching_the_catalog(importer, tokens, stubs, baseline, case, code):
    path = f"/{REGION}/{REGION}-latest.osm.pbf"
    saved = dict(Source.redirects)
    if case == "redirect_outside":
        Source.redirects[path] = "http://127.0.0.2:9/elsewhere.osm.pbf"
    elif case == "corrupt":
        Source.files[f"/{REGION}/{REGION}-261201.osm.pbf"] = b"this is not a pbf file" * 100
    else:
        Source.redirects[path] = f"/{REGION}/{REGION}-000000.osm.pbf"
    try:
        stamps = catalog_count()
        job = run_import(importer, tokens["admin"])
        assert (job["status"], job["last_error"]["code"]) == ("failed", code)
        assert job["dataset"] is None and job["source_checksum"] is None
        assert job["delivery_attempts"] == 0
        assert catalog_count() == stamps == SAMPLE_KEYS
        for leak in ("127.0.0", "http://", "Traceback"):
            assert leak not in job["last_error"]["message"]
    finally:
        Source.redirects.clear()
        Source.redirects.update(saved)
