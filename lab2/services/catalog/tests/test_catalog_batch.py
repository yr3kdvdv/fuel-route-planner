"""Internal update by the source key (osm_type, osm_id), caller rights, restart.

These stations live far from the search data set (near 10° N, 10° E) so the table of
search cases is not affected.
"""
from __future__ import annotations

import uuid

import pytest

from conftest import DB_URL, Catalog

BATCH = "/internal/v1/stations/batch"


def station(osm_type="node", osm_id=4242, **overrides) -> dict:
    item = {"osm_type": osm_type, "osm_id": osm_id, "name": f"Test {osm_type}/{osm_id}",
            "brand": "TestNet", "location": {"lat": 10.0, "lon": 10.0},
            "fuel_types": ["petrol"], "opening_hours": None, "timezone": "Africa/Lagos"}
    item.update(overrides)
    return item


def batch(upserts=(), deletes=()) -> dict:
    return {"import_id": str(uuid.uuid4()), "upserts": list(upserts), "deletes": list(deletes)}


def counts(resp) -> tuple:
    assert resp.status == 200, resp.text
    j = resp.json
    return j["created"], j["updated"], j["unchanged"], j["deleted"]


def get(catalog, tokens, sid):
    return catalog.request("GET", f"/v1/stations/{sid}", token=tokens["user"])


def test_node_and_way_with_same_id_are_different_stations(catalog, tokens, contract):
    resp = catalog.request("POST", BATCH, token=tokens["import"], body=batch([
        station("node", 4242, name="Node 4242", location={"lat": 10.0, "lon": 10.0}),
        station("way", 4242, name="Way 4242", location={"lat": 10.001, "lon": 10.001}),
        station("relation", 4242, name="Relation 4242", location={"lat": 10.002, "lon": 10.002}),
    ]))
    assert counts(resp) == (3, 0, 0, 0)
    assert not list(contract(BATCH, "POST", 200).iter_errors(resp.json))
    node, way = get(catalog, tokens, "st-node-4242"), get(catalog, tokens, "st-way-4242")
    assert (node.json["name"], way.json["name"]) == ("Node 4242", "Way 4242")
    assert (node.json["osm_type"], way.json["osm_type"]) == ("node", "way")

    # Changing way/4242 does not touch node/4242.
    resp = catalog.request("POST", BATCH, token=tokens["import"],
                           body=batch([station("way", 4242, name="Way 4242 renamed",
                                               location={"lat": 10.001, "lon": 10.001})]))
    assert counts(resp) == (0, 1, 0, 0)
    assert get(catalog, tokens, "st-node-4242").json["name"] == "Node 4242"
    assert get(catalog, tokens, "st-way-4242").json["name"] == "Way 4242 renamed"

    # Deleting node/4242 keeps way/4242 and relation/4242.
    resp = catalog.request("POST", BATCH, token=tokens["import"],
                           body=batch(deletes=[{"osm_type": "node", "osm_id": 4242}]))
    assert counts(resp) == (0, 0, 0, 1)
    assert get(catalog, tokens, "st-node-4242").status == 404
    assert get(catalog, tokens, "st-way-4242").status == 200
    assert get(catalog, tokens, "st-relation-4242").status == 200


def test_repeated_delivery_is_idempotent(catalog, tokens):
    items = [station("node", 5001), station("node", 5002, fuel_types=["diesel", "petrol"])]
    first = counts(catalog.request("POST", BATCH, token=tokens["import"], body=batch(items)))
    again = counts(catalog.request("POST", BATCH, token=tokens["import"], body=batch(items)))
    assert first == (2, 0, 0, 0)
    assert again == (0, 0, 2, 0)
    # Order of fuel types and duplicates are not a change.
    reordered = [station("node", 5002, fuel_types=["petrol", "diesel", "petrol"])]
    assert counts(catalog.request("POST", BATCH, token=tokens["import"],
                                  body=batch(reordered))) == (0, 0, 1, 0)
    # Deleting twice: the second delivery deletes nothing and is not an error.
    gone = [{"osm_type": "node", "osm_id": 5001}]
    assert counts(catalog.request("POST", BATCH, token=tokens["import"],
                                  body=batch(deletes=gone))) == (0, 0, 0, 1)
    assert counts(catalog.request("POST", BATCH, token=tokens["import"],
                                  body=batch(deletes=gone))) == (0, 0, 0, 0)


