"""评价一个摆法：在内存里挪器件，比较挪前挪后。KiCad 自带 python，板子须 10.0 格式。
  placeeval.py board.kicad_pcb U10:0,-1 R59:0,-1 ...   （写法同 place.py：REF:dx,dy  REF@x,y  /角度  /=角度）
比较项：
  飞线长    挪到的器件所连的网，按焊盘算最小生成树的长度（不看已有走线，只看摆法；GND 和焊盘多于 --maxpads 的网不算）
  未连接    KiCad 算的未连接数（已有走线被挪开的会算进去）
  占位重叠  和同面别的器件新出现的重叠（有外框用外框，没有用焊盘外接矩形外扩 0.1 mm）
"""
import argparse, math, re, sys
import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("moves", nargs="+")
ap.add_argument("--maxpads", type=int, default=40)
ap.add_argument("--margin", type=float, default=0.1, help="没有外框时焊盘外接矩形外扩 mm")
ap.add_argument("--top", type=int, default=15, help="列出变化最大的这么多个网")
a = ap.parse_args()
MARGIN = a.margin

b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
moves = []
for s in a.moves:
    m = re.fullmatch(r"([^:@/]+)(?:([:@])(-?[\d.]+),(-?[\d.]+))?(?:/(=?)(-?[\d.]+))?", s)
    if not m:
        sys.exit(f"看不懂 {s}")
    fp = b.FindFootprintByReference(m.group(1))
    if not fp:
        sys.exit(f"没有 {m.group(1)}")
    moves.append((fp, m.groups()))
refs = {fp.GetReference() for fp, _ in moves}
nets = sorted({p.GetNetname() for fp, _ in moves for p in fp.Pads() if p.GetNetname() and p.GetNetname() != "GND"})


def mst(points):
    if len(points) < 2:
        return 0.0
    inn = [False] * len(points); d = [math.inf] * len(points); d[0] = 0; tot = 0.0
    for _ in points:
        i = min((j for j in range(len(points)) if not inn[j]), key=lambda j: d[j])
        inn[i] = True; tot += d[i]
        for j in range(len(points)):
            if not inn[j]:
                d[j] = min(d[j], math.hypot(points[i][0] - points[j][0], points[i][1] - points[j][1]))
    return tot / 1e6


def net_pads():
    out = {n: [] for n in nets}
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname() in out:
                out[p.GetNetname()].append((p.GetPosition().x, p.GetPosition().y))
    return out


def body(fp):
    """占位：有外框（courtyard）用外框，没有就用焊盘外接矩形外扩 --margin（AD 导进来的封装都没有外框）"""
    fp.BuildCourtyardCaches()
    for side in (pcbnew.F_CrtYd, pcbnew.B_CrtYd):
        cy = fp.GetCourtyard(side)
        if cy.OutlineCount():
            return side, pcbnew.SHAPE_POLY_SET(cy)
    bb = None
    for p in fp.Pads():
        q = p.GetBoundingBox()
        bb = q if bb is None else bb.Merge(q) or bb
    if bb is not None:
        bb.Inflate(int(MARGIN * 1e6))
    ps = pcbnew.SHAPE_POLY_SET()
    if bb is not None:
        ps.NewOutline()
        for x, y in ((bb.GetLeft(), bb.GetTop()), (bb.GetRight(), bb.GetTop()), (bb.GetRight(), bb.GetBottom()), (bb.GetLeft(), bb.GetBottom())):
            ps.Append(x, y)
    return (pcbnew.B_CrtYd if fp.IsFlipped() else pcbnew.F_CrtYd), ps


def overlaps():
    """被挪器件和同面别的器件的占位重叠：{(甲, 乙): 面积 mm²}"""
    res = {}
    B = {fp.GetReference(): body(fp) for fp in b.GetFootprints()}
    for fp, _ in moves:
        side, mine = B[fp.GetReference()]
        if mine.OutlineCount() == 0:
            continue
        for ref, (s2, th) in B.items():
            if ref == fp.GetReference() or s2 != side or th.OutlineCount() == 0 or not th.BBox().Intersects(mine.BBox()):
                continue
            x = pcbnew.SHAPE_POLY_SET(mine); x.BooleanIntersection(th)
            ar = x.Area() / 1e12
            if ar > 1e-4:
                res[tuple(sorted((fp.GetReference(), ref)))] = ar
    return res


def measure():
    b.BuildConnectivity()
    np_ = net_pads()
    L = {n: (mst(pts) if len(pts) <= a.maxpads else None) for n, pts in np_.items()}
    return L, b.GetConnectivity().GetUnconnectedCount(False), overlaps()


L0, U0, O0 = measure()
for fp, (ref, kind, x, y, absrot, rot) in moves:
    if rot is not None:
        ang = float(rot) if not absrot else float(rot) - fp.GetOrientationDegrees()
        fp.Rotate(fp.GetPosition(), pcbnew.EDA_ANGLE(ang, pcbnew.DEGREES_T))
    if kind == ":":
        fp.Move(pcbnew.VECTOR2I(int(round(float(x) * 1e6)), int(round(-float(y) * 1e6))))
    elif kind == "@":
        tgt = pcbnew.VECTOR2I(int(round(o.x + float(x) * 1e6)), int(round(o.y - float(y) * 1e6)))
        fp.Move(tgt - fp.GetPosition())
L1, U1, O1 = measure()

tot0 = sum(v for v in L0.values() if v is not None); tot1 = sum(v for v in L1.values() if v is not None)
print(f"挪 {len(moves)} 个器件，涉及 {len(nets)} 个网（不含 GND）")
print(f"  飞线长合计 {tot0:.2f} → {tot1:.2f} mm（{tot1 - tot0:+.2f}）")
print(f"  未连接 {U0} → {U1}（{U1 - U0:+d}，含已有走线被挪开的）")
new_ov = {k: v for k, v in O1.items() if k not in O0}
gone_ov = [k for k in O0 if k not in O1]
print(f"  占位重叠：新出现 {len(new_ov)}，消失 {len(gone_ov)}，仍有 {len(O1) - len(new_ov)}")
for (p, q), ar in sorted(new_ov.items(), key=lambda kv: -kv[1]):
    print(f"      新 {p} × {q} {ar:.3f} mm²")
ch = sorted(((n, L0[n], L1[n]) for n in nets if L0[n] is not None), key=lambda t: -abs(t[2] - t[1]))
print(f"  变化最大的网：")
for n, l0, l1 in ch[:a.top]:
    if abs(l1 - l0) < 0.005:
        break
    print(f"      {n:18s} {l0:7.2f} → {l1:7.2f}（{l1 - l0:+.2f}）")
