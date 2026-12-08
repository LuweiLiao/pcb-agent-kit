"""多层找路：在栅格上用 A* 找一条能走的线（可换层打孔），输出 RouteTracks 的计划。KiCad 自带 python，板子须 10.0 格式。
  maze.py board.kicad_pcb plan.json [-o out.json] [--png out.png]
plan.json:
  {"box": [x0, x1, y0, y1], "res": 0.04, "clr": 0.127, "via": 0.4, "via_cost": 1.0,
   "ignore": ["CAN1-H", ...],                 # 当作不存在的网（准备重布的）
   "layers": ["F.Cu", "In2.Cu", "In3.Cu", "In4.Cu", "B.Cu"],   # 默认可走的层
   "routes": [{"net": "CAN1-H", "from": {"at": [x, y], "layers": ["F.Cu"]} 或 {"pad": "PWRC2.3"},
               "to": {...}, "width": 0.1524, "layers": [...], "no_via": [[x0,x1,y0,y1], ...],
               "keepout": [{"box": [x0,x1,y0,y1], "layers": ["In2.Cu"]}],   # 禁布区（不给层=全部层），plan 顶层也可以给
               "probe": [[x, y], ...]}]}                                     # 打印这些点能不能走/打孔
几根线按顺序找，前面找到的线和孔当作后面的障碍。走线只用 0°/45°/90°，转弯有代价，打孔代价 via_cost mm。
同网的铜不算障碍；PWR1（GND 平面）会重新铺，不算障碍。
结果是近似的（栅格 res），要用 rt.py 试布核对间距。
"""
import argparse, heapq, json, math, sys
import numpy as np
import pcbnew

# 会重新铺的铜不算障碍：默认是 In1.Cu（默认主地平面）；设了 KW_REFILL（网名正则）就按网名判断，所有层都算
import os as _os, re as _re
_REFILL = _re.compile(_os.environ["KW_REFILL"]) if _os.environ.get("KW_REFILL") else None
def zone_is_obstacle(z, L):
    if _REFILL is not None:
        return not _REFILL.search(z.GetNetname())
    return L != pcbnew.In1_Cu
from PIL import Image, ImageDraw

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("plan")
ap.add_argument("-o", "--out"); ap.add_argument("--png")
a = ap.parse_args()
P = json.load(open(a.plan, encoding="utf-8"))
x0, x1, y0, y1 = P["box"]
res = P.get("res", 0.04); clr = P.get("clr", 0.127); via_d = P.get("via", 0.4)
via_cost = P.get("via_cost", 1.0) / res
ignore = set(P.get("ignore", []))
slack = P.get("slack", res / 2)   # 栅格乐观量：外扩少算这么多，宁可多给路，再由 rt.py 精确核对

b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
CU = list(b.GetEnabledLayers().CuStack())
NAME = {L: pcbnew.BOARD.GetStandardLayerName(L) for L in CU}
ID = {v: k for k, v in NAME.items()}
ERR = pcbnew.ERROR_INSIDE
W, H = int(round((x1 - x0) / res)) + 1, int(round((y1 - y0) / res)) + 1
px = lambda X, Y: (((X - o.x) / 1e6 - x0) / res, (y1 + (Y - o.y) / 1e6) / res)   # 板内坐标 -> 像素
tw = lambda P_: ((P_.x - o.x) / 1e6, -(P_.y - o.y) / 1e6)
cell = lambda x, y: (int(round((x - x0) / res)), int(round((y1 - y) / res)))
mm = lambda u, v: (round(x0 + u * res, 4), round(y1 - v * res, 4))
bx = pcbnew.BOX2I(pcbnew.VECTOR2I(int(o.x + (x0 - 1) * 1e6), int(o.y - (y1 + 1) * 1e6)),
                  pcbnew.VECTOR2L(int((x1 - x0 + 2) * 1e6), int((y1 - y0 + 2) * 1e6)))


