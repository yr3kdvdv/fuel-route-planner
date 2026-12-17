"""Codex review of 12f9a4e (B5, #6): D9 — a station left out by the planner's own limit
(one wave: 4 detour calls × 25 = 100 stations) must not be blamed on a healthy routing.

The catalog gets 88 copies of st-node-170 through its batch API (removed afterwards):
102 stations in the corridor, 101 with petrol, so exactly one (the farthest, st-node-330)
stays beyond the limit. Contract statuses stay: 200 partial with unchecked_station_ids,
or 502/504 partial_dependency_* without a candidate; only the stated cause changes.
"""
from __future__ import annotations

import uuid

import pytest

from conftest import STATIONS, assert_contract, fact, plan_body

COPIES = [{**next(u for u in STATIONS["upserts"] if u["osm_id"] == 170),
           "osm_id": 50000 + i, "name": f"Копия АЗС 170 №{i}"} for i in range(88)]


@pytest.fixture
def crowded(stand):
    token = stand.service_token("svc:import")

    def batch(upserts, deletes):
        r = stand.catalog.request("POST", "/internal/v1/stations/batch", token=token,
                                  body={"import_id": str(uuid.uuid4()), "upserts": upserts,
                                        "deletes": deletes})
        assert r.status == 200, r.text
        return r.json

    assert batch(COPIES, [])["created"] == 88
    yield
    assert batch([], [{"osm_type": "node", "osm_id": c["osm_id"]} for c in COPIES])["deleted"] == 88


def post(stand, tokens, contract, fuel):
    r = stand.planner.request("POST", "/v1/plans", token=tokens["a"], body=plan_body(fuel={"fuel_l": fuel}))
    assert_contract(contract, "/v1/plans", "POST", r)
    return r


def detour_calls(stand):
    return [p for p in stand.proxy["routing"].paths if p.endswith("/detours")]


def test_capacity_with_candidates_is_partial_without_blaming_routing(stand, tokens, contract, crowded):
    r = post(stand, tokens, contract, 25)
    assert r.status == 200 and r.json["completeness"] == "partial"
    assert r.json["unchecked_station_ids"] == ["st-node-330"]
    summary = r.json["display"]["summary"]
    assert "лимит" in summary and "100" in summary
    assert "не ответил" not in summary and "ошибк" not in summary
    assert len(detour_calls(stand)) == 4  # the limit is kept: one wave of 4 × 25
    line = [l for l in stand.planner.log_lines() if l.get("message") == "detour_capacity_exceeded"]
    assert line and line[-1]["count"] == 1
    fact("D9: 101 АЗС с бензином, 25 л", "200 partial, причина — лимит planner 100 АЗС",
         f"{r.status} {r.json['completeness']} {r.json['unchecked_station_ids']}: {summary}")


def test_capacity_without_candidates_keeps_status_and_tells_the_cause(stand, tokens, contract, crowded):
    r = post(stand, tokens, contract, 6)
    assert (r.status, r.code) == (502, "partial_dependency_failure")  # contract status kept
    assert "лимит" in r.json["detail"] and "не помож" in r.json["detail"]
    assert "сервиса маршрутов" not in r.json["detail"] and "не ответил" not in r.json["detail"]
    fact("D9: 101 АЗС с бензином, 6 л", "502 partial_dependency_failure, причина — лимит planner",
         f"{r.status} {r.code}: {r.json['detail']}")


def test_capacity_and_timeout_keep_timeout_priority(stand, tokens, contract, crowded):
    stand.proxy["routing"].detour_status = {"st-node-170": "timeout"}
    none = post(stand, tokens, contract, 6)
    assert (none.status, none.code) == (504, "partial_dependency_timeout")
    assert "не ответил вовремя" in none.json["detail"] and "лимит" in none.json["detail"]
    some = post(stand, tokens, contract, 25)
    assert some.status == 200 and some.json["unchecked_station_ids"] == ["st-node-170", "st-node-330"]
    summary = some.json["display"]["summary"]
    assert "не ответил вовремя: 1" in summary and "лимит" in summary
    fact("D9: лимит + таймаут одной АЗС, 6 л", "504 partial_dependency_timeout, обе причины",
         f"{none.status} {none.code}: {none.json['detail']}")
