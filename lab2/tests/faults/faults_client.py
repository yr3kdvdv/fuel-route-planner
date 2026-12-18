"""Client of lab2/tests/faults/run.sh (B7, #8): the driver and the inspector during faults.

run.sh stops (or freezes) ONE dependency of its own stand at a time — routing, the database,
the broker — and calls a step here while the fault is on and again after the restore. Each step
prints "PASS|FAIL case | ожидание | факт" (the same format as make e2e) and writes one row per
measured fact to /state/facts.jsonl (the table of the PR: limit, seconds, code, readiness,
recovery). Every HTTP answer seen here is kept in /state/responses.jsonl and checked at the end
for secrets of this run and internal traces. Tokens and secrets are never printed.

Limits come from the contract and the service configuration (rest.md, frp_platform/config.py,
planner/app/main.py): planner → routing 3 s per call, plan budget 8 s; DB readiness probe 2 s,
DB query 3 s. MARGIN_S is the allowance for the HTTP round trip and the test container, not for
the service: a check is "seconds ≤ limit + MARGIN_S".
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, "/tests/e2e")
import e2e_client as e  # noqa: E402 - helpers of make e2e: login, gps points, SQL, AMQP

STATE = Path("/state")
TRIP, PLANNER = e.TRIP, e.PLANNER
READY = {"catalog": "http://catalog:8002", "vehicle": "http://vehicle:8004", "planner": PLANNER,
         "trip": TRIP, "routing": "http://routing:8003", "auth": "http://auth:8000"}
DB_SERVICES = ("catalog", "vehicle", "planner", "trip")
ROUTING_TIMEOUT_S, PLAN_BUDGET_S = 3.0, 8.0
DB_PROBE_S, DB_QUERY_S = 2.0, 3.0
MARGIN_S = 0.5
check = e.check


# --- helpers ----------------------------------------------------------------------------------

def http(method, url, body=None, token=None, rid=None, timeout=20, label=""):
    """One HTTP call: status, headers, body, seconds. The answer is kept for the leak scan."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if rid:
        headers["X-Request-ID"] = rid
    req = urllib.request.Request(url, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status, hdrs, raw = r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        status, hdrs, raw = exc.code, dict(exc.headers), exc.read()
    secs = round(time.monotonic() - t0, 3)
    with (STATE / "responses.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"label": label, "method": method, "url": url.split("//", 1)[-1],
                            "status": status, "headers": hdrs, "body": raw.decode("utf-8", "replace")},
                           ensure_ascii=False) + "\n")
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        data = raw.decode("utf-8", "replace")
    return status, {k.lower(): v for k, v in hdrs.items()}, data, secs


def fact(experiment, what, limit, seconds, code, ready, recovery):
    """One row of the before/after table (no ids, no secrets)."""
    with (STATE / "facts.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"experiment": experiment, "what": what, "limit": limit, "seconds": seconds,
                            "code": code, "ready": ready, "recovery": recovery}, ensure_ascii=False) + "\n")


def code_of(body):
    return body.get("code") if isinstance(body, dict) else None


def ready(name):
    status, _, body, secs = http("GET", READY[name] + "/ready", timeout=10, label=f"ready {name}")
    return status, (body or {}).get("checks", {}) if isinstance(body, dict) else {}, secs


def since_restore() -> float:
    return round(time.time() - float((STATE / "restore_t0").read_text()), 1)


def problem_ok(status, hdrs, body, rid, code):
    """A safe dependency error: problem+json, the contract code, the caller's request id echoed."""
    return (isinstance(body, dict) and hdrs.get("content-type", "").startswith("application/problem+json")
            and body.get("status") == status and body.get("code") == code
            and body.get("request_id") == rid and hdrs.get("x-request-id") == rid
            and "candidates" not in body)


def wait_broker(name, want, timeout=20):
    deadline = time.monotonic() + timeout
    while True:
        status, checks, _ = ready(name)
        if checks.get("broker") == want or time.monotonic() > deadline:
            return status, checks
        time.sleep(0.5)


def trip_row(tid):
    return e.sql("E2E_TRIP_DB", "SELECT status, route_version, selected_station_id, watch_station_id,"
                                " last_position::text, updated_at::text,"
                                " (SELECT count(*) FROM positions p WHERE p.trip_id = t.trip_id)"
                                " FROM trips t WHERE trip_id = %s", (tid,))


