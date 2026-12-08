"""布局检查（KiCad 自带 python 跑）：在内存里把器件按 moves 挪好，查
  - 板内：外框（没有外框就用焊盘外接矩形外扩 0.1 mm）要整个落在板框里、不压挖孔；
  - 重叠：同一面的外框两两不能重叠（面积 > 0.01 mm²）；
  - 飞线：挪动的器件所连的网（去掉 GND 和焊盘超过 40 个的网），按焊盘最小生成树算总长，挪前挪后对比。
用法：place_check.py board.kicad_pcb out.json [move ...] [--all]
  move 写法同 place：U10:0,-1（相对）、U10@x,y（绝对）、/90 再转、/=180 设成绝对角度。坐标孪生 mm，y 向上。
  --all：不管挪没挪，把板上所有器件都查一遍（布局过门用）。
"""
import json
import math
import re
import sys

import pcbnew

args = [a for a in sys.argv[1:] if not a.startswith("--")]
ALL = "--all" in sys.argv
b = pcbnew.LoadBoard(args[0])
out_path = args[1]
moves = args[2:]

o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda p: (round((p.x - o.x) / 1e6, 3), round(-(p.y - o.y) / 1e6, 3))
ki = lambda x, y: pcbnew.VECTOR2I(int(round(x * 1e6 + o.x)), int(round(-y * 1e6 + o.y)))

fps = {fp.GetReference(): fp for fp in b.GetFootprints()}


def pad_pts():
    return {r: [(p, p.GetPosition()) for p in fp.Pads()] for r, fp in fps.items()}


def mst_len(pts):
    """Prim 最小生成树总长（mm）"""
    if len(pts) < 2:
        return 0.0
    done = [pts[0]]
    rest = list(pts[1:])
    best = {i: math.dist(pts[0], q) for i, q in enumerate(rest)}
    tot = 0.0
    while best:
        i = min(best, key=best.get)
        tot += best.pop(i)
        q = rest[i]
        for j in best:
            d = math.dist(q, rest[j])
            if d < best[j]:
                best[j] = d
    return tot


def net_lengths(nets):
    by = {n: [] for n in nets}
    for fp in fps.values():
        for p in fp.Pads():
            n = p.GetNetname()
            if n in by:
                by[n].append(tw(p.GetPosition()))
    return {n: mst_len(v) for n, v in by.items()}


moved = []
for s in moves:
    m = re.fullmatch(r"([^:@/]+)(?:([:@])(-?[\d.]+),(-?[\d.]+))?(?:/(=?)(-?[\d.]+))?", s)
    if not m or m.group(1) not in fps:
        continue
    moved.append(m)

refs = [m.group(1) for m in moved]
# 挪动器件涉及的网
nets = set()
for r in refs:
    for p in fps[r].Pads():
        n = p.GetNetname()
        if n and not re.match(r"^(GND|GNDA|GNDD|AGND|DGND)$", n, re.I):
            nets.add(n)
cnt = {}
for fp in fps.values():
    for p in fp.Pads():
        cnt[p.GetNetname()] = cnt.get(p.GetNetname(), 0) + 1
nets = {n for n in nets if cnt.get(n, 0) <= 40}
before = net_lengths(nets)

for m in moved:
    ref, kind, x, y, absrot, rot = m.groups()
    fp = fps[ref]
    if kind == ":":
        fp.Move(pcbnew.VECTOR2I(int(round(float(x) * 1e6)), int(round(-float(y) * 1e6))))
    elif kind == "@":
        fp.SetPosition(ki(float(x), float(y)))
    if rot is not None:
        if absrot:
            fp.SetOrientationDegrees(float(rot))
        else:
            fp.SetOrientationDegrees(fp.GetOrientationDegrees() + float(rot))

after = net_lengths(nets)

outline = pcbnew.SHAPE_POLY_SET()
b.GetBoardPolygonOutlines(outline, True)
ob = b.GetBoardEdgesBoundingBox()


