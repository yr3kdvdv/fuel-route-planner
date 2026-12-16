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


# --- regressions from the Codex review of eda611c ----------------------------------------

@pytest.mark.parametrize("value,status,code", [
    ("true", 200, None),
    ("1", 400, "bad_request"),          # was 200 "full tank" before the fix (1 == True)
    ("1.0", 400, "bad_request"),
    ('"true"', 400, "bad_request"),
    ("false", 422, "validation_failed"),
])
def test_full_tank_only_json_true(vehicle, tokens, contract, value, status, code):
    raw = ('{"fuel_type":"petrol","tank_l":50,"consumption_l_per_100km":7,"reserve_l":5,'
           '"fuel":{"full_tank":%s},"distances_m":[]}' % value).encode()
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], raw=raw)
    assert (resp.status, resp.code) == (status, code), resp.text
    assert_contract(contract, "/v1/range", "post", resp)


def raw_range(vehicle, tokens, fuel_l: str, distance: str):
    raw = ('{"fuel_type":"petrol","tank_l":50,"consumption_l_per_100km":7,"reserve_l":5,'
           '"fuel":{"fuel_l":%s},"distances_m":[%s]}' % (fuel_l, distance)).encode()
    return vehicle.request("POST", "/v1/range", token=tokens["a"], raw=raw)


@pytest.mark.parametrize("fuel_l,distance,reachable", [
    ("19", "200000", True),
    ("19", "200000.00000000001", False),       # float would read 200000.0 → true (Codex #4)
    ("19", "200000.000000000000000000001", False),
    ("19", "2e5", True),
    ("19", "2.00000000000001E5", False),
    ("19.000000000000001", "200000.00000000001", True),   # 14.000000000000001 L over reserve
    ("18.99999999999999999", "200000", False),
])
def test_decimal_precision_of_the_request_is_kept(vehicle, tokens, contract, fuel_l, distance,
                                                  reachable):
    resp = raw_range(vehicle, tokens, fuel_l, distance)
    assert resp.status == 200, resp.text
    assert_contract(contract, "/v1/range", "post", resp)
    assert resp.json["arrivals"][0]["reachable"] is reachable, (fuel_l, distance, resp.json)


@pytest.mark.parametrize("distance", ["1e31", "1.0e31", "1" + "0" * 31, "1" * 32, "1e-31",
                                      "0." + "0" * 39 + "1", "1e999999999",
                                      "1." + "0" * 33 + "1"])   # 35 significant digits
def test_numbers_outside_supported_range_are_400(vehicle, tokens, distance):
    resp = raw_range(vehicle, tokens, "19", distance)
    assert (resp.status, resp.code) == (400, "bad_request"), resp.text


def test_large_but_supported_distance(vehicle, tokens):
    resp = raw_range(vehicle, tokens, "19", "1e30")
    assert resp.status == 200 and resp.json["arrivals"][0]["reachable"] is False


@pytest.mark.parametrize("vid", ["5C6D7E8F-9A0B-4C1D-8E2F-3A4B5C6D7E80",
                                 "5c6d7e8f9a0b4c1d8e2f3a4b5c6d7e80",
                                 "{5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e80}", 42])
def test_vehicle_id_must_be_contract_uuid(vehicle, tokens, contract, vid):
    resp = vehicle.request("POST", "/v1/range", token=tokens["a"], body={
        "vehicle_id": vid, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": []})
    assert (resp.status, resp.code) == (400, "bad_request"), resp.text
    assert_contract(contract, "/v1/range", "post", resp)


# --- regressions from the Codex review of a055afc ----------------------------------------

@pytest.mark.parametrize("spelling", ["1e30", "1.0e30", "1E+30", "1" + "0" * 30,
                                      "1." + "0" * 60 + "e30"])
def test_same_value_same_answer_whatever_the_spelling(vehicle, tokens, contract, spelling):
    """1e30 in any form is inside the range (Codex: 1e30 → 200, 10…0 → 400 before)."""
    resp = raw_range(vehicle, tokens, "19", spelling)
    assert resp.status == 200, (spelling, resp.text)
    assert_contract(contract, "/v1/range", "post", resp)
    assert resp.json["arrivals"][0] == {"distance_m": 1e30, "fuel_at_arrival_l": -7e25,
                                        "reachable": False}


@pytest.mark.parametrize("spelling", ["0", "0.0", "0e-50", "-0"])
def test_zero_in_any_form_is_a_valid_distance(vehicle, tokens, spelling):
    resp = raw_range(vehicle, tokens, "19", spelling)
    assert resp.status == 200 and resp.json["arrivals"][0]["reachable"] is True, resp.text
