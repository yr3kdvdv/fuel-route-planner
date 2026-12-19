"""Client of lab2/tests/e2e/run.sh (B6, #7): the driver and the inspector.

Each step talks to the separately started containers by name: HTTP to the services, SQL reads of
planner_db / trip_db (evidence only; the one write is the simulated relay crash in step
duplicate_v2), AMQP for queue depths, the injected messages and a wire tap that validates every
StopMissed.v1 / PlanReady.v1 against the contract's JSON Schema. Prints
"PASS|FAIL case | ожидание | факт" lines and exits non-zero on a mismatch. State between steps
lives in /state (ids only). Tokens and secrets are never printed.

What is proven is the number of APPLICATIONS, not of calculations: a recalculation may run twice
after a crash; trip applies at most one PlanReady per route_version, only while it is waiting.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pika
import warnings
import psycopg
from jsonschema import Draft202012Validator

E2E = Path(__file__).resolve().parent
STATE = Path("/state")
GRAPH = json.loads((STATE / "e2e-graph.json").read_text(encoding="utf-8"))  # written by run.sh
STATIONS = json.loads((E2E.parent / "planner" / "data" / "planner-stations.json").read_text(encoding="utf-8"))
SCHEMAS = {n: json.loads((Path("/contracts/events") / f"{n}.schema.json").read_text(encoding="utf-8"))
           for n in ("StopMissed.v1", "PlanReady.v1")}
TRIP, PLANNER = "http://trip:8006", "http://planner:8005"
# pika 1.5 marks BlockingConnection deprecated (still supported); keep the test output readable
warnings.filterwarnings("ignore", message="BlockingConnection is deprecated")
R = 6_371_008.8
FAILED: list[str] = []
SPEED_MS = 25.0  # 90 km/h between synthetic points


# --- helpers ----------------------------------------------------------------------------------

def call(method, url, body=None, token=None, rid=None, timeout=20):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if rid:
        headers["X-Request-ID"] = rid
    req = urllib.request.Request(url, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


def check(case, expected, actual, ok):
    print(f"{'PASS' if ok else 'FAIL'} {case} | ожидание: {expected} | факт: {actual}", flush=True)
    if not ok:
        FAILED.append(case)


def save(**kw):
    data = load()
    data.update(kw)
    (STATE / "state.json").write_text(json.dumps(data))


def load() -> dict:
    p = STATE / "state.json"
    return json.loads(p.read_text()) if p.exists() else {}


def login(user="driver"):
    pw = os.environ["E2E_DRIVER_PASSWORD" if user == "driver" else "E2E_DRIVER2_PASSWORD"]
    status, body = call("POST", "http://auth:8000/v1/auth/token", {"username": user, "password": pw})
    assert status == 200, status
    return body["access_token"]


def sql(db, query, params=()):
    with psycopg.connect(os.environ[db], autocommit=True, connect_timeout=5) as conn:
        return conn.execute(query, params).fetchall()


def amqp():
    return pika.BlockingConnection(pika.URLParameters(os.environ["E2E_AMQP_URL"]))


def depth(queue: str) -> int:
    with amqp() as conn:
        return conn.channel().queue_declare(queue, passive=True).method.message_count


def publish(key: str, body: bytes, message_id: str):
    with amqp() as conn:
        ch = conn.channel()
        ch.confirm_delivery()
        ch.basic_publish("frp.events", key, body, mandatory=True,
                         properties=pika.BasicProperties(content_type="application/json", delivery_mode=2,
                                                         message_id=message_id))


def dest(start, bearing_deg, distance_m):
    lat1, lon1 = map(math.radians, start)
    b, d = math.radians(bearing_deg), distance_m / R
    lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(b))
    lon2 = lon1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return round(math.degrees(lat2), 7), round(math.degrees(lon2), 7)


def node_at(offset_m: int):
    """The main-road node at exactly offset_m (multiples of 500 m or a junction)."""
    for name in (f"M{offset_m}", f"J{offset_m}"):
        if name in GRAPH["nodes"]:
            n = GRAPH["nodes"][name]
            return n["lat"], n["lon"]
    raise KeyError(offset_m)


def node_after(offset_m: float) -> int:
    return int(math.ceil(offset_m / 500.0) * 500)


def gps(seq, offset_m, minute_of_day: float, cross_m=20.0, acc=8, **extra):
    lat, lon = dest(node_at(offset_m), 110, cross_m) if cross_m else node_at(offset_m)
    h, m = divmod(int(minute_of_day), 60)
    return {"seq": seq, "lat": lat, "lon": lon, "accuracy_m": acc,
            "recorded_at": f"2026-12-15T{h:02d}:{m:02d}:00+02:00", **extra}


def post_point(tok, tid, body, rid=None):
    return call("POST", f"{TRIP}/v1/trips/{tid}/positions", body, tok, rid)


def get_trip(tok, tid):
    return call("GET", f"{TRIP}/v1/trips/{tid}", token=tok)


def wait_trip(tok, tid, pred, timeout=40):
    deadline, body = time.monotonic() + timeout, None
    while time.monotonic() < deadline:
        status, body = get_trip(tok, tid)
        if status == 200 and pred(body):
            return body
        time.sleep(0.3)
    return body


def snapshot(tid) -> dict:
    """The evidence: trip_db and planner_db rows of one trip."""
    return {
        "trips": sql("E2E_TRIP_DB", "SELECT status, route_version, plan_id::text, applied_event_id::text,"
                                    " watch_station_id FROM trips WHERE trip_id = %s", (tid,)),
        "plan_applications": sql("E2E_TRIP_DB", "SELECT route_version, plan_ready_status, event_id::text"
                                                " FROM plan_applications WHERE trip_id = %s ORDER BY 1", (tid,)),
        "inbox": sql("E2E_TRIP_DB", "SELECT route_version, outcome, event_id::text FROM inbox"
                                    " WHERE trip_id = %s ORDER BY received_at", (tid,)),
        "plan_requests": sql("E2E_PLANNER_DB", "SELECT route_version, status, attempt, reason, plan_id::text"
                                               " FROM plan_requests WHERE trip_id = %s ORDER BY 1", (tid,)),
        "planner_outbox": sql("E2E_PLANNER_DB", "SELECT route_version, event_id::text, body->>'status',"
                                                " body->>'attempt' FROM outbox WHERE trip_id = %s ORDER BY 1",
                              (tid,)),
    }


def show(label, snap):
    print(f"  [{label}]")
    for k, rows in snap.items():
        print(f"    {k}: {[tuple(str(x)[:8] if isinstance(x, str) and len(x) == 36 else x for x in r) for r in rows]}")


def validate_tap():
    """Every StopMissed/PlanReady seen on the wire (tap queue bound to frp.events) is valid."""
    bad, seen = [], {"StopMissed.v1": 0, "PlanReady.v1": 0}
    with amqp() as conn:
        ch = conn.channel()
        while True:
            method, props, body = ch.basic_get("e2e.tap", auto_ack=True)
            if method is None:
                break
            try:
                ev = json.loads(body)
            except ValueError:
                continue  # the deliberately broken messages of step dlq
            name = ev.get("event_type") if isinstance(ev, dict) else None
            if name in SCHEMAS:  # StopMissed.v9 of step dlq is not a contract event: skipped
                seen[name] += 1
                errs = [e.message[:120] for e in Draft202012Validator(SCHEMAS[name]).iter_errors(ev)]
                if errs:
                    bad.append((name, errs[:2]))
    return seen, bad


# --- steps ------------------------------------------------------------------------------------

def setup():
    with amqp() as conn:  # wire tap: a copy of every event, validated in the summary
        ch = conn.channel()
        ch.exchange_declare("frp.events", "topic", durable=True)
        ch.queue_declare("e2e.tap", durable=False)
        ch.queue_bind("e2e.tap", "frp.events", "#")
    _, svc = call("POST", "http://auth:8000/internal/v1/auth/service-token",
                  {"client_id": "svc:import", "client_secret": os.environ["E2E_IMPORT_SECRET"]})
    status, res = call("POST", "http://catalog:8002/internal/v1/stations/batch",
                       {"import_id": str(uuid.uuid4()), "upserts": STATIONS["upserts"], "deletes": []},
                       token=svc["access_token"])
    check("каталог: 14 учебных АЗС через batch API", "200", f"{status} {res}", status == 200)
    tok = login()
    body = {"origin": {"lat": 47.1585, "lon": 27.6014}, "destination": STATIONS["destination"],
            "departure_at": "2026-12-15T08:00:00+02:00",
            "vehicle": {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7},
            "fuel": {"fuel_l": 25}, "reserve_l": 5, "max_detour_min": 10}
    status, plan = call("POST", f"{PLANNER}/v1/plans", body, tok)
    first = plan["candidates"][0]
    check("план 25 л (planner, синхронно)", "200 stop_required, первая st-node-170",
          f"{status} {plan.get('status')}, первая {first['station_id']} ({first['display']['distance']})",
          status == 200 and plan["status"] == "stop_required" and first["station_id"] == "st-node-170")
    status, trip = call("POST", f"{TRIP}/v1/trips", {"plan_id": plan["plan_id"], "selected_station_id": "st-node-170"}, tok)
    check("POST /v1/trips с выбранной st-node-170", "201 active v1 «В пути»",
          f"{status} {trip.get('status')} v{trip.get('route_version')} «{trip.get('display', {}).get('status_text')}»",
          status == 201 and trip["status"] == "active" and trip["route_version"] == 1
          and trip["selected_station_id"] == "st-node-170")
    offsets = {c["station_id"]: c["offset_along_route_m"] for c in plan["candidates"]}
    save(trip_id=trip["trip_id"], plan_id=plan["plan_id"], offsets=offsets, before_restart=trip,
         candidates=[c["station_id"] for c in plan["candidates"]], plan_body=body)
    print(f"  кандидаты плана v1: {[(c['station_id'], round(c['offset_along_route_m'])) for c in plan['candidates']]}")


def persist():
    s = load()
    tok = login()
    body = None
    for _ in range(60):  # postgres was restarted: the pool reconnects within ~1 s
        status, body = get_trip(tok, s["trip_id"])
        if status == 200:
            break
        time.sleep(0.5)
    check("GET после перезапуска trip и postgres", "200, тот же ответ, что до перезапуска",
          f"{status} {body.get('status')} v{body.get('route_version')} {body.get('selected_station_id')}",
          status == 200 and body == s["before_restart"])


def miss_v2():
    s = load()
    tok, tid = login(), s["trip_id"]
    st = s["offsets"]["st-node-170"]
    p1_off = int(math.floor((st - 300) / 500) * 500)  # a node before the station
    p2_off = node_after(st + 600)
    p3_off = p2_off + 500
    rid = str(uuid.uuid4())
    (STATE / "rid_p3").write_text(rid)
    t = 10 * 60 + 28
    r1 = post_point(tok, tid, gps(1, p1_off, t))
    noisy = gps(2, p1_off + 2000, t + 3, cross_m=600, acc=85)
    r1n = post_point(tok, tid, noisy)
    r2 = post_point(tok, tid, gps(3, p2_off, t + 5, fuel_l_manual=14.0))
    r3 = post_point(tok, tid, gps(4, p3_off, t + 8), rid)
    check("P1 до съезда", f"accepted, счётчик 0 (along {p1_off} < {round(st)} + 500)",
          f"{r1[1]['position_result']}, счётчик {r1[1]['miss_counter']}, along {round(r1[1]['last_position']['along_m'])}",
          r1[1]["position_result"] == "accepted" and r1[1]["miss_counter"] == 0)
    check("P1' точность 85 м", "noise, счётчик не меняется", f"{r1n[1]['position_result']}, {r1n[1]['miss_counter']}",
          r1n[1]["position_result"] == "noise" and r1n[1]["miss_counter"] == 0)
    check("P2 после съезда + ручной остаток 14 л", "accepted, счётчик 1, оценка 14.0 л (введено вручную)",
          f"{r2[1]['position_result']}, {r2[1]['miss_counter']}, {r2[1]['display']['fuel_estimate']}",
          r2[1]["miss_counter"] == 1 and r2[1]["fuel_estimate_l"] == 14.0)
    body = r3[1]
    want_fuel = 14.0 - (body["last_position"]["along_m"] - r2[1]["last_position"]["along_m"]) * 7 / 100_000
    check("P3 → пропуск st-node-170", "202 replanning v2, StopMissed в outbox, остаток от ручной поправки",
          f"{r3[0]} {body['status']} v{body['route_version']}, watch {body['watch_station_id']}, "
          f"{body['fuel_estimate_l']} л, позади {body['pending']['behind_station_ids']}",
          r3[0] == 202 and body["status"] == "replanning" and body["route_version"] == 2
          and abs(body["fuel_estimate_l"] - want_fuel) < 0.001)
    time.sleep(1.5)
    d = depth("planner.stop_missed.v1")
    _, waiting = get_trip(tok, tid)
    check("planner остановлен: StopMissed v2 ждёт в очереди", "1 сообщение; GET «Идёт пересчёт»",
          f"{d} в planner.stop_missed.v1; GET {waiting['status']} «{waiting['display']['status_text']}»",
          d == 1 and waiting["status"] == "replanning")
    save(p3_off=p3_off, watch=body["watch_station_id"], sm2_event=body["pending"]["event_id"], waiting=waiting)
    print("  пример для водителя (ожидание):", json.dumps({k: waiting[k] for k in
          ("status", "route_version", "missed_station_id", "fuel_estimate_l", "display")}, ensure_ascii=False))


def duplicate_v2():
    s = load()
    rows = sql("E2E_TRIP_DB", "UPDATE outbox SET published_at = NULL WHERE trip_id = %s AND route_version = 2"
                              " RETURNING event_id::text", (s["trip_id"],))
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and depth("planner.stop_missed.v1") < 2:
        time.sleep(0.3)
    d = depth("planner.stop_missed.v1")
    check("relay упал после confirm до published_at (сброс в trip_db)", "тот же event_id опубликован ещё раз: 2 в очереди",
          f"сброшено {len(rows)} строка, event_id {rows[0][0][:8]}…, в очереди {d}", d == 2 and rows[0][0] == s["sm2_event"])


def miss_v3():
    s = load()
    tok, tid = login(), s["trip_id"]
    w = s["offsets"][s["watch"]]
    p4 = node_after(w + 600)
    p5 = p4 + 500
    t4 = 10 * 60 + 36 + (p4 - s["p3_off"]) / SPEED_MS / 60
    r4 = post_point(tok, tid, gps(5, p4, t4))
    r5 = post_point(tok, tid, gps(6, p5, t4 + 1))
    body = r5[1]
    check(f"P4, P5 проехали наблюдаемую {s['watch']} (v2 ещё не ответила)", "202 replanning v3, StopMissed v3",
          f"{r4[1]['position_result']}/{r4[1]['miss_counter']}, {r5[0]} {body['status']} v{body['route_version']}, "
          f"пропущена {body['missed_station_id']}",
          r5[0] == 202 and body["route_version"] == 3 and body["missed_station_id"] == s["watch"])
    time.sleep(1.5)
    d = depth("planner.stop_missed.v1")
    check("в очереди v2, v2 (дубль), v3", "3 сообщения", f"{d}", d == 3)
    save(p5_off=p5, t5=t4 + 1, before_crash=snapshot(tid))
    show("БД до запуска planner", snapshot(tid))


def after_crash():
    s = load()
    snap = snapshot(s["trip_id"])
    show("БД сразу после падения planner", snap)
    pr = snap["plan_requests"]
    check("planner упал после COMMIT до ACK", "plan_requests v2 = 1 строка ready, attempt 1; PlanReady v2 в outbox",
          f"plan_requests {[(r[0], r[1], r[2]) for r in pr]}, outbox {[(r[0], r[2]) for r in snap['planner_outbox']]}",
          [(r[0], r[1], r[2]) for r in pr] == [(2, "ready", 1)] and [r[0] for r in snap["planner_outbox"]] == [2])
    d = depth("planner.stop_missed.v1")
    check("неподтверждённый StopMissed v2 вернулся в очередь", "3 сообщения (v2 снова, v2-дубль, v3)", f"{d}", d == 3)


def converge():
    s = load()
    tok, tid = login(), s["trip_id"]
    final = wait_trip(tok, tid, lambda b: b["status"] == "awaiting_selection" and b["route_version"] == 3)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and depth("planner.stop_missed.v1") > 0:
        time.sleep(0.5)
    time.sleep(2)  # PlanReady copies of v2 reach trip
    snap = snapshot(tid)
    show("БД после восстановления planner", snap)
    pr = [(r[0], r[1], r[2]) for r in snap["plan_requests"]]
    outbox = [(r[0], r[2]) for r in snap["planner_outbox"]]
    apps = [(r[0], r[1]) for r in snap["plan_applications"]]
    inbox = [(r[0], r[1]) for r in snap["inbox"]]
    check("planner: ключ (trip_id, route_version, 'StopMissed')", "v2 и v3 по одной строке, attempt 1 (v2 не пересчитан)",
          f"{pr}", pr == [(2, "ready", 1), (3, "ready", 1)])
    check("planner: PlanReady в outbox", "по одному на версию", f"{outbox}", outbox == [(2, "ready"), (3, "ready")])
    check("trip: применения", "только v3 (v2 устарела при ожидании v3)", f"plan_applications {apps}", apps == [(3, "ready")])
    check("trip: inbox", "v2 → stale_plan_ready один event_id, v3 → applied",
          f"{inbox}", inbox == [(2, "stale_plan_ready"), (3, "applied")])
    check("GET после пересчёта", "200 awaiting_selection v3 «Выберите АЗС», варианты",
          f"{final['status']} v{final['route_version']} «{final['display']['status_text']}», "
          f"{[c['station_id'] for c in final['candidates']]}, watch {final['watch_station_id']}",
          final["status"] == "awaiting_selection" and final["route_version"] == 3 and final["candidates"])
    first = final["candidates"][0]
    print("  пример для водителя (успех):", f"«{final['display']['status_text']}»: {first['name']} — "
          f"{first['display']['distance']}, {first['display']['detour']}, останется {first['display']['fuel_at_arrival']}, "
          f"приезд {first['display']['arrival_local']}, {first['display']['hours']}. {first['explanation']}")
    save(final_v3=final, snap_v3=snap)


def late():
    s = load()
    tok, tid = login(), s["trip_id"]
    before_api, before_db = get_trip(tok, tid)[1], snapshot(tid)
    stored = sql("E2E_PLANNER_DB", "SELECT body::text FROM outbox WHERE trip_id = %s AND route_version = 2", (tid,))[0][0]
    late_v2 = json.loads(stored)
    late_v2["event_id"] = str(uuid.uuid4())       # a different, late answer for version 2
    publish("planner.plan_ready.v1", json.dumps(late_v2).encode(), late_v2["event_id"])
    v3 = sql("E2E_PLANNER_DB", "SELECT body::text FROM outbox WHERE trip_id = %s AND route_version = 3", (tid,))[0][0]
    publish("planner.plan_ready.v1", v3.encode(), json.loads(v3)["event_id"])  # the same v3 again
    time.sleep(3)
    after_api, after_db = get_trip(tok, tid)[1], snapshot(tid)
    inbox_new = [r for r in after_db["inbox"] if r not in before_db["inbox"]]
    check("поздний PlanReady v2 (новый event_id) при актуальной v3", "0 изменений поездки, inbox +1 stale_plan_ready",
          f"API равен: {after_api == before_api}; новые строки inbox {[(r[0], r[1]) for r in inbox_new]}",
          after_api == before_api and [(r[0], r[1]) for r in inbox_new] == [(2, "stale_plan_ready")])
    check("тот же PlanReady v3 повторно", "inbox по event_id: plan_applications без изменений",
          f"{[(r[0], r[1]) for r in after_db['plan_applications']]}",
          after_db["plan_applications"] == before_db["plan_applications"]
          and after_db["trips"] == before_db["trips"])


def dlq():
    s1, s2 = depth("planner.stop_missed.v1.dlq"), depth("trip.plan_ready.v1.dlq")
    publish("trip.stop_missed.v1", b'{"event_type": "StopMissed.v9"}', "broken-1")
    publish("planner.plan_ready.v1", b"not json", "broken-2")
    time.sleep(2)
    e1, e2 = depth("planner.stop_missed.v1.dlq"), depth("trip.plan_ready.v1.dlq")
    check("неизвестная версия StopMissed и не-JSON PlanReady", "reject → .dlq (+1 и +1), без вечных повторов",
          f"planner DLQ {s1}→{e1}, trip DLQ {s2}→{e2}", e1 == s1 + 1 and e2 == s2 + 1)


def fail_v4():
    s = load()
    tok, tid = login(), s["trip_id"]
    final = s["final_v3"]
    w = final["watch_station_id"]
    w_off = next(c["offset_along_route_m"] for c in final["candidates"] if c["station_id"] == w)
    start = s["p5_off"]  # the v3 geometry starts at the node of P5
    p6 = node_after(start + w_off + 600)
    t6 = s["t5"] + (p6 - start) / SPEED_MS / 60
    post_point(tok, tid, gps(7, p6, t6))
    r = post_point(tok, tid, gps(8, p6 + 500, t6 + 1))
    check(f"routing остановлен, P6 P7 проехали {w}", "202 replanning v4", f"{r[0]} {r[1]['status']} v{r[1]['route_version']}",
          r[0] == 202 and r[1]["route_version"] == 4)
    body = wait_trip(tok, tid, lambda b: b["status"] == "replan_failed", timeout=40)
    pr = sql("E2E_PLANNER_DB", "SELECT status, attempt, reason FROM plan_requests WHERE trip_id = %s AND route_version = 4", (tid,))
    check("три попытки с задержками 1 с и 2 с", "plan_requests v4 failed, attempt 3; trip replan_failed «Не удалось рассчитать маршрут»",
          f"{pr}; GET {body['status']} {body.get('last_error')}",
          pr == [("failed", 3, "routing_error")] and body["status"] == "replan_failed"
          and body["last_error"]["code"] == "routing_error")
    print("  пример для водителя (ошибка):", json.dumps({k: body[k] for k in ("status", "route_version", "last_error", "display")},
                                                         ensure_ascii=False))
    save(p7_off=p6 + 500, t7=t6 + 1)


def retry_v5():
    s = load()
    tok, tid = login(), s["trip_id"]
    r = call("POST", f"{TRIP}/v1/trips/{tid}/replan", {"expected_route_version": 4}, tok)
    check("routing снова работает, POST /replan", "202 replanning v5", f"{r[0]} {r[1]['status']} v{r[1]['route_version']}",
          r[0] == 202 and r[1]["route_version"] == 5)
    body = wait_trip(tok, tid, lambda b: b["route_version"] == 5 and b["status"] != "replanning")
    apps = sql("E2E_TRIP_DB", "SELECT route_version, plan_ready_status FROM plan_applications WHERE trip_id = %s ORDER BY 1", (tid,))
    check("пересчёт v5 после ручного повтора", "awaiting_selection или active, plan_applications v3, v4 failed, v5",
          f"{body['status']} v{body['route_version']}; {apps}",
          body["status"] in ("awaiting_selection", "active", "no_suitable_stations")
          and [a[0] for a in apps] == [3, 4, 5] and apps[1][1] == "failed")
    other = login("driver2")
    st_foreign, foreign = get_trip(other, tid)
    st_anon, anon = call("GET", f"{TRIP}/v1/trips/{tid}")
    check("чужой водитель и запрос без токена", "404 trip_not_found и 401", f"{st_foreign} {foreign.get('code')}, {st_anon} {anon.get('code')}",
          st_foreign == 404 and foreign.get("code") == "trip_not_found" and st_anon == 401)


def manual_create():
    """The trip of review D1/D2 is created while planner still answers (trip reads the plan)."""
    s = load()
    st, t = call("POST", f"{TRIP}/v1/trips", {"plan_id": s["plan_id"], "selected_station_id": "st-node-170"}, login())
    check("вторая поездка для D1/D2", "201 active v1", f"{st} {t.get('status')}", st == 201)
    save(manual_trip=t["trip_id"])


def manual_wait():
    """Review D1/D2 with the real planner: a second trip, planner stopped; miss → v2; the driver
    types 6 l 500 m later (→ v3, fresh snapshot) and drives 1500 m more while waiting."""
    s = load()
    tok, tid = login(), s["manual_trip"]
    off = s["offsets"]["st-node-170"]
    a, b = node_after(off + 600), node_after(off + 600) + 500
    post_point(tok, tid, gps(1, a, 9 * 60 + 15))
    r2 = post_point(tok, tid, gps(2, b, 9 * 60 + 16))
    r3 = post_point(tok, tid, gps(3, b + 500, 9 * 60 + 17, fuel_l_manual=6))
    r4 = post_point(tok, tid, gps(4, b + 2000, 9 * 60 + 18))
    check("пропуск, затем ручные 6 л при ожидании (planner стоит)", "202 v2, затем 202 v3 с fuel 6 л manual",
          f"{r2[0]} v{r2[1]['route_version']}, {r3[0]} v{r3[1]['route_version']} «{r3[1]['display']['fuel_estimate']}»",
          r2[0] == 202 and r3[0] == 202 and r3[1]["route_version"] == 3 and r3[1]["fuel_estimate_l"] == 6)
    want = 6 - (r4[1]["last_position"]["along_m"] - r3[1]["last_position"]["along_m"]) * 7 / 100_000
    check("ещё 1500 м без поправки", f"оценка {want:.6f} л (оценка)", f"{r4[1]['fuel_estimate_l']} {r4[1]['display']['fuel_estimate']}",
          abs(r4[1]["fuel_estimate_l"] - want) < 0.001)
    snaps = sql("E2E_TRIP_DB", "SELECT route_version, body->'fuel' FROM outbox WHERE trip_id = %s ORDER BY 1", (tid,))
    print(f"  снимки в outbox trip: {snaps}")
    save(manual_trip=tid, manual_want=want, manual_last_off=b + 2000)


def manual_apply():
    s = load()
    tok, tid = login(), s["manual_trip"]
    body = wait_trip(tok, tid, lambda b: b["status"] != "replanning", timeout=40)
    time.sleep(2)
    row = sql("E2E_TRIP_DB", "SELECT status, route_version, fuel_base_l, fuel_base_along_m, fuel_manual_at IS NOT NULL"
                             " FROM trips WHERE trip_id = %s", (tid,))[0]
    # the base is the estimate at the last point placed there (review 5865e25): base − metres since = GET
    base_ok = abs(row[2] - (body["last_position"]["along_m"] - row[3]) * 7 / 100_000 - body["fuel_estimate_l"]) < 1e-6
    inbox = sql("E2E_TRIP_DB", "SELECT route_version, outcome FROM inbox WHERE trip_id = %s ORDER BY received_at", (tid,))
    pr = sql("E2E_PLANNER_DB", "SELECT route_version, status, attempt FROM plan_requests WHERE trip_id = %s ORDER BY 1", (tid,))
    check("planner ответил на v2 (13 л) и v3 (6 л)", "v2 устарела; v3 применена, остаток не откатился к 13 л",
          f"GET {body['status']} v{body['route_version']} {body['fuel_estimate_l']} л «{body['display']['fuel_estimate']}», "
          f"кандидаты {[c['station_id'] for c in body['candidates']]}; trips {row}; inbox {inbox}; plan_requests {pr}",
          body["route_version"] == 3 and abs(body["fuel_estimate_l"] - s["manual_want"]) < 0.002
          and base_ok and row[4] and (2, "stale_plan_ready") in inbox and (3, "applied") in inbox)
    reach_m = (6 - 5) * 100_000 / 7
    far = [c["station_id"] for c in body["candidates"] if c["distance_to_station_m"] > reach_m]
    check("рекомендации для 6 л", f"нет станций дальше запаса {reach_m:.0f} м", f"{body['status']}, дальше запаса: {far}",
          not far)


def manual_order_a():
    """Review D5 with the real planner, the other order: the plan has arrived, then the driver
    corrects the fuel. 20 l (not enough to the finish) → a new list; then 6 l → recalculation, the old list is not selectable."""
    s = load()
    tok, tid = login(), s["manual_trip"]
    _, t0 = get_trip(tok, tid)
    v0 = t0["route_version"]
    r = post_point(tok, tid, gps(5, s["manual_last_off"] + 500, 9 * 60 + 19, fuel_l_manual=20))
    up = wait_trip(tok, tid, lambda b: b["route_version"] == v0 + 1 and b["status"] != "replanning")
    cons = 7 / 100_000
    far = [c["station_id"] for c in up["candidates"]
           if 20 - (c["distance_to_station_m"] - up["last_position"]["along_m"]) * cons < 5 - 1e-9]
    check("план есть (нет АЗС на 5.9 л), водитель ввёл 20 л", "202 → awaiting_selection, все АЗС достижимы на 20 л",
          f"{r[0]} → {up['status']} v{up['route_version']}, {len(up['candidates'])} АЗС, недостижимых {far}",
          r[0] == 202 and up["status"] == "awaiting_selection" and up["candidates"] and not far)
    first = up["candidates"][-1]["station_id"]
    r = post_point(tok, tid, gps(6, s["manual_last_off"] + 1000, 9 * 60 + 20, fuel_l_manual=6))
    sel = call("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop",
               {"station_id": first, "expected_route_version": r[1]["route_version"]}, tok)
    check("затем 6 л при показанном списке", "202 replanning, список скрыт, выбор старой АЗС — 409",
          f"{r[0]} {r[1]['status']} v{r[1]['route_version']}, кандидатов {len(r[1]['candidates'])}; PUT {sel[0]} {sel[1].get('code')}",
          r[0] == 202 and r[1]["status"] == "replanning" and not r[1]["candidates"] and sel[0] == 409)
    done = wait_trip(tok, tid, lambda b: b["status"] != "replanning")
    far = [c["station_id"] for c in done["candidates"]
           if 6 - (c["distance_to_station_m"] - done["last_position"]["along_m"]) * cons < 5 - 1e-9]
    check("ответ planner на 6 л", "нет недостижимых АЗС в списке", f"{done['status']} v{done['route_version']}, недостижимых {far}",
          not far)
    # review D9: a late point (older recorded_at) with 19 l changes nothing
    before = (get_trip(tok, tid)[1], sql("E2E_TRIP_DB", "SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    late = post_point(tok, tid, gps(7, s["manual_last_off"], 9 * 60 + 17, fuel_l_manual=19))
    after = (get_trip(tok, tid)[1], sql("E2E_TRIP_DB", "SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    check("опоздавшая точка (09:17 после 09:20) с 19 л", "200 noise, версия, остаток, список и outbox без изменений",
          f"{late[0]} {late[1]['position_result']} v{late[1]['route_version']} {late[1]['fuel_estimate_l']} л; без изменений: {after == before}",
          late[0] == 200 and late[1]["position_result"] == "noise" and after == before)
    # review D11: 6 l typed at 09:30 on a noisy point, then a valid point of 09:25 (older)
    m = post_point(tok, tid, gps(8, s["manual_last_off"] + 1500, 9 * 60 + 30, acc=85, fuel_l_manual=6))
    settled = wait_trip(tok, tid, lambda b: b["status"] != "replanning")
    before = (settled, sql("E2E_TRIP_DB", "SELECT fuel_base_l, fuel_source, route_version FROM trips WHERE trip_id = %s", (tid,))[0],
              sql("E2E_TRIP_DB", "SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    valid = post_point(tok, tid, gps(9, s["manual_last_off"] + 1000, 9 * 60 + 25))
    after_db = (sql("E2E_TRIP_DB", "SELECT fuel_base_l, fuel_source, route_version FROM trips WHERE trip_id = %s", (tid,))[0],
                sql("E2E_TRIP_DB", "SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0])
    check("6 л в 09:30 на шумной точке, затем верная точка 09:25", "accepted, остаток 6.0 л (расход до 09:30 уже в 6 л), БД и outbox без изменений",
          f"поправка {m[0]} v{m[1]['route_version']} → {settled['status']}; точка {valid[0]} {valid[1]['position_result']} "
          f"{valid[1]['fuel_estimate_l']} л; БД {after_db}",
          valid[0] == 200 and valid[1]["position_result"] == "accepted" and valid[1]["fuel_estimate_l"] == 6
          and after_db == (before[1], before[2]))


RACE = [(1, 50_000, 8 * 60 + 35, 8, 20), (3, 51_000, 8 * 60 + 37, 85, 6),
        (2, 50_500, 8 * 60 + 36, 8, 19), (4, 52_500, 8 * 60 + 39, 8, None)]
RACE_SPLIT = {"A": 2, "B": 3, "C": 4}  # points sent before the planner comes back


def race_point(tok, tid, g):
    seq, off, minute, acc, manual = g
    return post_point(tok, tid, gps(seq, off, minute, acc=acc, **({"fuel_l_manual": manual} if manual is not None else {})))


def race_create():
    """Review 5865e25 (rest of D11): three equal trips, only the moment of PlanReady v2 differs."""
    s, tok = load(), login()
    ids = {}
    for name in RACE_SPLIT:
        st, t = call("POST", f"{TRIP}/v1/trips", {"plan_id": s["plan_id"], "selected_station_id": "st-node-170"}, tok)
        ids[name] = t["trip_id"]
    check("три одинаковые поездки A, B, C", "201 ×3", f"{len(ids)}", len(ids) == 3)
    save(race=ids)


def race_before():
    s, tok = load(), login()
    before = {}
    for name, n in RACE_SPLIT.items():
        for g in RACE[:n]:
            race_point(tok, s["race"][name], g)
        _, t = get_trip(tok, s["race"][name])
        before[name] = (t["status"], t["route_version"], t["fuel_estimate_l"])
    check("planner стоит: A после seq3, B после seq2, C после seq4", "все replanning v2",
          f"{before}", all(v[:2] == ("replanning", 2) for v in before.values()))
    save(race_before=before)


def race_after():
    s, tok = load(), login()
    cons, out = 7 / 100_000, {}
    for name, n in RACE_SPLIT.items():
        tid = s["race"][name]
        applied = wait_trip(tok, tid, lambda b: b["status"] != "replanning")
        jump = abs(applied["fuel_estimate_l"] - s["race_before"][name][2])
        for g in RACE[n:]:
            race_point(tok, tid, g)
        _, final = get_trip(tok, tid)
        base, base_along = sql("E2E_TRIP_DB", "SELECT fuel_base_l, fuel_base_along_m FROM trips WHERE trip_id = %s", (tid,))[0]
        apps = sql("E2E_TRIP_DB", "SELECT route_version FROM plan_applications WHERE trip_id = %s", (tid,))
        lp = final["last_position"]["along_m"]
        out[name] = (final["fuel_estimate_l"], round(jump, 6), [a[0] for a in apps], round(base_along, 3),
                     abs(base - (lp - base_along) * cons - final["fuel_estimate_l"]) < 1e-6)
    check("момент PlanReady не меняет остаток", "везде 5.86 л (6 − 2 км × 0.07), скачок при применении 0, одно применение v2",
          f"{out}", all(abs(v[0] - 5.86) < 0.002 and v[1] < 0.001 and v[2] == [2] and v[4] for v in out.values()))


def off_route():
    s = load()
    tok = login()
    st, t = call("POST", f"{TRIP}/v1/trips", {"plan_id": s["plan_id"], "selected_station_id": "st-node-170"}, tok)
    tid = t["trip_id"]
    a = post_point(tok, tid, gps(1, 50_000, 8 * 60 + 35, cross_m=400))
    b = post_point(tok, tid, gps(2, 50_500, 8 * 60 + 36, cross_m=420))
    check("две точки в 400 м от трассы", "off_route «Вы отклонились от маршрута», без StopMissed",
          f"{a[1]['status']} → {b[1]['status']} «{b[1]['display']['status_text']}»",
          b[1]["status"] == "off_route" and sql("E2E_TRIP_DB", "SELECT count(*) FROM outbox WHERE trip_id = %s", (tid,))[0][0] == 0)
    old = call("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop",
               {"station_id": "st-node-170", "expected_route_version": 1, "plan_id": s["plan_id"]}, tok)
    _, still = get_trip(tok, tid)
    check("после отклонения прежний plan_id", "422, поездка остаётся off_route v1 с прежним остатком",
          f"{old[0]} {old[1].get('code')}; {still['status']} v{still['route_version']} {still['fuel_estimate_l']} л",
          old[0] == 422 and still["status"] == "off_route" and still["route_version"] == 1
          and still["fuel_estimate_l"] == b[1]["fuel_estimate_l"])
    here = gps(2, 50_500, 0, cross_m=420)
    body = {**s["plan_body"], "origin": {"lat": here["lat"], "lon": here["lon"]},
            "departure_at": "2026-12-15T08:36:00+02:00", "fuel": {"fuel_l": 21.5}}
    other_dest = GRAPH["nodes"]["M300000"]  # a real road point 100 km before the finish
    so, other = call("POST", f"{PLANNER}/v1/plans", {**body, "destination": {"lat": other_dest["lat"], "lon": other_dest["lon"]}}, tok)
    od = call("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop",
              {"station_id": other["candidates"][0]["station_id"] if other.get("candidates") else "st-node-170",
               "expected_route_version": 1, "plan_id": other["plan_id"]}, tok)
    dest = sql("E2E_TRIP_DB", "SELECT destination FROM trips WHERE trip_id = %s", (tid,))[0][0]
    check("новый план от текущего места, но к другому финишу", "422 other_destination, финиш поездки в БД прежний",
          f"план {so} {other.get('status')}; PUT {od[0]} {(od[1].get('errors') or [{}])[0].get('code')}; финиш {dest}",
          od[0] == 422 and (od[1].get("errors") or [{}])[0].get("code") == "other_destination"
          and abs(dest["lat"] - STATIONS["destination"]["lat"]) < 1e-9)
    # review D8 with the real planner: a plan asked for 21.5 l, then the driver types 6 l
    sp, stale = call("POST", f"{PLANNER}/v1/plans", body, tok)
    m6 = post_point(tok, tid, gps(3, 50_500, 8 * 60 + 37, cross_m=420, fuel_l_manual=6))
    put = call("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop",
               {"station_id": stale["candidates"][0]["station_id"], "expected_route_version": 1,
                "plan_id": stale["plan_id"]}, tok)
    _, p6 = call("POST", f"{PLANNER}/v1/plans", {**body, "fuel": {"fuel_l": 6}}, tok)
    row = sql("E2E_TRIP_DB", "SELECT status, route_version, fuel_base_l, fuel_source FROM trips WHERE trip_id = %s", (tid,))[0]
    check("план на 21.5 л, затем поправка 6 л, подтверждение старого плана",
          "422 plan_fuel_outdated, поездка off_route v1 с 6 л manual; planner на 6 л — нет АЗС",
          f"поправка {m6[0]} {m6[1]['fuel_estimate_l']} л; PUT {put[0]} {(put[1].get('errors') or [{}])[0].get('code')}; "
          f"БД {row}; planner на 6 л: {p6.get('status')} {(p6.get('reason') or {}).get('code')}",
          put[0] == 422 and (put[1].get("errors") or [{}])[0].get("code") == "plan_fuel_outdated"
          and row == ("off_route", 1, 6.0, "manual") and p6.get("status") == "no_suitable_stations")
    post_point(tok, tid, gps(4, 50_500, 8 * 60 + 40, cross_m=420, fuel_l_manual=21.5))  # the driver re-checks: 21.5 l
    sp, new_plan = call("POST", f"{PLANNER}/v1/plans", body, tok)
    first = new_plan["candidates"][0]["station_id"]
    r = call("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop",
             {"station_id": first, "expected_route_version": 1, "plan_id": new_plan["plan_id"]}, tok)
    check("новый план от текущей позиции → PUT selected-stop", "200 active v2, тот же trip_id",
          f"план {sp} {new_plan['status']}; {r[0]} {r[1].get('status')} v{r[1].get('route_version')} {first}",
          r[0] == 200 and r[1]["status"] == "active" and r[1]["route_version"] == 2 and r[1]["trip_id"] == tid)


def summary():
    s = load()
    seen, bad = validate_tap()
    check("все события на шине соответствуют JSON Schema контракта", "0 нарушений",
          f"StopMissed {seen['StopMissed.v1']}, PlanReady {seen['PlanReady.v1']}, нарушений {len(bad)} {bad[:1]}",
          not bad and seen["StopMissed.v1"] >= 4 and seen["PlanReady.v1"] >= 4)
    snap = snapshot(s["trip_id"])
    show("итог БД поездки", snap)
    per_version = {}
    for v, *_ in snap["plan_applications"]:
        per_version[v] = per_version.get(v, 0) + 1
    calcs = {r[0]: r[2] for r in snap["plan_requests"]}
    check("число применений", "не больше одного на route_version; v2 не применена",
          f"применения по версиям {per_version}; попытки расчёта по версиям {calcs}",
          all(n == 1 for n in per_version.values()) and 2 not in per_version)


STEPS = {f.__name__: f for f in (setup, persist, miss_v2, duplicate_v2, miss_v3, after_crash, converge, late,
                                 dlq, fail_v4, retry_v5, manual_create, manual_wait, manual_apply, manual_order_a, race_create, race_before, race_after, off_route, summary)}
if __name__ == "__main__":  # lab2/tests/faults/faults_client.py imports the helpers
    STEPS[os.environ["E2E_STEP"]]()
    sys.exit(1 if FAILED else 0)
