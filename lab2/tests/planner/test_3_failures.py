"""B5 (#6) part 3: three different answers, never mixed up (contracts/README.md, section 4).

  1. "no suitable stations"     → 200, status=no_suitable_stations, reason, complete
  2. "some stations unchecked"  → 200 completeness=partial when a candidate exists,
                                  else 504 partial_dependency_timeout / 502 ..._failure
  3. "dependency unavailable"   → 502 <dep>_error or 504 <dep>_timeout, problem+json
  plus 422 no_route (no road between the points) and vehicle's own 422.

Faults are injected by the proxies in front of the real routing, catalog and vehicle
processes. planner timeouts in this stand: routing 1.5 s, catalog and vehicle 1 s.
"""
from __future__ import annotations

import pytest

from conftest import assert_contract, fact, plan_body


def post(stand, tokens, contract, body=None):
    r = stand.planner.request("POST", "/v1/plans", token=tokens["a"], body=body or plan_body())
    assert_contract(contract, "/v1/plans", "POST", r)
    return r


def clean(r):
    """Problem bodies carry no stack trace and no internal address."""
    for word in ("Traceback", "127.0.0.1", "http://", "Bearer"):
        assert word not in r.text, word


def test_three_answers_side_by_side(stand, tokens, contract):
    none = post(stand, tokens, contract, plan_body(fuel={"fuel_l": 6}))
    stand.proxy["routing"].detour_status = {"st-node-2001": "timeout", "st-node-240": "error"}
    partial = post(stand, tokens, contract)
    stand.proxy["routing"].reset()
    stand.proxy["routing"].mode, stand.proxy["routing"].delay = "slow", 2.5
    down = post(stand, tokens, contract)
    assert (none.status, none.json["status"], none.json["completeness"]) == (
        200, "no_suitable_stations", "complete")
    assert partial.status == 200 and partial.json["completeness"] == "partial"
    assert partial.json["unchecked_station_ids"] == ["st-node-2001", "st-node-240"]
    assert "st-node-2001" not in [c["station_id"] for c in partial.json["candidates"]]
    assert "Не проверено станций: 2" in partial.json["display"]["summary"]
    assert (down.status, down.code) == (504, "routing_timeout") and down.elapsed < 2.5
    clean(down)
    fact("нет подходящих (6 л)", "200 no_suitable_stations", f"{none.status} {none.json['status']}")
    fact("2 станции без ответа routing", "200 partial + unchecked_station_ids",
         f"{partial.status} {partial.json['completeness']} {partial.json['unchecked_station_ids']}")
    fact("routing молчит 2.5 с", "504 routing_timeout", f"{down.status} {down.code} за {down.elapsed:.2f} с")


@pytest.mark.parametrize("cause, status, code", [
    ("timeout", 504, "partial_dependency_timeout"), ("error", 502, "partial_dependency_failure")])
def test_unchecked_and_nothing_suitable_is_an_error(stand, tokens, contract, cause, status, code):
    # 6 l: every checked station is beyond range; one is unchecked → "no stations" would lie
    stand.proxy["routing"].detour_status = {"st-node-170": cause}
    r = post(stand, tokens, contract, plan_body(fuel={"fuel_l": 6}))
    assert (r.status, r.code) == (status, code)
    assert "1 станция не проверена" in r.json["detail"] and "Повторите запрос позже." in r.json["detail"]
    clean(r)
    fact(f"6 л, одна станция {cause}", f"{status} {code}", f"{r.status} {r.code}")


@pytest.mark.parametrize("dep, mode, status, code", [
    ("routing", "reset", 502, "routing_error"),
    ("routing", 502, 502, "routing_error"),
    ("routing", 504, 504, "routing_timeout"),
    ("routing", "slow", 504, "routing_timeout"),
    ("catalog", "reset", 502, "catalog_error"),
    ("catalog", 503, 502, "catalog_error"),
    ("catalog", "slow", 504, "catalog_timeout"),
    ("vehicle", "reset", 502, "vehicle_error"),
    ("vehicle", 503, 502, "vehicle_error"),
    ("vehicle", "slow", 504, "vehicle_timeout"),
])
def test_dependency_unavailable(stand, tokens, contract, dep, mode, status, code):
    proxy = stand.proxy[dep]
    proxy.mode, proxy.delay = mode, 2.5
    r = post(stand, tokens, contract)
    assert (r.status, r.code) == (status, code), r.text
    assert r.elapsed < 2.4  # the planner's own timeout answers, not the slow dependency
    clean(r)
    line = [l for l in stand.planner.log_lines() if l.get("code") == code]
    assert line and line[-1]["level"] in ("warn", "error") and line[-1]["request_id"] != "-"


@pytest.mark.parametrize("mode, status, code", [("slow", 504, "routing_timeout"),
                                                ("reset", 502, "routing_error")])
def test_detours_fail_completely_after_the_base_route(stand, tokens, contract, mode, status, code):
    # /routes answered, every /detours call failed: a dependency failure, not "partly checked"
    proxy = stand.proxy["routing"]
    proxy.mode, proxy.delay, proxy.fault_path = mode, 2.5, "/detours"
    r = post(stand, tokens, contract)
    assert (r.status, r.code) == (status, code)
    assert any(p.endswith("/routes") for p in proxy.paths)


def test_no_road_between_points(stand, tokens, contract):
    r = post(stand, tokens, contract, plan_body(destination={"lat": 40.0, "lon": 20.0}))
    assert (r.status, r.code) == (422, "no_route")
    fact("финиш вне дорожного графа", "422 no_route", f"{r.status} {r.code}")


def test_vehicle_validation_is_returned_as_is(stand, tokens, contract):
    r = post(stand, tokens, contract, plan_body(fuel={"fuel_l": 60}))
    assert (r.status, r.code) == (422, "validation_failed")
    assert r.json["errors"] == [{"field": "fuel.fuel_l", "code": "exceeds_tank"}]
    assert "бака" in r.json["detail"]
    assert not [p for p in stand.proxy["catalog"].paths]  # nothing asked from the catalog
