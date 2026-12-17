"""trip over HTTP on a live process (B6, #7): first the selection survives a restart, then GPS.

Order of the Issue: (1) save the owner's trip with one selected station and read it back after
the process restarted; (2) three synthetic GPS points before and after the exit, the miss
threshold, GPS noise, a deviation from the route and the manual fuel correction.
"""
from __future__ import annotations

import time

from conftest import (USER_A, Planner, Service, dest, fact, on_line, schema_errors, token,
                      wait_for, wait_ready)


def create(stand, **kw):
    selected = kw.pop("selected", None)
    plan_id = stand.new_plan(**kw)
    body = {"plan_id": plan_id} | ({"selected_station_id": selected} if selected else {})
    return stand.trip.request("POST", "/v1/trips", tok=stand.a, body=body), plan_id


def point(seq, along, cross, acc, hhmm, **extra):
    lat, lon = on_line(along, cross)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": acc,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


# --- (1) one selected station survives a restart ---------------------------------------------

def test_selection_is_stored_and_survives_a_restart(stand):
    r, plan_id = create(stand, selected="st-node-170")
    assert r.status == 201, r.json
    t = r.json
    assert (t["status"], t["route_version"], t["selected_station_id"], t["display"]["status_text"]) == \
        ("active", 1, "st-node-170", "В пути")
    assert t["plan_id"] == plan_id and t["watch_station_id"] is None and t["candidates"] == []
    assert t["fuel_estimate_l"] == 25 and t["pending"] is None and t["applied_event_id"] is None
    # trip asked planner for the driver: service token + X-On-Behalf-Of = driver
    assert Planner.seen[-1]["x-on-behalf-of"] == USER_A
    before = stand.trip.request("GET", f"/v1/trips/{t['trip_id']}", tok=stand.a)
    stand.trip.stop()
    stand.trip.start()
    wait_ready(stand.trip)
    after = stand.trip.request("GET", f"/v1/trips/{t['trip_id']}", tok=stand.a)
    assert before.status == after.status == 200 and before.json == after.json
    row = stand.sql("SELECT status, route_version, selected_station_id FROM trips WHERE trip_id = %s",
                    (t["trip_id"],))
    assert row == [("active", 1, "st-node-170")]
    fact("выбор st-node-170 после перезапуска trip", "тот же ответ GET, строка в trip_db",
         f"GET {after.status} {after.json['status']} v{after.json['route_version']} "
         f"{after.json['selected_station_id']}; БД {row}")


def test_status_by_plan_status(stand):
    r, _ = create(stand)
    assert (r.json["status"], r.json["watch_station_id"], r.json["display"]["status_text"]) == \
        ("awaiting_selection", "st-node-170", "Выберите АЗС")
    assert [c["station_id"] for c in r.json["candidates"]] == ["st-node-170", "st-node-2001", "st-node-240"]
    assert r.json["candidates"][0]["hours_text"] == "круглосуточно"
    r, _ = create(stand, status="reachable_without_stop")
    assert (r.json["status"], r.json["watch_station_id"], r.json["display"]["status_text"]) == \
        ("active", None, "Топлива хватает до финиша")
    assert r.json["candidates"]  # stations along the way, only to look at
    r, _ = create(stand, status="no_suitable_stations")
    assert r.json["status"] == "no_suitable_stations" and r.json["candidates"] == []
    assert r.json["no_suitable_reason"]["code"] == "all_beyond_range"
    assert r.json["display"]["reason_text"] == "Все станции дальше запаса хода."


def test_select_stop_and_version_check(stand):
    r, _ = create(stand)
    tid = r.json["trip_id"]
    bad = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-2001", "expected_route_version": 2})
    assert (bad.status, bad.code) == (409, "version_conflict")
    bad = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                             body={"station_id": "st-node-120", "expected_route_version": 1})
    assert (bad.status, bad.code) == (422, "validation_failed")  # excluded, not a candidate
    ok = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                            body={"station_id": "st-node-2001", "expected_route_version": 1})
    assert (ok.status, ok.json["status"], ok.json["selected_station_id"], ok.json["route_version"]) == \
        (200, "active", "st-node-2001", 1)


