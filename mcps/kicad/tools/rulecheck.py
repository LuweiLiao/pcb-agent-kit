"""布线规矩检查（DRC 管不到的那些）。KiCad 自带 python 运行，板子须 10.0 格式（tools/snap.sh 出的 drc_tmp/cur.kicad_pcb）。
  rulecheck.py board.kicad_pcb [--rules rules.json] [--box x0,x1,y0,y1] [--nets REGEX] [--base old.json] [-o out.json] [--max 12]
查的项（类型名）：
  not_45        线段不是 0°/45°/90°（两头横向偏差小于 offset_tol mm 的不算：导入取整、焊盘中心差几 µm；和写后对齐线头的 10 µm 一致）
  right_angle   两段线 90° 拐弯（不是 T 型接头）
  acute         锐角（拐弯或 T 接头小于 90°）
  dangling      线头悬空（不在焊盘、孔、铺铜、别的线上）
  off_center    线头落在焊盘里但不在焊盘中心（自定义形状焊盘、大于 center_max_pad mm 的焊盘不查）
  fragment      碎线（短于 fragment mm）
  width         线宽低于这个网的要求
  under_ic      别的网从 IC 本体下面走（IC 同面和内层；本体 = 全部焊盘的外框）
  under_ic_own  自己的网在 IC 本体下面走得太长（超过 own_max mm）
  via_under_ic  别的网的孔打在 IC 本体下面
  hug           别的网贴着 IC 焊盘走（边到边小于 hug mm）
  via_size      孔的规格不在允许列表里
  arc           圆弧线
--base 给上一次的 -o 结果时，只列新出现的问题，并统计消失了多少。
规则文件里的 accept 是接受的例外：{"type": "under_ic_own", "net": "REGEX", "box": [x0,x1,y0,y1], "why": "..."}。
"""
import argparse, collections, json, math, re
import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("--rules")
ap.add_argument("--box"); ap.add_argument("--nets")
ap.add_argument("--base"); ap.add_argument("-o", "--out")
ap.add_argument("--max", type=int, default=12)
a = ap.parse_args()

CFG = {"fragment": 0.01, "angle_tol": 0.1, "offset_tol": 0.01, "center_tol": 0.01, "center_max_pad": 1.0,
       "width": [], "default_width": 0.1524,
       "ic_refs": r"^U\d", "ic_exempt": [], "via_under_ic_exempt": [], "own_max": 0.5, "hug": 0.2, "under_ic_inner": True,
       "vias": [[0.4, 0.3]], "accept": []}
if a.rules:
    CFG.update(json.load(open(a.rules, encoding="utf-8")))

b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 4), round(-(P.y - o.y) / 1e6, 4))
NAME = {L: pcbnew.BOARD.GetStandardLayerName(L) for L in b.GetEnabledLayers().CuStack()}
INNER = [L for L in NAME if L not in (pcbnew.F_Cu, pcbnew.B_Cu)]
TOL = 1000  # nm，线头算“重合”的容差

findings = []


def add(kind, level, net, layer, p, msg, ids):
    findings.append({"type": kind, "level": level, "net": net, "layer": NAME.get(layer, str(layer)),
                     "at": list(p), "msg": msg, "ids": [i[:8] for i in ids]})


def width_req(net):
    for r in CFG["width"]:
        if re.search(r["nets"], net):
            return r["min"]
    return CFG["default_width"]


# ---- 收集 ----
segs, arcs, vias = [], [], []
for t in b.GetTracks():
    ty = t.Type()
    if ty == pcbnew.PCB_VIA_T:
        vias.append(t)
    elif ty == pcbnew.PCB_ARC_T:
        arcs.append(t)
    else:
        segs.append(t)
CELL = 500000  # 空间索引格子 0.5 mm
grid = collections.defaultdict(list)   # 格子 -> 线段（查 T 接头）


