#!/usr/bin/env python3
"""make demo-osrm (B8, #9): the same six services on REAL data — a local OSRM graph prepared
beforehand and the real stations of the Romanian OSM extract, imported by the import service from
a file server inside the compose network. Nothing is downloaded during the run and no public
routing server is used.

Route: Iasi (47.1585, 27.6014) → Bucharest, Piața Unirii (44.4268, 26.1025), both public places.
The expected values are PROPERTIES (route between 286 and 642 km, full tank needs no stop, 25 l
needs one, the 13-minute list contains the 10-minute one), not predicted numbers: the numbers
come from this run and depend on the OSM data date and the OSRM version.
Writes lab2/tests/demo/out/osrm-run.json. Exit 1 on any FAIL.
"""
from __future__ import annotations

import collections
import json
import os
import sys
import time
from pathlib import Path

from demo_lib import (GATEWAY, SERVICES, anon, as_service, check, compose, finish, http, login, logs_with,
                      new_rid, read_env, ready_inside, revision, wait_until)

ORIGIN = {"lat": 47.1585, "lon": 27.6014}          # Iasi, contract example point
DESTINATION = {"lat": 44.4268, "lon": 26.1025}     # Bucharest, Piața Unirii
DEPARTURE = "2026-12-22T08:00:00+02:00"            # Tuesday, Europe/Bucharest
VEHICLE = {"fuel_type": "petrol", "tank_l": 50, "consumption_l_per_100km": 7}


def ids(items):
    return [i["station_id"] for i in items]


