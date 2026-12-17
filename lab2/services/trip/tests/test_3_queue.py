"""trip on the queue (B6, #7): PlanReady.v1 is applied once and only to the waiting version.

The test plays planner on the real broker: it reads the StopMissed.v1 trip published and sends
PlanReady.v1 answers — the right one, the same one again, another one for the same version, a
late one for an old version, a failed one, a broken one. Proof by API and by trip_db rows.
"""
from __future__ import annotations

import uuid

from conftest import fact, on_line, plan_ready, schema_errors, wait_for


def missed_trip(stand, selected="st-node-170"):
    """A trip whose selected station was just passed: replanning, route_version 2."""
    stand.bus.purge()
    plan_id = stand.new_plan()
    t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                           body={"plan_id": plan_id, "selected_station_id": selected}).json
    for seq, along, hhmm in ((1, 170_500, "10:30"), (2, 170_800, "10:31")):
        lat, lon = on_line(along, 10)
        r = stand.trip.request("POST", f"/v1/trips/{t['trip_id']}/positions", tok=stand.a,
                               body={"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
                                     "recorded_at": f"2026-12-15T{hhmm}:00+02:00"})
    assert r.status == 202
    return t["trip_id"], stand.bus.stop_missed()


def get(stand, tid):
    return stand.trip.request("GET", f"/v1/trips/{tid}", tok=stand.a).json


def applications(stand, tid):
    return stand.sql("SELECT route_version, plan_ready_status FROM plan_applications WHERE trip_id = %s"
                     " ORDER BY route_version", (tid,))


def inbox(stand, tid):
    return stand.sql("SELECT route_version, outcome FROM inbox WHERE trip_id = %s ORDER BY received_at", (tid,))


def until_inbox(stand, tid, n):
    return wait_for(lambda: len(inbox(stand, tid)) >= n, timeout=10)


def test_plan_ready_applied_once_then_duplicates_and_late_answers_change_nothing(stand):
    tid, sm = missed_trip(stand)
    waiting = get(stand, tid)
    assert waiting["status"] == "replanning" and waiting["display"]["status_text"] == "Идёт пересчёт"
    pr = plan_ready(sm)
    assert schema_errors("PlanReady.v1", pr) == []
    stand.bus.publish(pr)
    assert until_inbox(stand, tid, 1)
    done = get(stand, tid)
    assert (done["status"], done["route_version"], done["plan_id"], done["applied_event_id"]) == \
        ("awaiting_selection", 2, pr["plan_id"], pr["event_id"])
    assert done["watch_station_id"] == "st-node-240" and done["pending"] is None
    assert [c["station_id"] for c in done["candidates"]] == ["st-node-240"]
    assert done["last_position"]["along_m"] < 5  # reprojected onto the new geometry
    assert abs(done["fuel_estimate_l"] - sm["fuel"]["fuel_l"]) < 0.01  # base = result.fuel_l
    db_after = (applications(stand, tid), stand.sql("SELECT status, route_version, plan_id FROM trips"
                                                    " WHERE trip_id = %s", (tid,)))
    # 1) the very same PlanReady again (redelivery): inbox
    stand.bus.publish(pr)
    # 2) another PlanReady for the same version (planner recalculated after a crash)
    stand.bus.publish(plan_ready(sm, attempt=2))
    # 3) a late PlanReady for version 1 (stale)
    stand.bus.publish(plan_ready({**sm, "route_version": 1}))
    assert until_inbox(stand, tid, 3)
    assert get(stand, tid) == done
    assert (applications(stand, tid), stand.sql("SELECT status, route_version, plan_id FROM trips"
                                                " WHERE trip_id = %s", (tid,))) == db_after
    assert applications(stand, tid) == [(2, "ready")]
    assert inbox(stand, tid) == [(2, "applied"), (2, "duplicate_plan_ready"), (1, "stale_plan_ready")]
    logs = " ".join(ln.get("message", "") for ln in stand.trip.log_lines() if ln.get("trip_id") == tid)
    assert "plan_ready_applied" in logs and "duplicate_plan_ready" in logs and "stale_plan_ready" in logs
    fact("PlanReady v2 ×1, тот же ещё раз, другой для v2, поздний для v1",
         "одно применение (plan_applications v2 = 1), остальное — лог и ACK",
         f"plan_applications {applications(stand, tid)}, inbox {inbox(stand, tid)}, GET без изменений")


