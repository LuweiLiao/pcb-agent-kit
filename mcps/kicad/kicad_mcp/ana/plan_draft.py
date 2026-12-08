"""起草全板通道规划（第 5 阶段）。KiCad 自带 python，板子须 10.0 格式。
  plan_draft.py board.kicad_pcb intent.json out.json [--png out.png]

做法：
1. 跨模块的信号网（两端落在意图里不同模块的器件上），按“同一对模块 + 同一总线前缀”分组。
2. 每组取两端焊盘的范围，连成一条走廊（两端焊盘外接框的凸包，外扩 0.6 mm）。
3. 按主走方向挑层：层用途里写了方向的按方向挑（横向组 → 横向层），没写的按
   In2.Cu 横、In3.Cu 竖的默认；只有一端在大芯片上、长度 < 8 mm 的组建议走外层。
4. 多组用同一层、走廊交叉的，标出来，让人决定谁换层。
全是草稿：输出给 agent 和用户改，plan_set 写入，用户确认后才算数。
"""
import argparse
import collections
import json
import math
import re

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("out"); ap.add_argument("--png")
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3))

mod_of = {}
for m in I.get("modules", []):
    for r in m["refs"]:
        mod_of[r] = m["name"]
gnds = set(I.get("gnd_domains", {}))
pwr = set(I.get("power", {}))
bus_of = {}
for k, v in I.get("buses", {}).items():
    for n in v:
        bus_of[n] = k
pairs = {n: i for i, pr in enumerate(I.get("diff_pairs", [])) for n in pr}

pads = collections.defaultdict(list)
pad_side = {}
for fp in b.GetFootprints():
    for p in fp.Pads():
        if not p.HasHole():
            pad_side[(fp.GetReference(), p.GetNumber())] = "B.Cu" if p.IsOnLayer(pcbnew.B_Cu) else "F.Cu"
for fp in b.GetFootprints():
    for p in fp.Pads():
        n = p.GetNetname()
        if n and n not in gnds and n not in pwr:
            bb = p.GetBoundingBox()
            (x0, y1), (x1, y0) = tw(bb.GetOrigin()), tw(bb.GetEnd())
            pads[n].append((fp.GetReference(), p.GetNumber(), tw(p.GetPosition()), (x0, x1, y0, y1)))

groups = collections.defaultdict(list)
for n, ps in pads.items():
    mods = sorted({mod_of.get(r, r) for r, *_ in ps})
    if len(mods) < 2:
        continue
    key = (tuple(mods), bus_of.get(n, "") or (f"pair{pairs[n]}" if n in pairs else ""))
    groups[key].append(n)

LDIR = {L["name"]: L.get("direction") for L in I.get("layers", [])}
inner = [L["name"] for L in I.get("layers", []) if L["name"].startswith("In") and (L.get("use") in (None, "signal"))]
if not inner:   # 意图里没写层用途时，才按 6 层板的习惯默认 In2/In3
    inner = ["In2.Cu", "In3.Cu"]
default_dir = {inner[0]: "h", inner[-1]: "v"} if len(inner) >= 2 else {inner[0]: "any"}
for L in inner:
    if LDIR.get(L) in ("h", "v", "any"):
        default_dir[L] = LDIR[L]


LONG_INNER = 18.0   # 两端相距超过这个就走内层（参考飞控板：长的 F9P、P3/P4、CAN、U2、RMII 都在内层）
OUTER_FREE = 0.12   # 外层走廊里器件（焊盘外接框）占比低于这个就走外层


FP_BOX = {"F.Cu": [], "B.Cu": []}
for fp in b.GetFootprints():
    side = "B.Cu" if fp.IsFlipped() else "F.Cu"
    for p in fp.Pads():
        if p.IsOnLayer(pcbnew.B_Cu if side == "B.Cu" else pcbnew.F_Cu):
            bb = p.GetBoundingBox()
            (x0, y1), (x1, y0) = tw(bb.GetOrigin()), tw(bb.GetEnd())
            FP_BOX[side].append((x0 - 0.15, x1 + 0.15, y0 - 0.15, y1 + 0.15))


