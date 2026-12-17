"""Road graph of make e2e (B6, #7): the planner test road (lab2/tests/planner/data/make_fixtures.py,
400 km from Iasi on bearing 200°, the same stations and spurs) with a node every 500 m of the
main road. The routing fixture adapter snaps a point to the nearest node (≤ 1000 m), so a GPS
point anywhere on the road gets a route from where the driver is, not from a junction tens of
kilometres back. Station spurs, durations (0.045 s per metre) and the island are unchanged, so
station road distances are the planner's.

    python3 lab2/tests/e2e/data/make_graph.py OUT.json   # make e2e writes it to its temp dir

Not kept in Git: it is derived deterministically from the planner fixtures at every run.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1] / "planner" / "data" / "make_fixtures.py"
STEP_M = 500


def load_planner_fixtures():
    spec = importlib.util.spec_from_file_location("make_fixtures", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def build() -> dict:
    fx = load_planner_fixtures()
    graph, _ = fx.build()
    junctions = {d - spur for _, d, spur, *_ in fx.STATIONS}
    offsets = sorted(set(range(STEP_M, fx.TOTAL_M, STEP_M)) | junctions | {fx.TOTAL_M})
    nodes = {"O": graph["nodes"]["O"]}
    edges, prev, prev_off = [], "O", 0
    for off in offsets:
        if off == fx.TOTAL_M:
            name = "D"
            nodes[name] = graph["nodes"]["D"]
        elif off in junctions:
            name = f"J{off}"
            nodes[name] = graph["nodes"][name]
        else:
            name = f"M{off}"
            lat, lon = fx.on_line(off)
            nodes[name] = {"lat": lat, "lon": lon, "note": f"трасса, {off} м"}
        edges.append({"from": prev, "to": name, "distance_m": off - prev_off,
                      "duration_s": (off - prev_off) * 45 / 1000, "oneway": False})
        prev, prev_off = name, off
    for name, node in graph["nodes"].items():  # stations and the island
        if name.startswith("S"):
            nodes[name] = node
    edges += [e for e in graph["edges"] if e["to"].startswith("S") or e["from"].startswith("S")]
    return {"meta": {"description": "Граф make e2e (B6, #7): трасса planner (400 000 м / 18 000 с из Ясс, "
                                    "азимут 200°) с узлом каждые 500 м; станции и съезды как в "
                                    "planner-graph.json. Не реальные дороги. Сгенерирован make_graph.py.",
                     "units": "distance_m — метры, duration_s — секунды", "step_m": STEP_M},
            "nodes": nodes, "edges": edges}


if __name__ == "__main__":
    import sys
    g = build()
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "e2e-graph.json"
    out.write_text(json.dumps(g, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"e2e graph: {len(g['nodes'])} nodes, {len(g['edges'])} edges")
