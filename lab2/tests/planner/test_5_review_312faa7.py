"""Codex review of 312faa7 (B5, #6): regression tests D1–D5, copied as received.

D1 exact consumption of manual input, D2 tiny consumption, D3 offset +02:60,
D4 arrival beyond year 9999, D5 fuel below the supported number range.
"""
import json
import pytest
from conftest import plan_body, PETROL_50


def post(stand, tokens, **args):
    raw = json.dumps(plan_body(**args)).replace('"exact_consumption"', '7.0000000000000001')
    return stand.planner.request("POST", "/v1/plans", token=tokens["a"], raw=raw.encode())


def test_exact_consumption(stand, tokens):
    vehicle = {**PETROL_50, "consumption_l_per_100km": "exact_consumption"}
    response = post(stand, tokens, vehicle=vehicle, fuel={"fuel_l": 19})
    assert response.status == 200
    # 19 - 2 * 7.0000000000000001 = 4.9999999999999998 < 5
    excluded = {s["station_id"]: s["reasons"] for s in response.json["excluded"]}
    for sid in ("st-node-2001", "st-node-2002"):
        assert "below_reserve_at_arrival" in excluded.get(sid, []), sid


def test_tiny_consumption(stand, tokens):
    vehicle = {**PETROL_50, "consumption_l_per_100km": 1e-30}
    response = post(stand, tokens, vehicle=vehicle)
    assert response.status == 200
    assert response.json["status"] == "reachable_without_stop"


@pytest.mark.parametrize("args", [
    {"departure_at": "2026-12-15T08:00:00+02:60"},
    {"departure_at": "9999-12-31T23:59:00Z"},
    {"fuel": {"fuel_l": 1e-31}},
])
def test_input_error(stand, tokens, args):
    response = post(stand, tokens, **args)
    assert response.status in (400, 422), (response.status, response.json.get("code"))
