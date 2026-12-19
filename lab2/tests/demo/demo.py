#!/usr/bin/env python3
"""make demo (B8, #9): the 7-minute defence story on FIXED data through the real gateway and the
six services of lab2/compose.yaml (compose project frpdemo, see run.sh).

Data are synthetic, not real roads or stations: the planner test road (400 km from Iasi on
bearing 200°, 0.045 s per metre) and its 14 stations (lab2/tests/planner/data/), loaded into the
catalog through its batch API as svc:import would. The numbers 50/25 l, 13/10 min are properties
of this test road and must not be told as numbers of a real route (that is make demo-osrm).

Steps: six processes and their /ready · catalog · access (owner, no token, second user) ·
profile and range 50/25 l · plans 50 l, 25 l with 10 and 13 min · reserve boundary · trip with
the selected station · three GPS points (one noisy) and a repeated point · replan through
RabbitMQ → one current plan · the same StopMissed published again: first to a key with no queue
(E0, must NOT count) and while planner is paused (E1a, delivered but not processed, must NOT count),
then processed — planner and trip log the duplicate for THIS event_id — and still one application ·
restart of the whole stack (volumes kept) → profile, catalog, trip unchanged · routing stopped →
safe 502 with request_id, station search still works, routing back.
Writes lab2/tests/demo/out/demo-run.json (anonymised ids, no tokens). Exit 1 on any FAIL.
"""
from __future__ import annotations

import json
import math
import sys
import time

from demo_lib import (GATEWAY, ROOT, SERVICES, anon, as_service, check, compose, finish, http, log_events, login,
                      logs_with, mq_publish, new_rid, psql, read_env, ready_inside, revision, wait_until)

DATA = json.loads((ROOT / "lab2/tests/planner/data/planner-stations.json").read_text(encoding="utf-8"))
ORIGIN = {"lat": 47.1585, "lon": 27.6014}
DESTINATION = DATA["destination"]
DEPARTURE = "2026-12-15T08:00:00+02:00"  # Tuesday, Europe/Bucharest
R, BEARING = 6_371_008.8, 200.0


def on_line(offset_m: float, side_m: float = 0.0):
    """A point of the synthetic road (great circle from Iasi, bearing 200°), side_m to the east."""
    def dest(start, b_deg, d_m):
        lat1, lon1 = map(math.radians, start)
        b, d = math.radians(b_deg), d_m / R
        lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(b))
        lon2 = lon1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(lat1),
                                 math.cos(d) - math.sin(lat1) * math.sin(lat2))
        return math.degrees(lat2), math.degrees(lon2)
    p = dest((ORIGIN["lat"], ORIGIN["lon"]), BEARING, offset_m)
    if side_m:
        p = dest(p, BEARING - 90, side_m)
    return round(p[0], 7), round(p[1], 7)


def ids(items):
    return [i["station_id"] for i in items]


def by_id(items):
    return {i["station_id"]: i for i in items}


def gps(seq, offset, hhmm, cross_m=20.0, acc=8, **extra):
    lat, lon = on_line(offset, cross_m)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": acc,
            "recorded_at": f"2026-12-15T{hhmm}:00+02:00", **extra}


