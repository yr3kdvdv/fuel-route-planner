"""Generates the planner test data (B5, #6): a synthetic 400 km road graph from Iasi for the
routing fixture adapter and the stations the catalog receives through its batch API.

    python3 lab2/tests/planner/data/make_fixtures.py   # rewrites the two JSON files

Not real roads and not real stations. The straight line from Iasi runs 400 km on bearing 200°,
so a station's offset along the line equals its road distance up to the spur. The main road
is 400 000 m and 18 000 s (80 km/h, 0.045 s per metre). Each station hangs on a dead-end spur
off a junction on the main road: road distance to the station = junction offset + spur,
via-station distance = 400 000 + 2 × spur, detour = 2 × spur seconds. The numbers below are
what the planner tests expect; they are derived here once, by hand, not from the planner.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

R = 6_371_008.8
ORIGIN = (47.1585, 27.6014)        # Iasi (contract example)
BEARING = 200.0
TOTAL_M, TOTAL_S = 400_000, 18_000
S_PER_M = TOTAL_S / TOTAL_M         # 0.045


def destination(start, bearing_deg, distance_m):
    lat1, lon1 = map(math.radians, start)
    b, d = math.radians(bearing_deg), distance_m / R
    lat2 = math.asin(math.sin(lat1) * math.cos(d) + math.cos(lat1) * math.sin(d) * math.cos(b))
    lon2 = lon1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(lat1),
                             math.cos(d) - math.sin(lat1) * math.sin(lat2))
    return (round(math.degrees(lat2), 6), round(math.degrees(lon2), 6))


def on_line(offset_m):
    return destination(ORIGIN, BEARING, offset_m)


def beside(offset_m, side_m):
    """A point side_m to the left (east, bearing 110°) of the line at offset_m."""
    return destination(on_line(offset_m), BEARING - 90, side_m)


# station: id suffix, road distance to the station, spur metres, spur seconds (one way),
# metres from the line, fuel types, opening_hours, time zone, note
STATIONS = [
    ("100", 100_000, 100, 120, 400, ["diesel"], "24/7", "Europe/Bucharest",
     "только дизель: fuel_type_mismatch для бензина"),
    ("120", 120_000, 2_250, 390, 150, ["petrol", "diesel"], "24/7", "Europe/Bucharest",
     "150 м от трассы, но заезд 2.25 км через развязку: объезд 780 с = 13 мин"),
    ("150", 150_000, 100, 150, 600, ["petrol"], "Mo-Su 10:00-20:00", "Europe/Bucharest",
     "прибытие 09:54:55.5 местного, открывается в 10:00: closed_at_arrival"),
    ("170", 170_000, 100, 120, 200, ["petrol", "diesel"], "24/7", "Europe/Bucharest",
     "объезд 240 с, ближе двух st-200*: первая при равном объезде"),
    ("200a", 200_000, 100, 120, 120, ["petrol", "diesel", "lpg"], "Mo-Su 06:00-22:00",
     "Europe/Bucharest", "близнец st-200b: тот же объезд и то же расстояние, порядок по id"),
    ("200b", 200_000, 100, 120, 130, ["petrol", "diesel"], "Mo-Su 06:00-22:00",
     "Europe/Bucharest", "близнец st-200a, по другую сторону развязки"),
    ("210", 210_000, 100, 120, 300, ["petrol"], "Mo-Su 10:00-20:00", "Europe/Budapest",
     "зона Europe/Budapest (UTC+1, условно): прибытие 10:39 по Бухаресту = 09:39 местного, закрыта"),
    ("230", 230_000, 100, 150, 250, ["petrol"], "Mo-Fr 08:00-18:00; PH off", "Europe/Bucharest",
     "часы с PH не разбираются: hours_unknown"),
    ("240", 240_000, 200, 180, 500, ["petrol"], None, "Europe/Bucharest",
     "часов нет в источнике: hours_unknown"),
    ("260", 260_000, 100, 210, 350, ["petrol", "diesel"], "Mo-Su 06:00-22:00", "Europe/Bucharest",
     "объезд 420 с"),
    ("2857", 285_700, 100, 150, 300, ["petrol", "diesel"], "24/7", "Europe/Bucharest",
     "25 л: при прибытии 5.001 л ≥ 5 — допускается"),
    ("2858", 285_800, 100, 150, 300, ["petrol", "diesel"], "24/7", "Europe/Bucharest",
     "25 л: при прибытии 4.994 л < 5, на экране ≈5.0 л и ≈286 км — исключается"),
    ("330", 330_000, 100, 150, 400, ["petrol"], "24/7", "Europe/Bucharest",
     "25 л: остаток 1.9 л — ниже резерва"),
]
ISLAND = ("isl", 180_000, 500, ["petrol"], "24/7", "Europe/Bucharest",
          "в коридоре (500 м от трассы), но дорога без связи с графом: routing no_route")


def build():
    nodes = {"O": {"lat": ORIGIN[0], "lon": ORIGIN[1], "note": "старт: Яссы"}}
    end = on_line(TOTAL_M)
    junctions = sorted({TOTAL_M} | {d - spur for _, d, spur, *_ in STATIONS})
    edges, prev, prev_off = [], "O", 0
    for off in junctions:
        name = "D" if off == TOTAL_M else f"J{off}"
        lat, lon = end if off == TOTAL_M else on_line(off)
        nodes[name] = {"lat": lat, "lon": lon,
                       "note": "финиш, 400 км по трассе" if name == "D" else f"развязка, {off} м"}
        edges.append({"from": prev, "to": name, "distance_m": off - prev_off,
                      "duration_s": (off - prev_off) * 45 / 1000, "oneway": False})
        # offsets are multiples of 50 m, so every duration is a multiple of 2.25 s: exact in
        # binary floating point, the sum along the road is exactly 18 000 s
        prev, prev_off = name, off
    upserts = []
    for sid, dist, spur_m, spur_s, side, fuels, hours, tz, note in STATIONS:
        name = f"S{sid}"
        lat, lon = beside(dist - spur_m, side if sid != "200b" else -side)
        nodes[name] = {"lat": lat, "lon": lon, "note": f"st-node-{sid}: {note}"}
        edges.append({"from": f"J{dist - spur_m}", "to": name, "distance_m": spur_m,
                      "duration_s": spur_s, "oneway": False})
        upserts.append(_station(sid, lat, lon, fuels, hours, tz))
    sid, off, side, fuels, hours, tz, note = ISLAND
    lat, lon = beside(off, side)
    nodes["Sisl"] = {"lat": lat, "lon": lon, "note": f"st-node-{sid}: {note}"}
    lat2, lon2 = beside(off + 600, side + 300)
    nodes["Sisl2"] = {"lat": lat2, "lon": lon2, "note": "остров"}
    edges.append({"from": "Sisl", "to": "Sisl2", "distance_m": 700, "duration_s": 60, "oneway": False})
    upserts.append(_station(sid, lat, lon, fuels, hours, tz))
    graph = {"meta": {"description": "Синтетический граф planner (B5, #6): трасса 400 000 м / 18 000 с из Ясс "
                                     "на азимут 200°, станции на тупиковых съездах. Не реальные дороги. "
                                     "Сгенерирован make_fixtures.py.",
                      "units": "distance_m — метры, duration_s — секунды"},
             "nodes": nodes, "edges": edges}
    stations = {"meta": {"description": "Станции для catalog (POST /internal/v1/stations/batch). Учебные, не OSM. "
                                        "Сгенерированы make_fixtures.py.",
                         "notes": {f"st-node-{s[0]}": s[-1] for s in STATIONS} | {"st-node-isl": ISLAND[-1]}},
                "destination": {"lat": end[0], "lon": end[1]},
                "upserts": upserts}
    return graph, stations


def _station(sid, lat, lon, fuels, hours, tz):
    # station_id in the catalog is st-node-<osm_id>: st-node-170, st-node-2001 (200a), st-node-999
    osm_id = {"200a": 2001, "200b": 2002, "isl": 999}.get(sid) or int(sid)
    return {"osm_type": "node", "osm_id": osm_id, "name": f"Учебная АЗС {sid}",
            "brand": None if sid == "240" else "DemoFuel", "location": {"lat": lat, "lon": lon},
            "fuel_types": fuels, "opening_hours": hours, "timezone": tz}


if __name__ == "__main__":
    here = Path(__file__).resolve().parent
    graph, stations = build()
    (here / "planner-graph.json").write_text(json.dumps(graph, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    (here / "planner-stations.json").write_text(json.dumps(stations, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(f"{len(graph['nodes'])} nodes, {len(graph['edges'])} edges, {len(stations['upserts'])} stations")