# --- errors, access, configuration ----------------------------------------------------------

def test_access_and_input_errors(stand):
    r, plan_id = create(stand, selected="st-node-170")
    tid = r.json["trip_id"]
    assert stand.trip.request("GET", f"/v1/trips/{tid}").code == "token_missing"
    foreign = stand.trip.request("GET", f"/v1/trips/{tid}", tok=stand.b)
    missing = stand.trip.request("GET", "/v1/trips/00000000-0000-4000-8000-000000000000", tok=stand.a)
    assert foreign.status == missing.status == 404
    assert {k: v for k, v in foreign.json.items() if k not in ("request_id", "instance")} == \
        {k: v for k, v in missing.json.items() if k not in ("request_id", "instance")}
    # another driver's plan is 404 from planner itself (X-On-Behalf-Of)
    other = stand.new_plan(owner="someone-else")
    r = stand.trip.request("POST", "/v1/trips", tok=stand.a, body={"plan_id": other})
    assert (r.status, r.code) == (404, "plan_not_found")
    r = stand.trip.request("POST", "/v1/trips", tok=stand.a, body={"plan_id": plan_id, "owner_id": "x"})
    assert (r.status, r.code) == (400, "owner_id_forbidden")
    r = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": plan_id, "selected_station_id": "st-node-120"})
    assert (r.status, r.code) == (422, "validation_failed")
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(1, 1000, 0, 5, "08:01") | {"lat": 91})
    assert (r.status, r.code) == (422, "validation_failed")
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(1, 1000, 0, 5, "08:01") | {"seq": "1"})
    assert (r.status, r.code) == (400, "bad_request")
    r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                           body=point(1, 1000, 0, 5, "08:01") | {"recorded_at": "2026-12-15T08:01:00"})
    assert (r.status, r.code) == (422, "validation_failed")  # no offset


def test_planner_failures_are_dependency_errors(stand):
    plan_id = stand.new_plan()
    try:
        Planner.mode = "down"
        r = stand.trip.request("POST", "/v1/trips", tok=stand.a, body={"plan_id": plan_id})
        assert (r.status, r.code) == (502, "planner_error")
        Planner.mode = "slow"
        started = time.monotonic()
        r = stand.trip.request("POST", "/v1/trips", tok=stand.a, body={"plan_id": plan_id})
        assert (r.status, r.code) == (504, "planner_timeout") and time.monotonic() - started < 3
    finally:
        Planner.mode = "pass"


def test_health_ready_openapi_and_logs(stand):
    assert stand.trip.request("GET", "/health").json == {"status": "ok", "service": "trip"}
    r = wait_ready(stand.trip)
    assert r.status == 200 and r.json["checks"] == {"database": "up", "broker": "up"}
    doc = stand.trip.request("GET", "/openapi.json").json
    assert set(doc["paths"]) == {"/v1/trips", "/v1/trips/{trip_id}", "/v1/trips/{trip_id}/selected-stop",
                                 "/v1/trips/{trip_id}/positions", "/v1/trips/{trip_id}/replan",
                                 "/health", "/ready"}
    rid = "0c6e5d2a-4b7f-4e1a-9c3d-2f8b6a1e7d05"
    r = stand.trip.request("GET", "/v1/trips/00000000-0000-4000-8000-000000000000", tok=stand.a,
                           headers={"X-Request-ID": rid})
    assert r.headers["X-Request-ID"] == rid and r.json["request_id"] == rid
    lines = [ln for ln in stand.trip.log_lines() if ln.get("request_id") == rid]
    assert lines and all({"timestamp", "service", "level", "request_id", "message"} <= set(ln) for ln in lines)
    text = stand.trip.log_path.read_text()
    assert stand.env["TRIP_CLIENT_SECRET"] not in text and "Bearer " not in text
    assert stand.env["RABBITMQ_URL"].split("@")[0].split(":")[-1] not in text  # broker password


