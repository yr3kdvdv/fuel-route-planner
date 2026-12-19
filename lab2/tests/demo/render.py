#!/usr/bin/env python3
"""Static HTML scheme of one demo run (B8, #9): the path, stations, GPS points and the results,
drawn from the anonymised result JSON of demo.py or demo_osrm.py. No JavaScript, no map tiles,
no network: one self-contained file with an inline SVG.

    python3 lab2/tests/demo/render.py IN.json OUT.html
"""
from __future__ import annotations

import html
import json
import math
import sys
from pathlib import Path

COLORS = {"candidate": "#1a7f37", "selected": "#0b57d0", "excluded": "#b3261e", "noise": "#9aa0a6",
          "gps": "#0b57d0", "road": "#5f6368"}


def esc(v) -> str:
    return html.escape(str(v), quote=True)


def project(points, w=900, h=560, pad=40):
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    k = math.cos(math.radians(sum(lats) / len(lats)))
    x0, x1 = min(lons) * k, max(lons) * k
    y0, y1 = min(lats), max(lats)
    s = min((w - 2 * pad) / max(x1 - x0, 1e-9), (h - 2 * pad) / max(y1 - y0, 1e-9))

    def f(lat, lon):
        return round(pad + (lon * k - x0) * s, 1), round(h - pad - (lat - y0) * s, 1)
    return f


