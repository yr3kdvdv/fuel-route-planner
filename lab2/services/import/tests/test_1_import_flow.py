"""Issue #3, part 2: repeatable import of one regional extract into the catalog.

The tests run in file order and share one catalog: each one measures the real number of
stations in catalog_db before and after its import run (SELECT count(*) in the catalog's
own database, plus answers of the catalog API), never only the import's statistics.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import osmium

from conftest import (DATA_SEQ, DATA_TS, DATED, REGION, catalog_count, catalog_rows,
                      import_rows, osm_to_pbf, run_import, sha256)

SAMPLE_KEYS = 9   # stations of import-sample.osm accepted by normalisation


def station_view(body: dict) -> dict:
    """Catalog Station → the fields the import delivers (catalog adds station_id)."""
    return {k: body[k] for k in ("osm_type", "osm_id", "name", "brand", "location",
                                 "fuel_types", "opening_hours", "timezone")}


def test_normalisation_of_the_sample_matches_the_written_expectation(stubs, expected):
    """The checkable example: rules written down by hand in import-expected.json."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.osm import read_extract

    path = Path(tempfile.mkstemp(suffix=".osm.pbf")[1])
    path.write_bytes(osm_to_pbf(stubs["source"].sample))
    extract = read_extract(str(path), "Europe/Bucharest")
    assert extract.stations == expected["stations"]
    assert (extract.seen, extract.invalid, extract.fuel_inferred) == (
        expected["seen"], expected["invalid"], expected["fuel_inferred"])
    assert extract.data_timestamp.isoformat() == "2026-12-01T00:00:00+00:00"
    assert extract.sequence == DATA_SEQ


def test_first_import_fills_the_catalog_and_records_the_origin(importer, catalog, tokens,
                                                              stubs, expected, contract):
    before = catalog_count()
    job = run_import(importer, tokens["admin"])
    after = catalog_count()
    assert not list(contract("/v1/imports/{import_id}", "GET", 200).iter_errors(job))
    assert job["status"] == "succeeded", job
    assert job["stats"] == {"seen": 11, "created": SAMPLE_KEYS, "updated": 0, "unchanged": 0,
                            "invalid": 2, "fuel_inferred": 1, "deleted": 0,
                            "delivered": SAMPLE_KEYS}
    assert (before, after) == (0, SAMPLE_KEYS)
    assert job["delivery_attempts"] == 1 and job["last_error"] is None
    assert job["finished_at"] is not None

    data = stubs["source"].current()
    assert job["source_checksum"] == sha256(data)
    assert job["dataset"] == {
        "source": "geofabrik",
        "source_url": f"{stubs['source'].base}{REGION}/{DATED}",   # after the 307
        "version": f"seq {DATA_SEQ}",
        "data_timestamp": DATA_TS,
        "license": "ODbL-1.0",
        "attribution": "© OpenStreetMap contributors",
        "size_bytes": len(data),
        "test_data": True,
    }

    # What the catalog now serves is exactly the expected normalisation.
    for want in expected["stations"]:
        sid = f"st-{want['osm_type']}-{want['osm_id']}"
        resp = catalog.request("GET", f"/v1/stations/{sid}", token=tokens["driver"])
        assert resp.status == 200, (sid, resp.text)
        assert station_view(resp.json) == want

    # Region, source, date, version, license, attribution, checksum and status are kept in
    # import_db (not only in the response).
    (row,) = import_rows("SELECT region, source, status, data_timestamp, data_version, license,"
                         " attribution, source_checksum, test_data FROM import_jobs"
                         " WHERE import_id = %s", (job["import_id"],))
    assert row[0:3] == (REGION, "geofabrik", "succeeded")
    assert row[3].isoformat() == "2026-12-01T00:00:00+00:00"
    assert row[4:] == (f"seq {DATA_SEQ}", "ODbL-1.0", "© OpenStreetMap contributors",
                       sha256(data), True)


def test_second_run_of_the_same_extract_changes_nothing(importer, tokens):
    before = catalog_count()
    stamps = dict(catalog_rows("SELECT station_id, updated_at FROM stations"))
    job = run_import(importer, tokens["admin"])
    after = catalog_count()
    assert job["status"] == "succeeded", job
    assert (before, after) == (SAMPLE_KEYS, SAMPLE_KEYS)
    assert job["stats"]["created"] == 0 and job["stats"]["updated"] == 0
    assert job["stats"]["unchanged"] == SAMPLE_KEYS and job["stats"]["deleted"] == 0
    # Whole region delivered again, the catalog left every row untouched.
    assert job["stats"]["delivered"] == SAMPLE_KEYS
    assert dict(catalog_rows("SELECT station_id, updated_at FROM stations")) == stamps
    first = import_rows("SELECT source_checksum FROM import_jobs ORDER BY created_at")[0][0]
    assert job["source_checksum"] == first


