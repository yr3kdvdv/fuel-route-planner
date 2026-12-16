"""Range arithmetic and input rules on the live process (Issue #4, rest.md → vehicle).

Tank 50 L, reserve 5 L, 7 L/100 km unless stated otherwise. Values are compared before
rounding: range_m is the float of the exact fraction.
"""
from __future__ import annotations

import pytest

from conftest import assert_contract

CAR = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7}


def ask(vehicle, tokens, fuel, distances=(), reserve=5, **car):
    body = {**CAR, **car, "reserve_l": reserve, "fuel": fuel, "distances_m": list(distances)}
    return vehicle.request("POST", "/v1/range", token=tokens["a"], body=body)


# The nearest doubles to the exact fractions 4 500 000/7 and 2 000 000/7 (Python divides
# two integers with correct rounding). The contract example prints 285714.2857142857: the
# same value with 16 digits, one unit of the last place away from the nearest double.
FULL_M, HALF_M = 4_500_000 / 7, 2_000_000 / 7


@pytest.mark.parametrize("fuel,expected_m", [
    ({"full_tank": True}, FULL_M),   # (50 − 5) × 100 000 / 7
    ({"fuel_l": 50}, FULL_M),
    ({"fuel_pct": 100}, FULL_M),
    ({"fuel_pct": 50}, HALF_M),      # 25 L
    ({"fuel_l": 25}, HALF_M),
])
def test_range_full_half_litres_percent(vehicle, tokens, contract, fuel, expected_m):
    resp = ask(vehicle, tokens, fuel)
    assert resp.status == 200, resp.text
    assert_contract(contract, "/v1/range", "post", resp)
    assert resp.json["range_m"] == expected_m
    assert round(resp.json["range_m"] / 1000, 3) in (642.857, 285.714)


def test_display_is_the_only_rounded_value(vehicle, tokens):
    resp = ask(vehicle, tokens, {"fuel_l": 25})
    assert resp.json["display"] == {"range": "≈286 км"}
    assert resp.json["range_m"] != 286000


def test_25_litres_rejects_285_8_km(vehicle, tokens):
    resp = ask(vehicle, tokens, {"fuel_l": 25}, [200000, 285714, 285800])
    arrivals = resp.json["arrivals"]
    assert [a["reachable"] for a in arrivals] == [True, True, False]
    assert arrivals[0]["fuel_at_arrival_l"] == 11.0
    assert arrivals[2]["fuel_at_arrival_l"] == 4.994          # < reserve 5 → not reachable
    # Rounding first would have said "286 km ≥ 285.8 km": the exact answer says no.
    assert resp.json["range_m"] < 285800


def test_19_litres_boundary_200_km(vehicle, tokens):
    resp = ask(vehicle, tokens, {"fuel_l": 19}, [200000, 200000.5, 200001])
    assert resp.json["range_m"] == 200000.0
    arrivals = resp.json["arrivals"]
    assert [a["reachable"] for a in arrivals] == [True, False, False]
    assert arrivals[0]["fuel_at_arrival_l"] == 5.0           # exactly the reserve


def test_4_litres_below_reserve_gives_zero(vehicle, tokens, contract):
    resp = ask(vehicle, tokens, {"fuel_l": 4}, [0, 1000])
    assert resp.status == 200
    assert_contract(contract, "/v1/range", "post", resp)
    assert resp.json["available_l"] == 0 and resp.json["range_m"] == 0
    assert resp.json["display"]["range"] == "≈0 км"
    assert [a["reachable"] for a in resp.json["arrivals"]] == [False, False]
    assert resp.json["arrivals"][1]["fuel_at_arrival_l"] == pytest.approx(3.93)


def test_fuel_at_arrival_may_be_negative(vehicle, tokens):
    resp = ask(vehicle, tokens, {"fuel_l": 10}, [500000])
    assert resp.json["arrivals"][0]["fuel_at_arrival_l"] == -25.0
    assert resp.json["arrivals"][0]["reachable"] is False


def test_exact_comparison_not_float_noise(vehicle, tokens):
    # 0.1 + 0.2 style inputs: (5.3 − 5) × 100 000 / 6 = 5000 m exactly in decimal terms.
    resp = ask(vehicle, tokens, {"fuel_l": 5.3}, [5000], consumption_l_per_100km=6)
    assert resp.json["arrivals"][0]["reachable"] is True


