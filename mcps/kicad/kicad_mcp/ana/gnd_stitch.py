"""按规则批量算地孔位置（不落板，只给清单）。KiCad 自带 python，板子须 10.0 格式。
  gnd_stitch.py board.kicad_pcb intent.json plan.json out.json [--box x0,x1,y0,y1] [--net GND]
               [--pad-r 1.0] [--return-r 1.0] [--pitch 2.5] [--via 0.4572] [--drill 0.254] [--clr 0.1524]

地孔是规则活，不需要逐个斟酌：
  pad     每个 IC 的地脚、每个去耦电容的地端，1 mm 内没有同地孔就补一个（取最近的能放的点）
  return  每个信号换层孔，1 mm 内没有地孔就补一个
  grid    铺铜里按 pitch 网格补，离已有地孔太近的跳过
只放在这个地网至少两层有铺铜的地方（孔才连得上两层）；避开别的网的铜、孔、板边、
规划里的专用通道，以及 IC 信号脚正前方 1.2 mm 的出线区。
"""
import argparse
import collections
import json
import math
import re

import pcbnew
from PIL import Image, ImageChops, ImageDraw

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("plan"); ap.add_argument("out")
ap.add_argument("--box"); ap.add_argument("--net")
ap.add_argument("--pad-r", type=float, default=1.0)
ap.add_argument("--return-r", type=float, default=1.0)
ap.add_argument("--pitch", type=float, default=2.5)
ap.add_argument("--via", type=float, default=0.4572)
ap.add_argument("--drill", type=float, default=0.254)
ap.add_argument("--clr", type=float, default=0.1524)
ap.add_argument("--h2h", type=float, default=0.2032, help="孔边到孔边")
ap.add_argument("--edge", type=float, default=0.3)
ap.add_argument("--res", type=float, default=0.04)
ap.add_argument("--fanout", type=float, default=1.2, help="IC 信号脚正前方不放孔的长度")
ap.add_argument("--clr-map", default="{}", help='按网加大的间距，json：{"GNDE": 0.508}（板子的 .kicad_dru 里有的要写进来）')
a = ap.parse_args()
CLR = json.loads(a.clr_map)
clr_of = lambda n: max(a.clr, CLR.get(n, 0.0))

b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
P = json.load(open(a.plan, encoding="utf-8")) if a.plan != "-" else {"channels": []}
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda Q: ((Q.x - o.x) / 1e6, -(Q.y - o.y) / 1e6)
CU = list(b.GetEnabledLayers().CuStack())
ERR = pcbnew.ERROR_INSIDE
edges = b.GetBoardEdgesBoundingBox()
if a.box:
    x0, x1, y0, y1 = map(float, a.box.split(","))
else:
    (x0, y1), (x1, y0) = tw(edges.GetOrigin()), tw(edges.GetEnd())
W, H = int((x1 - x0) / a.res) + 1, int((y1 - y0) / a.res) + 1
px = lambda X, Y: (((X - o.x) / 1e6 - x0) / a.res, (y1 + (Y - o.y) / 1e6) / a.res)
cell_mm = lambda u, v: (round(x0 + u * a.res, 3), round(y1 - v * a.res, 3))
bx = pcbnew.BOX2I(pcbnew.VECTOR2I(int(o.x + (x0 - 2) * 1e6), int(o.y - (y1 + 2) * 1e6)),
                  pcbnew.VECTOR2L(int((x1 - x0 + 4) * 1e6), int((y1 - y0 + 4) * 1e6)))
inbox = lambda xy: x0 <= xy[0] <= x1 and y0 <= xy[1] <= y1

domains = I.get("gnd_domains", {})
targets = [a.net] if a.net else [g for g, d in domains.items() if not d.get("chassis")]
pwr = set(I.get("power", {}))
r = a.via / 2


def fill_poly(dr, g, val=1):
    for i in range(g.OutlineCount()):
        ch = g.Outline(i)
        pts = [px(ch.CPoint(k).x, ch.CPoint(k).y) for k in range(ch.PointCount())]
        if len(pts) > 2:
            dr.polygon(pts, fill=val)
        for h in range(g.HoleCount(i)):
            hc = g.Hole(i, h)
            hp = [px(hc.CPoint(k).x, hc.CPoint(k).y) for k in range(hc.PointCount())]
            if len(hp) > 2:
                dr.polygon(hp, fill=1 - val)


# 各层铜（不含铺铜，铺铜会重铺让开）
copper = []
for L in CU:
    for t in b.GetTracks():
        if t.IsOnLayer(L) and t.GetBoundingBox().Intersects(bx):
            ps = pcbnew.SHAPE_POLY_SET(); t.TransformShapeToPolygon(ps, L, 0, 2000, ERR)
            copper.append((t.GetNetname(), ps))
    for fp in b.GetFootprints():
        if fp.GetBoundingBox().Intersects(bx):
            for p in fp.Pads():
                if p.IsOnLayer(L) and p.FlashLayer(L):
                    copper.append((p.GetNetname(), p.GetEffectivePolygon(L, ERR)))