def svg(scheme: dict) -> str:
    road = [tuple(p) for p in scheme["road"]]
    stations = scheme.get("stations", [])
    gps = scheme.get("gps", [])
    pts = road + [(s["lat"], s["lon"]) for s in stations] + [(g["lat"], g["lon"]) for g in gps]
    f = project(pts)
    parts = ['<svg viewBox="0 0 900 560" width="100%" role="img" aria-label="Схема пути" '
             'xmlns="http://www.w3.org/2000/svg" style="background:#fafafa;border:1px solid #ddd">']
    parts.append('<polyline fill="none" stroke="%s" stroke-width="3" points="%s"/>'
                 % (COLORS["road"], " ".join("%s,%s" % f(*p) for p in road)))
    for label, p in (("старт", road[0]), ("финиш", road[-1])):
        x, y = f(*p)
        parts.append(f'<circle cx="{x}" cy="{y}" r="6" fill="#000"/><text x="{x + 9}" y="{y + 4}" '
                     f'font-size="13" font-weight="bold">{esc(scheme.get(label + "_label", label))}</text>')
    sel, missed = scheme.get("selected"), scheme.get("missed")
    labels = len(stations) <= 20  # a real route has dozens of stations: colour and tooltip only
    placed: list[float] = []      # label baselines already used (all labels go to the right)

    def free_y(y: float) -> float:
        while any(abs(y - q) < 13 for q in placed):
            y += 13
        placed.append(y)
        return y

    for s in sorted(stations, key=lambda s: (-s["lat"], s["id"])):
        x, y = f(s["lat"], s["lon"])
        st = s.get("status_25_10", "")
        color = COLORS["selected"] if s["id"] == sel else COLORS["candidate"] if st == "candidate" else COLORS["excluded"]
        parts.append(f'<circle cx="{x}" cy="{y}" r="5" fill="{color}"><title>{esc(s["id"])}: {esc(st)}</title></circle>')
        if labels or s["id"] == missed:
            short = s["id"].replace("st-node-", "").replace("st-way-", "w")
            text = f'{short} ✕ выбрана и пропущена' if s["id"] == missed else f'{short} {st.replace("excluded:", "")}'
            ly = free_y(y + 4)
            parts.append(f'<line x1="{x + 5}" y1="{y}" x2="{x + 40}" y2="{ly - 4}" stroke="{color}" stroke-width="0.5"/>'
                         f'<text x="{x + 43}" y="{ly}" font-size="10" fill="{color}">{esc(text)}</text>')
    if gps:  # a column in the free space left of the road: never clipped, never over a station label
        x0, y0 = f(gps[0]["lat"], gps[0]["lon"])
        parts.append(f'<text x="30" y="{y0 - 150}" font-size="11" font-weight="bold">GPS у выбранной АЗС:</text>')
    for k, g in enumerate(gps):
        x, y = f(g["lat"], g["lon"])
        color = COLORS["noise"] if g.get("result") == "noise" else COLORS["gps"]
        name = f'{g.get("label", "seq " + str(g["seq"]))} (seq {g["seq"]})'
        ly = y0 - 134 + 14 * k
        parts.append(f'<rect x="{x - 4}" y="{y - 4}" width="8" height="8" fill="{color}" stroke="#fff">'
                     f'<title>GPS {esc(name)}: {esc(g.get("result"))}</title></rect>'
                     f'<rect x="30" y="{ly - 8}" width="8" height="8" fill="{color}"/>'
                     f'<text x="43" y="{ly}" font-size="10" fill="{color}">{esc(name)}: {esc(g.get("result"))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def main(src: str, dst: str) -> None:
    run = json.loads(Path(src).read_text(encoding="utf-8"))
    rev = run.get("revision", {})
    scheme = run.get("scheme")
    rows = "".join(
        f'<tr class="{"ok" if s["ok"] else "fail"}"><td>{esc(s["id"])}</td><td>{"PASS" if s["ok"] else "FAIL"}</td>'
        f'<td>{esc(s["title"])}</td><td>{esc(s["input"])}</td><td>{esc(s["expected"])}</td><td>{esc(s["actual"])}</td></tr>'
        for s in run.get("steps", []))
    legend = (f'<span style="color:{COLORS["selected"]}">● выбранная</span> · '
              f'<span style="color:{COLORS["candidate"]}">● кандидат</span> · '
              f'<span style="color:{COLORS["excluded"]}">● исключена</span> · '
              f'<span style="color:{COLORS["gps"]}">■ GPS принята</span> · '
              f'<span style="color:{COLORS["noise"]}">■ GPS шум</span>')
    summ = run.get("summary", {})
    gps_legend = ""
    if (scheme or {}).get("gps"):
        gps_legend = " GPS-точки: " + ", ".join(f'{g.get("label", "?")} = seq {g["seq"]} ({g.get("result")})'
                                                for g in scheme["gps"]) + "."
    counts = {}
    for st in (scheme or {}).get("stations", []):
        key = "candidate" if st.get("status_25_10") == "candidate" else "excluded"
        counts[key] = counts.get(key, 0) + 1
    doc = f"""<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><title>{esc(run.get("title", "Fuel Route Planner · демо"))}</title>
<style>body{{font:14px/1.45 system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#202124}}
table{{border-collapse:collapse;width:100%;font-size:12px}}td,th{{border:1px solid #ddd;padding:4px 6px;vertical-align:top}}
tr.fail td{{background:#fce8e6}}.cap{{background:#fff4e5;border:1px solid #f0c36d;padding:8px 12px}}code{{font-size:12px}}</style></head>
<body><h1>{esc(run.get("title", "Fuel Route Planner · демо на фиксированных данных"))}</h1>
<p class="cap"><b>Статический снимок одного прогона</b>, а не живая карта. Ревизия <code>{esc(rev.get("sha", "?"))}</code>
(ветка {esc(rev.get("branch", "?"))}, изменённых отслеживаемых файлов при запуске: {esc(rev.get("dirty_tracked_files", "?"))}),
начало {esc(run.get("started_at", "?"))}. {esc(run.get("kind", ""))}.
{esc((scheme or {}).get("note", ""))}. Идентификаторы поездки и плана обезличены, токенов нет.
HTML построен lab2/tests/demo/render.py из JSON рядом с ним.</p>
<p>Итог: {esc(summ.get("passed"))} PASS, FAIL: {esc(summ.get("failed"))}</p>
{svg(scheme) if scheme else ""}
<p>{legend}.{gps_legend} Статус станций — план 25 л, лимит объезда 10 мин: кандидатов {counts.get("candidate", 0)}, исключено {counts.get("excluded", 0)} (причина — в подсказке и подписи).</p>
<p><b>Пример для водителя:</b> {esc(run.get("driver_example", "—"))}</p>
<h2>Шаги: вход, ожидание, факт</h2>
<table><tr><th>id</th><th></th><th>шаг</th><th>вход</th><th>ожидание</th><th>факт</th></tr>{rows}</table>
<h2>Время</h2><pre>{esc(json.dumps(run.get("timings_s", {}), ensure_ascii=False, indent=1))}</pre>
</body></html>
"""
    Path(dst).write_text(doc, encoding="utf-8")
    print(f"схема: {dst}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
