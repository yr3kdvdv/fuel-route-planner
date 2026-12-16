"""Catalogue, owner profiles, corrections, restart and access (Issue #4)."""
from __future__ import annotations

import uuid

import pytest

from conftest import DB_URL, USER_A, USER_B, Vehicle, assert_contract

CAR = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7}


def models(vehicle, tokens, query=""):
    resp = vehicle.request("GET", "/v1/vehicle-models" + query, token=tokens["a"])
    assert resp.status == 200, resp.text
    return resp


def test_pick_modification_by_make_model_year_engine(vehicle, tokens, contract):
    resp = models(vehicle, tokens, "?make=dacia&model=LOGAN&year=2020")
    assert_contract(contract, "/v1/vehicle-models", "get", resp)
    found = resp.json["models"]
    assert {m["engine"] for m in found} == {"1.0 SCe 73", "1.5 dCi 90"}
    assert all((m["make"], m["model"], m["year"]) == ("Dacia", "Logan", 2020) for m in found)
    diesel = next(m for m in found if m["engine"] == "1.5 dCi 90")
    assert (diesel["fuel_type"], diesel["tank_l"], diesel["consumption_l_per_100km"]) == ("diesel", 50, 4.6)

    created = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                              body={"model_id": diesel["model_id"], "label": "Логан папы"})
    assert created.status == 201, created.text
    assert_contract(contract, "/v1/vehicles", "post", created)
    assert {k: created.json[k] for k in ("model_id", "source", "fuel_type", "tank_l",
                                         "consumption_l_per_100km", "label")} == {
        "model_id": diesel["model_id"], "source": "catalog", "fuel_type": "diesel",
        "tank_l": 50, "consumption_l_per_100km": 4.6, "label": "Логан папы"}


def test_model_ids_are_stable_and_filters_narrow(vehicle, tokens):
    every = models(vehicle, tokens).json["models"]
    assert len(every) == len({m["model_id"] for m in every}) >= 50
    assert models(vehicle, tokens, "?make=Lada").json["models"] == []
    assert models(vehicle, tokens, "?year=2024&make=Toyota").json["models"][0]["engine"] == "1.8 Hybrid"


def test_unknown_model_id_is_404(vehicle, tokens, contract):
    resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                           body={"model_id": str(uuid.uuid4())})
    assert (resp.status, resp.code) == (404, "model_not_found")
    assert_contract(contract, "/v1/vehicles", "post", resp)


def test_catalogue_with_corrections_is_catalog_edited(vehicle, tokens):
    golf = models(vehicle, tokens, "?make=Volkswagen&model=Golf&year=2022").json["models"][0]
    resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                           body={"model_id": golf["model_id"], "consumption_l_per_100km": 6.9})
    assert resp.status == 201
    assert (resp.json["source"], resp.json["consumption_l_per_100km"], resp.json["tank_l"]) == (
        "catalog_edited", 6.9, golf["tank_l"])


def test_unknown_car_manual_input_then_correction(vehicle, tokens, contract):
    """A car that is not in the catalogue: manual input, then the owner fixes it."""
    created = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                              body={"label": "Москвич 412", "fuel_type": "petrol",
                                    "tank_l": 46, "consumption_l_per_100km": 9.5})
    assert created.status == 201 and created.json["source"] == "manual"
    assert created.json["model_id"] is None
    vid = created.json["vehicle_id"]
    patched = vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"],
                              body={"consumption_l_per_100km": 8.7, "label": "Москвич 412 ИЭ"})
    assert patched.status == 200, patched.text
    assert_contract(contract, "/v1/vehicles/{vehicle_id}", "patch", patched)
    assert (patched.json["consumption_l_per_100km"], patched.json["label"],
            patched.json["source"], patched.json["tank_l"]) == (8.7, "Москвич 412 ИЭ", "manual", 46)
    got = vehicle.request("GET", f"/v1/vehicles/{vid}", token=tokens["a"])
    assert got.json == patched.json


def test_patch_catalog_profile_and_back(vehicle, tokens):
    clio = models(vehicle, tokens, "?make=Renault&model=Clio&year=2021").json["models"][0]
    vid = vehicle.request("POST", "/v1/vehicles", token=tokens["a"],
                          body={"model_id": clio["model_id"]}).json["vehicle_id"]
    edited = vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"], body={"tank_l": 40})
    assert (edited.json["source"], edited.json["tank_l"]) == ("catalog_edited", 40)
    back = vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"],
                           body={"tank_l": clio["tank_l"]})
    assert back.json["source"] == "catalog"
    label_only = vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"], body={"label": "x"})
    assert label_only.json["source"] == "catalog"