zone_fill = []   # (网, 层, 填充)
for z in b.Zones():
    if z.GetIsRuleArea() or not z.IsFilled() or not z.GetBoundingBox().Intersects(bx):
        continue
    for L in z.GetLayerSet().CuStack():
        zone_fill.append((z.GetNetname(), L, z.GetFilledPolysList(L)))
holes = []
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_VIA_T:
        holes.append((t.GetNetname(), tw(t.GetPosition()), t.GetDrillValue() / 2e6))
for fp in b.GetFootprints():
    for p in fp.Pads():
        if p.HasHole():
            holes.append((p.GetNetname(), tw(p.GetPosition()), min(p.GetDrillSize().x, p.GetDrillSize().y) / 2e6))

# 不随网变的障碍：板边、专用通道、出线区
static = Image.new("1", (W, H), 1); de = ImageDraw.Draw(static)
outline = pcbnew.SHAPE_POLY_SET(); b.GetBoardPolygonOutlines(outline, True)
outline.Deflate(int((r + a.edge) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
fill_poly(de, outline, 0)
ds = ImageDraw.Draw(static)
for ch in P.get("channels", []):
    if ch.get("exclusive"):
        ds.polygon([((x - x0) / a.res, (y1 - y) / a.res) for x, y in ch["corridor"]], fill=1)
fan = 0
for fp in b.GetFootprints():
    if not re.match(r"^U\d", fp.GetReference()) or not fp.GetBoundingBox().Intersects(bx):
        continue
    cx, cy = tw(fp.GetPosition())
    for p in fp.Pads():
        n = p.GetNetname()
        if not n or n in domains or n in pwr or p.HasHole():
            continue
        x, y = tw(p.GetPosition())
        dx, dy = x - cx, y - cy
        bb = p.GetBoundingBox(); hw, hh = bb.GetWidth() / 2e6, bb.GetHeight() / 2e6
        if abs(dx) >= abs(dy):  # 脚在左右两边，往外是 x 方向
            s = 1 if dx > 0 else -1
            xa, xb = sorted([x + s * hw, x + s * (hw + a.fanout)])
            rect = [xa, xb, y - hh, y + hh]
        else:
            s = 1 if dy > 0 else -1
            ya, yb = sorted([y + s * hh, y + s * (hh + a.fanout)])
            rect = [x - hw, x + hw, ya, yb]
        ds.rectangle([(rect[0] - x0) / a.res, (y1 - rect[3]) / a.res, (rect[1] - x0) / a.res, (y1 - rect[2]) / a.res], fill=1)
        fan += 1

result = {"vias": [], "skipped_domains": {}, "params": vars(a)}
for G in targets:
    # 这个地网在哪些层有铺铜：只在至少两层都有铺铜的地方放
    zl = []
    for z in b.Zones():
        if z.GetNetname() == G and not z.GetIsRuleArea() and z.IsFilled():
            for L in z.GetLayerSet().CuStack():
                zl.append((L, z.GetFilledPolysList(L)))
    layers = {L for L, _ in zl}
    if len(layers) < 2:
        result["skipped_domains"][G] = f"只有 {len(layers)} 层铺铜，打孔连不到第二层"
        continue
    cover = None
    per = {}
    for L, ps in zl:
        im = per.setdefault(L, Image.new("1", (W, H), 0))
        g = pcbnew.SHAPE_POLY_SET(ps); g.Deflate(int(r * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
        fill_poly(ImageDraw.Draw(im), g)
    ims = list(per.values())
    # 至少两层覆盖：两两相与再取或
    two = Image.new("1", (W, H), 0)
    for i in range(len(ims)):
        for j in range(i + 1, len(ims)):
            two = ImageChops.logical_or(two, ImageChops.logical_and(ims[i], ims[j]))
    block = ImageChops.invert(two.convert("L")).convert("1")
    block = ImageChops.logical_or(block, static)
    db = ImageDraw.Draw(block)
    for n, ps in copper:
        if n == G:
            continue
        g = pcbnew.SHAPE_POLY_SET(ps); g.Inflate(int((r + max(clr_of(n), clr_of(G)) + a.res) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
        fill_poly(db, g)
    # 别的网的铺铜带洞，直接画会把洞里已经画上的障碍擦掉：先画到一张单独的图上再并进来
    zim = Image.new("1", (W, H), 0); dz = ImageDraw.Draw(zim)
    for n, L, ps in zone_fill:
        # 主地的大铺铜重铺时会让开新孔，不算障碍；别的网（隔离地、机壳地、电源岛）的铺铜一打孔就会被挖开甚至切断
        if n == G or not n or n == I.get("main_gnd"):
            continue
        g = pcbnew.SHAPE_POLY_SET(ps); g.Inflate(int((r + max(clr_of(n), clr_of(G)) + a.res) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
        zt = Image.new("1", (W, H), 0)
        fill_poly(ImageDraw.Draw(zt), g)
        zim = ImageChops.logical_or(zim, zt)
    block = ImageChops.logical_or(block, zim)
    db = ImageDraw.Draw(block)
    # 外扩都多加一格（a.res）：位图取整会让间距差到一格，DRC 会报（11-14 见过 0.118 < 0.1524）
    for n, c, hr in holes:
        R = a.res + ((hr + a.drill / 2 + a.h2h) if n == G else max(hr + a.drill / 2 + a.h2h, hr + r + max(clr_of(n), clr_of(G))))
        X, Y = (c[0] - x0) / a.res, (y1 - c[1]) / a.res
        db.ellipse([X - R / a.res, Y - R / a.res, X + R / a.res, Y + R / a.res], fill=1)
    data = block.load()
    exist = [c for n, c, _ in holes if n == G]
    picked = []
    min_gap = a.via + a.clr  # 新孔之间中心距

    def ok(xy):
        u, v = int(round((xy[0] - x0) / a.res)), int(round((y1 - xy[1]) / a.res))
        if not (0 <= u < W and 0 <= v < H) or data[u, v]:
            return False
        return all(math.dist(xy, q) >= min_gap for q in picked)

    def nearest(c, R):
        best = None
        steps = int(R / a.res)
        for dv in range(-steps, steps + 1):
            for du in range(-steps, steps + 1):
                xy = (c[0] + du * a.res, c[1] + dv * a.res)
                d = math.dist(xy, c)
                if d <= R and (best is None or d < best[0]) and ok(xy):
                    best = (d, xy)
        return best

    def add(xy, why, anchor):
        xy = (round(xy[0], 3), round(xy[1], 3))
        picked.append(xy)
        result["vias"].append({"net": G, "at": list(xy), "why": why, "anchor": anchor})

    near_any = lambda c, R: any(math.dist(c, q) <= R for q in exist + picked)
    # pad：IC 地脚、去耦电容地端
    decap_caps = {d["cap"] for d in I.get("decaps", []) if d.get("gnd") == G}
    for fp in b.GetFootprints():
        ref = fp.GetReference()
        if not (re.match(r"^U\d", ref) or ref in decap_caps):
            continue
        for p in fp.Pads():
            if p.GetNetname() != G or p.HasHole():
                continue
            c = tw(p.GetPosition())
            if not inbox(c) or near_any(c, a.pad_r):
                continue
            bst = nearest(c, a.pad_r)
            if bst:
                add(bst[1], "pad", f"{ref}.{p.GetNumber()}")
    # return：信号换层孔
    for n, c, _ in holes:
        if n in domains or n in pwr or not n or not inbox(c):
            continue
        dom = next((g for g, d in domains.items() if n in d.get("nets", [])), I.get("main_gnd"))
        if dom != G or near_any(c, a.return_r):
            continue
        bst = nearest(c, a.return_r)
        if bst:
            add(bst[1], "return", f"{n}@{c[0]:.2f},{c[1]:.2f}")
    # grid：先按网格点放；再在细格点上补，凡是 0.7×pitch 内没有地孔的能放就放（细长的铺铜，比如板边的机壳地，网格点落不进去）
    hashed = collections.defaultdict(list)
    HC = a.pitch
    for q in exist + picked:
        hashed[(int(q[0] // HC), int(q[1] // HC))].append(q)

    def near_h(c, R):
        i, j = int(c[0] // HC), int(c[1] // HC)
        return any(math.dist(c, q) <= R for di in (-1, 0, 1) for dj in (-1, 0, 1) for q in hashed[(i + di, j + dj)])

    def add_g(xy):
        add(xy, "grid", "")
        hashed[(int(xy[0] // HC), int(xy[1] // HC))].append(picked[-1])
    gx = math.ceil(x0 / a.pitch) * a.pitch
    while gx <= x1:
        gy = math.ceil(y0 / a.pitch) * a.pitch
        while gy <= y1:
            c = (gx, gy)
            if not near_h(c, a.pitch * 0.7):
                bst = nearest(c, a.pitch * 0.3)
                if bst:
                    add_g(bst[1])
            gy += a.pitch
        gx += a.pitch
    step = a.pitch / 5
    gx = x0
    while gx <= x1:
        gy = y0
        while gy <= y1:
            c = (round(gx, 3), round(gy, 3))
            if ok(c) and not near_h(c, a.pitch * 0.7):
                add_g(c)
            gy += step
        gx += step

json.dump(result, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
import collections
c = collections.Counter((v["net"], v["why"]) for v in result["vias"])
print(json.dumps({"共": len(result["vias"]), "分类": {f"{k[0]}/{k[1]}": n for k, n in c.items()},
                  "跳过的地": result["skipped_domains"], "出线区": fan}, ensure_ascii=False))