def test_db_down_is_503_and_not_ready(stand):
    svc = Service({**stand.env, "DATABASE_URL": "postgresql://trip_svc:x@127.0.0.1:1/trip_db"}).start()
    try:
        ready = svc.request("GET", "/ready")
        assert ready.status == 503 and ready.json["checks"]["database"] == "down"
        r = svc.request("GET", "/v1/trips/00000000-0000-4000-8000-000000000000", tok=stand.a)
        assert (r.status, r.code) == (503, "database_unavailable")
    finally:
        svc.stop()


def test_broker_down_keeps_trip_working_and_ends_in_a_final_error(stand):
    """No broker: /ready stays 200 with broker=down, GPS is accepted, the StopMissed waits in
    trip_db, and the watchdog ends the wait with replan_failed instead of waiting forever."""
    stand.trip.stop()  # the only trip process now has no broker (same trip_db)
    svc = Service({**stand.env, "RABBITMQ_URL": "amqp://frp:x@127.0.0.1:1/frp",
                   "TRIP_REPLAN_TIMEOUT_S": "2"}).start()
    try:
        r = svc.request("GET", "/ready")
        assert (r.status, r.json["checks"]) == (200, {"database": "up", "broker": "down"})
        plan_id = stand.new_plan()
        t = svc.request("POST", "/v1/trips", tok=stand.a,
                        body={"plan_id": plan_id, "selected_station_id": "st-node-170"}).json
        for p in (point(1, 170_500, 10, 5, "10:30"), point(2, 170_700, 10, 5, "10:31")):
            r = svc.request("POST", f"/v1/trips/{t['trip_id']}/positions", tok=stand.a, body=p)
        assert (r.status, r.json["status"]) == (202, "replanning")
        unsent = stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s AND published_at IS NULL",
                           (t["trip_id"],))[0][0]
        final = wait_for(lambda: (g := svc.request("GET", f"/v1/trips/{t['trip_id']}", tok=stand.a).json)
                         and g["status"] == "replan_failed" and g, timeout=10)
        assert final and final["last_error"]["code"] == "replan_timeout"
        assert final["display"]["status_text"] == "Не удалось рассчитать маршрут"
        fact("брокер недоступен, пропуск", "/ready 200 broker=down, StopMissed ждёт в outbox, через 2 с replan_failed",
             f"outbox неотправленных {unsent}, итог {final['status']} {final['last_error']['code']}")
        assert stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s AND published_at IS NULL",
                         (t["trip_id"],))[0][0] == 1  # still waiting, nothing lost
    finally:
        svc.stop()
        stand.trip.start()
        wait_ready(stand.trip)
    # the trip process with a broker publishes what was left in the outbox
    assert wait_for(lambda: stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s AND published_at IS NULL",
                                      (t["trip_id"],))[0][0] == 0, timeout=10)
    stand.bus.purge()


# --- (2) GPS: three points, threshold, noise, deviation, manual fuel -------------------------