def court(fp):
    """器件占位：先用外框层，没有就用焊盘外接矩形外扩 0.1 mm"""
    side = pcbnew.B_CrtYd if fp.IsFlipped() else pcbnew.F_CrtYd
    try:
        fp.BuildCourtyardCaches()
    except Exception:
        pass
    c = fp.GetCourtyard(side)
    if c is not None and c.OutlineCount() > 0:
        return pcbnew.SHAPE_POLY_SET(c), "外框"
    bb = None
    for p in fp.Pads():
        pb = p.GetBoundingBox()
        if bb is None:
            bb = pcbnew.BOX2I(pb.GetOrigin(), pb.GetSize())
        else:
            bb.Merge(pb)
    if bb is None:
        return None, ""
    bb.Inflate(int(0.1e6))
    ps = pcbnew.SHAPE_POLY_SET()
    ps.NewOutline()
    for px, py in ((bb.GetLeft(), bb.GetTop()), (bb.GetRight(), bb.GetTop()), (bb.GetRight(), bb.GetBottom()),
                   (bb.GetLeft(), bb.GetBottom())):
        ps.Append(px, py)
    return ps, "焊盘框"


def area_mm2(ps):
    return ps.Area() / 1e12


def sub(a, c):
    d = pcbnew.SHAPE_POLY_SET(a)
    d.BooleanSubtract(c)
    return d


def inter(a, c):
    d = pcbnew.SHAPE_POLY_SET(a)
    d.BooleanIntersection(c)
    return d


check_refs = list(fps) if ALL else refs
cache = {}
for r, fp in fps.items():
    cache[r] = court(fp)

issues = []
offboard = []
for r in check_refs:
    ps, how = cache[r]
    if ps is None:
        continue
    fp = fps[r]
    bb = fp.GetBoundingBox(False)
    p = tw(fp.GetPosition())
    if not ob.Intersects(bb):
        offboard.append(r)
        continue
    if fp.IsLocked():
        continue   # 锁定的（接插件、开关等由机械定死）常常故意伸出板边，不查越界
    a = area_mm2(sub(ps, outline))
    if a > 0.01:
        issues.append({"kind": "place_outside", "net": r, "at": list(p),
                       "detail": f"{r} 的{how}有 {a:.2f} mm² 在板框外或压到挖孔",
                       "key": f"place_outside|{r}"})

# 外框重叠：同一面；THT 器件两面都算
def sides(fp):
    s = {"B" if fp.IsFlipped() else "F"}
    if any(p.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH) for p in fp.Pads()):
        s = {"F", "B"}
    return s


seen = set()
for r in check_refs:
    ps, how = cache[r]
    if ps is None or r in offboard:
        continue
    bb = fps[r].GetBoundingBox(False)
    for r2, fp2 in fps.items():
        if r2 == r or (r2, r) in seen or r2 in offboard:
            continue
        ps2, how2 = cache[r2]
        if ps2 is None or not (sides(fps[r]) & sides(fp2)):
            continue
        if not bb.Intersects(fp2.GetBoundingBox(False)):
            continue
        a = area_mm2(inter(ps, ps2))
        if a > 0.01:
            seen.add((r, r2))
            pr = tw(fps[r].GetPosition())
            k = "|".join(sorted((r, r2)))
            issues.append({"kind": "place_overlap", "net": r, "at": list(pr),
                           "detail": f"{r} 和 {r2} 的占位重叠 {a:.2f} mm²（{how}/{how2}）",
                           "key": f"place_overlap|{k}"})

res = {"issues": issues, "offboard": offboard,
       "ratsnest_before": round(sum(before.values()), 1), "ratsnest_after": round(sum(after.values()), 1),
       "nets_changed": sorted(([n, round(before[n], 1), round(after[n], 1)] for n in nets
                               if abs(before[n] - after[n]) > 0.5), key=lambda t: t[2] - t[1])}
if ALL:
    # 全板飞线总长（去掉 GND 和大网），给布局前后对比用
    alln = {n for n, c in cnt.items() if n and c <= 40 and not re.match(r"^(GND|GNDA|GNDD|AGND|DGND)$", n, re.I)}
    res["board_ratsnest"] = round(sum(net_lengths(alln).values()), 1)
json.dump(res, open(out_path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