def main() -> int:
    env = read_env()
    graph_dir = Path(os.environ.get("OSRM_DATA_DIR", "."))
    graph = os.environ.get("OSRM_GRAPH", "iasi-bucuresti.osrm")
    out: dict = {"kind": "real data: local OSRM graph + real OSM stations (ODbL, © OpenStreetMap contributors)",
                 "title": "Fuel Route Planner · реальный маршрут Яссы → Бухарест (локальный OSRM)",
                 "revision": revision(), "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "gateway": GATEWAY,
                 "graph": {"name": graph, "files_mb": round(sum(p.stat().st_size for p in graph_dir.glob(graph + "*"))
                                                            / 2**20, 1)}}
    names = [u.split(":", 1)[0] for u in env["AUTH_TEST_USERS"].split(",")]
    admin = env.get("AUTH_ADMIN_USERS", "ops_admin").split(",")[0].strip()

    print("== 0. шесть сервисов, routing на локальном OSRM")
    readies = {n: ready_inside(n, p) for n, p, _, _ in SERVICES}
    out["ready"] = readies
    check("R0", "шесть сервисов готовы, routing видит OSRM", "GET /ready внутри контейнеров",
          "6 × 200, routing checks.osrm=up", json.dumps(readies, ensure_ascii=False),
          all(v.startswith("200") for v in readies.values()) and '"osrm": "up"' in readies["routing"])

    print("== 1. импорт реальных АЗС Румынии (import → catalog), файл из сети compose")
    tok_admin = login(admin, env)
    t0 = time.monotonic()
    st, _, job, _ = http("POST", "/v1/imports", tok_admin, {"region": "romania", "source": "geofabrik"})
    jid = job.get("import_id") if isinstance(job, dict) else None
    final = {"status": f"HTTP {st}: {job}"} if st != 202 else wait_until(lambda: (lambda r: r[2] if r[2].get("status") in ("succeeded", "failed", "delivery_failed")
                                else None)(http("GET", f"/v1/imports/{jid}", tok_admin)), 900, 3) or {}
    out.setdefault("timings_s", {})["import"] = round(time.monotonic() - t0, 1)
    ds = final.get("dataset") or {}
    out["import"] = {"status": final.get("status"), "stats": final.get("stats"),
                     "dataset": {k: ds.get(k) for k in ("version", "data_timestamp", "license", "attribution",
                                                        "size_bytes", "test_data")},
                     "source_checksum_prefix": (final.get("source_checksum") or "")[:12]}
    check("R1", "импорт региона romania", "POST /v1/imports {region: romania, source: geofabrik} от администратора",
          "202, затем succeeded; станции переданы в catalog",
          f"{st} → {final.get('status')} за {out['timings_s']['import']} с; stats {final.get('stats')}; "
          f"данные OSM на {ds.get('data_timestamp')}",
          st == 202 and final.get("status") == "succeeded" and (final.get("stats") or {}).get("delivered", 0) > 0)

    print("== 2. реальный маршрут по дорогам (routing → OSRM)")
    st, route = as_service("svc:planner", "POST", "http://routing:8003/internal/v1/routes",
                           {"origin": ORIGIN, "destination": DESTINATION})
    dist, dur = (route or {}).get("distance_m", 0), (route or {}).get("duration_s", 0)
    coords = ((route or {}).get("geometry") or {}).get("coordinates", [])
    out["route"] = {"distance_m": dist, "duration_s": dur, "geometry_points": len(coords)}
    check("R2", "Яссы → Бухарест по графу", "POST /internal/v1/routes (сервисный токен planner)",
          "200, длина > 285 714 м и < 642 857 м (между запасами 25 и 50 л)",
          f"{st}, {dist / 1000:.1f} км, {dur / 60:.0f} мин, {len(coords)} точек линии",
          st == 200 and 285_714.3 < dist < 642_857.1)

    print("== 3. планы: 50 л, 25 л с лимитом 10 и 13 мин (planner → vehicle, routing, catalog)")
    tok_a = login(names[0], env)
    plans = {}
    for key, fuel, limit in (("50l_10", {"full_tank": True}, 10), ("25l_10", {"fuel_l": 25}, 10),
                             ("25l_13", {"fuel_l": 25}, 13)):
        st, _, p, dt = http("POST", "/v1/plans", tok_a, {"origin": ORIGIN, "destination": DESTINATION,
                                                         "departure_at": DEPARTURE, "vehicle": VEHICLE, "fuel": fuel,
                                                         "reserve_l": 5, "max_detour_min": limit})
        out.setdefault("timings_s", {})[f"plan_{key}"] = dt
        plans[key] = p if st == 200 else {"status": f"HTTP {st}", "code": (p or {}).get("code"),
                                          "candidates": [], "excluded": []}
    summary = {}
    for k, p in plans.items():
        reasons = collections.Counter(r for e in p.get("excluded", []) for r in e.get("reasons", []))
        summary[k] = {"status": p.get("status"), "completeness": p.get("completeness"),
                      "unchecked": len(p.get("unchecked_station_ids") or []), "candidates": len(p["candidates"]),
                      "excluded_by_reason": dict(reasons), "range": (p.get("display") or {}).get("range"),
                      "summary": (p.get("display") or {}).get("summary"),
                      "first": [{"id": c["station_id"], "name": c.get("name"), "brand": c.get("brand"), **c["display"],
                                 "detour_s": c["detour_s"]} for c in p["candidates"][:3]]}
    out["plans"] = summary
    p50, p25, p13 = plans["50l_10"], plans["25l_10"], plans["25l_13"]
    check("R3", "полный бак 50 л", "Яссы → Бухарест, бензин 50 л, 7 л/100 км, резерв 5 л",
          "reachable_without_stop (маршрут короче 642.9 км)",
          f"{p50.get('status')}, {summary['50l_10']['candidates']} АЗС для просмотра, "
          f"полнота {p50.get('completeness')}, {out['timings_s']['plan_50l_10']} с",
          p50.get("status") == "reachable_without_stop")
    first = p25["candidates"][0] if p25["candidates"] else {}
    check("R4", "половина бака 25 л, лимит 10 мин", "тот же маршрут, 25 л",
          "stop_required, есть достижимые АЗС (маршрут длиннее 285.7 км)",
          f"{p25.get('status')}, кандидатов {summary['25l_10']['candidates']}, исключены {summary['25l_10']['excluded_by_reason']}, "
          f"не проверены {summary['25l_10']['unchecked']}, полнота {p25.get('completeness')}; первая: "
          f"{first.get('name')} ({first.get('brand')}) {first.get('display')}", p25.get("status") == "stop_required"
          and len(p25["candidates"]) >= 1)
    only13 = sorted(set(ids(p13["candidates"])) - set(ids(p25["candidates"])))
    det = {c["station_id"]: c["detour_s"] for c in p13["candidates"]}
    check("R5", "лимит объезда 10 → 13 мин", "25 л, max_detour_min 10 и 13",
          "список 13 мин содержит список 10 мин; добавленные АЗС имеют объезд 600–780 с",
          f"10 мин: {len(p25['candidates'])}, 13 мин: {len(p13['candidates'])}; только при 13: "
          f"{[(s, round(det[s])) for s in only13][:8]}",
          set(ids(p25["candidates"])) <= set(ids(p13["candidates"])) and all(600 < det[s] <= 780 for s in only13))
    if first:
        out["driver_example"] = (f"{first['name'] or 'АЗС'} ({first.get('brand') or 'сеть неизвестна'}) — "
                                 f"{first['display']['distance']}, {first['display']['detour']}, останется "
                                 f"{first['display']['fuel_at_arrival']}, приезд {first['display']['arrival_local']}, "
                                 f"{first['display']['hours']}. {first['explanation']}")
        print("   пример для водителя:", out["driver_example"])

    print("== 4. отказ движка: OSRM остановлен, routing и planner не перезапускаются")
    compose("stop", "osrm")
    try:
        rid = new_rid()
        st, _, fail, dt = http("POST", "/v1/plans", tok_a, {"origin": ORIGIN, "destination": DESTINATION,
                                                            "departure_at": DEPARTURE, "vehicle": VEHICLE,
                                                            "fuel": {"fuel_l": 25}, "reserve_l": 5, "max_detour_min": 10},
                               headers={"X-Request-ID": rid})
        rr = ready_inside("routing", 8003)
        st_s, _, sres, _ = http("GET", "/v1/stations?lat=47.1585&lon=27.6014&radius_m=5000", tok_a)
        check("R6", "OSRM остановлен", "POST /v1/plans; routing /ready; поиск АЗС в 5 км от центра Ясс",
              "502 routing_error с request_id; routing /ready 503 osrm down; поиск 200",
              f"{st} {fail.get('code')} за {dt} с; routing /ready {rr}; поиск {st_s} ({len(sres.get('stations', []))} АЗС)",
              st == 502 and fail.get("code") == "routing_error" and fail.get("request_id") == rid
              and rr.startswith("503") and st_s == 200)
        out["failure_log"] = logs_with(rid, ["gateway", "planner", "routing"])
    finally:
        compose("start", "osrm")
    back = wait_until(lambda: ready_inside("routing", 8003).startswith("200"), 90, 1)
    check("R7", "OSRM снова запущен", "compose start osrm", "routing /ready 200 без перезапуска routing",
          "200" if back else "нет 200 за 90 с", bool(back))

    step = max(1, len(coords) // 400)
    road = [(round(c[1], 5), round(c[0], 5)) for c in coords[::step]] + ([(coords[-1][1], coords[-1][0])] if coords else [])
    c10 = set(ids(p25["candidates"]))
    out["scheme"] = {
        "note": "Реальная геометрия OSRM (упрощена до ~400 точек) и реальные АЗС OSM; GPS-точек нет — поездка "
                "на реальном маршруте не прогонялась",
        "старт_label": "Яссы", "финиш_label": "Бухарест", "road": road,
        "stations": [{"id": s["station_id"], "lat": s["location"]["lat"], "lon": s["location"]["lon"],
                      "status_25_10": "candidate" if s["station_id"] in c10 else
                      "excluded:" + ",".join(s.get("reasons", []))}
                     for s in p25["candidates"] + p25["excluded"] if s.get("location")],
    }
    out["ids"] = {"plan_25": anon(p25.get("plan_id", ""), "plan")}
    return finish("osrm-run.json", out)


if __name__ == "__main__":
    sys.exit(main())