def shapes(L):
    out = []
    for t in b.GetTracks():
        if t.IsOnLayer(L) and t.GetBoundingBox().Intersects(bx):
            ps = pcbnew.SHAPE_POLY_SET(); t.TransformShapeToPolygon(ps, L, 0, 2000, ERR)
            out.append((t.GetNetname(), ps))
    for fp in b.GetFootprints():
        if fp.GetBoundingBox().Intersects(bx):
            for p in fp.Pads():
                if p.IsOnLayer(L) and p.FlashLayer(L):
                    out.append((p.GetNetname(), p.GetEffectivePolygon(L, ERR)))
    for z in b.Zones():
        if z.IsOnLayer(L) and not z.GetIsRuleArea() and zone_is_obstacle(z, L) and z.IsFilled():
            out.append((z.GetNetname(), z.GetFilledPolysList(L)))
    return out


SH = {L: shapes(L) for L in CU}
HOLES = []
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_VIA_T and t.GetBoundingBox().Intersects(bx):
        HOLES.append((t.GetNetname(), t.GetPosition(), t.GetDrillValue() / 2e6))
for fp in b.GetFootprints():
    if fp.GetBoundingBox().Intersects(bx):
        for p in fp.Pads():
            if p.HasHole():
                HOLES.append((p.GetNetname(), p.GetPosition(), min(p.GetDrillSize().x, p.GetDrillSize().y) / 2e6))
EDGE = pcbnew.SHAPE_POLY_SET(); b.GetBoardPolygonOutlines(EDGE, True)


def poly_fill(dr, g):
    for i in range(g.OutlineCount()):
        ch = g.Outline(i)
        pts = [px(ch.CPoint(k).x, ch.CPoint(k).y) for k in range(ch.PointCount())]
        if len(pts) > 2:
            dr.polygon(pts, fill=1)
        for h in range(g.HoleCount(i)):
            hc = g.Hole(i, h)
            hp = [px(hc.CPoint(k).x, hc.CPoint(k).y) for k in range(hc.PointCount())]
            if len(hp) > 2:
                dr.polygon(hp, fill=0)