# --- setup: the trip of the experiments ---------------------------------------------------------

def setup():
    e.setup()  # 14 stations, plan 25 l, trip active v1 with st-node-170 (the same as make e2e)
    s = e.load()
    e.save(trip_v1=e.get_trip(e.login(), s["trip_id"])[1])


# --- F1 routing ---------------------------------------------------------------------------------

def routing_hang():
    """routing is frozen (docker pause): TCP connects, no answer. Bounded wait, then 504."""
    s = e.load()
    tok, rid = e.login(), str(uuid.uuid4())
    status, hdrs, body, secs = http("POST", f"{PLANNER}/v1/plans", s["plan_body"], tok, rid, label="plan routing frozen")
    check("F1a routing завис: POST /v1/plans", f"504 routing_timeout problem+json, {ROUTING_TIMEOUT_S:g} с ≤ t ≤ "
          f"{PLAN_BUDGET_S:g} с (бюджет), не пустой список",
          f"{status} {code_of(body)}, {secs} с, request_id совпал: {isinstance(body, dict) and body.get('request_id') == rid}",
          status == 504 and problem_ok(status, hdrs, body, rid, "routing_timeout")
          and ROUTING_TIMEOUT_S - 0.1 <= secs <= PLAN_BUDGET_S + MARGIN_S)
    check("F1a заголовок ошибки называет зависимость (контракт, пример 504)",
          "type /v1/problems/dependency-timeout, title «Сервис маршрутов не ответил вовремя», не «Внутренняя ошибка»",
          f"type {body.get('type')}, title «{body.get('title')}»",
          body.get("type") == "/v1/problems/dependency-timeout" and body.get("title") == "Сервис маршрутов не ответил вовремя")
    rs, checks, _ = ready("planner")
    check("F1a готовность planner при зависшем routing", "200 (routing не входит в /ready planner)",
          f"{rs} {checks}", rs == 200)
    fact("routing завис (pause)", "POST /v1/plans", f"routing {ROUTING_TIMEOUT_S:g} с, бюджет {PLAN_BUDGET_S:g} с",
         secs, f"{status} {code_of(body)}", f"planner /ready {rs}", "")
    print("  пример для водителя (сбой, а не пустой список):",
          json.dumps({k: body.get(k) for k in ("status", "title", "detail", "code")}, ensure_ascii=False))


def routing_down():
    """routing is stopped: no such host / connection refused. Fast 502."""
    s = e.load()
    tok, rid = e.login(), str(uuid.uuid4())
    status, hdrs, body, secs = http("POST", f"{PLANNER}/v1/plans", s["plan_body"], tok, rid, label="plan routing stopped")
    check("F1b routing остановлен: POST /v1/plans", f"502 routing_error problem+json за ≤ {ROUTING_TIMEOUT_S:g} с",
          f"{status} {code_of(body)}, {secs} с",
          status == 502 and problem_ok(status, hdrs, body, rid, "routing_error") and secs <= ROUTING_TIMEOUT_S + MARGIN_S)
    check("F1b заголовок ошибки называет зависимость", "type /v1/problems/dependency-error, не internal",
          f"type {body.get('type')}, title «{body.get('title')}»",
          body.get("type") == "/v1/problems/dependency-error" and body.get("title") == "Сервис маршрутов ответил ошибкой")
    rs, _, _ = ready("planner")
    st, _, tb, _ = http("GET", f"{TRIP}/v1/trips/{s['trip_id']}", token=tok, label="trip routing stopped")
    check("F1b поездка доступна без routing", "GET /v1/trips 200, planner /ready 200", f"GET {st}, /ready {rs}",
          st == 200 and rs == 200)
    fact("routing остановлен (stop)", "POST /v1/plans", f"routing {ROUTING_TIMEOUT_S:g} с", secs,
         f"{status} {code_of(body)}", f"planner /ready {rs}", "")


