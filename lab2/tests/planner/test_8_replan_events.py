"""planner's queue messages without a broker (B6, #7): StopMissed.v1 is read exactly as the contract
says, PlanReady.v1 built from a real plan passes the contract's JSON Schema, failures map to the
contract codes. The broker path itself (lease, fencing, crash before ACK, retries, DLQ) is
`make e2e` on separate processes and a real RabbitMQ.
"""
from __future__ import annotations

import copy
import json
import sys
import uuid
from decimal import Decimal

import pytest
from conftest import CONTRACTS, DIRS, INTERNAL_AUD, USER_A, make_token, plan_body
from jsonschema import Draft202012Validator

sys.path.insert(0, str(DIRS["planner"]))
from app.replan import FAILED_CODES, StopMissedIn, Worker, failure_code  # noqa: E402
from frp_platform.errors import ProblemError  # noqa: E402

EVENTS = CONTRACTS.parent / "events"
EXAMPLES = CONTRACTS.parent / "examples"
PLAN_READY = Draft202012Validator(json.loads((EVENTS / "PlanReady.v1.schema.json").read_text(encoding="utf-8")))
STOP_MISSED = json.loads((EXAMPLES / "event-StopMissed.v1.json").read_text(encoding="utf-8"))


def parse(event: dict) -> StopMissedIn:
    return StopMissedIn.model_validate(json.loads(json.dumps(event), parse_float=Decimal))


@pytest.mark.parametrize("name", ["event-StopMissed.v1.json", "event-StopMissed.v1-v3.json"])
def test_contract_examples_are_read(name):
    ev = parse(json.loads((EXAMPLES / name).read_text(encoding="utf-8")))
    assert ev.event_type == "StopMissed.v1" and ev.route_version >= 2
    assert isinstance(ev.fuel.fuel_l, Decimal)  # exact decimal text, as in POST /v1/plans


@pytest.mark.parametrize("label, change", [
    ("other version", lambda e: e.update(event_type="StopMissed.v2")),
    ("unknown field", lambda e: e.update(extra=1)),
    ("missing field", lambda e: e.pop("constraints")),
    ("route_version 1", lambda e: e.update(route_version=1)),
    ("stop_missed without missed station", lambda e: e.update(missed_station_id=None)),
    ("fuel as a string", lambda e: e["fuel"].update(fuel_l="10.9")),
    ("upper-case uuid", lambda e: e.update(trip_id=e["trip_id"].upper())),
    ("negative along", lambda e: e["position"].update(along_m=-1)),
])
def test_messages_outside_the_schema_are_refused(label, change):
    ev = copy.deepcopy(STOP_MISSED)
    change(ev)
    with pytest.raises(Exception):  # pydantic ValidationError → reject → .dlq
        parse(ev)


def test_manual_retry_may_have_no_missed_station():
    ev = copy.deepcopy(STOP_MISSED) | {"trigger": "manual_retry", "missed_station_id": None}
    assert parse(ev).missed_station_id is None


def test_failure_codes_are_the_contract_ones():
    assert failure_code(ProblemError(422, "no_route", "")) == ("no_route", True)
    assert failure_code(ProblemError(504, "routing_timeout", "")) == ("routing_timeout", False)
    assert failure_code(ProblemError(502, "partial_dependency_failure", "")) == ("partial_dependency_failure", False)
    assert failure_code(ProblemError(404, "vehicle_not_found", "")) == ("vehicle_error", True)
    assert failure_code(ProblemError(503, "not_ready", "")) == ("routing_error", False)
    assert failure_code(RuntimeError("bug")) == ("attempts_exhausted", False)
    schema_codes = set(PLAN_READY.schema["$defs"]["failed_code"]["enum"])
    assert FAILED_CODES == schema_codes


def test_plan_ready_from_a_real_plan_passes_the_schema(stand, tokens):
    # a real plan of the stand (25 l, stop_required) read the way trip reads it
    r = stand.planner.request("POST", "/v1/plans", token=tokens["a"], body=plan_body())
    assert r.status == 200
    full = stand.planner.request("GET", f"/internal/v1/plans/{r.json['plan_id']}",
                                 token=make_token("svc:trip", INTERNAL_AUD),
                                 headers={"X-On-Behalf-Of": USER_A}).json
    ev = parse(copy.deepcopy(STOP_MISSED) | {"owner_sub": USER_A})
    worker = Worker(db=None, compute=None, store_plan=None, plan_in=None, loop_ref=lambda: None,
                    relay_ref=lambda: None, timezone="Europe/Bucharest", lease_s=15,
                    delays_ms=[5000, 30000], busy_ms=5000, db_retry_ms=30000, fault=None)
    # mark two stations as behind the position, as planner does for behind_station_ids
    for e in full["excluded"][:2]:
        e["reasons"] = ["behind_position"]
    ready = worker.plan_ready(ev, 1, full)
    assert [e.message for e in PLAN_READY.iter_errors(ready)] == []
    assert ready["causation_event_id"] == ev.event_id and ready["request_id"] == ev.request_id
    assert ready["result"]["route"]["geometry_polyline"] and ready["result"]["candidates"]
    assert all(e["offset_along_route_m"] == 0 for e in ready["result"]["excluded"]
               if "behind_position" in e["reasons"])
    failed = worker.plan_ready_failed(ev, 3, "attempts_exhausted")
    assert [e.message for e in PLAN_READY.iter_errors(failed)] == []
    assert (failed["plan_id"], failed["result"], failed["completeness"]) == (None, None, None)
    assert uuid.UUID(ready["event_id"]) != uuid.UUID(failed["event_id"])