@pytest.mark.parametrize("body,status,code", [
    ({}, 422, "validation_failed"),
    ({"tank_l": 0}, 422, "validation_failed"),
    ({"consumption_l_per_100km": 0}, 422, "validation_failed"),
    ({"tank_l": None}, 400, "bad_request"),
    ({"model_id": str(uuid.uuid4())}, 400, "unknown_field"),
    ({"owner_id": USER_B}, 400, "owner_id_forbidden"),
])
def test_patch_rejections(vehicle, tokens, contract, body, status, code):
    vid = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json["vehicle_id"]
    resp = vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"], body=body)
    assert (resp.status, resp.code) == (status, code), resp.text
    assert_contract(contract, "/v1/vehicles/{vehicle_id}", "patch", resp)


@pytest.mark.parametrize("body,status", [
    ({}, 422),                                                   # neither model nor manual
    ({"fuel_type": "petrol", "tank_l": 50}, 422),                # manual without consumption
    ({**CAR, "consumption_l_per_100km": 0}, 422),
    ({**CAR, "tank_l": -5}, 422),
    ({**CAR, "fuel_type": "hydrogen"}, 422),
    ({**CAR, "tank_l": "50"}, 400),
])
def test_create_rejections(vehicle, tokens, contract, body, status):
    resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=body)
    assert resp.status == status, resp.text
    assert_contract(contract, "/v1/vehicles", "post", resp)