def routing_back():
    s = e.load()
    tok = e.login()
    deadline, status, body = time.monotonic() + 60, None, None
    while time.monotonic() < deadline:
        status, _, body, _ = http("POST", f"{PLANNER}/v1/plans", s["plan_body"], tok, label="plan routing back", timeout=15)
        if status == 200:
            break
        time.sleep(0.5)
    rec = since_restore()
    rs, _, _ = ready("planner")
    check("F1 routing вернулся", "POST /v1/plans 200 stop_required без перезапуска planner",
          f"{status} {(body or {}).get('status') if isinstance(body, dict) else body}, через {rec} с после старта routing",
          status == 200 and body.get("status") == "stop_required")
    fact("routing вернулся", "POST /v1/plans", "", "", f"{status} {body.get('status') if isinstance(body, dict) else ''}",
         f"planner /ready {rs}", f"{rec} с")


# --- F2 database --------------------------------------------------------------------------------

def _db_fault(tag, label, probe_limit, query_limit):
    s = e.load()
    tok, tid = e.login(), s["trip_id"]
    readies = {}
    for name in DB_SERVICES:
        deadline = time.monotonic() + 15  # docker stop/pause returned: the server is gone or frozen
        while True:
            status, checks, secs = ready(name)
            if status == 503 or time.monotonic() > deadline:
                break
            time.sleep(0.3)
        readies[name] = (status, checks.get("database"), secs)
        check(f"{tag} /ready {name}", f"503, database=down, за ≤ {probe_limit:g} с",
              f"{status} database={checks.get('database')}, {secs} с",
              status == 503 and checks.get("database") == "down" and secs <= probe_limit + MARGIN_S)
    for name in ("routing", "auth"):
        status, checks, secs = ready(name)
        check(f"{tag} /ready {name} (без БД)", "200", f"{status} {checks}", status == 200)
        readies[name] = (status, None, secs)
    rid = str(uuid.uuid4())
    status, hdrs, body, secs = http("GET", f"{TRIP}/v1/trips/{tid}", token=tok, rid=rid, label=f"trip {label}")
    check(f"{tag} GET /v1/trips/{{id}} владельцем", f"503 database_unavailable, Retry-After, за ≤ {query_limit:g} с",
          f"{status} {code_of(body)}, Retry-After {hdrs.get('retry-after')}, {secs} с",
          status == 503 and problem_ok(status, hdrs, body, rid, "database_unavailable")
          and hdrs.get("retry-after") is not None and secs <= query_limit + MARGIN_S)
    fact(label, "GET /v1/trips/{id}", f"запрос к БД {query_limit:g} с", secs, f"{status} {code_of(body)}",
         "trip /ready " + str(readies["trip"][0]), "")
    fact(label, "GET /ready ×4 (catalog, vehicle, planner, trip)", f"проба БД {probe_limit:g} с",
         max(r[2] for n, r in readies.items() if n in DB_SERVICES),
         "/".join(str(readies[n][0]) for n in DB_SERVICES), f"routing {readies['routing'][0]}, auth {readies['auth'][0]}", "")
    # POST /v1/plans asks vehicle first; vehicle's DB is down too, so either answer is honest:
    # planner's own 503, vehicle's error (502) or vehicle not answering within its 2 s (504).
    # First run expected only 503; the fact was 504 vehicle_timeout at 2.01 s (vehicle's pool
    # waits DB_TIMEOUT_S = 2 s, planner waits vehicle 2 s) — allowed by rest.md, not a defect.
    allowed = {503: "database_unavailable", 502: "vehicle_error", 504: "vehicle_timeout"}
    rid = str(uuid.uuid4())
    status, hdrs, body, secs = http("POST", f"{PLANNER}/v1/plans", s["plan_body"], tok, rid, label=f"plan {label}")
    check(f"{tag} POST /v1/plans", f"сбой, а не пустой список: 503 database_unavailable | 502 vehicle_error | "
          f"504 vehicle_timeout, за ≤ {PLAN_BUDGET_S:g} с",
          f"{status} {code_of(body)}, {secs} с",
          status in allowed and problem_ok(status, hdrs, body, rid, allowed[status]) and secs <= PLAN_BUDGET_S + MARGIN_S)
    fact(label, "POST /v1/plans", f"бюджет {PLAN_BUDGET_S:g} с", secs, f"{status} {code_of(body)}", "", "")


def db_down():
    _db_fault("F2a", "БД остановлена (stop)", DB_PROBE_S, DB_QUERY_S)


def db_frozen():
    _db_fault("F2b", "БД заморожена (pause)", DB_PROBE_S, DB_QUERY_S)