@pytest.mark.parametrize("name,body_patch,fuel,field_code", [
    ("consumption 0", {"consumption_l_per_100km": 0}, {"fuel_l": 25},
     ("consumption_l_per_100km", "greater_than")),
    ("consumption negative", {"consumption_l_per_100km": -1}, {"fuel_l": 25},
     ("consumption_l_per_100km", "greater_than")),
    ("tank 0", {"tank_l": 0}, {"fuel_l": 0}, ("tank_l", "greater_than")),
    ("negative litres", {}, {"fuel_l": -1}, ("fuel.fuel_l", "greater_than_equal")),
    ("negative percent", {}, {"fuel_pct": -5}, ("fuel.fuel_pct", "greater_than_equal")),
    ("litres over tank", {}, {"fuel_l": 50.001}, ("fuel.fuel_l", "exceeds_tank")),
    ("percent over 100", {}, {"fuel_pct": 101}, ("fuel.fuel_pct", "less_than_equal")),
    ("litres and percent", {}, {"fuel_l": 25, "fuel_pct": 50}, ("fuel", "fuel_input_conflict")),
    ("litres and full tank", {}, {"fuel_l": 25, "full_tank": True}, ("fuel", "fuel_input_conflict")),
    ("no fuel input", {}, {}, ("fuel", "fuel_input_conflict")),
    ("full_tank false", {}, {"full_tank": False}, ("fuel.full_tank", "literal_error")),
    ("negative reserve", {"reserve_l": -1}, {"fuel_l": 25}, ("reserve_l", "greater_than_equal")),
    ("negative distance", {"distances_m": [-1]}, {"fuel_l": 25}, ("distances_m.0", "greater_than_equal")),
    ("no car at all", {"fuel_type": None}, {"fuel_l": 25}, ("body", "vehicle_input_missing")),
])
def test_rejected_with_422(vehicle, tokens, contract, name, body_patch, fuel, field_code):
    body = {**CAR, "reserve_l": 5, "fuel": fuel, "distances_m": [1000], **body_patch}
    body = {k: v for k, v in body.items() if v is not None}
    if name == "no car at all":
        body = {k: v for k, v in body.items() if k not in CAR}
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], body=body)
    assert (resp.status, resp.code) == (422, "validation_failed"), f"{name}: {resp.text}"
    assert field_code in resp.field_codes, (name, resp.json.get("errors"))
    assert_contract(contract, "/v1/range", "post", resp)
    assert resp.json["request_id"] == resp.headers["X-Request-ID"]


def test_profile_and_parameters_together_rejected(vehicle, tokens):
    created = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json
    body = {**CAR, "vehicle_id": created["vehicle_id"], "reserve_l": 5,
            "fuel": {"fuel_l": 25}, "distances_m": []}
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], body=body)
    assert (resp.status, resp.code) == (422, "validation_failed")
    assert ("body", "vehicle_input_conflict") in resp.field_codes


def test_profile_fuel_over_its_tank_rejected(vehicle, tokens):
    created = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                              body={**CAR, "tank_l": 40}).json
    body = {"vehicle_id": created["vehicle_id"], "reserve_l": 5, "fuel": {"fuel_l": 45},
            "distances_m": []}
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], body=body)
    assert ("fuel.fuel_l", "exceeds_tank") in resp.field_codes and resp.status == 422


@pytest.mark.parametrize("name,body,code", [
    ("string number", {**CAR, "reserve_l": 5, "fuel": {"fuel_l": "25"}, "distances_m": []}, "bad_request"),
    ("boolean number", {**CAR, "reserve_l": True, "fuel": {"fuel_l": 25}, "distances_m": []}, "bad_request"),
    ("unknown fuel unit", {**CAR, "reserve_l": 5, "fuel": {"fuel_gal": 6}, "distances_m": []}, "unknown_field"),
    ("unknown field", {**CAR, "reserve_l": 5, "fuel": {"fuel_l": 2}, "distances_m": [], "x": 1}, "unknown_field"),
    ("owner_id", {**CAR, "reserve_l": 5, "fuel": {"fuel_l": 2}, "distances_m": [], "owner_id": "b"},
     "owner_id_forbidden"),
])
def test_rejected_with_400(vehicle, tokens, contract, name, body, code):
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], body=body)
    assert (resp.status, resp.code) == (400, code), f"{name}: {resp.text}"
    assert_contract(contract, "/v1/range", "post", resp)


def test_not_json_is_400(vehicle, tokens):
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], raw=b"{fuel")
    assert (resp.status, resp.code) == (400, "bad_request")