def test_failed_plan_ready_then_manual_retry(stand):
    tid, sm = missed_trip(stand)
    stand.bus.publish(plan_ready(sm, status="failed", attempt=3))
    assert until_inbox(stand, tid, 1)
    t = get(stand, tid)
    assert (t["status"], t["last_error"]["code"], t["display"]["status_text"]) == \
        ("replan_failed", "routing_error", "Не удалось рассчитать маршрут")
    assert t["watch_station_id"] == "st-node-2001"  # watching continues on the old plan
    r = stand.trip.request("POST", f"/v1/trips/{tid}/replan", tok=stand.a, body={"expected_route_version": 1})
    assert (r.status, r.code) == (409, "version_conflict")
    r = stand.trip.request("POST", f"/v1/trips/{tid}/replan", tok=stand.a, body={"expected_route_version": 2})
    assert (r.status, r.json["status"], r.json["route_version"]) == (202, "replanning", 3)
    sm3 = stand.bus.stop_missed()
    assert schema_errors("StopMissed.v1", sm3) == []
    assert (sm3["trigger"], sm3["missed_station_id"], sm3["route_version"]) == ("manual_retry", None, 3)
    stand.bus.publish(plan_ready(sm3, plan_status="no_suitable_stations"))
    assert until_inbox(stand, tid, 2)
    t = get(stand, tid)
    assert (t["status"], t["no_suitable_reason"]["code"], t["display"]["status_text"]) == \
        ("no_suitable_stations", "all_beyond_range", "Подходящих АЗС нет")
    assert applications(stand, tid) == [(2, "failed"), (3, "no_suitable_stations")]


def test_watch_station_miss_while_waiting_makes_version_3_and_v2_is_stale(stand):
    """Scenario B: v2 is still waiting, the driver passes the watched station → v3; the late
    PlanReady v2 is ignored, PlanReady v3 is applied once."""
    tid, sm2 = missed_trip(stand)
    assert get(stand, tid)["watch_station_id"] == "st-node-2001"
    for seq, along, hhmm in ((3, 200_450, "10:55"), (4, 200_700, "10:56")):
        lat, lon = on_line(along, 10)
        r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                               body={"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
                                     "recorded_at": f"2026-12-15T{hhmm}:00+02:00"})
    assert (r.status, r.json["route_version"], r.json["missed_station_id"]) == (202, 3, "st-node-2001")
    sm3 = stand.bus.stop_missed()
    assert "st-node-2001" in sm3["behind_station_ids"] and sm3["source_plan_id"] == sm2["source_plan_id"]
    stand.bus.publish(plan_ready(sm2))          # late answer for v2
    assert until_inbox(stand, tid, 1)
    assert get(stand, tid)["status"] == "replanning" and applications(stand, tid) == []
    stand.bus.publish(plan_ready(sm3))
    assert until_inbox(stand, tid, 2)
    t = get(stand, tid)
    assert (t["status"], t["route_version"]) == ("awaiting_selection", 3)
    assert applications(stand, tid) == [(3, "ready")]
    assert inbox(stand, tid) == [(2, "stale_plan_ready"), (3, "applied")]


