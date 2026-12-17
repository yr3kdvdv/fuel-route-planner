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


# --- Codex review of ecb2313: one consistent piece of advice for mixed causes -------------

RETRY = "Повторите запрос, чтобы проверить станции с временной ошибкой"
SPLIT = "Для проверки станций сверх лимита уменьшите коридор или разбейте маршрут"


def assert_one_advice(text: str, *, temporary: bool, capacity: bool) -> None:
    """Advice matches the causes and never contradicts itself (before: "повтор не поможет"
    and "Повторите запрос позже" in the same answer)."""
    has_no_retry = "повтор не поможет" in text.lower()
    has_retry = "повторите запрос" in text.lower()
    assert not (has_no_retry and has_retry), text
    if temporary and capacity:
        assert RETRY in text and SPLIT in text, text
    elif capacity:
        assert has_no_retry and not has_retry, text
    elif temporary:
        assert has_retry and not has_no_retry, text


@pytest.mark.parametrize("faults, fuel, status, code", [
    ({"st-node-170": "timeout", "st-node-2001": "error"}, 6, 504, "partial_dependency_timeout"),
    ({"st-node-170": "error"}, 6, 502, "partial_dependency_failure"),
    ({"st-node-170": "timeout"}, 25, 200, None),
])
def test_mixed_causes_give_consistent_advice(stand, tokens, contract, crowded, faults, fuel, status, code):
    stand.proxy["routing"].detour_status = faults
    r = post(stand, tokens, contract, fuel)
    assert (r.status, r.code) == (status, code)
    text = r.json["detail"] if code else r.json["display"]["summary"]
    assert_one_advice(text, temporary=True, capacity=True)
    assert "лимит" in text and "станций не проверены" not in text  # no "3 станций не проверены"
    assert len(detour_calls(stand)) == 4  # the limit 4 × 25 is kept
    fact(f"лимит + {sorted(set(faults.values()))}, {fuel} л", "одна согласованная рекомендация",
         f"{r.status} {code or ''}: {text}")


def test_single_cause_advice(stand, tokens, contract, crowded):
    only_limit = post(stand, tokens, contract, 6)
    assert_one_advice(only_limit.json["detail"], temporary=False, capacity=True)
    stand.proxy["routing"].reset()
    stand.proxy["routing"].detour_status = {"st-node-170": "error"}
    with_candidate = post(stand, tokens, contract, 25)
    assert_one_advice(with_candidate.json["display"]["summary"], temporary=True, capacity=True)


def test_temporary_cause_alone_advises_retry(stand, tokens, contract):
    stand.proxy["routing"].detour_status = {"st-node-170": "timeout"}
    r = post(stand, tokens, contract, 6)
    assert (r.status, r.code) == (504, "partial_dependency_timeout")
    assert_one_advice(r.json["detail"], temporary=True, capacity=False)
    assert "1 станция не проверена" in r.json["detail"]


def test_one_candidate_wording(stand, tokens, contract):
    # 17 l: range 171 428 m, only st-node-170 (170 km) is reachable → "1 АЗС", not "одну из 1"
    r = post(stand, tokens, contract, 17)
    assert r.status == 200 and [c["station_id"] for c in r.json["candidates"]] == ["st-node-170"]
    assert "одну из 1 " not in r.json["display"]["summary"]
    assert "Подходит одна АЗС" in r.json["display"]["summary"]