def test_three_points_noise_and_the_miss(stand):
    stand.bus.purge()
    r, plan_id = create(stand, selected="st-node-170")
    tid = r.json["trip_id"]
    url = f"/v1/trips/{tid}/positions"
    rid = "6a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2ba004"
    p1 = stand.trip.request("POST", url, tok=stand.a, body=point(1, 169_400, 20, 12, "10:28"))
    noisy = {"seq": 2, "lat": 45.6390, "lon": 27.2410, "accuracy_m": 85, "recorded_at": "2026-12-15T10:31:00+02:00"}
    p1n = stand.trip.request("POST", url, tok=stand.a, body=noisy)
    p2 = stand.trip.request("POST", url, tok=stand.a, body=point(3, 170_550, 30, 15, "10:33"))
    p3 = stand.trip.request("POST", url, tok=stand.a, body=point(4, 171_200, 25, 10, "10:36"),
                            headers={"X-Request-ID": rid})
    assert (p1.status, p1.json["position_result"], p1.json["miss_counter"]) == (200, "accepted", 0)
    # test points are placed on a sphere, trip measures on the WGS 84 ellipsoid (as the catalog):
    # 169.4 km differ by ~8 m (0.005 %), far below the 100/150/500 m thresholds
    assert abs(p1.json["last_position"]["along_m"] - 169_400) < 15
    assert (p1n.status, p1n.json["position_result"], p1n.json["miss_counter"]) == (200, "noise", 0)
    assert (p2.status, p2.json["position_result"], p2.json["miss_counter"]) == (200, "accepted", 1)
    t = p3.json
    assert p3.status == 202 and (t["status"], t["route_version"], t["miss_counter"]) == ("replanning", 2, 2)
    assert (t["selected_station_id"], t["missed_station_id"], t["watch_station_id"]) == \
        (None, "st-node-170", "st-node-2001")
    assert t["pending"]["route_version"] == 2 and t["display"]["status_text"] == "Идёт пересчёт"
    assert t["pending"]["behind_station_ids"] == ["st-node-100", "st-node-120", "st-node-170"]
    assert abs(t["fuel_estimate_l"] - 13.016) < 0.001 and t["display"]["fuel_estimate"] == "≈13.0 л (оценка)"
    # the same transaction wrote version 2 and the outbox row; the relay published it (confirm)
    rows = stand.sql("SELECT route_version, event_type, routing_key FROM outbox WHERE trip_id = %s", (tid,))
    assert rows == [(2, "StopMissed.v1", "trip.stop_missed.v1")]
    sm = stand.bus.stop_missed()
    assert schema_errors("StopMissed.v1", sm) == []
    assert (sm["trip_id"], sm["route_version"], sm["event_id"], sm["request_id"]) == \
        (tid, 2, t["pending"]["event_id"], rid)
    assert (sm["trigger"], sm["missed_station_id"], sm["source_plan_id"], sm["owner_sub"]) == \
        ("stop_missed", "st-node-170", plan_id, USER_A)
    assert sm["fuel"]["source"] == "estimated" and abs(sm["fuel"]["fuel_l"] - 13.016) < 0.001
    assert abs(sm["remaining_route_distance_m"] - 228_800) < 15  # sphere vs ellipsoid, see above
    assert sm["constraints"]["reserve_l"] == 5 and sm["destination"]["lat"] > 43
    assert wait_for(lambda: stand.sql("SELECT published_at IS NOT NULL FROM outbox WHERE trip_id = %s",
                                      (tid,))[0][0])
    # a repeated seq returns the earlier result (rest.md: 202 and counter 2) and changes nothing
    again = stand.trip.request("POST", url, tok=stand.a, body=point(4, 171_200, 25, 10, "10:36"))
    assert (again.status, again.json["position_result"], again.json["route_version"], again.json["miss_counter"]) \
        == (202, "duplicate", 2, 2)
    assert stand.sql("SELECT count(*) FROM positions WHERE trip_id = %s", (tid,))[0][0] == 4
    lines = [ln for ln in stand.trip.log_lines() if ln.get("request_id") == rid and "stop_missed" in ln.get("message", "")]
    assert lines and lines[0]["trip_id"] == tid and lines[0]["event_id"] == sm["event_id"]
    fact("P1, P1' (85 м), P2, P3 после съезда st-node-170", "noise, счётчик 0→1→2, 202 replanning v2, StopMissed",
         f"{p1n.json['position_result']}, {p1.json['miss_counter']}→{p2.json['miss_counter']}→{t['miss_counter']}, "
         f"{p3.status} {t['status']} v{t['route_version']}, топливо {t['fuel_estimate_l']} л, "
         f"позади {t['pending']['behind_station_ids']}, event_id {sm['event_id']}")