def db_back():
    s = e.load()
    deadline, last = time.monotonic() + 90, {}
    for name in DB_SERVICES:
        while time.monotonic() < deadline:
            status, checks, _ = ready(name)
            last[name] = status
            if status == 200:
                break
            time.sleep(0.3)
    rec = since_restore()
    tok = e.login()
    status, _, body, _ = http("GET", f"{TRIP}/v1/trips/{s['trip_id']}", token=tok, label="trip db back")
    before = (STATE / "started_before").read_text().split()
    after = (STATE / "started_after").read_text().split()
    check("F2 БД вернулась", "/ready ×4 = 200 без перезапуска сервисов; поездка прежняя",
          f"/ready {last}, через {rec} с; GET {status}, совпадает с v1: {body == s['trip_v1']}; "
          f"время старта контейнеров не изменилось: {before == after}",
          all(v == 200 for v in last.values()) and status == 200 and body == s["trip_v1"] and before == after)
    fact("БД вернулась", "GET /ready ×4, GET /v1/trips/{id}", "", "", f"{status}, поездка прежняя: {body == s['trip_v1']}",
         "/ready " + "/".join(str(last[n]) for n in DB_SERVICES), f"{rec} с, без перезапуска: {before == after}")


# --- F3 broker ----------------------------------------------------------------------------------

def mq_down():
    """The broker is stopped. GPS keeps working, StopMissed waits in trip's outbox."""
    s = e.load()
    tok, tid = e.login(), s["trip_id"]
    readies = {}
    for name in ("trip", "planner"):
        status, checks = wait_broker(name, "down")
        readies[name] = status
        check(f"F3 /ready {name} без брокера", "200, broker=down (необязательная зависимость: GPS и план работают)",
              f"{status} {checks}", status == 200 and checks.get("broker") == "down")
    st = s["offsets"]["st-node-170"]
    p1 = int(math.floor((st - 300) / 500) * 500)
    p2 = e.node_after(st + 600)
    p3 = p2 + 500
    rid = str(uuid.uuid4())
    t = 10 * 60 + 28
    e.post_point(tok, tid, e.gps(1, p1, t))
    e.post_point(tok, tid, e.gps(2, p2, t + 5))
    status, hdrs, body, secs = http("POST", f"{TRIP}/v1/trips/{tid}/positions", e.gps(3, p3, t + 8), tok, rid,
                                    label="P3 broker down")
    check("F3 P3 проехала АЗС при остановленном брокере", "202 replanning v2, ответ без ожидания брокера",
          f"{status} {body.get('status')} v{body.get('route_version')}, {secs} с",
          status == 202 and body["status"] == "replanning" and body["route_version"] == 2 and secs <= DB_QUERY_S)
    event_id = body["pending"]["event_id"]
    time.sleep(3)  # the relay tries at least once (interval 0.5 s, backoff up to 5 s)
    row = e.sql("E2E_TRIP_DB", "SELECT published_at IS NULL, publish_attempts, last_error FROM outbox"
                               " WHERE event_id = %s", (event_id,))
    check("F3 StopMissed v2 ждёт в outbox trip", "1 строка, published_at пуст, попытки ≥ 1, last_error BrokerDown",
          f"{row}", len(row) == 1 and row[0][0] and row[0][1] >= 1 and row[0][2] == "BrokerDown")
    _, _, waiting, _ = http("GET", f"{TRIP}/v1/trips/{tid}", token=tok, label="trip broker down")
    check("F3 водитель видит ожидание", "GET replanning «Идёт пересчёт»",
          f"{waiting['status']} «{waiting['display']['status_text']}»", waiting["status"] == "replanning")
    e.save(mq_rid=rid, mq_event=event_id, mq_p3=p3, mq_t3=t + 8)
    fact("брокер остановлен (stop)", "POST /positions (P3)", "", secs, f"{status} {body['status']} v2",
         f"trip /ready {readies['trip']}, planner /ready {readies['planner']} (broker=down)", "")


def _log(name):
    lines = []
    for raw in (STATE / "logs" / f"{name}.log").read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            lines.append(json.loads(raw))
        except ValueError:
            pass
    return lines