def occupancy(corridor, L, res=0.25):
    """走廊里这一层被焊盘（外扩 0.15）盖住的比例，粗略按网格点算"""
    xs = [p[0] for p in corridor]; ys = [p[1] for p in corridor]
    ch = pcbnew.SHAPE_LINE_CHAIN()
    for x, y in corridor:
        ch.Append(pcbnew.VECTOR2I(int(x * 1e6), int(y * 1e6)))
    ch.SetClosed(True)
    boxes = [bx for bx in FP_BOX[L] if bx[1] >= min(xs) and bx[0] <= max(xs) and bx[3] >= min(ys) and bx[2] <= max(ys)]
    tot = hit = 0
    x = min(xs)
    while x <= max(xs):
        y = min(ys)
        while y <= max(ys):
            if ch.PointInside(pcbnew.VECTOR2I(int(x * 1e6), int(y * 1e6))):
                tot += 1
                if any(b0 <= x <= b1 and b2 <= y <= b3 for b0, b1, b2, b3 in boxes):
                    hit += 1
            y += res
        x += res
    return hit / tot if tot else 0.0


def hull(points):
    pts = sorted(set(points))
    if len(pts) < 3:
        return pts
    cross = lambda o_, a_, b_: (a_[0] - o_[0]) * (b_[1] - o_[1]) - (a_[1] - o_[1]) * (b_[0] - o_[0])
    lo, up = [], []
    for p in pts:
        while len(lo) >= 2 and cross(lo[-2], lo[-1], p) <= 0:
            lo.pop()
        lo.append(p)
    for p in reversed(pts):
        while len(up) >= 2 and cross(up[-2], up[-1], p) <= 0:
            up.pop()
        up.append(p)
    return lo[:-1] + up[:-1]


chans = []
for (mods, bus), nets in sorted(groups.items(), key=lambda kv: -len(kv[1])):
    pts, ends = [], collections.defaultdict(list)
    for n in nets:
        for r, num, c, (x0, x1, y0, y1) in pads[n]:
            g = 0.6
            pts += [(x0 - g, y0 - g), (x0 - g, y1 + g), (x1 + g, y0 - g), (x1 + g, y1 + g)]
            ends[mod_of.get(r, r)].append(c)
    cents = {m: (sum(p[0] for p in v) / len(v), sum(p[1] for p in v) / len(v)) for m, v in ends.items()}
    cs = list(cents.values())
    dx = max(p[0] for p in cs) - min(p[0] for p in cs)
    dy = max(p[1] for p in cs) - min(p[1] for p in cs)
    length = math.hypot(dx, dy)
    d = "h" if dx >= dy else "v"
    # 走廊：两端（各模块焊盘的重心）之间的一条带子，宽度按线数（线宽 + 间距）留 1.5 倍
    width = max(1.0, len(nets) * (0.254 + 0.254) * 1.5)
    ms = list(cents)
    A_, B_ = max(((cents[p_], cents[q_]) for i, p_ in enumerate(ms) for q_ in ms[i + 1:]), key=lambda t: math.dist(*t))
    vx, vy = B_[0] - A_[0], B_[1] - A_[1]; L_ = math.hypot(vx, vy) or 1.0
    nx, ny = -vy / L_ * width / 2, vx / L_ * width / 2
    corridor = [[round(A_[0] + nx, 2), round(A_[1] + ny, 2)], [round(B_[0] + nx, 2), round(B_[1] + ny, 2)],
                [round(B_[0] - nx, 2), round(B_[1] - ny, 2)], [round(A_[0] - nx, 2), round(A_[1] - ny, 2)]]
    occ = {L: occupancy(corridor, L) for L in ("F.Cu", "B.Cu")}
    best_outer = min(occ, key=occ.get)
    side_cnt = collections.Counter(pad_side[(r, num)] for n in nets for r, num, *_ in pads[n] if (r, num) in pad_side)
    home = side_cnt.most_common(1)[0][0] if side_cnt else best_outer
    all_home = len(side_cnt) == 1
    if length >= LONG_INNER:
        cand = [L for L, dd in default_dir.items() if dd in (d, "any")] or inner
        layer, why = cand[0], f"长 {length:.1f} mm 的跨区线走内层（外层留给器件、扇出和短线，铺铜不被切碎）；主方向{'横' if d == 'h' else '竖'}"
    elif all_home and (length < 8 or occ[home] < OUTER_FREE * 1.5):
        layer, why = home, f"两端焊盘都在 {home}，走廊里器件占 {occ[home]:.0%}，同层走完不打孔"
    elif length < 8:
        layer, why = home, f"两端只隔 {length:.1f} mm，走焊盘多的一面 {home}"
    elif occ[best_outer] < OUTER_FREE:
        layer, why = best_outer, (f"长 {length:.1f} mm，{best_outer} 走廊里器件只占 {occ[best_outer]:.0%}"
                                  f"（另一面 {max(occ.values()):.0%}），外层不打孔就能走")
    else:
        cand = [L for L, dd in default_dir.items() if dd in (d, "any")] or inner
        layer, why = cand[0], f"主方向{'横' if d == 'h' else '竖'}、长 {length:.1f} mm，两个外层走廊里器件都多（{occ}）"
    if bus.startswith("pair"):
        bus = "/".join(sorted(nets))
    name = bus or "-".join(mods)
    chans.append({"group": name, "nets": sorted(nets), "modules": list(mods), "layer": layer, "corridor": corridor,
                  "exclusive": False, "length_mm": round(length, 1), "why": why, "draft": True})