@pytest.mark.parametrize("field,value", [
    ("name", "Renamed"), ("brand", None), ("location", {"lat": 10.0005, "lon": 10.0}),
    ("fuel_types", ["petrol", "lpg"]), ("opening_hours", "24/7"), ("timezone", "Europe/Bucharest"),
])
def test_each_field_change_updates_the_record(catalog, tokens, field, value):
    osm_id = 6000 + ["name", "brand", "location", "fuel_types", "opening_hours", "timezone"].index(field)
    sid = f"st-node-{osm_id}"
    counts(catalog.request("POST", BATCH, token=tokens["import"], body=batch([station("node", osm_id)])))
    resp = catalog.request("POST", BATCH, token=tokens["import"],
                           body=batch([station("node", osm_id, **{field: value})]))
    assert counts(resp) == (0, 1, 0, 0)
    stored = get(catalog, tokens, sid).json
    assert stored[field] == (sorted(value) if field == "fuel_types" else value)


def test_new_station_is_found_by_radius_after_update(catalog, tokens):
    """The update path feeds the search path: what import writes, the driver finds."""
    counts(catalog.request("POST", BATCH, token=tokens["import"],
                           body=batch([station("node", 7001, location={"lat": 11.0, "lon": 11.0})])))
    found = catalog.request("GET", "/v1/stations?lat=11.0&lon=11.0&radius_m=10", token=tokens["user"])
    assert [s["station_id"] for s in found.json["stations"]] == ["st-node-7001"]
    assert found.json["stations"][0]["distance_m"] == 0


@pytest.mark.parametrize("who,status,code", [
    ("planner", 403, "forbidden_role"),     # valid service token, not allowed to write
    ("trip", 403, "forbidden_role"),
    ("user", 401, "token_invalid"),         # user token: wrong audience for /internal
    ("import_as_user_aud", 401, "token_invalid"),
    ("expired", 401, "token_expired"),
    ("foreign", 401, "token_invalid"),      # signed by a key the JWKS does not know
    (None, 401, "token_missing"),
])
def test_batch_rights(catalog, tokens, contract, who, status, code):
    resp = catalog.request("POST", BATCH, token=tokens.get(who) if who else None,
                           body=batch([station("node", 8001)]))
    assert (resp.status, resp.code) == (status, code)
    assert not list(contract(BATCH, "POST", status).iter_errors(resp.json))
    assert get(catalog, tokens, "st-node-8001").status == 404  # nothing was written


@pytest.mark.parametrize("path,method,body", [
    ("/internal/v1/stations/corridor", "POST",
     {"geometry": {"type": "LineString", "coordinates": [[27.7, 47.0], [27.7, 46.7]]}, "buffer_m": 1000}),
])
def test_corridor_needs_a_service_token(catalog, tokens, path, method, body):
    assert catalog.request(method, path, token=tokens["user"], body=body).status == 401
    assert catalog.request(method, path, body=body).code == "token_missing"
    assert catalog.request(method, path, token=tokens["import"], body=body).status == 200


def test_search_needs_a_user_token(catalog, tokens):
    path = "/v1/stations?lat=47.1585&lon=27.6014&radius_m=1000"
    assert catalog.request("GET", path).code == "token_missing"
    assert catalog.request("GET", path, token=tokens["planner"]).code == "token_invalid"
    assert catalog.request("GET", path, token=tokens["expired"]).code == "token_expired"