def test_changed_field_updates_the_station_without_a_duplicate(importer, catalog, tokens, stubs):
    new_hours = "Mo-Su 07:00-21:00"
    stubs["source"].publish(stubs["source"].sample.replace(
        "Mo-Fr 06:00-22:00; Sa-Su 08:00-20:00", new_hours))
    before = catalog_count()
    job = run_import(importer, tokens["admin"])
    after = catalog_count()
    assert job["status"] == "succeeded", job
    assert (job["stats"]["created"], job["stats"]["updated"], job["stats"]["unchanged"]) == (0, 1, 8)
    assert (before, after) == (SAMPLE_KEYS, SAMPLE_KEYS)
    assert catalog_count("WHERE osm_type = 'node' AND osm_id = 43") == 1
    resp = catalog.request("GET", "/v1/stations/st-node-43", token=tokens["driver"])
    assert resp.json["opening_hours"] == new_hours
    # And back: the original value returns as one more update, still one row.
    stubs["source"].publish(stubs["source"].sample)
    job = run_import(importer, tokens["admin"])
    assert (job["stats"]["updated"], catalog_count()) == (1, SAMPLE_KEYS)


def test_node_42_and_way_42_stay_two_stations(catalog, tokens):
    rows = catalog_rows("SELECT station_id, name FROM stations WHERE osm_id = 42 ORDER BY 1")
    assert rows == [("st-node-42", "MOL Copou"), ("st-way-42", "Lukoil Păcurari")]
    node = catalog.request("GET", "/v1/stations/st-node-42", token=tokens["driver"]).json
    way = catalog.request("GET", "/v1/stations/st-way-42", token=tokens["driver"]).json
    assert node["location"] != way["location"]
    assert way["location"] == {"lat": 47.1405, "lon": 27.5805}   # mean of the outline


def test_station_missing_from_the_extract_is_deleted_and_comes_back(importer, catalog, tokens, stubs):
    sample = stubs["source"].sample
    start, end = sample.index('  <node id="50"'), sample.index("</node>", sample.index('<node id="50"')) + 7
    stubs["source"].publish(sample[:start] + sample[end:])
    before = catalog_count()
    job = run_import(importer, tokens["admin"])
    assert job["status"] == "succeeded", job
    assert (job["stats"]["deleted"], job["stats"]["unchanged"]) == (1, 8)
    assert (before, catalog_count()) == (SAMPLE_KEYS, SAMPLE_KEYS - 1)
    assert catalog.request("GET", "/v1/stations/st-node-50", token=tokens["driver"]).status == 404
    # A second run does not send the delete again (confirmed) and nothing changes.
    job = run_import(importer, tokens["admin"])
    assert (job["stats"]["deleted"], job["stats"]["delivered"], catalog_count()) == (0, 8, 8)
    # Back in the extract → created again under the same station_id.
    stubs["source"].publish(sample)
    job = run_import(importer, tokens["admin"])
    assert (job["stats"]["created"], catalog_count()) == (1, SAMPLE_KEYS)
    assert catalog.request("GET", "/v1/stations/st-node-50", token=tokens["driver"]).status == 200


def test_catalog_and_jobs_survive_a_restart_of_both_processes(importer, catalog, tokens):
    jobs = import_rows("SELECT import_id::text, status FROM import_jobs ORDER BY created_at")
    snapshot = catalog_rows("SELECT station_id, name, lat, lon, fuel_types FROM stations ORDER BY 1")
    catalog.restart()
    importer.restart()
    assert catalog_rows("SELECT station_id, name, lat, lon, fuel_types FROM stations ORDER BY 1") == snapshot
    near = catalog.request("GET", "/v1/stations?bbox=27.5,47.1,27.7,47.2&limit=500",
                           token=tokens["driver"])
    assert near.status == 200 and len(near.json["stations"]) == SAMPLE_KEYS
    for import_id, status in jobs:
        body = importer.request("GET", f"/v1/imports/{import_id}", token=tokens["admin"]).json
        assert body["status"] == status
    # And the next run after the restart still finds nothing to change.
    job = run_import(importer, tokens["admin"])
    assert (job["status"], job["stats"]["created"], job["stats"]["updated"], catalog_count()) == (
        "succeeded", 0, 0, SAMPLE_KEYS)


def test_import_never_reads_catalog_tables():
    """Data ownership (ADR 0001): import_db has no catalog tables and no dblink."""
    tables = {r[0] for r in import_rows(
        "SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
    assert tables == {"import_jobs", "stations", "schema_migrations"}
    assert not import_rows("SELECT 1 FROM pg_extension WHERE extname IN ('dblink', 'postgres_fdw')")
    exts = json.dumps(import_rows("SELECT extname FROM pg_extension"))
    assert "postgis" not in exts