def test_deviation_from_the_route_is_not_a_miss(stand):
    stand.bus.purge()
    r, _ = create(stand, selected="st-node-170")
    tid = r.json["trip_id"]
    url = f"/v1/trips/{tid}/positions"
    a = stand.trip.request("POST", url, tok=stand.a, body=point(1, 170_600, 400, 8, "10:30"))
    b = stand.trip.request("POST", url, tok=stand.a, body=point(2, 170_800, 420, 8, "10:31"))
    assert (a.status, a.json["status"]) == (200, "active")
    assert (b.status, b.json["status"], b.json["route_version"], b.json["display"]["status_text"]) == \
        (200, "off_route", 1, "Вы отклонились от маршрута")
    assert stand.sql("SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0] == 0  # no StopMissed
    r = stand.trip.request("POST", f"/v1/trips/{tid}/replan", tok=stand.a, body={"expected_route_version": 1})
    assert (r.status, r.code) == (409, "invalid_state")
    r = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                           body={"station_id": "st-node-2001", "expected_route_version": 1})
    assert (r.status, r.code) == (422, "validation_failed")  # a new plan is required
    # the new plan is the one POST /v1/plans gives from where the driver is (rest.md; review D3)
    here = (b.json["last_position"]["lat"], b.json["last_position"]["lon"])
    new_plan = stand.new_plan(origin=here, start_offset=170_800, fuel_l=b.json["fuel_estimate_l"])
    r = stand.trip.request("PUT", f"/v1/trips/{tid}/selected-stop", tok=stand.a,
                           body={"station_id": "st-node-2001", "expected_route_version": 1, "plan_id": new_plan})
    assert (r.status, r.json["status"], r.json["route_version"], r.json["plan_id"]) == (200, "active", 2, new_plan)
    fact("две точки в 400 м от трассы", "off_route без StopMissed; новый план → active v2",
         f"{b.json['status']}, outbox 0; затем {r.json['status']} v{r.json['route_version']}")


def test_manual_fuel_correction(stand):
    stand.bus.purge()
    r, _ = create(stand, selected="st-node-240")
    tid = r.json["trip_id"]
    url = f"/v1/trips/{tid}/positions"
    a = stand.trip.request("POST", url, tok=stand.a, body=point(1, 100_000, 5, 5, "09:15"))
    assert abs(a.json["fuel_estimate_l"] - 18.0) < 0.001  # 25 − 100 × 0.07
    b = stand.trip.request("POST", url, tok=stand.a, body=point(2, 110_000, 5, 5, "09:22", fuel_l_manual=20))
    assert b.json["fuel_estimate_l"] == 20 and b.json["display"]["fuel_estimate"] == "≈20.0 л (введено вручную)"
    c = stand.trip.request("POST", url, tok=stand.a, body=point(3, 130_000, 5, 5, "09:37"))
    assert abs(c.json["fuel_estimate_l"] - 18.6) < 0.001 and c.json["display"]["fuel_estimate"].endswith("(оценка)")
    big = stand.trip.request("POST", url, tok=stand.a, body=point(4, 131_000, 5, 5, "09:38", fuel_l_manual=50.5))
    assert (big.status, big.code) == (422, "validation_failed")
    fact("ручная поправка 20 л на 110 км", "оценка 20.0, через 20 км 18.6; 50.5 л > бака → 422",
         f"{a.json['fuel_estimate_l']} → {b.json['fuel_estimate_l']} → {c.json['fuel_estimate_l']}; {big.status}")


def test_noise_kinds_over_http(stand):
    r, _ = create(stand, selected="st-node-240")
    url = f"/v1/trips/{r.json['trip_id']}/positions"
    seq = iter(range(1, 100))
    res = [stand.trip.request("POST", url, tok=stand.a, body=point(next(seq), *args)).json["position_result"]
           for args in ((150_000, 5, 5, "10:00"), (150_100, 5, 5, "10:00"),      # same time
                        (160_000, 5, 5, "10:02"),                                # 300 km/h
                        (149_500, 5, 5, "10:03"),                                # 500 m back
                        (151_000, 5, 5, "10:04"))]
    assert res == ["accepted", "noise", "noise", "noise", "accepted"]
    lat, lon = dest(on_line(152_000), 290, 10)
    r = stand.trip.request("POST", url, tok=stand.a,
                           body={"seq": 99, "lat": lat, "lon": lon, "accuracy_m": 50.5,
                                 "recorded_at": "2026-12-15T10:05:00+02:00"})
    assert r.json["position_result"] == "noise"


def test_token_of_another_user_cannot_post_points(stand):
    r, _ = create(stand, selected="st-node-170")
    p = stand.trip.request("POST", f"/v1/trips/{r.json['trip_id']}/positions", tok=token("intruder"),
                           body=point(1, 1000, 0, 5, "08:01"))
    assert (p.status, p.code) == (404, "trip_not_found")