def mq_logs():
    """Codex D1: the outage line must keep the identifiers of the event and the request."""
    s = e.load()
    lines = [d for d in _log("trip") if d.get("message") == "event_not_published" and d.get("event_id") == s["mq_event"]]
    bad = [{k: d.get(k) for k in ("trip_id", "route_version", "request_id")} for d in lines
           if d.get("trip_id") != s["trip_id"] or d.get("route_version") != 2 or d.get("request_id") != s["mq_rid"]]
    check("F3 лог event_not_published связан с поездкой и запросом (D1)",
          "≥ 1 строка; в каждой trip_id, route_version 2, request_id точки P3",
          f"{len(lines)} строк, без идентификаторов {len(bad)}: {bad[:1]}", lines and not bad)


def mq_back():
    """The broker is back: the waiting StopMissed is published, the plan is applied exactly once."""
    s = e.load()
    tok, tid = e.login(), s["trip_id"]
    body = e.wait_trip(tok, tid, lambda b: b["status"] == "awaiting_selection" and b["route_version"] == 2, timeout=60)
    rec = since_restore()
    check("F3 брокер вернулся: план применён", "GET awaiting_selection v2 «Выберите АЗС»",
          f"{body['status']} v{body['route_version']} «{body['display']['status_text']}», через {rec} с",
          body["status"] == "awaiting_selection" and body["route_version"] == 2)
    time.sleep(5)  # any second copy would arrive now
    snap = e.snapshot(tid)
    e.show("БД после возврата брокера", snap)
    apps = [(r[0], r[1]) for r in snap["plan_applications"]]
    pr = [(r[0], r[1], r[2]) for r in snap["plan_requests"]]
    pub = e.sql("E2E_TRIP_DB", "SELECT published_at IS NOT NULL FROM outbox WHERE event_id = %s", (s["mq_event"],))
    check("F3 одно применение ожидающего плана", "plan_applications [(2, ready)], plan_requests [(2, ready, 1)], "
          "inbox [(2, applied)], StopMissed опубликован",
          f"{apps}, {pr}, {[(r[0], r[1]) for r in snap['inbox']]}, опубликован {pub}",
          apps == [(2, "ready")] and pr == [(2, "ready", 1)]
          and [(r[0], r[1]) for r in snap["inbox"]] == [(2, "applied")] and pub == [(True,)])
    readies = {}
    for name in ("trip", "planner"):
        status, checks = wait_broker(name, "up")
        readies[name] = status
        check(f"F3 /ready {name} после брокера", "200, broker=up", f"{status} {checks}",
              status == 200 and checks.get("broker") == "up")
    e.save(mq_final=body, mq_plan_event=next(r[1] for r in snap["planner_outbox"] if r[0] == 2),
           mq_apply_event=snap["plan_applications"][0][2])
    fact("брокер вернулся", "GET /v1/trips/{id}", "", "", f"{body['status']} v2, применений v2: {len(apps)}",
         f"trip /ready {readies['trip']}, planner /ready {readies['planner']} (broker=up)", f"{rec} с")


# --- F3b broker lost while planner computes (Codex review of 2ef6924, kept as a test) -------------

def compute_trip():
    """A second trip of the same driver, active with st-node-170 (the first one is at v2 already)."""
    s = e.load()
    tok = e.login()
    status, _, plan, _ = http("POST", f"{PLANNER}/v1/plans", s["plan_body"], tok, label="plan F3b")
    st, _, trip, _ = http("POST", f"{TRIP}/v1/trips", {"plan_id": plan["plan_id"], "selected_station_id": "st-node-170"},
                          tok, label="trip F3b")
    check("F3b вторая поездка", "план 200, поездка 201 active v1", f"{status}, {st} {trip.get('status')} v{trip.get('route_version')}",
          status == 200 and st == 201 and trip["status"] == "active")
    e.save(c_trip=trip["trip_id"], c_offsets={c["station_id"]: c["offset_along_route_m"] for c in plan["candidates"]})


def _c_pr(tid):
    return e.sql("E2E_PLANNER_DB", "SELECT status, attempt FROM plan_requests WHERE trip_id = %s AND route_version = 2", (tid,))