# 同层走廊重叠
def poly(c):
    ch = pcbnew.SHAPE_LINE_CHAIN()
    for x, y in c:
        ch.Append(pcbnew.VECTOR2I(int(x * 1e6), int(y * 1e6)))
    ch.SetClosed(True)
    return pcbnew.SHAPE_POLY_SET(ch)


conflicts = []
for i in range(len(chans)):
    for j in range(i + 1, len(chans)):
        A, B = chans[i], chans[j]
        if A["layer"] != B["layer"] or A["layer"] == "外层" or len(A["corridor"]) < 3 or len(B["corridor"]) < 3:
            continue
        x = poly(A["corridor"])
        x.BooleanIntersection(poly(B["corridor"]))
        ar = x.Area() / 1e12
        if ar > 2:
            conflicts.append([A["group"], B["group"], A["layer"], round(ar, 1)])

out = {"channels": chans, "conflicts": conflicts, "note": "草稿：层和走廊都要人改，冲突的组要决定谁换层或改道"}
json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

if a.png:
    from PIL import Image, ImageDraw, ImageFont
    bb = b.GetBoardEdgesBoundingBox()
    (X0, Y1), (X1, Y0) = tw(bb.GetOrigin()), tw(bb.GetEnd())
    k = 14
    W, H = int((X1 - X0) * k) + 40, int((Y1 - Y0) * k) + 40
    im = Image.new("RGB", (W, H), "white"); dr = ImageDraw.Draw(im, "RGBA")
    f = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 13)
    P = lambda x, y: (20 + (x - X0) * k, 20 + (Y1 - y) * k)
    dr.rectangle([P(X0, Y1), P(X1, Y0)], outline=(80, 80, 80))
    for fp in b.GetFootprints():
        fb = fp.GetBoundingBox()
        (fx0, fy1), (fx1, fy0) = tw(fb.GetOrigin()), tw(fb.GetEnd())
        if (fx1 - fx0) * (fy1 - fy0) > 20:
            dr.rectangle([P(fx0, fy1), P(fx1, fy0)], outline=(150, 150, 150))
            dr.text(P((fx0 + fx1) / 2, (fy0 + fy1) / 2), fp.GetReference(), fill=(90, 90, 90), font=f, anchor="mm")
    COL = {"In2.Cu": (230, 120, 30), "In3.Cu": (40, 170, 190), "F.Cu": (210, 50, 50), "B.Cu": (50, 90, 200)}
    for c in chans:
        col = COL.get(c["layer"], (120, 60, 200))
        if len(c["corridor"]) >= 3:
            dr.polygon([P(*p) for p in c["corridor"]], fill=col + (50,), outline=col + (220,))
            cx = sum(p[0] for p in c["corridor"]) / len(c["corridor"]); cy = sum(p[1] for p in c["corridor"]) / len(c["corridor"])
            dr.text(P(cx, cy), f"{c['group']}({len(c['nets'])})", fill=col, font=f, anchor="mm")
    dr.text((24, 4), "通道草稿：红=F.Cu 蓝=B.Cu 橙=In2.Cu 青=In3.Cu", fill="black", font=f)
    im.save(a.png)

print(json.dumps({"组": len(chans), "按层": dict(collections.Counter(c["layer"] for c in chans)),
                  "同层冲突": conflicts[:20]}, ensure_ascii=False))