@pytest.mark.parametrize("name,body,status,code", [
    ("duplicate key in one batch", batch([station("node", 9001), station("node", 9001)]), 422, "validation_failed"),
    ("upsert and delete of one key", batch([station("node", 9002)], [{"osm_type": "node", "osm_id": 9002}]), 422, "validation_failed"),
    ("unknown osm_type", batch([station("area", 9003)]), 422, "validation_failed"),
    ("osm_id 0", batch([station("node", 0)]), 422, "validation_failed"),
    ("osm_id as string", batch([station("node", "9004")]), 400, "bad_request"),
    ("lat 91", batch([station("node", 9005, location={"lat": 91, "lon": 10})]), 422, "validation_failed"),
    ("lat as string", batch([station("node", 9006, location={"lat": "10", "lon": 10})]), 400, "bad_request"),
    ("empty fuel list", batch([station("node", 9007, fuel_types=[])]), 422, "validation_failed"),
    ("unknown fuel", batch([station("node", 9008, fuel_types=["kerosene"])]), 422, "validation_failed"),
    ("unknown time zone", batch([station("node", 9009, timezone="Mars/Olympus")]), 422, "validation_failed"),
    ("brand missing (must be null or string)", batch([{k: v for k, v in station("node", 9010).items() if k != "brand"}]), 422, "validation_failed"),
    ("unknown field", batch([{**station("node", 9011), "price": 7.5}]), 400, "unknown_field"),
    ("import_id not a uuid", {**batch([station("node", 9012)]), "import_id": "x"}, 400, "bad_request"),
    ("1001 items", batch([station("node", 10000 + i) for i in range(1001)]), 422, "validation_failed"),
    ("osm_id 2**63 (above bigint)", batch([station("node", 2**63)]), 422, "validation_failed"),
    ("import_id in upper case (contract pattern)", {**batch([station("node", 9013)]),
                                                    "import_id": str(uuid.uuid4()).upper()}, 400, "bad_request"),
])
def test_batch_rejects_bad_input_and_writes_nothing(catalog, tokens, contract, name, body, status, code):
    resp = catalog.request("POST", BATCH, token=tokens["import"], body=body)
    assert (resp.status, resp.code) == (status, code), name
    assert not list(contract(BATCH, "POST", status).iter_errors(resp.json))
    for item in body["upserts"][:3]:
        if isinstance(item.get("osm_id"), int) and item.get("osm_type") in ("node", "way", "relation"):
            assert get(catalog, tokens, f"st-{item['osm_type']}-{item['osm_id']}").status == 404


def test_batch_of_1000_items_fits_the_db_deadline(catalog, tokens):
    items = [station("node", 20000 + i, location={"lat": 12.0 + i / 10000, "lon": 12.0})
             for i in range(1000)]
    assert counts(catalog.request("POST", BATCH, token=tokens["import"], body=batch(items))) == (1000, 0, 0, 0)
    assert counts(catalog.request("POST", BATCH, token=tokens["import"], body=batch(items))) == (0, 0, 1000, 0)


def test_data_survives_catalog_restart(catalog, jwks_url, tokens):
    """Stop the process, start a new one on the same DB: stations and their keys remain."""
    before = catalog.request("GET", "/v1/stations?bbox=27.5,47.1,27.7,47.2", token=tokens["user"]).json
    way = get(catalog, tokens, "st-way-42").json
    catalog.stop()
    catalog.start()
    after = catalog.request("GET", "/v1/stations?bbox=27.5,47.1,27.7,47.2", token=tokens["user"]).json
    assert after == before and len(after["stations"]) == 6
    assert get(catalog, tokens, "st-way-42").json == way
    assert get(catalog, tokens, "st-node-42").json["name"] == "MOL Nicolina"


def test_batch_callers_come_from_configuration(migrated, jwks_url, tokens):
    """CATALOG_BATCH_CALLERS is configuration: a process that allows svc:planner lets it write."""
    other = Catalog(jwks_url, DB_URL, batch_callers="svc:planner").start()
    try:
        resp = other.request("POST", BATCH, token=tokens["planner"], body=batch([station("node", 30001)]))
        assert counts(resp) == (1, 0, 0, 0)
        assert other.request("POST", BATCH, token=tokens["import"],
                             body=batch([station("node", 30002)])).code == "forbidden_role"
    finally:
        other.stop()


def test_largest_osm_id_is_stored_exactly(catalog, tokens):
    """Upper bound of the contract (bigint 2**63-1): stored and returned without rounding."""
    big = 2**63 - 1
    assert counts(catalog.request("POST", BATCH, token=tokens["import"],
                                  body=batch([station("way", big)]))) == (1, 0, 0, 0)
    got = get(catalog, tokens, f"st-way-{big}")
    assert (got.status, got.json["osm_id"]) == (200, big)
    assert counts(catalog.request("POST", BATCH, token=tokens["import"],
                                  body=batch(deletes=[{"osm_type": "way", "osm_id": big}]))) == (0, 0, 0, 1)