def cells(x0, y0, x1, y1, pad=0):
    for gx in range((min(x0, x1) - pad) // CELL, (max(x0, x1) + pad) // CELL + 1):
        for gy in range((min(y0, y1) - pad) // CELL, (max(y0, y1) + pad) // CELL + 1):
            yield gx, gy


for t in segs:
    s, e = t.GetStart(), t.GetEnd()
    for c in cells(s.x, s.y, e.x, e.y):
        grid[c].append(t)
ends = collections.defaultdict(list)   # (网, 层, 格点) -> [(线段, 是起点吗)]
key = lambda net, L, P: (net, L, round(P.x / TOL), round(P.y / TOL))
for t in segs + arcs:
    ends[key(t.GetNetname(), t.GetLayer(), t.GetStart())].append((t, True))
    ends[key(t.GetNetname(), t.GetLayer(), t.GetEnd())].append((t, False))
via_at = {}
for v in vias:
    via_at[(v.GetNetname(), round(v.GetPosition().x / TOL), round(v.GetPosition().y / TOL))] = v
pad_grid = collections.defaultdict(list)
ALLPADS = []
for fp in b.GetFootprints():
    for p in fp.Pads():
        bb = p.GetBoundingBox()
        ALLPADS.append((fp, p))
        for c in cells(bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom()):
            pad_grid[c].append((fp, p))
zones = [z for z in b.Zones() if not z.GetIsRuleArea() and z.IsFilled()]


def pads_at(P, net, L):
    out = []
    for fp, p in pad_grid.get((P.x // CELL, P.y // CELL), []):
        if p.GetNetname() == net and p.IsOnLayer(L) and p.FlashLayer(L) and p.HitTest(P, 0):
            out.append((fp, p))
    return out


def seg_dist(P, A, B):
    """点到线段的距离（nm）和投影参数 t"""
    dx, dy = B.x - A.x, B.y - A.y
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return math.hypot(P.x - A.x, P.y - A.y), 0.0
    t = max(0.0, min(1.0, ((P.x - A.x) * dx + (P.y - A.y) * dy) / L2))
    return math.hypot(P.x - A.x - t * dx, P.y - A.y - t * dy), t


def on_segment_interior(P, net, L, me):
    """P 落在同网同层别的线段中间（T 接头），返回那根线段"""
    for t in grid.get((P.x // CELL, P.y // CELL), []):
        if t is me or t.GetNetname() != net or t.GetLayer() != L:
            continue
        d, u = seg_dist(P, t.GetStart(), t.GetEnd())
        if d <= max(TOL, t.GetWidth() / 2) and 0.0 < u < 1.0:   # 线头落在那根线的铜上就算接上
            seglen = math.hypot(t.GetEnd().x - t.GetStart().x, t.GetEnd().y - t.GetStart().y)
            if TOL < u * seglen < seglen - TOL:
                return t
    return None


def direction(t, from_start):
    """从这个线头往线里走的方向（度）"""
    s, e = (t.GetStart(), t.GetEnd()) if from_start else (t.GetEnd(), t.GetStart())
    return math.degrees(math.atan2(-(e.y - s.y), e.x - s.x))


def angle_between(d1, d2):
    x = abs(d1 - d2) % 360
    return min(x, 360 - x)


# ---- 线段本身 ----
for t in segs:
    s, e = t.GetStart(), t.GetEnd(); net, L = t.GetNetname(), t.GetLayer()
    ln = math.hypot(e.x - s.x, e.y - s.y) / 1e6
    mid = tw(pcbnew.VECTOR2I((s.x + e.x) // 2, (s.y + e.y) // 2))
    if ln < CFG["fragment"]:
        add("fragment", "违规", net, L, mid, f"碎线 {ln * 1000:.1f} µm", [t.m_Uuid.AsString()])
        continue
    ang = math.degrees(math.atan2(-(e.y - s.y), e.x - s.x)) % 45
    dev = min(ang, 45 - ang)
    if dev > CFG["angle_tol"] and ln * math.sin(math.radians(dev)) > CFG["offset_tol"]:
        add("not_45", "违规", net, L, mid, f"斜 {dev:.2f}°，长 {ln:.3f}", [t.m_Uuid.AsString()])
    w = t.GetWidth() / 1e6; req = width_req(net)
    if w < req - 1e-4:
        add("width", "违规", net, L, mid, f"宽 {w:.4f} < {req}", [t.m_Uuid.AsString()])
for t in arcs:
    add("arc", "提醒", t.GetNetname(), t.GetLayer(), tw(t.GetMid()), "圆弧线", [t.m_Uuid.AsString()])

# ---- 线头：悬空 / 拐角 / T 接头 / 不在焊盘中心 ----
for (net, L, _, _), lst in ends.items():
    t0, st0 = lst[0]
    P = t0.GetStart() if st0 else t0.GetEnd()
    ids = [t.m_Uuid.AsString() for t, _ in lst]
    at = tw(P)
    if (net, round(P.x / TOL), round(P.y / TOL)) in via_at:
        continue
    pads = pads_at(P, net, L)
    if pads:
        for fp, p in pads:
            if p.GetShape(L) == pcbnew.PAD_SHAPE_CUSTOM or max(p.GetSize(L).x, p.GetSize(L).y) / 1e6 > CFG["center_max_pad"]:
                continue
            d = math.hypot(P.x - p.GetPosition().x, P.y - p.GetPosition().y) / 1e6
            if d > CFG["center_tol"]:
                add("off_center", "提醒", net, L, at, f"线头离 {fp.GetReference()}.{p.GetNumber()} 中心 {d:.3f}", ids)
        continue
    if any(z.GetNetname() == net and z.IsOnLayer(L) and z.HitTestFilledArea(L, P) for z in zones):
        continue
    dirs = [direction(t, st) for t, st in lst]
    thru = on_segment_interior(P, net, L, t0) if len(lst) == 1 else None
    if thru is not None:
        d_thru = direction(thru, True)
        th = angle_between(dirs[0], d_thru)
        th = min(th, 180 - th)
        if abs(th - 90) > CFG["angle_tol"]:
            add("acute", "违规", net, L, at, f"T 接头 {th:.1f}°（要 90°）", ids + [thru.m_Uuid.AsString()])
        continue
    if len(lst) == 1:
        add("dangling", "违规", net, L, at, "线头悬空", ids)
        continue
    worst = min(angle_between(d1, d2) for i, d1 in enumerate(dirs) for d2 in dirs[i + 1:])
    if worst < 90 - CFG["angle_tol"]:
        add("acute", "违规", net, L, at, f"锐角 {worst:.1f}°", ids)
    elif len(lst) == 2 and abs(worst - 90) <= CFG["angle_tol"]:
        add("right_angle", "违规", net, L, at, "90° 拐弯（不是 T 接头）", ids)


# ---- IC 本体下面 / 贴脚 ----
def clip_len(A, B, r):
    """线段 AB 在矩形 r=(x0,y0,x1,y1) 里的长度（nm）"""
    x0, y0, x1, y1 = r
    dx, dy = B.x - A.x, B.y - A.y
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, A.x - x0), (dx, x1 - A.x), (-dy, A.y - y0), (dy, y1 - A.y)):
        if p == 0:
            if q < 0:
                return 0.0
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
    return max(0.0, t1 - t0) * math.hypot(dx, dy)


def seg_rect_dist(A, B, r):
    """线段到矩形的距离（nm），相交为 0"""
    if clip_len(A, B, r) > 0:
        return 0.0
    x0, y0, x1, y1 = r
    cl = lambda P: math.hypot(P.x - min(max(P.x, x0), x1), P.y - min(max(P.y, y0), y1))
    d = min(cl(A), cl(B))
    for cx, cy in ((x0, y0), (x0, y1), (x1, y0), (x1, y1)):
        d = min(d, seg_dist(pcbnew.VECTOR2I(cx, cy), A, B)[0])
    return d


seg_grid_items = lambda r, pad=0: {id(t): t for c in cells(r[0], r[1], r[2], r[3], pad) for t in grid.get(c, [])}.values()
for fp in b.GetFootprints():
    ref = fp.GetReference()
    if not re.search(CFG["ic_refs"], ref) or ref in CFG["ic_exempt"]:
        continue
    pads = [p for p in fp.Pads() if p.GetNumber() or p.GetNetname()]
    if len(pads) < 3:
        continue
    bbs = [p.GetBoundingBox() for p in pads]
    body = (min(q.GetLeft() for q in bbs), min(q.GetTop() for q in bbs), max(q.GetRight() for q in bbs), max(q.GetBottom() for q in bbs))
    side = pcbnew.B_Cu if fp.IsFlipped() else pcbnew.F_Cu
    layers = (set(INNER) if CFG["under_ic_inner"] else set()) | {side}
    own = {p.GetNetname() for p in fp.Pads() if p.GetNetname()}
    per = collections.defaultdict(float)
    for t in seg_grid_items(body):
        if t.GetLayer() not in layers:
            continue
        ln = clip_len(t.GetStart(), t.GetEnd(), body) / 1e6
        if ln > 0.01:
            per[(t.GetNetname(), t.GetLayer())] += ln
            per[("ids", t.GetNetname(), t.GetLayer())] = per.get(("ids", t.GetNetname(), t.GetLayer()), ()) + (t.m_Uuid.AsString(),)
    cx, cy = (body[0] + body[2]) // 2, (body[1] + body[3]) // 2
    for k, ln in list(per.items()):
        if k[0] == "ids":
            continue
        net, L = k
        ids = per[("ids", net, L)]
        if net in own:
            if ln > CFG["own_max"]:
                add("under_ic_own", "提醒", net, L, tw(pcbnew.VECTOR2I(cx, cy)), f"在 {ref} 本体下走 {ln:.2f} mm（自己的网）", ids)
        else:
            add("under_ic", "违规", net, L, tw(pcbnew.VECTOR2I(cx, cy)), f"从 {ref} 本体下走 {ln:.2f} mm", ids)
    if ref not in CFG["via_under_ic_exempt"]:
        for v in vias:
            P = v.GetPosition()
            if body[0] <= P.x <= body[2] and body[1] <= P.y <= body[3] and v.GetNetname() not in own:
                add("via_under_ic", "违规", v.GetNetname(), side, tw(P), f"孔在 {ref} 本体下", [v.m_Uuid.AsString()])
    # 贴脚：别的网的线离这个 IC 的焊盘太近
    hug = CFG["hug"] * 1e6
    seen = set()
    for p in pads:
        if not p.GetNetname() or not p.IsOnLayer(side):
            continue
        bb = p.GetBoundingBox(); r = (bb.GetLeft(), bb.GetTop(), bb.GetRight(), bb.GetBottom())
        for t in seg_grid_items(r, int(hug) + 300000):
            if t.GetLayer() != side or t.GetNetname() == p.GetNetname() or id(t) in seen:
                continue
            d = seg_rect_dist(t.GetStart(), t.GetEnd(), r) - t.GetWidth() / 2
            if d < hug - TOL:
                seen.add(id(t))
                add("hug", "提醒", t.GetNetname(), side, tw(p.GetPosition()),
                    f"离 {ref}.{p.GetNumber()} 边到边 {max(d, 0) / 1e6:.3f}", [t.m_Uuid.AsString()])

# ---- 孔规格 ----
for v in vias:
    sz, dr = round(v.GetWidth(pcbnew.F_Cu) / 1e6, 3), round(v.GetDrillValue() / 1e6, 3)
    if not any(abs(sz - s) < 1e-3 and abs(dr - d) < 1e-3 for s, d in CFG["vias"]):
        add("via_size", "提醒", v.GetNetname(), pcbnew.F_Cu, tw(v.GetPosition()), f"孔 {sz}/{dr}", [v.m_Uuid.AsString()])


# ---- 过滤、例外、对比、输出 ----
box = list(map(float, a.box.split(","))) if a.box else None
inbox = lambda p, bx: bx[0] <= p[0] <= bx[1] and bx[2] <= p[1] <= bx[3]
nre = re.compile(a.nets) if a.nets else None
sel = [f for f in findings if (box is None or inbox(f["at"], box)) and (nre is None or nre.search(f["net"]))]
accepted = []
for f in list(sel):
    for ac in CFG["accept"]:
        if ac["type"] == f["type"] and re.search(ac.get("net", ".*"), f["net"]) and ("box" not in ac or inbox(f["at"], ac["box"])):
            accepted.append((f, ac.get("why", ""))); sel.remove(f); break
fkey = lambda f: (f["type"], f["net"], f["layer"], round(f["at"][0], 2), round(f["at"][1], 2))
gone = None
if a.base:
    old = [f for f in json.load(open(a.base, encoding="utf-8"))["findings"]
           if (box is None or inbox(f["at"], box)) and (nre is None or nre.search(f["net"]))]
    ok_ = {fkey(f) for f in old}; nk = {fkey(f) for f in sel}
    gone = sum(1 for f in old if fkey(f) not in nk)
    show = [f for f in sel if fkey(f) not in ok_]
else:
    show = sel
cnt = collections.Counter(f["type"] for f in sel)
lvl = collections.Counter(f["level"] for f in sel)
print(f"规矩检查：{'框 ' + a.box if a.box else '全板'}{'，网 ' + a.nets if a.nets else ''}  违规 {lvl['违规']}  提醒 {lvl['提醒']}  接受的例外 {len(accepted)}")
print("  ", "  ".join(f"{k} {v}" for k, v in cnt.most_common()))
if a.base:
    print(f"  对比 {a.base}：新出现 {len(show)}，消失 {gone}")
by = collections.defaultdict(list)
for f in show:
    by[f["type"]].append(f)
for k in sorted(by, key=lambda k: (by[k][0]["level"] != "违规", k)):
    lst = by[k]
    print(f"[{lst[0]['level']}] {k} {len(lst)}")
    for f in lst[:a.max]:
        print(f"    {f['net']:16s} {f['layer']:6s} ({f['at'][0]:.3f}, {f['at'][1]:.3f})  {f['msg']}  {','.join(f['ids'][:3])}")
    if len(lst) > a.max:
        print(f"    ……还有 {len(lst) - a.max} 个")
if a.out:
    ox, oy = o.x / 1e6, o.y / 1e6
    json.dump({"findings": sel, "accepted": [dict(f, why=w) for f, w in accepted],
               "violations": [{"type": "rule_" + f["type"], "description": f["msg"],
                               "items": [{"description": f["net"], "pos": {"x": ox + f["at"][0], "y": oy - f["at"][1]}}]} for f in sel]},
              open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("结果", a.out)