def test_second_user_cannot_see_change_or_use_profile(vehicle, tokens, contract):
    vid = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json["vehicle_id"]
    missing = vehicle.request("GET", f"/v1/vehicles/{uuid.uuid4()}", token=tokens["b"])
    calls = {
        "get": vehicle.request("GET", f"/v1/vehicles/{vid}", token=tokens["b"]),
        "patch": vehicle.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["b"],
                                 body={"tank_l": 10}),
        "range": vehicle.request("POST", "/v1/range", token=tokens["b"], body={
            "vehicle_id": vid, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": []}),
        "planner for B": vehicle.request("POST", "/v1/range", token=tokens["planner"],
                                         headers={"X-On-Behalf-Of": USER_B}, body={
            "vehicle_id": vid, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": []}),
    }
    for name, resp in calls.items():
        assert (resp.status, resp.code) == (404, "vehicle_not_found"), name
        # Hiding 404: same body as for a profile that does not exist (except request_id).
        strip = lambda j: {k: v for k, v in j.items() if k not in ("request_id", "instance")}
        assert strip(resp.json) == strip(missing.json), name
    # A's profile is untouched by B's PATCH.
    assert vehicle.request("GET", f"/v1/vehicles/{vid}", token=tokens["a"]).json["tank_l"] == 50
    assert any(l.get("message") == "owner_mismatch" and l.get("vehicle_id") == vid
               for l in vehicle.log_lines())


def test_internal_call_rules(vehicle, tokens, contract):
    vid = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json["vehicle_id"]
    body = {"vehicle_id": vid, "reserve_l": 5, "fuel": {"fuel_l": 25}, "distances_m": [200000]}
    ok = vehicle.request("POST", "/v1/range", token=tokens["planner"], body=body,
                         headers={"X-On-Behalf-Of": USER_A})
    assert ok.status == 200 and ok.json["vehicle"]["vehicle_id"] == vid
    no_obo = vehicle.request("POST", "/v1/range", token=tokens["planner"], body=body)
    assert (no_obo.status, no_obo.code) == (400, "on_behalf_of_required")
    assert_contract(contract, "/v1/range", "post", no_obo)
    trip = vehicle.request("POST", "/v1/range", token=tokens["trip"], body=body,
                           headers={"X-On-Behalf-Of": USER_A})
    assert (trip.status, trip.code) == (403, "on_behalf_not_allowed")
    assert_contract(contract, "/v1/range", "post", trip)
    # A user cannot act as somebody else: the header is ignored, the owner is the token's sub.
    as_a = vehicle.request("POST", "/v1/range", token=tokens["b"], body=body,
                           headers={"X-On-Behalf-Of": USER_A})
    assert as_a.status == 404
    # Explicit parameters need no owner: a service token without X-On-Behalf-Of is fine.
    explicit = vehicle.request("POST", "/v1/range", token=tokens["planner"], body={
        **CAR, "reserve_l": 5, "fuel": {"full_tank": True}, "distances_m": []})
    assert explicit.status == 200 and explicit.json["vehicle"]["vehicle_id"] is None
    # The service token does not open the user's profile resource.
    assert vehicle.request("GET", f"/v1/vehicles/{vid}", token=tokens["planner"],
                           headers={"X-On-Behalf-Of": USER_A}).status == 401


@pytest.mark.parametrize("token,code", [(None, "token_missing"), ("expired", "token_expired"),
                                        ("foreign", "token_invalid")])
def test_no_valid_token_is_401(vehicle, tokens, contract, token, code):
    for method, path, body in (("GET", "/v1/vehicle-models", None),
                               ("POST", "/v1/vehicles", CAR),
                               ("POST", "/v1/range", {**CAR, "reserve_l": 5, "fuel": {"fuel_l": 1},
                                                      "distances_m": []})):
        resp = vehicle.request(method, path, token=tokens.get(token), body=body)
        assert (resp.status, resp.code) == (401, code), (path, resp.text)
        assert_contract(contract, path, method, resp)


def test_profile_and_corrections_survive_restart(migrated, jwks_url, tokens):
    """Stop the process, start a new one on the same database: the data is still there."""
    first = Vehicle(jwks_url, DB_URL).start()
    try:
        logan = first.request("GET", "/v1/vehicle-models?make=Dacia&model=Logan&year=2022",
                              token=tokens["a"]).json["models"][0]
        vid = first.request("POST", "/v1/vehicles", token=tokens["a"],
                            body={"model_id": logan["model_id"]}).json["vehicle_id"]
        before = first.request("PATCH", f"/v1/vehicles/{vid}", token=tokens["a"],
                               body={"consumption_l_per_100km": 6.2, "label": "после поправки"}).json
        manual = first.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json
    finally:
        first.stop()
    assert first.proc.returncode is not None  # the first process is really gone
    second = Vehicle(jwks_url, DB_URL).start()
    try:
        after = second.request("GET", f"/v1/vehicles/{vid}", token=tokens["a"])
        assert after.status == 200 and after.json == before
        assert after.json["source"] == "catalog_edited"
        assert second.request("GET", f"/v1/vehicles/{manual['vehicle_id']}",
                              token=tokens["a"]).json == manual
        assert second.request("GET", f"/v1/vehicles/{vid}", token=tokens["b"]).status == 404
        rng = second.request("POST", "/v1/range", token=tokens["a"], body={
            "vehicle_id": vid, "reserve_l": 5, "fuel": {"full_tank": True}, "distances_m": []})
        assert rng.json["range_m"] == pytest.approx((logan["tank_l"] - 5) * 100000 / 6.2, rel=1e-12)
    finally:
        second.stop()


# --- regressions from the Codex review of eda611c ----------------------------------------

@pytest.mark.parametrize("query,status,code", [
    ("?yaer=2020", 400, "unknown_field"),          # was 200 with all 55 rows
    ("?make=Dacia&engine=1.5", 400, "unknown_field"),
    ("?year=abc", 400, "bad_request"),
    ("?year=2020&year=2021", 400, "bad_request"),
    ("?year=1949", 422, "validation_failed"),
    ("?year=2101", 422, "validation_failed"),
    ("?year=1950", 200, None),
])
def test_models_query_errors_are_in_the_contract(vehicle, tokens, contract, query, status, code):
    resp = vehicle.request("GET", "/v1/vehicle-models" + query, token=tokens["a"])
    assert (resp.status, resp.code) == (status, code), resp.text
    assert_contract(contract, "/v1/vehicle-models", "get", resp)
    if status == 200:
        assert resp.json == {"models": []}


def test_model_id_must_be_contract_uuid(vehicle, tokens, contract):
    mid = models(vehicle, tokens, "?make=Dacia&model=Logan&year=2020").json["models"][0]["model_id"]
    for bad in (mid.upper(), mid.replace("-", "")):
        resp = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body={"model_id": bad})
        assert (resp.status, resp.code) == (400, "bad_request"), resp.text
        assert_contract(contract, "/v1/vehicles", "post", resp)


# --- regressions from the Codex review of a055afc ----------------------------------------

def test_path_id_must_be_contract_uuid_and_rejected_patch_changes_nothing(vehicle, tokens, contract):
    created = vehicle.request("POST", "/v1/vehicles", token=tokens["a"], body=CAR).json
    vid = created["vehicle_id"]
    missing = vehicle.request("GET", f"/v1/vehicles/{uuid.uuid4()}", token=tokens["a"]).json
    strip = lambda j: {k: v for k, v in j.items() if k not in ("request_id", "instance")}
    for other in (vid.upper(), vid.replace("-", ""), "{" + vid + "}", "urn:uuid:" + vid):
        got = vehicle.request("GET", f"/v1/vehicles/{other}", token=tokens["a"])
        assert (got.status, got.code) == (404, "vehicle_not_found"), (other, got.text)
        assert_contract(contract, "/v1/vehicles/{vehicle_id}", "get", got)
        assert strip(got.json) == strip(missing)
        patched = vehicle.request("PATCH", f"/v1/vehicles/{other}", token=tokens["a"],
                                  body={"tank_l": 44})   # Codex: was 200 and 50 → 44 L
        assert (patched.status, patched.code) == (404, "vehicle_not_found"), (other, patched.text)
        assert_contract(contract, "/v1/vehicles/{vehicle_id}", "patch", patched)
    after = vehicle.request("GET", f"/v1/vehicles/{vid}", token=tokens["a"])
    assert after.status == 200 and after.json == created and after.json["tank_l"] == 50