def test_off_route_while_waiting_abandons_the_pending_version(stand):
    tid, sm = missed_trip(stand)
    for seq, along, hhmm in ((3, 172_000, "10:33"), (4, 172_500, "10:34")):
        lat, lon = on_line(along, 400)
        r = stand.trip.request("POST", f"/v1/trips/{tid}/positions", tok=stand.a,
                               body={"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
                                     "recorded_at": f"2026-12-15T{hhmm}:00+02:00"})
    assert (r.status, r.json["status"], r.json["pending"], r.json["route_version"]) == (200, "off_route", None, 2)
    stand.bus.publish(plan_ready(sm))  # the answer for the abandoned version arrives later
    assert until_inbox(stand, tid, 1)
    assert get(stand, tid)["status"] == "off_route" and applications(stand, tid) == []
    assert inbox(stand, tid) == [(2, "duplicate_plan_ready")]  # same version, no longer waiting


def test_broken_or_unknown_messages_go_to_the_dlq(stand):
    before = stand.bus.count("trip.plan_ready.v1.dlq")
    tid, sm = missed_trip(stand)
    stand.bus.publish(None, raw=b"not json")
    stand.bus.publish(None, raw=b'{"event_type": "PlanReady.v2", "event_id": "x"}')
    pr = plan_ready(sm)
    stand.bus.publish({**pr, "status": "ready", "result": None})  # breaks the status rule
    assert wait_for(lambda: stand.bus.count("trip.plan_ready.v1.dlq") == before + 3, timeout=10)
    assert get(stand, tid)["status"] == "replanning"
    fact("3 неразбираемых PlanReady", "reject → trip.plan_ready.v1.dlq, поездка ждёт",
         f"DLQ {before} → {stand.bus.count('trip.plan_ready.v1.dlq')}")


def test_publisher_confirm_unroutable_stays_in_outbox(stand):
    """mandatory + confirm: with no queue bound the broker cannot route StopMissed; trip keeps
    it (published_at NULL, last_error) and publishes it once the queue is bound again."""
    stand.bus.purge()
    stand.bus.unbind()
    try:
        plan_id = stand.new_plan()
        t = stand.trip.request("POST", "/v1/trips", tok=stand.a,
                               body={"plan_id": plan_id, "selected_station_id": "st-node-170"}).json
        for seq, along, hhmm in ((1, 170_500, "10:30"), (2, 170_800, "10:31")):
            lat, lon = on_line(along, 10)
            stand.trip.request("POST", f"/v1/trips/{t['trip_id']}/positions", tok=stand.a,
                               body={"seq": seq, "lat": lat, "lon": lon, "accuracy_m": 5,
                                     "recorded_at": f"2026-12-15T{hhmm}:00+02:00"})
        row = wait_for(lambda: (r := stand.sql("SELECT published_at, publish_attempts, last_error FROM outbox"
                                               " WHERE trip_id = %s", (t["trip_id"],)))
                       and r[0][1] >= 1 and r[0], timeout=10)
        assert row[0] is None and row[2] == "PublishRejected"
    finally:
        stand.bus.bind()
    assert wait_for(lambda: stand.sql("SELECT published_at IS NOT NULL FROM outbox WHERE trip_id = %s",
                                      (t["trip_id"],))[0][0], timeout=15)
    sm = stand.bus.stop_missed()
    assert sm["trip_id"] == t["trip_id"]
    fact("очередь planner отвязана", "не подтверждено → остаётся в outbox; после привязки отправлено",
         f"попыток {row[1]}, last_error {row[2]}; затем опубликовано, event_id {sm['event_id']}")


def test_unknown_trip_is_acknowledged_and_recorded(stand):
    sm = {"trip_id": str(uuid.uuid4()), "route_version": 2, "request_id": str(uuid.uuid4()),
          "event_id": str(uuid.uuid4()), "position": {"along_m": 0}, "fuel": {"fuel_l": 10},
          "behind_station_ids": []}
    stand.bus.publish(plan_ready(sm))
    assert wait_for(lambda: stand.sql("SELECT outcome FROM inbox WHERE trip_id = %s", (sm["trip_id"],))
                    == [("unknown_trip",)], timeout=10)