def compute_miss():
    """routing is frozen: the driver passes the station, planner takes StopMissed and hangs in routing."""
    s = e.load()
    tok, tid = e.login(), s["c_trip"]
    st = s["c_offsets"]["st-node-170"]
    p1 = int(math.floor((st - 300) / 500) * 500)
    p2 = e.node_after(st + 600)
    rid = str(uuid.uuid4())
    t = 10 * 60 + 28
    e.post_point(tok, tid, e.gps(1, p1, t))
    e.post_point(tok, tid, e.gps(2, p2, t + 5))
    status, _, body, _ = http("POST", f"{TRIP}/v1/trips/{tid}/positions", e.gps(3, p2 + 500, t + 8), tok, rid, label="P3 F3b")
    deadline, pr = time.monotonic() + 15, []
    while time.monotonic() < deadline:
        pr = _c_pr(tid)
        if pr and pr[0][0] == "processing":
            break
        time.sleep(0.2)
    check("F3b planner взял StopMissed v2 и считает (routing заморожен)", "202 replanning v2; plan_requests v2 processing",
          f"{status} {body.get('status')} v{body.get('route_version')}; {pr}",
          status == 202 and body["route_version"] == 2 and pr == [("processing", 1)])
    e.save(c_rid=rid, c_event=body["pending"]["event_id"])


def compute_stored():
    """The broker went down mid-computation, routing is back: the result is stored, PlanReady waits."""
    s = e.load()
    tok, tid = e.login(), s["c_trip"]
    deadline, pr, ob = time.monotonic() + 40, [], []
    while time.monotonic() < deadline:
        pr = _c_pr(tid)
        ob = e.sql("E2E_PLANNER_DB", "SELECT published_at IS NULL, publish_attempts, last_error FROM outbox"
                                     " WHERE trip_id = %s AND route_version = 2", (tid,))
        if pr and pr[0][0] == "ready" and ob and ob[0][1] >= 1:
            break
        time.sleep(0.5)
    _, _, waiting, _ = http("GET", f"{TRIP}/v1/trips/{tid}", token=tok, label="trip F3b broker down")
    rs, checks = wait_broker("planner", "down")
    e.save(c_ready=f"planner /ready {rs} (broker={checks.get('broker')})")
    check("F3b расчёт завершён без брокера", "plan_requests v2 ready (1 попытка); PlanReady v2 в outbox planner не "
          "опубликован, попытки ≥ 1; поездка ждёт (replanning)",
          f"{pr}; outbox {ob}; GET {waiting['status']} v{waiting['route_version']}",
          pr == [("ready", 1)] and len(ob) == 1 and ob[0][0] and ob[0][1] >= 1
          and waiting["status"] == "replanning" and waiting["route_version"] == 2)


def compute_back():
    s = e.load()
    tok, tid = e.login(), s["c_trip"]
    body = e.wait_trip(tok, tid, lambda b: b["status"] == "awaiting_selection" and b["route_version"] == 2, timeout=60)
    rec = since_restore()
    time.sleep(5)  # a second copy (redelivered StopMissed → PlanReady re-sent) would arrive now
    snap = e.snapshot(tid)
    e.show("БД F3b после возврата брокера", snap)
    apps = [(r[0], r[1]) for r in snap["plan_applications"]]
    pr = [(r[0], r[1], r[2]) for r in snap["plan_requests"]]
    pub = [r[0] for r in e.sql("E2E_PLANNER_DB", "SELECT published_at IS NOT NULL FROM outbox WHERE trip_id = %s", (tid,))]
    check("F3b брокер вернулся: одно применение", "GET awaiting_selection v2; plan_applications [(2, ready)], "
          "plan_requests [(2, ready, 1)], PlanReady v2 опубликован",
          f"{body['status']} v{body['route_version']} через {rec} с; {apps}; {pr}; опубликован {pub}",
          body["status"] == "awaiting_selection" and body["route_version"] == 2
          and apps == [(2, "ready")] and pr == [(2, "ready", 1)] and pub == [True])
    fact("брокер остановлен во время расчёта planner", "PlanReady в outbox planner", "", "",
         f"{body['status']} v2, применений v2: {len(apps)}", s["c_ready"], f"{rec} с")


# --- F4 access, identifiers, leaks --------------------------------------------------------------

