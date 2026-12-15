"""Table of expected answers (lab2/tests/data/catalog-cases.json) on the live catalog.

Every answer is also validated against the contract schema of that status
(lab2/contracts/openapi/catalog.v1.json + common.v1.json).
"""
from __future__ import annotations

import json
import urllib.parse

import pytest

from conftest import DATA_DIR

CASES = json.loads((DATA_DIR / "catalog-cases.json").read_text())["cases"]


def _path(case: dict) -> str:
    query = case.get("query")
    return case["path"] + ("?" + urllib.parse.urlencode(query) if query else "")


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_case(case, catalog, tokens, contract):
    resp = catalog.request(case["method"], _path(case), token=tokens[case["auth"]],
                           body=case.get("body"))
    expect = case["expect"]
    assert resp.status == expect["status"], f"{case['id']} {case['title']}: {resp.text}"
    template = ("/v1/stations/{station_id}" if case["path"].startswith("/v1/stations/")
                else case["path"])
    errors = list(contract(template, case["method"], resp.status).iter_errors(resp.json))
    assert not errors, f"{case['id']}: answer does not match the contract: {errors[0].message}"
    if "code" in expect:
        assert resp.code == expect["code"]
        assert resp.json["request_id"] == resp.headers["X-Request-ID"]
    if "station_ids" in expect:
        got = [s["station_id"] for s in resp.json["stations"]]
        assert got == expect["station_ids"], case["title"]
        for excluded in expect.get("excluded", []):
            assert excluded not in got
    if "truncated" in expect:
        assert resp.json["truncated"] is expect["truncated"]
    for field, values in expect.get("approx", {}).items():
        by_id = {s["station_id"]: s for s in resp.json["stations"]}
        for sid, (value, tolerance) in values.items():
            assert abs(by_id[sid][field] - value) <= tolerance, (sid, field, by_id[sid][field])
    for key in ("station_id", "osm_type", "osm_id", "name"):
        if key in expect:
            assert resp.json[key] == expect[key]


def test_distance_only_in_radius_mode(catalog, tokens):
    """Contract: distance_m is filled only for the radius search, not for bbox."""
    bbox = catalog.request("GET", "/v1/stations?bbox=27.58,47.15,27.62,47.168", token=tokens["user"])
    radius = catalog.request("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000",
                             token=tokens["user"])
    assert all("distance_m" not in s for s in bbox.json["stations"])
    assert all("distance_m" in s for s in radius.json["stations"])


def test_radius_boundary_is_inclusive(catalog, tokens):
    """A station exactly at radius_m (its own distance_m) is inside; 1 m less excludes it."""
    first = catalog.request("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=2000",
                            token=tokens["user"]).json["stations"]
    far = next(s for s in first if s["station_id"] == "st-node-42")
    at = catalog.request("GET", f"/v1/stations?lat=47.1585&lon=27.6014&radius_m={far['distance_m']!r}",
                         token=tokens["user"]).json["stations"]
    below = catalog.request("GET", "/v1/stations?lat=47.1585&lon=27.6014"
                            f"&radius_m={far['distance_m'] - 1!r}", token=tokens["user"]).json["stations"]
    assert "st-node-42" in [s["station_id"] for s in at]
    assert "st-node-42" not in [s["station_id"] for s in below]


def test_corridor_order_is_along_route_not_by_distance(catalog, tokens):
    """2003 is closer to the line (≈100 m) than 2001 (≈500 m) but comes later on the route."""
    body = {"geometry": {"type": "LineString", "coordinates": [[27.70, 47.00], [27.70, 46.70]]},
            "buffer_m": 1000}
    stations = catalog.request("POST", "/internal/v1/stations/corridor", token=tokens["planner"],
                               body=body).json["stations"]
    assert [s["station_id"] for s in stations] == ["st-node-2001", "st-node-2003"]
    assert stations[0]["distance_from_line_m"] > stations[1]["distance_from_line_m"]
    assert stations[0]["offset_along_route_m"] < stations[1]["offset_along_route_m"]


def test_corridor_reversed_route_reverses_offsets(catalog, tokens):
    """Offsets are measured from the first point of the line (the driver's start)."""
    body = {"geometry": {"type": "LineString", "coordinates": [[27.70, 46.70], [27.70, 47.00]]},
            "buffer_m": 1000}
    stations = catalog.request("POST", "/internal/v1/stations/corridor", token=tokens["planner"],
                               body=body).json["stations"]
    assert [s["station_id"] for s in stations] == ["st-node-2003", "st-node-2001"]
    assert abs(stations[0]["offset_along_route_m"] - (33358 - 25019)) < 100


def test_corridor_limit_keeps_the_first_along_route(catalog, tokens):
    body = {"geometry": {"type": "LineString", "coordinates": [[27.70, 47.00], [27.70, 46.70]]},
            "buffer_m": 2100, "limit": 1}
    stations = catalog.request("POST", "/internal/v1/stations/corridor", token=tokens["planner"],
                               body=body).json["stations"]
    assert [s["station_id"] for s in stations] == ["st-node-2001"]


def test_corridor_boundary_is_inclusive(catalog, tokens):
    """A station exactly at buffer_m from the line (its distance_from_line_m) is inside."""
    line = {"type": "LineString", "coordinates": [[27.70, 47.00], [27.70, 46.70]]}

    def ids(buffer_m):
        return [s["station_id"] for s in catalog.request(
            "POST", "/internal/v1/stations/corridor", token=tokens["planner"],
            body={"geometry": line, "buffer_m": buffer_m}).json["stations"]]

    near = catalog.request("POST", "/internal/v1/stations/corridor", token=tokens["planner"],
                           body={"geometry": line, "buffer_m": 1000}).json["stations"][0]
    assert near["station_id"] == "st-node-2001"
    assert "st-node-2001" in ids(near["distance_from_line_m"])
    assert "st-node-2001" not in ids(near["distance_from_line_m"] - 1)
