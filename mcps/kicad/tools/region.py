"""一片区域的现状：器件、网（本地/进出/路过）、每层占用、未连接。KiCad 自带 python，板子须 10.0 格式。
  region.py board.kicad_pcb x0,x1,y0,y1 [--drc drc.json] [-o out.json]
网的分类：
  本地  这一片里的焊盘全在框内
  进出  框内有焊盘，框外也有
  路过  框内没有焊盘，只有线/孔经过
"""
import argparse, collections, json, re
import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("box")
ap.add_argument("--drc"); ap.add_argument("-o", "--out")
a = ap.parse_args()
x0, x1, y0, y1 = map(float, a.box.split(","))
b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: ((P.x - o.x) / 1e6, -(P.y - o.y) / 1e6)
inside = lambda p: x0 <= p[0] <= x1 and y0 <= p[1] <= y1
CU = {b.GetLayerName(l): l for l in b.GetEnabledLayers().CuStack()}
ALIAS = {"Top Layer": "TOP", "PWR1": "PWR1", "Layer 1": "L3", "Layer 2": "L4", "PWR2": "PWR2", "Bottom Layer": "BOT"}
NAME_STD = {b.GetLayerName(l): pcbnew.LayerName(l) for l in b.GetEnabledLayers().CuStack()}

fps_in, pads_in, pads_out = [], collections.defaultdict(list), collections.defaultdict(int)
for fp in b.GetFootprints():
    c = tw(fp.GetPosition())
    fin = inside(c)
    if fin:
        fps_in.append((fp.GetReference(), fp.GetValue(), "BOT" if fp.IsFlipped() else "TOP",
                       (round(c[0], 3), round(c[1], 3)), fp.GetOrientationDegrees()))
    for p in fp.Pads():
        n = p.GetNetname()
        if not n:
            continue
        if fin:
            pads_in[n].append(f"{fp.GetReference()}.{p.GetNumber()}")
        else:
            pads_out[n] += 1

# 线：裁到框内算长度（简单按端点在框内的比例近似：两端都在框内=全长，一端=一半）
seg = collections.defaultdict(lambda: collections.defaultdict(float))
vias = collections.Counter()
for t in b.GetTracks():
    n = t.GetNetname()
    if t.Type() == pcbnew.PCB_VIA_T:
        if inside(tw(t.GetPosition())):
            vias[n] += 1
        continue
    s, e = tw(t.GetStart()), tw(t.GetEnd())
    k = inside(s) + inside(e)
    if k:
        seg[n][ALIAS.get(b.GetLayerName(t.GetLayer()), b.GetLayerName(t.GetLayer()))] += t.GetLength() / 1e6 * k / 2

nets = set(pads_in) | set(seg) | set(vias)
rows = []
for n in nets:
    kind = ("本地" if pads_out[n] == 0 else "进出") if n in pads_in else "路过"
    rows.append({"net": n, "kind": kind, "pads_in": sorted(pads_in.get(n, [])), "pads_out": pads_out[n],
                 "len": {k: round(v, 2) for k, v in seg[n].items()}, "vias": vias[n]})

# 每层占用：框内铜面积 / 框面积（不含 PWR1 地平面）
area = (x1 - x0) * (y1 - y0)
occ = {}
box = pcbnew.SHAPE_POLY_SET()
box.NewOutline()
for X, Y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)):
    box.Append(int(o.x + X * 1e6), int(o.y - Y * 1e6))
for name, L in CU.items():
    ps = pcbnew.SHAPE_POLY_SET()
    for t in b.GetTracks():
        if t.IsOnLayer(L):
            t.TransformShapeToPolygon(ps, L, 0, 5000, pcbnew.ERROR_INSIDE)
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.IsOnLayer(L) and p.FlashLayer(L):
                ps.Append(p.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE))
    ps.Simplify()
    ps.BooleanIntersection(box)
    occ[ALIAS.get(name, name)] = round(ps.Area() / 1e12 / area * 100, 1)

un = []
if a.drc:
    d = json.load(open(a.drc, encoding="utf-8"))
    ox, oy = o.x / 1e6, o.y / 1e6
    for u in d["unconnected_items"]:
        p0, p1 = u["items"][0]["pos"], u["items"][1]["pos"]
        q0, q1 = (p0["x"] - ox, -(p0["y"] - oy)), (p1["x"] - ox, -(p1["y"] - oy))
        if inside(q0) or inside(q1):
            n = re.search(r"\[(.*?)\]", u["items"][0]["description"]).group(1)
            un.append({"net": n, "a": u["items"][0]["description"][:60], "b": u["items"][1]["description"][:60]})

print(f"区域 x {x0}..{x1} y {y0}..{y1}（{area:.0f} mm²）：器件 {len(fps_in)}，网 {len(nets)}")
print("每层铜占用 %：", occ)
for kind in ("本地", "进出", "路过"):
    rs = sorted([r for r in rows if r["kind"] == kind], key=lambda r: -sum(r["len"].values()))
    print(f"\n{kind} {len(rs)} 个：")
    for r in rs:
        print(f"  {r['net']:18s} 框内焊盘 {len(r['pads_in']):2d} 框外 {r['pads_out']:3d}  线 {r['len']}  孔 {r['vias']}")
nonGND = [u for u in un if u["net"] != "GND"]
print(f"\n框内未连接：非GND {len(nonGND)}，GND {len(un) - len(nonGND)}")
for u in nonGND:
    print("  ", u["net"], "|", u["a"], "|", u["b"])
if a.out:
    json.dump({"box": [x0, x1, y0, y1], "footprints": fps_in, "nets": rows, "occupancy": occ, "unconnected": un},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
