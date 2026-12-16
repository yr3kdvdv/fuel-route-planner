"""The six expected answers of lab2/tests/range-cases.json against real HTTP answers.

Only the inputs of a case go into the request; the expected range and reachability stay in
the test and are compared with what the live vehicle process returned. The kilometre
figures are converted to metres with Decimal (285.8 km → 285800 m exactly), and the answer
is rounded to 3 decimals only here, for the comparison with the file.
Three ways of asking: explicit parameters (user token), an owner profile (user token) and
the planner's internal call for that profile (service token + X-On-Behalf-Of).
"""
from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal

import pytest

from conftest import RANGE_CASES, RANGE_TABLE, USER_A, assert_contract

CASES = json.loads(RANGE_CASES.read_text())
EXPECTED_KEYS = {"range_km_3dp", "reachable"}
MODES = ("explicit", "profile", "planner")


def test_file_has_the_six_cases():
    assert [c["id"] for c in CASES] == ["full", "half", "rounding", "boundary", "over",
                                        "below-reserve"]


def km_to_m(km) -> int | float:
    metres = Decimal(str(km)) * 1000
    return int(metres) if metres == metres.to_integral_value() else float(metres)


def km_3dp(range_m: float) -> str:
    return str((Decimal(repr(range_m)) / 1000).quantize(Decimal("0.001"), ROUND_HALF_UP))


@pytest.fixture(scope="module")
def profiles(vehicle, tokens):
    """One manual profile of user A per (tank, consumption) found in the cases."""
    out = {}
    for case in CASES:
        key = (case["tank_l"], case["l_per_100km"])
        if key not in out:
            resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body={
                "label": "range-cases", "fuel_type": "petrol", "tank_l": case["tank_l"],
                "consumption_l_per_100km": case["l_per_100km"]})
            assert resp.status == 201, resp.text
            out[key] = resp.json["vehicle_id"]
    return out


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_range_case(case, mode, vehicle, tokens, profiles, contract):
    fuel = {k: case[k] for k in ("fuel_l", "fuel_pct") if k in case}
    body = {"reserve_l": case["reserve_l"], "fuel": fuel, "distances_m": [km_to_m(case["road_km"])]}
    headers, token = {}, tokens["a"]
    if mode == "explicit":
        body.update(fuel_type="petrol", tank_l=case["tank_l"],
                    consumption_l_per_100km=case["l_per_100km"])
    else:
        body["vehicle_id"] = profiles[(case["tank_l"], case["l_per_100km"])]
        if mode == "planner":
            token, headers = tokens["planner"], {"X-On-Behalf-Of": USER_A}
    assert not any(k in json.dumps(body) for k in EXPECTED_KEYS), "expected values must not be sent"
    assert not list(contract("/v1/range", "post", 200, request=True).iter_errors(body))

    resp = vehicle.request("POST", "/v1/range", token=token, body=body, headers=headers)
    assert resp.status == 200, f"{case['id']}/{mode}: {resp.text}"
    assert_contract(contract, "/v1/range", "post", resp)
    got = resp.json
    arrival = got["arrivals"][0]
    got_km, got_reach = km_3dp(got["range_m"]), arrival["reachable"]
    ok = got_km == case["range_km_3dp"] and got_reach is case["reachable"]
    RANGE_TABLE.append((case["id"], mode, case["range_km_3dp"], got_km, repr(got["range_m"]),
                        str(case["reachable"]).lower(), str(got_reach).lower(),
                        repr(arrival["fuel_at_arrival_l"]), "OK" if ok else "РАСХОЖДЕНИЕ"))
    assert got_km == case["range_km_3dp"], (case["id"], mode, got["range_m"])
    assert got_reach is case["reachable"], (case["id"], mode, arrival)
    # The answer agrees with itself: reachable means "at least the reserve is left".
    assert got_reach is (arrival["fuel_at_arrival_l"] >= case["reserve_l"])
    assert arrival["distance_m"] == body["distances_m"][0]
    assert got["estimate"] is True and got["display"]["range"].startswith("≈")
    assert got["vehicle"]["tank_l"] == case["tank_l"]
    assert got["vehicle"]["consumption_l_per_100km"] == case["l_per_100km"]
    assert got["vehicle"]["fuel_type"] == "petrol"
    assert (got["vehicle"]["vehicle_id"] is None) is (mode == "explicit")
