"""Контур России и соседних стран для карты стенда (lab/static/geo.json).

Источник: Natural Earth 1:50m (общественное достояние) в виде TopoJSON из пакета world-atlas@2.0.2:
  https://cdn.jsdelivr.net/npm/world-atlas@2.0.2/countries-50m.json
Запуск: python lab/geo.py <путь к countries-50m.json>
Результат кладётся в репозиторий, поэтому стенду интернет не нужен.
"""
import json
import sys
from pathlib import Path

OUT = Path(__file__).with_name("static") / "geo.json"
BBOX = (14, 34, 115, 78)          # lon/lat окна, из которого берутся соседи России
TOL = 0.04                         # упрощение контура, градусы


def decode(topo):
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    arcs = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for dx, dy in arc:
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        arcs.append(pts)
    return arcs


def ring(arcs, idx):
    pts = []
    for i in idx:
        a = arcs[i] if i >= 0 else arcs[~i][::-1]
        pts.extend(a if not pts else a[1:])
    return pts


def simplify(pts, tol):
    """Дуглас - Пекер."""
    if len(pts) < 4:
        return pts
    (x1, y1), (x2, y2) = pts[0], pts[-1]
    dx, dy = x2 - x1, y2 - y1
    norm = (dx * dx + dy * dy) ** 0.5 or 1e-9
    k, dmax = 0, 0
    for i in range(1, len(pts) - 1):
        d = abs(dy * pts[i][0] - dx * pts[i][1] + x2 * y1 - y2 * x1) / norm
        if d > dmax:
            k, dmax = i, d
    if dmax <= tol:
        return [pts[0], pts[-1]]
    return simplify(pts[:k + 1], tol)[:-1] + simplify(pts[k:], tol)


def simplify_ring(pts, tol):
    """У кольца первая и последняя точки совпадают: делим его по самой дальней точке."""
    x0, y0 = pts[0]
    k = max(range(len(pts)), key=lambda i: (pts[i][0] - x0) ** 2 + (pts[i][1] - y0) ** 2)
    return simplify(pts[:k + 1], tol)[:-1] + simplify(pts[k:], tol)


def polygons(geom, arcs):
    polys = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
    return [[ring(arcs, r) for r in poly] for poly in polys]


def main(src):
    topo = json.load(open(src, encoding="utf-8"))
    arcs = decode(topo)
    out = {"source": "Natural Earth 1:50m, world-atlas@2.0.2", "russia": [], "neighbors": []}
    for g in topo["objects"]["countries"]["geometries"]:
        if g["type"] not in ("Polygon", "MultiPolygon"):
            continue
        is_ru = g["properties"]["name"] == "Russia"
        for poly in polygons(g, arcs):
            outer = poly[0]
            if is_ru:   # Чукотка за 180-м меридианом: продолжаем долготу дальше 180
                outer = [(x + 360 if x < -100 else x, y) for x, y in outer]
            xs, ys = [p[0] for p in outer], [p[1] for p in outer]
            if not is_ru and (max(xs) < BBOX[0] or min(xs) > BBOX[2] or max(ys) < BBOX[1] or min(ys) > BBOX[3]):
                continue
            if (max(xs) - min(xs)) * (max(ys) - min(ys)) < 0.05:     # мелкие острова не нужны
                continue
            simple = [[round(x, 2), round(y, 2)] for x, y in simplify_ring(outer, TOL)]
            (out["russia"] if is_ru else out["neighbors"]).append(simple)
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")
    print(f"{OUT.name}: Россия {len(out['russia'])} контуров, соседи {len(out['neighbors'])}, "
          f"{OUT.stat().st_size // 1024} КБ")


if __name__ == "__main__":
    main(sys.argv[1])