def access():
    s = e.load()
    tid, plan_id = s["trip_id"], s["plan_id"]
    owner, other = e.login(), e.login("driver2")
    rid = str(uuid.uuid4())
    status, hdrs, body, _ = http("GET", f"{TRIP}/v1/trips/{tid}", token=owner, rid=rid, label="owner get")
    check("F4 владелец читает поездку", "200, X-Request-ID возвращён", f"{status}, X-Request-ID совпал: {hdrs.get('x-request-id') == rid}",
          status == 200 and hdrs.get("x-request-id") == rid and body["trip_id"] == tid)
    point = e.gps(9, s["mq_p3"] + 500, s["mq_t3"] + 1)
    reqs = [("GET", f"{TRIP}/v1/trips/{tid}", None), ("POST", f"{TRIP}/v1/trips/{tid}/positions", point),
            ("PUT", f"{TRIP}/v1/trips/{tid}/selected-stop", {"station_id": "st-node-170", "expected_route_version": 2}),
            ("POST", f"{TRIP}/v1/trips/{tid}/replan", {"expected_route_version": 2}), ("GET", f"{PLANNER}/v1/plans/{plan_id}", None),
            ("POST", f"{PLANNER}/v1/plans", s["plan_body"])]
    for method, url, body in reqs:
        path = url.split("/", 3)[3].replace(tid, "{id}").replace(plan_id, "{id}")
        for name, tok in (("без токена", None), ("испорченный токен", owner[:-4] + "AAAA")):
            st, hd, b, _ = http(method, url, body, tok, label=f"{name} {method} {path}")
            check(f"F4 {name}: {method} /{path}", "401 problem+json", f"{st} {code_of(b)}",
                  st == 401 and hd.get("content-type", "").startswith("application/problem+json"))
    before_db = trip_row(tid)
    missing = str(uuid.uuid4())
    for method, url, body in reqs[:5]:
        path = url.split("/", 3)[3].replace(tid, "{id}").replace(plan_id, "{id}")
        st, _, b, _ = http(method, url, body, other, label=f"foreign {method} {path}")
        st2, _, b2, _ = http(method, url.replace(tid, missing).replace(plan_id, missing), body, other,
                             label=f"missing {method} {path}")
        check(f"F4 чужой водитель: {method} /{path}", "404 как для несуществующего id (наличие скрыто)",
              f"{st} {code_of(b)}; несуществующий: {st2} {code_of(b2)}",
              st == 404 and st2 == 404 and code_of(b) == code_of(b2))
    after_db = trip_row(tid)
    check("F4 чужая запись ничего не изменила", "строка trips та же (статус, версия, АЗС, seq)",
          f"до {before_db}, после {after_db}", before_db == after_db)
    status, _, body, _ = http("GET", f"{TRIP}/v1/trips/{tid}", token=owner, label="owner get after foreign")
    check("F4 владелец после попыток чужого", "200, ответ API тот же", f"{status}, тот же: {body == s['mq_final']}",
          status == 200 and body == s["mq_final"])


def ids():
    """One driver request (P3) across trip → broker → planner → broker → trip, by log lines."""
    s = e.load()
    rid, tid = s["mq_rid"], s["trip_id"]
    chain = {}
    for name in ("trip", "planner"):
        chain[name] = [d for d in _log(name) if d.get("request_id") == rid]
    need = [
        ("trip", lambda d: d.get("path", "").endswith("/positions") and d.get("status") == 202, "запрос P3 202"),
        ("trip", lambda d: d["message"].startswith("stop_missed") and d.get("trip_id") == tid and d.get("route_version") == 2,
         "stop_missed v2"),
        ("trip", lambda d: d["message"] == "event_not_published" and d.get("event_id") == s["mq_event"],
         "event_not_published (брокер остановлен)"),
        ("trip", lambda d: d["message"] == "event_published StopMissed.v1" and d.get("event_id") == s["mq_event"]
         and d.get("trip_id") == tid and d.get("route_version") == 2, "event_published StopMissed.v1"),
        ("planner", lambda d: d["message"].startswith("replan_started") and d.get("event_id") == s["mq_event"]
         and d.get("trip_id") == tid and d.get("route_version") == 2, "replan_started"),
        ("planner", lambda d: d["message"].startswith("replan_stored") and d.get("trip_id") == tid, "replan_stored"),
        ("planner", lambda d: d["message"] == "event_published PlanReady.v1" and d.get("event_id") == s["mq_plan_event"]
         and d.get("trip_id") == tid and d.get("route_version") == 2, "event_published PlanReady.v1"),
        ("trip", lambda d: d["message"].startswith("plan_ready_applied") and d.get("event_id") == s["mq_apply_event"]
         and d.get("route_version") == 2, "plan_ready_applied"),
    ]
    found = []
    for svc, pred, label in need:
        hit = next((d for d in chain[svc] if pred(d)), None)
        found.append((label, hit is not None))
        if hit:
            print(f"   {hit['timestamp']} {svc:7} {hit['level']:5} {hit['message'][:60]:60} "
                  f"v{hit.get('route_version', '')} event {str(hit.get('event_id', ''))[:8]}")
    check("F4 сквозной request_id P3 по логам trip и planner",
          "8 звеньев: запрос, stop_missed, event_not_published, StopMissed, replan_started/stored, PlanReady, применение",
          f"{[(l, ok) for l, ok in found if not ok] or 'все найдены'}", all(ok for _, ok in found))
    fields = {"timestamp", "service", "level", "request_id", "message"}
    for name in ("trip", "planner", "routing", "catalog", "vehicle", "auth"):
        lines = _log(name)
        missing = sum(1 for d in lines if not fields <= d.keys())
        check(f"F4 логи {name}: обязательные поля", "timestamp, service, level, request_id, message в каждой строке",
              f"{len(lines)} строк, без полей {missing}", lines and missing == 0)


