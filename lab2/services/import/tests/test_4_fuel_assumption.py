"""Regression (Codex review of 0b919d2): the brand assumption never overrides the source.

A known chain without any fuel:*=yes gets diesel + petrol, minus the grades the source
denies: fuel:diesel=no → no diesel, fuel:octane_95=no → no petrol. Checked the way the
driver meets it: through the catalog filter fuel_type=diesel after a real import.
Own region (test-neg) and own coordinates; the stations are deleted again at the end, so the
counts of the other test files stay as they are.
"""
from __future__ import annotations

import sys
from pathlib import Path

from conftest import catalog_count, run_import

REGION_NEG = "test-neg"
BBOX = "27.67,47.185,27.70,47.195"
NODES = {
    # id: (tags, expected catalog fuel_types or None if rejected)
    60: ({"brand": "LukOil", "fuel:diesel": "no"}, ["petrol"]),
    61: ({"brand": "LukOil"}, ["diesel", "petrol"]),                         # control
    62: ({"brand": "Petrom", "fuel:octane_95": "no"}, ["diesel"]),
    63: ({"brand": "MOL", "fuel:diesel": "no", "fuel:octane_95": "no"}, None),
    64: ({"brand": "OMV", "fuel:HGV_diesel": "no"}, ["diesel", "petrol"]),  # truck pump only
}


def osm(nodes: dict) -> str:
    body = []
    for i, (tags, _) in nodes.items():
        tag_xml = "".join(f'<tag k="{k}" v="{v}"/>' for k, v in {"amenity": "fuel", **tags}.items())
        body.append(f'<node id="{i}" version="1" lat="47.19" lon="{27.67 + (i - 59) * 0.005:.3f}">'
                    f"{tag_xml}</node>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!-- TEST DATA (#3 regression) -->\n'
            '<osm version="0.6" generator="frp-test-fixture (TEST DATA)">' + "".join(body) + "</osm>")


def test_normalize_keeps_explicit_no():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app.osm import normalize

    for osm_id, (tags, want) in NODES.items():
        station, note = normalize("node", osm_id, {"amenity": "fuel", **tags}, (47.19, 27.68),
                                  "Europe/Bucharest")
        got = station["fuel_types"] if station else None
        assert got == want, osm_id
        assert note == ("fuel_inferred" if want else "no_fuel_types"), osm_id


def test_denied_diesel_is_not_found_by_the_catalog_diesel_filter(importer, catalog, tokens, stubs):
    before = catalog_count()
    stubs["source"].publish(osm(NODES), region=REGION_NEG)
    job = run_import(importer, tokens["admin"], region=REGION_NEG)
    assert job["status"] == "succeeded", job
    assert (job["stats"]["fuel_inferred"], job["stats"]["invalid"], job["stats"]["created"]) == (4, 1, 4)
    assert catalog_count() == before + 4

    def ids(fuel: str) -> list[str]:
        resp = catalog.request("GET", f"/v1/stations?bbox={BBOX}&fuel_type={fuel}&limit=500",
                               token=tokens["driver"])
        assert resp.status == 200, resp.text
        return sorted(s["station_id"] for s in resp.json["stations"])

    assert ids("diesel") == ["st-node-61", "st-node-62", "st-node-64"]   # not 60, not 63
    assert ids("petrol") == ["st-node-60", "st-node-61", "st-node-64"]   # not 62, not 63
    assert catalog.request("GET", "/v1/stations/st-node-63", token=tokens["driver"]).status == 404

    # Clean up through the import itself: an extract without stations deletes them.
    stubs["source"].publish(osm({}), region=REGION_NEG)
    job = run_import(importer, tokens["admin"], region=REGION_NEG)
    assert (job["status"], job["stats"]["deleted"], catalog_count()) == ("succeeded", 4, before)