def blocked(L, net, grow):
    """这一层别的网的铜外扩 grow mm 后的位图（1=挡）"""
    im = Image.new("1", (W, H), 0); dr = ImageDraw.Draw(im)
    for n, ps in SH[L]:
        if (n == net and n) or n in ignore:
            continue
        g = pcbnew.SHAPE_POLY_SET(ps)
        g.Inflate(int(max(0.0, grow - slack) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
        poly_fill(dr, g)
    return im


def draw_line(im, p, q, half):
    """在位图上画一段圆头粗线，p/q 为 mm 坐标，half 为半宽 mm"""
    dr = ImageDraw.Draw(im)
    (u0, v0), (u1, v1) = [((x - x0) / res, (y1 - y) / res) for x, y in (p, q)]
    r = half / res
    dr.line([(u0, v0), (u1, v1)], fill=1, width=max(1, int(round(2 * r))))
    for u, v in ((u0, v0), (u1, v1)):
        dr.ellipse([u - r, v - r, u + r, v + r], fill=1)


DIRS = [(1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1), (0, 1), (1, 1)]
found = []   # 前面找到的线：(net, width, [(x, y, layer)], [vias (x, y)])


def anchor(spec):
    """起止点：返回 (x, y, [层名])"""
    if "pad" in spec:
        ref, num = spec["pad"].split(".")
        fp = b.FindFootprintByReference(ref)
        for p in fp.Pads():
            if p.GetNumber() == num:
                x, y = tw(p.GetPosition())
                if "at" in spec:
                    x, y = spec["at"]
                ls = [NAME[L] for L in CU if p.IsOnLayer(L) and p.FlashLayer(L)]
                return x, y, spec.get("layers", ls)
        sys.exit(f"找不到焊盘 {spec['pad']}")
    return spec["at"][0], spec["at"][1], spec["layers"]


def route(R):
    net, w = R["net"], R.get("width", 0.1524)
    lnames = R.get("layers", P.get("layers", [NAME[L] for L in CU if L != pcbnew.In1_Cu]))
    Ls = [ID[n] for n in lnames]
    half = w / 2 + clr
    vr = via_d / 2
    free = []
    for L in Ls:
        im = blocked(L, net, half)
        for fn, fw, pts, vias in found:
            if fn == net:
                continue
            for (xa, ya, la), (xb, yb, lb) in zip(pts, pts[1:]):
                if la == lb == NAME[L]:
                    draw_line(im, (xa, ya), (xb, yb), fw / 2 + half)
            for vx, vy in vias:
                draw_line(im, (vx, vy), (vx, vy), vr + half)
        free.append(bytearray((~np.array(im, dtype=bool)).astype(np.uint8).tobytes()))
    # 能打孔的位置：所有铜层外扩 + 孔对孔 + 板边
    vim = Image.new("1", (W, H), 0)
    for L in CU:
        vim = Image.fromarray(np.array(vim) | np.array(blocked(L, net, vr + clr)))
    dv = ImageDraw.Draw(vim)
    for n, c, hr in HOLES:
        if (n == net and n) or n in ignore:
            continue
        r = (hr + 0.15 + 0.25 - slack) / res; u, v = px(c.x, c.y)
        dv.ellipse([u - r, v - r, u + r, v + r], fill=1)
    for fn, fw, pts, vias in found:
        if fn == net:
            continue
        for (xa, ya, la), (xb, yb, lb) in zip(pts, pts[1:]):
            if la == lb:
                draw_line(vim, (xa, ya), (xb, yb), fw / 2 + vr + clr)
        for vx, vy in vias:
            draw_line(vim, (vx, vy), (vx, vy), max(2 * vr + clr, 0.15 + 0.15 + 0.25))
    inside = Image.new("1", (W, H), 0)
    eg = pcbnew.SHAPE_POLY_SET(EDGE); eg.Deflate(int((vr + 0.2) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
    poly_fill(ImageDraw.Draw(inside), eg)
    vim = np.array(vim, dtype=bool) | ~np.array(inside, dtype=bool)
    for bxx in R.get("no_via", []):
        ua, va = cell(bxx[0], bxx[3]); ub, vb = cell(bxx[1], bxx[2])
        vim[max(0, va):vb + 1, max(0, ua):ub + 1] = True
    viaok = bytearray((~vim).astype(np.uint8).tobytes())

    for ko in R.get("keepout", []) + P.get("keepout", []):   # 禁布区：{"box": [x0,x1,y0,y1], "layers": [...]}，不给层就是全部层
        ua, va = cell(ko["box"][0], ko["box"][3]); ub, vb = cell(ko["box"][1], ko["box"][2])
        for i, L in enumerate(Ls):
            if NAME[L] in ko.get("layers", [NAME[q] for q in Ls]):
                for vv in range(max(0, va), min(H, vb + 1)):
                    free[i][vv * W + max(0, ua): vv * W + min(W, ub + 1)] = bytes(min(W, ub + 1) - max(0, ua))
    for q in R.get("probe", []):
        u, v = cell(*q)
        print(f"  探测 {q}: 能打孔 {viaok[v * W + u]}  能走 " + " ".join(f"{NAME[L]}:{free[i][v * W + u]}" for i, L in enumerate(Ls)))
    sx, sy, sl = anchor(R["from"]); ex, ey, el = anchor(R["to"])
    su, sv = cell(sx, sy); eu, ev = cell(ex, ey)
    sL = [Ls.index(ID[n]) for n in sl if ID[n] in Ls]; eL = {Ls.index(ID[n]) for n in el if ID[n] in Ls}
    nL = len(Ls)
    for li in sL:
        free[li][sv * W + su] = 1
    for li in eL:
        free[li][ev * W + eu] = 1
    t45, t90 = R.get("turn45", 0.4), R.get("turn90", 4.0)
    hfun = lambda u, v: (lambda dx, dy: max(dx, dy) + 0.4142 * min(dx, dy))(abs(u - eu), abs(v - ev))
    g = {}; parent = {}; heap = []
    for li in sL:
        k = (li, su, sv, 8); g[k] = 0.0; heapq.heappush(heap, (hfun(su, sv), 0.0, k))
    goal = None; n_exp = 0
    while heap:
        f, gc, k = heapq.heappop(heap)
        if gc > g.get(k, 1e18):
            continue
        li, u, v, d = k
        n_exp += 1
        if u == eu and v == ev and li in eL:
            goal = k; break
        for nd, (du, dv_) in enumerate(DIRS):
            if d != 8:
                t = abs(nd - d); t = min(t, 8 - t)
                if t > 2:
                    continue
                tc = 0 if t == 0 else (t45 if t == 1 else t90)
            else:
                tc = 0
            nu, nv = u + du, v + dv_
            if not (0 <= nu < W and 0 <= nv < H) or not free[li][nv * W + nu]:
                continue
            ng = gc + (1.4142 if du and dv_ else 1.0) + tc
            nk = (li, nu, nv, nd)
            if ng < g.get(nk, 1e18):
                g[nk] = ng; parent[nk] = k; heapq.heappush(heap, (ng + hfun(nu, nv), ng, nk))
        if viaok[v * W + u]:
            for lj in range(nL):
                if lj != li and free[lj][v * W + u]:
                    nk = (lj, u, v, 8); ng = gc + via_cost
                    if ng < g.get(nk, 1e18):
                        g[nk] = ng; parent[nk] = k; heapq.heappush(heap, (ng + hfun(u, v), ng, nk))
    if goal is None:
        return None, n_exp, (free, viaok, Ls)
    path = [goal]
    while path[-1] in parent:
        path.append(parent[path[-1]])
    path.reverse()
    return path, n_exp, (free, viaok, Ls)


def to_plan(R, path, Ls):
    """格点路径 -> 拐点 + RouteTracks 计划"""
    pts = []   # (x, y, 层名)
    vias = []
    prev = None
    for i, (li, u, v, d) in enumerate(path):
        x, y = mm(u, v); ln = NAME[Ls[li]]
        if prev and prev[2] != ln:
            vias.append((x, y))
        pts.append((x, y, ln)); prev = (x, y, ln)
    # 去掉共线的中间点（同层、方向不变）
    keep = [pts[0]]
    for i in range(1, len(pts) - 1):
        a_, b_, c_ = keep[-1], pts[i], pts[i + 1]
        if b_[2] != a_[2] or c_[2] != b_[2]:
            keep.append(b_); continue
        d1 = (np.sign(round(b_[0] - a_[0], 4)), np.sign(round(b_[1] - a_[1], 4)))
        d2 = (np.sign(round(c_[0] - b_[0], 4)), np.sign(round(c_[1] - b_[1], 4)))
        if d1 != d2:
            keep.append(b_)
    keep.append(pts[-1])
    # 换层的点在 keep 里会出现两次（同一位置不同层），合成一个打孔航点
    plans = []
    start, k0 = R["from"], 0
    if len(keep) > 1 and (keep[1][0], keep[1][1]) == (keep[0][0], keep[0][1]) and keep[1][2] != keep[0][2]:
        # 起点就换层（盘中孔）：先单独打一个孔，后面的线从孔开始
        at = list(start.get("at", keep[0][:2])) if isinstance(start, dict) else list(keep[0][:2])
        plans.append({"comment": f"maze: {R['net']} 起点打孔", "start": start, "layer": keep[0][2],
                      "waypoints": [{"at": at, "via": keep[1][2]}], "width": R.get("width", 0.1524)})
        start, k0 = {"at": at}, 1
    wps = []
    for i in range(k0 + 1, len(keep) - 1):
        x, y, ln = keep[i]
        if i + 1 < len(keep) and (keep[i + 1][0], keep[i + 1][1]) == (x, y) and keep[i + 1][2] != ln:
            wps.append({"at": [x, y], "via": keep[i + 1][2]})
        elif (keep[i - 1][0], keep[i - 1][1]) == (x, y):
            continue
        else:
            wps.append([x, y])
    plans.append({"comment": f"maze: {R['net']}", "start": start, "layer": keep[k0][2],
                  "waypoints": wps, "end": R["to"], "width": R.get("width", 0.1524)})
    length = sum(math.hypot(q[0] - p_[0], q[1] - p_[1]) for p_, q in zip(keep, keep[1:]))
    return plans, keep, vias, length


out_routes = []; panels = []
for R in P["routes"]:
    path, n_exp, (free, viaok, Ls) = route(R)
    if path is None:
        print(f"{R['net']}: 找不到路（展开 {n_exp} 个状态）")
        out_routes.append({"net": R["net"], "status": "none"})
        found.append((R["net"], R.get("width", 0.1524), [], []))
        continue
    plans, keep, vias, length = to_plan(R, path, Ls)
    found.append((R["net"], R.get("width", 0.1524), keep, vias))
    print(f"{R['net']}: 长 {length:.2f} mm，孔 {len(vias)} {vias}，拐点 {sum(len(q['waypoints']) for q in plans)}（展开 {n_exp}）")
    print("   ", " → ".join(f"{p_[2][:3]}({p_[0]:.3f},{p_[1]:.3f})" for p_ in keep))
    out_routes.append({"net": R["net"], "status": "ok", "plans": plans})

if a.out:
    json.dump({"mode": "mark", "routes": [q for r in out_routes if r["status"] == "ok" for q in r["plans"]]},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("计划", a.out)
if a.png:
    from PIL import ImageFont
    f = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 12)
    COLS = [(220, 40, 40), (40, 90, 220), (20, 150, 20), (200, 120, 0), (150, 0, 150), (0, 150, 150)]
    lnames = P.get("layers", [NAME[L] for L in CU if L != pcbnew.In1_Cu])
    UP = max(1, int(round(0.02 / res * 0 + 25 * res)))
    ims = []
    for ln in lnames:
        L = ID[ln]
        im = Image.new("RGB", (W, H), (255, 255, 255))
        im.paste((200, 200, 200), mask=blocked(L, "", slack))
        im = im.resize((W * UP, H * UP), Image.NEAREST); d = ImageDraw.Draw(im)
        k = UP / res
        for gx in np.arange(math.ceil(x0), x1 + 1e-9, 1.0):
            d.line([((gx - x0) * k, 0), ((gx - x0) * k, H * UP)], fill=(225, 225, 225)); d.text(((gx - x0) * k + 2, 14), f"{gx:g}", fill=0, font=f)
        for gy in np.arange(math.ceil(y0), y1 + 1e-9, 1.0):
            d.line([(0, (y1 - gy) * k), (W * UP, (y1 - gy) * k)], fill=(225, 225, 225)); d.text((2, (y1 - gy) * k + 2), f"{gy:g}", fill=0, font=f)
        for i, (fn, fw, pts, vias) in enumerate(found):
            c = COLS[i % len(COLS)]
            for (xa, ya, la), (xb, yb, lb) in zip(pts, pts[1:]):
                if la == lb == ln:
                    d.line([((xa - x0) * k, (y1 - ya) * k), ((xb - x0) * k, (y1 - yb) * k)], fill=c, width=max(2, int(fw * k)))
            for vx, vy in vias:
                r = via_d / 2 * k; d.ellipse([(vx - x0) * k - r, (y1 - vy) * k - r, (vx - x0) * k + r, (y1 - vy) * k + r], outline=c, width=2)
        d.rectangle([0, 0, W * UP, 13], fill=(255, 255, 255)); d.text((3, 0), ln + "  " + "  ".join(fn for fn, *_ in found), fill=0, font=f)
        ims.append(im)
    cols = min(3, len(ims)); rows = (len(ims) + cols - 1) // cols; pw, ph = ims[0].size
    sheet = Image.new("RGB", (cols * (pw + 6), rows * (ph + 6)), (60, 60, 60))
    for i, im in enumerate(ims):
        sheet.paste(im, ((i % cols) * (pw + 6), (i // cols) * (ph + 6)))
    sheet.save(a.png); print("图", a.png, sheet.size)