TRACE = re.compile(r"Traceback|File \"/|psycopg|pika\.|postgresql://|amqp://|/usr/local/lib/python|"
                   r"site-packages|\"stack\"|Exception\b", re.I)
JWT = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.")
# "Bearer <credential>" (RFC 6750 b64token). A bare scheme name — the platform's
# "WWW-Authenticate: Bearer" on 401, or 'Bearer realm="…"' / 'Bearer error="…"' — is not a leak.
BEARER = re.compile(r"Bearer\s+(?![A-Za-z_]+=)[A-Za-z0-9._~+/-]{8,}=*")


def leaked(text: str, secrets) -> list[str]:
    """What of this run's secrets, JWTs and bearer credentials the text contains."""
    found = ["secret" for x in secrets if x in text]
    found += ["jwt"] * len(JWT.findall(text)) + ["bearer"] * len(BEARER.findall(text))
    return found


def leaks():
    secrets = [x for x in (STATE / "secrets.txt").read_text().split() if x]
    rows = [json.loads(x) for x in (STATE / "responses.jsonl").read_text(encoding="utf-8").splitlines()]
    errors = [r for r in rows if r["status"] >= 400]
    # body AND headers of every answer: secrets of this run, JWTs, bearer credentials (Codex D4:
    # only known passwords were looked for here, a token in a header or body passed)
    bad_secret = [f"{r['label']}: {sorted(set(hits))}" for r in rows
                  if (hits := leaked(r["body"] + "\n" + json.dumps(r["headers"], ensure_ascii=False), secrets))]
    bad_trace = [r["label"] for r in errors if TRACE.search(r["body"])]
    check("F4 ответы клиенту без секретов", f"0 из {len(rows)} ответов (тело и заголовки) содержат пароли, "
          "секреты этого прогона, JWT или Bearer-токен",
          f"{len(bad_secret)} {bad_secret[:3]}", not bad_secret)
    check("F4 ошибки без внутренних трассировок", f"0 из {len(errors)} ответов 4xx/5xx со stack trace, адресами БД/брокера",
          f"{len(bad_trace)} {bad_trace[:3]}", not bad_trace and len(errors) >= 20)
    for name in ("trip", "planner", "routing", "catalog", "vehicle", "auth"):
        text = (STATE / "logs" / f"{name}.log").read_text(encoding="utf-8", errors="replace")
        hits = sum(1 for x in secrets if x in text) + len(JWT.findall(text)) + text.count("Bearer ")
        check(f"F4 лог {name} без секретов и токенов", "0 паролей, JWT и Bearer", f"{hits}", hits == 0)


STEPS = {f.__name__: f for f in (setup, routing_hang, routing_down, routing_back, db_down, db_frozen, db_back,
                                 mq_down, mq_logs, mq_back, compute_trip, compute_miss,
                                 compute_stored, compute_back, access, ids, leaks)}
if __name__ == "__main__":
    STEPS[os.environ["E2E_STEP"]]()
    sys.exit(1 if e.FAILED else 0)