def main() -> int:
    env = read_env()
    out: dict = {"kind": "fixed-data demo (synthetic road and stations)", "revision": revision(),
                 "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "gateway": GATEWAY,
                 "services": [{"name": n, "port": p, "data": d, "api": a} for n, p, d, a in SERVICES]}
    names = [u.split(":", 1)[0] for u in env["AUTH_TEST_USERS"].split(",")]
    user_a, user_b = names[0], names[1]

    # --- 0. six processes -------------------------------------------------------------------
    print("== 0. шесть бизнес-сервисов: отдельные контейнеры, свои порты, /ready")
    ps = compose("ps", "--format", "json")
    rows = [json.loads(line) for line in ps.stdout.splitlines() if line.strip().startswith("{")]
    state = {r["Service"]: f"{r['State']}/{r.get('Health') or '-'}" for r in rows}
    readies = {n: ready_inside(n, p) for n, p, _, _ in SERVICES}
    out["processes"] = {"compose_ps": state, "ready": readies}
    check("S0", "шесть сервисов запущены отдельно и готовы", "compose ps; GET /ready внутри каждого контейнера",
          "6 × running/healthy, /ready 200",
          "; ".join(f"{n}:{state.get(n)} {readies[n][:3]}" for n, *_ in SERVICES),
          all(state.get(n) == "running/healthy" and readies[n].startswith("200") for n, *_ in SERVICES))
    print("   ", json.dumps(readies, ensure_ascii=False))

    # --- 1. catalog: fixed stations --------------------------------------------------------
    print("== 1. каталог: 14 учебных АЗС через batch API (как поставка import)")
    status, res = as_service("svc:import", "POST", "http://catalog:8002/internal/v1/stations/batch",
                             {"import_id": new_rid(), "upserts": DATA["upserts"], "deletes": []})
    check("C1", "загрузка учебного каталога", "14 станций planner-stations.json, токен svc:import",
          "200, created+unchanged = 14", f"{status} {res}",
          status == 200 and isinstance(res, dict) and res.get("created", 0) + res.get("unchanged", 0) == 14)

    # --- 2. access --------------------------------------------------------------------------
    print("== 2. доступ: токен говорит, кто я; владелец решает, что можно читать")
    tok_a, tok_b = login(user_a, env), login(user_b, env)
    st, _, body, _ = http("GET", "/v1/trips/" + new_rid())
    check("A1", "запрос без токена", "GET /v1/trips/{случайный id} без Authorization", "401 token_missing",
          f"{st} {body.get('code') if isinstance(body, dict) else body}", st == 401 and body.get("code") == "token_missing")

    # --- 3. profile and range ---------------------------------------------------------------
    print("== 3. профиль машины и запас хода (vehicle)")
    st, _, veh, _ = http("POST", "/v1/vehicles", tok_a, {"fuel_type": "petrol", "tank_l": 50,
                                                          "consumption_l_per_100km": 7, "label": "Демо, бензин"})
    vid = veh.get("vehicle_id") if isinstance(veh, dict) else None
    check("V1", "профиль водителя A", "POST /v1/vehicles бензин, 50 л, 7 л/100 км", "201 source=manual",
          f"{st} source={veh.get('source') if isinstance(veh, dict) else veh}", st == 201 and bool(vid))
    ranges = {}
    for litres in (50, 25):
        st, _, rng, _ = http("POST", "/v1/range", tok_a, {"vehicle_id": vid, "reserve_l": 5,
                                                          "fuel": {"fuel_l": litres}, "distances_m": [285700, 285800]})
        ranges[litres] = rng
    r50, r25 = ranges[50], ranges[25]
    check("V2", "запас хода 50 и 25 л", "POST /v1/range, резерв 5 л, расход 7",
          "642 857.14 м (≈643 км) и 285 714.29 м (≈286 км)",
          f"{r50['range_m']:.2f} м {r50['display']['range']}; {r25['range_m']:.2f} м {r25['display']['range']}",
          abs(r50["range_m"] - 642857.142857) < 1e-3 and abs(r25["range_m"] - 285714.285714) < 1e-3)
    arr = {a["distance_m"]: a for a in r25["arrivals"]}
    check("V3", "граница резерва при 25 л", "distances_m 285 700 и 285 800",
          "5.001 л — достижима; 4.994 л — нет (на экране обе ≈5.0 л)",
          f"{arr[285700]['fuel_at_arrival_l']:.3f} л {arr[285700]['reachable']}; "
          f"{arr[285800]['fuel_at_arrival_l']:.3f} л {arr[285800]['reachable']}",
          arr[285700]["reachable"] is True and arr[285800]["reachable"] is False)

    # --- 4. plans ---------------------------------------------------------------------------
    print("== 4. планы на учебной дороге 400 км (planner → vehicle, routing, catalog)")
    base = {"origin": ORIGIN, "destination": DESTINATION, "departure_at": DEPARTURE, "vehicle_id": vid,
            "reserve_l": 5}
    plans, rids = {}, {}
    for key, fuel, limit in (("50l_10", {"full_tank": True}, 10), ("25l_10", {"fuel_l": 25}, 10),
                             ("25l_13", {"fuel_l": 25}, 13)):
        rid = new_rid()
        st, hdr, p, dt = http("POST", "/v1/plans", tok_a, {**base, "fuel": fuel, "max_detour_min": limit},
                              headers={"X-Request-ID": rid})
        plans[key], rids[key] = p, rid
        out.setdefault("timings_s", {})[f"plan_{key}"] = dt
        if st != 200:
            check("P0", f"план {key}", key, "200", f"{st} {p}", False)
            return finish("demo-run.json", out)
    p50, p25, p13 = plans["50l_10"], plans["25l_10"], plans["25l_13"]
    check("P1", "полный бак 50 л", "Яссы → финиш учебной дороги 400 км, резерв 5 л, лимит 10 мин",
          "reachable_without_stop, 22 л на финише, станции для просмотра",
          f"{p50['status']}, {p50['fuel']['fuel_at_destination_l']} л на финише, {len(p50['candidates'])} АЗС; "
          f"«{p50['display']['summary']}»",
          p50["status"] == "reachable_without_stop" and p50["fuel"]["fuel_at_destination_l"] == 22)
    c170 = by_id(p25["candidates"]).get("st-node-170", {})
    check("P2", "половина бака 25 л", "тот же путь, 25 л, лимит 10 мин",
          "stop_required, несколько АЗС, первая st-node-170 (170.0 км, +4 мин, ≈13.1 л)",
          f"{p25['status']}, {len(p25['candidates'])} АЗС {ids(p25['candidates'])}; первая "
          f"{p25['candidates'][0]['station_id']}: {c170.get('display')}",
          p25["status"] == "stop_required" and len(p25["candidates"]) >= 2
          and p25["candidates"][0]["station_id"] == "st-node-170")
    ex10 = by_id(p25["excluded"])
    e120 = ex10.get("st-node-120", {})
    c120 = by_id(p13["candidates"]).get("st-node-120", {})
    check("P3", "лимит объезда 10 → 13 мин", "25 л; st-node-120 в 150 м от трассы, заезд через развязку",
          "10 мин: detour_exceeds_limit (780 с); 13 мин: кандидат последним",
          f"10: {e120.get('reasons')} {e120.get('detour_s')} с, {round(e120.get('distance_from_line_m', 0))} м от линии; "
          f"13: rank {c120.get('rank')} из {len(p13['candidates'])}, {c120.get('display', {}).get('detour')}",
          e120.get("reasons") == ["detour_exceeds_limit"] and e120.get("detour_s") == 780
          and c120.get("rank") == len(p13["candidates"]))
    c2857, e2858 = by_id(p25["candidates"]).get("st-node-2857", {}), ex10.get("st-node-2858", {})
    check("P4", "граница резерва в плане", "25 л: АЗС на 285.7 и 285.8 км",
          "2857 кандидат 5.001 л; 2858 исключена 4.994 л", f"2857: {c2857.get('fuel_at_arrival_l')} л; "
          f"2858: {e2858.get('reasons')} «{e2858.get('explanation')}»",
          c2857.get("fuel_at_arrival_l") == 5.001 and e2858.get("reasons") == ["below_reserve_at_arrival"])
    reasons = {e["station_id"]: e["reasons"] for e in p25["excluded"]}
    warn = {c["station_id"]: c["warnings"] for c in p25["candidates"] if c["warnings"]}
    check("P5", "топливо, часы, неизвестный график", "25 л, выезд вт 08:00 по Бухаресту",
          "100 fuel_type_mismatch; 150 и 210 closed_at_arrival; 230, 240 hours_unknown (допущены)",
          f"исключены {reasons}; предупреждения {warn}",
          reasons.get("st-node-100") == ["fuel_type_mismatch"] and reasons.get("st-node-150") == ["closed_at_arrival"]
          and reasons.get("st-node-210") == ["closed_at_arrival"] and "hours_unknown" in warn.get("st-node-240", []))
    # 404 bodies differ only in request_id and instance (= the requested path, different on purpose)
    strip = lambda b: {k: v for k, v in (b or {}).items() if k not in ("request_id", "instance")}
    st, _, foreign, _ = http("GET", f"/v1/plans/{p25['plan_id']}", tok_b)
    st_m, _, missing, _ = http("GET", f"/v1/plans/{new_rid()}", tok_b)
    check("A2", "второй водитель читает чужой план", "GET /v1/plans/{план A} и /v1/plans/{несуществующий} токеном B",
          "оба 404 plan_not_found, тела равны без request_id и instance (instance — запрошенный путь)",
          f"{st} {foreign.get('code') if isinstance(foreign, dict) else foreign}; {st_m} "
          f"{missing.get('code') if isinstance(missing, dict) else missing}; равны: {strip(foreign) == strip(missing)}",
          st == 404 and st_m == 404 and strip(foreign) == strip(missing))

    # --- 5. trip with the selected station -------------------------------------------------
    print("== 5. поездка с выбранной АЗС (trip)")
    st, _, trip, _ = http("POST", "/v1/trips", tok_a, {"plan_id": p25["plan_id"], "selected_station_id": "st-node-170"})
    tid = trip.get("trip_id") if isinstance(trip, dict) else None
    check("T1", "выбор st-node-170", "POST /v1/trips {plan 25 л, st-node-170}", "201 active v1 «В пути»",
          f"{st} {trip.get('status')} v{trip.get('route_version')} «{trip.get('display', {}).get('status_text')}»",
          st == 201 and trip.get("status") == "active" and trip.get("route_version") == 1)
    st_b, _, fb, _ = http("GET", f"/v1/trips/{tid}", tok_b)
    st_m, _, fm, _ = http("GET", f"/v1/trips/{new_rid()}", tok_a)
    check("A3", "чужая поездка", "GET /v1/trips/{поездка A} токеном B; несуществующая токеном A",
          "оба 404 trip_not_found, тела равны без request_id и instance", f"{st_b} {fb.get('code')}; {st_m} {fm.get('code')}; "
          f"равны: {strip(fb) == strip(fm)}", st_b == 404 and strip(fb) == strip(fm))

    # --- 6. three GPS points, missed stop, replan through RabbitMQ --------------------------
    print("== 6. три GPS-точки: до съезда, шум, после съезда → пропуск → пересчёт через RabbitMQ")
    off = c170["offset_along_route_m"]
    p1 = int(math.floor((off - 300) / 500) * 500)
    p2 = int(math.ceil((off + 600) / 500) * 500)
    p3 = p2 + 500
    points = [gps(1, p1, "10:28"), gps(2, p1 + 2000, "10:31", cross_m=600, acc=85),
              gps(3, p2, "10:33"), gps(4, p3, "10:36")]
    answers = []
    rid_p3 = new_rid()
    for pt in points:
        h = {"X-Request-ID": rid_p3} if pt["seq"] == 4 else None
        answers.append(http("POST", f"/v1/trips/{tid}/positions", tok_a, pt, headers=h))
    res = [(a[0], a[2].get("position_result"), a[2].get("miss_counter"), a[2].get("status")) for a in answers]
    check("G1", "P1 до съезда, P1' шум (точность 85 м), P2 после съезда",
          f"along {p1}, {p1 + 2000} (600 м в сторону), {p2} м; станция на {round(off)} м",
          "accepted 0; noise 0; accepted 1", f"{res[:3]}",
          [r[1:3] for r in res[:3]] == [("accepted", 0), ("noise", 0), ("accepted", 1)])
    r3 = answers[3]
    check("G2", "P3 → пропуск st-node-170", f"along {p3} м (вторая точка дальше станции + 500 м)",
          "202 replanning v2, StopMissed в outbox", f"{r3[0]} {r3[2].get('status')} v{r3[2].get('route_version')} "
          f"пропущена {r3[2].get('missed_station_id')}",
          r3[0] == 202 and r3[2].get("status") == "replanning" and r3[2].get("route_version") == 2)
    dup = http("POST", f"/v1/trips/{tid}/positions", tok_a, points[3])
    check("G3", "повтор точки P3 (тот же seq 4)", "клиент повторил запрос после обрыва связи",
          "тот же код 202, position_result=duplicate, версия не растёт",
          f"{dup[0]} {dup[2].get('position_result')} v{dup[2].get('route_version')}",
          dup[0] == 202 and dup[2].get("position_result") == "duplicate" and dup[2].get("route_version") == 2)
    t0 = time.monotonic()
    final = wait_until(lambda: (lambda r: r[2] if r[0] == 200 and r[2].get("status") != "replanning" else None)(
        http("GET", f"/v1/trips/{tid}", tok_a)), 40, 0.3)
    out.setdefault("timings_s", {})["replan_to_screen"] = round(time.monotonic() - t0, 2)
    final = final or {}
    first = (final.get("candidates") or [{}])[0]
    check("G4", "актуальный план после пересчёта", "GET /v1/trips/{id} (опрос клиента)",
          "awaiting_selection v2 «Выберите АЗС», новые варианты от текущей позиции",
          f"{final.get('status')} v{final.get('route_version')} «{final.get('display', {}).get('status_text')}» "
          f"за {out['timings_s']['replan_to_screen']} с; {ids(final.get('candidates', []))}",
          final.get("status") == "awaiting_selection" and final.get("route_version") == 2 and bool(final.get("candidates")))
    driver_line = (f"«{final.get('display', {}).get('status_text')}»: {first.get('name')} — "
                   f"{first.get('display', {}).get('distance')}, {first.get('display', {}).get('detour')}, "
                   f"останется {first.get('display', {}).get('fuel_at_arrival')}, приезд "
                   f"{first.get('display', {}).get('arrival_local')}, {first.get('display', {}).get('hours')}. "
                   f"{first.get('explanation')}")
    print("   пример для водителя:", driver_line)
    chain = logs_with(rid_p3, ["gateway", "trip", "planner"])
    check("L1", "одна цепочка по request_id P3", "docker compose logs gateway trip planner | request_id",
          "шлюз → trip (StopMissed) → planner (пересчёт) → trip (PlanReady)",
          f"{len(chain)} строк, сервисы {sorted({c['service'] for c in chain})}",
          {"gateway", "trip", "planner"} <= {c["service"] for c in chain})

    # --- 7. the same StopMissed published again --------------------------------------------
    print("== 7. повтор события: тот же StopMissed v2 ещё раз в RabbitMQ (и два контроля, что проверка не ложная)")
    sm_id, sm_key, sm_body = psql("trip_db", f"SELECT event_id, routing_key, body::text FROM outbox WHERE trip_id = "
                                             f"'{tid}' AND route_version = 2 AND event_type = 'StopMissed.v1'", env)[0]
    pr_id = psql("planner_db", f"SELECT event_id FROM outbox WHERE trip_id = '{tid}' AND route_version = 2", env)[0][0]

    def evidence() -> dict:
        """What a processed duplicate leaves behind, tied to THIS event: planner logs duplicate_stop_missed
        for the StopMissed event_id and re-sends the stored PlanReady (published_at moves), trip logs
        duplicate_plan_ready for that PlanReady event_id. Plus the state that must NOT change."""
        lines = log_events(["planner", "trip"])
        return {
            "planner_dup": sum(1 for d in lines if d.get("code") == "duplicate_stop_missed" and d.get("event_id") == sm_id),
            "trip_dup": sum(1 for d in lines if d.get("code") == "duplicate_plan_ready" and d.get("event_id") == pr_id),
            "pr_published_at": psql("planner_db", f"SELECT coalesce(published_at::text, 'pending') FROM outbox WHERE event_id = '{pr_id}'", env)[0][0],
            "state": (psql("planner_db", f"SELECT route_version, status, attempt FROM plan_requests WHERE trip_id = '{tid}'", env),
                      psql("planner_db", f"SELECT count(*) FROM outbox WHERE trip_id = '{tid}'", env),
                      psql("trip_db", f"SELECT route_version, plan_ready_status FROM plan_applications WHERE trip_id = '{tid}'", env)),
            "api": http("GET", f"/v1/trips/{tid}", tok_a)[2]}

    def processed(e: dict, ref: dict) -> bool:
        return (e["planner_dup"] == ref["planner_dup"] + 1 and e["trip_dup"] == ref["trip_dup"] + 1
                and e["pr_published_at"] not in (ref["pr_published_at"], "pending"))

    def unchanged(e: dict, ref: dict) -> bool:
        return e["state"] == ref["state"] == ([["2", "ready", "1"]], [["1"]], [["2", "ready"]]) and e["api"] == ref["api"]

    def show(e: dict, ref: dict) -> str:
        return (f"duplicate_stop_missed {ref['planner_dup']}→{e['planner_dup']}, PlanReady переотправлен "
                f"{e['pr_published_at'] != ref['pr_published_at']}, duplicate_plan_ready {ref['trip_dup']}→{e['trip_dup']}; "
                f"plan_requests {e['state'][0]}, planner outbox {e['state'][1][0][0]}, plan_applications {e['state'][2]}, "
                f"API прежний {e['api'] == ref['api']}")

    ref = evidence()
    neg = mq_publish(env, "demo.unbound.v1", sm_body, sm_id)  # no queue is bound to this key
    time.sleep(3)
    e0 = evidence()
    check("E0", "отрицательный контроль: событие не доставлено", f"тот же StopMissed v2 на ключ без очереди "
          f"demo.unbound.v1", "routed=false; обработки нет — проверка E1 на таком входе не прошла бы",
          f"routed={neg.get('routed')}; {show(e0, ref)}", neg.get("routed") is False and not processed(e0, ref)
          and e0["planner_dup"] == ref["planner_dup"] and unchanged(e0, ref))
    compose("pause", "planner")
    try:
        pos = mq_publish(env, sm_key, sm_body, sm_id)
        time.sleep(4)
        e1a = evidence()
        check("E1a", "контроль: доставлено, но ещё не обработано (planner на паузе)", f"тот же event_id "
              f"{sm_id[:8]}… на {sm_key}", "routed=true, обработок 0 — сохранённое состояние ещё не успех",
              f"routed={pos.get('routed')}; {show(e1a, ref)}", pos.get("routed") is True
              and e1a["planner_dup"] == ref["planner_dup"] and e1a["trip_dup"] == ref["trip_dup"])
    finally:
        compose("unpause", "planner")
    e1 = wait_until(lambda: (lambda e: e if processed(e, ref) else None)(evidence()), 30, 1) or evidence()
    check("E1", "повторная доставка StopMissed v2 обработана один раз", "planner снят с паузы",
          "planner: duplicate_stop_missed по этому event_id +1 и повторная отправка того же PlanReady; trip: "
          "duplicate_plan_ready +1; по-прежнему 1 запрос v2 attempt 1, 1 PlanReady, 1 применение; ответ API прежний",
          show(e1, ref), pos.get("routed") is True and processed(e1, ref) and unchanged(e1, ref))

    # --- 8. restart, data kept ---------------------------------------------------------------
    print("== 8. перезапуск всего стека (docker compose down; up), тома сохраняются")
    near = on_line(off)
    q = f"/v1/stations?lat={near[0]}&lon={near[1]}&radius_m=50000"
    before = {"vehicle": http("GET", f"/v1/vehicles/{vid}", tok_a)[2], "stations": http("GET", q, tok_a)[2],
              "trip": http("GET", f"/v1/trips/{tid}", tok_a)[2]}
    t0 = time.monotonic()
    down = compose("down", "--remove-orphans")
    up = compose("up", "-d", "--wait", "--wait-timeout", "240")
    out.setdefault("timings_s", {})["restart"] = round(time.monotonic() - t0, 1)
    tok_a = login(user_a, env)
    after = {"vehicle": http("GET", f"/v1/vehicles/{vid}", tok_a)[2], "stations": http("GET", q, tok_a)[2],
             "trip": http("GET", f"/v1/trips/{tid}", tok_a)[2]}
    same = {k: before[k] == after[k] for k in before}
    check("H1", "профиль, каталог и поездка после перезапуска", "compose down (без -v) и up --wait",
          "те же ответы: профиль, АЗС в 50 км, поездка v2", f"down rc={down.returncode}, up rc={up.returncode} "
          f"за {out['timings_s']['restart']} с; совпадает {same}; АЗС {len(after['stations'].get('stations', []))}",
          down.returncode == 0 and up.returncode == 0 and all(same.values()))

    # --- 9. routing stopped ------------------------------------------------------------------
    print("== 9. отказ routing в тестовой среде: остановить, показать ответ, восстановить")
    compose("stop", "routing")
    try:
        rid = new_rid()
        st, hdr, fail, dt = http("POST", "/v1/plans", tok_a, {**base, "fuel": {"fuel_l": 25}, "max_detour_min": 10},
                                 headers={"X-Request-ID": rid})
        body_text = json.dumps(fail, ensure_ascii=False)
        check("F1", "planner без routing", "POST /v1/plans при остановленном routing",
              "502 routing_error за < 8 с, request_id в ответе, без stack trace и адресов",
              f"{st} {fail.get('code')} за {dt} с, «{fail.get('detail')}», request_id совпал: {fail.get('request_id') == rid}",
              st == 502 and fail.get("code") == "routing_error" and fail.get("request_id") == rid and dt < 8
              and "Traceback" not in body_text and "routing:8003" not in body_text)
        st_s, _, sres, _ = http("GET", q, tok_a)
        st_t, _, tres, _ = http("GET", f"/v1/trips/{tid}", tok_a)
        check("F2", "независимость: поиск АЗС и поездка без routing", "GET /v1/stations (радиус); GET /v1/trips/{id}",
              "200 и 200", f"{st_s} ({len(sres.get('stations', []))} АЗС); {st_t} {tres.get('status')}",
              st_s == 200 and st_t == 200)
        ready_p = ready_inside("planner", 8005)
        chain_f = logs_with(rid, ["gateway", "planner"])
        check("F3", "поиск отказа по request_id", "compose logs gateway planner | request_id",
              "строки шлюза и planner с кодом routing_error", f"{len(chain_f)} строк: "
              f"{[(c['service'], c.get('code') or c.get('status')) for c in chain_f]}; planner /ready {ready_p[:3]}",
              {"gateway", "planner"} <= {c["service"] for c in chain_f})
        out["failure_log"] = chain_f
    finally:
        compose("start", "routing")
    back = wait_until(lambda: http("POST", "/v1/plans", tok_a, {**base, "fuel": {"fuel_l": 25}, "max_detour_min": 10})[0] == 200,
                      60, 1)
    check("F4", "routing снова запущен", "compose start routing; POST /v1/plans", "200 без перезапуска planner",
          f"{'200' if back else 'нет 200 за 60 с'}", bool(back))

    # --- result for the HTML scheme ----------------------------------------------------------
    out["driver_example"] = driver_line
    out["request_chain_p3"] = chain
    out["scheme"] = {
        "note": "Учебная дорога и станции синтетические (planner-stations.json), не реальные дороги",
        "origin": ORIGIN, "destination": DESTINATION,
        "road": [on_line(m) for m in range(0, 400_001, 10_000)],
        "stations": [{"id": s["station_id"], "lat": s["location"]["lat"], "lon": s["location"]["lon"],
                      "offset_m": round(s.get("offset_along_route_m", 0)),
                      "status_25_10": ("candidate" if s["station_id"] in by_id(p25["candidates"]) else
                                       "excluded:" + ",".join(ex10.get(s["station_id"], {}).get("reasons", ["?"]))),
                      "status_25_13": "candidate" if s["station_id"] in by_id(p13["candidates"]) else "excluded"}
                     for s in p25["candidates"] + p25["excluded"]],
        "selected": "st-node-170", "missed": r3[2].get("missed_station_id"),
        # names as in defense.md and steps G1-G3: seq 1..4 = P1, P1′ (noise), P2, P3
        "gps": [{"seq": pt["seq"], "label": name, "lat": pt["lat"], "lon": pt["lon"], "result": a[2].get("position_result")}
                for name, pt, a in zip(("P1", "P1′", "P2", "P3"), points, answers)],
        "replan_candidates": ids(final.get("candidates", [])),
        "plans": {k: {"status": v["status"], "candidates": ids(v["candidates"]),
                      "range": v["display"]["range"]} for k, v in plans.items()},
    }
    out["ids"] = {"trip": anon(tid, "trip"), "plan_25": anon(p25["plan_id"], "plan"), "vehicle": anon(vid, "vehicle")}
    return finish("demo-run.json", out)


if __name__ == "__main__":
    sys.exit(main())
