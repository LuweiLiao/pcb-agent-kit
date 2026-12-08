"""按设计意图检查（DRC 和 rulecheck 管不到的工程问题）。KiCad 自带 python，板子须 10.0 格式。
  intent_check.py board.kicad_pcb intent.json plan.json out.json [--box x0,x1,y0,y1] [--nets REGEX] [--only k1,k2]

检查项（kind）：
  isolation     线或孔进了隔离器件两排焊盘之间的隔离带
  decap_order   电源先到了 IC 脚、后到去耦电容：电源孔离脚比离电容近（同一组里）
  decap_far     去耦电容离它服务的脚太远（> decap_max_mm）
  channel       跨区组的线在内层跑出了规划的通道；或别的网占了别人的专用通道
  return_via    信号换层孔 return_mm 内没有地孔（主地或本域地）
  pair_split    差分对两根不在同一层的长度占比 > pair_layer_tol
输出 [{"kind","net","at","detail","key"}]
"""
import argparse
import collections
import json
import math
import re

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("plan"); ap.add_argument("out")
ap.add_argument("--box"); ap.add_argument("--nets"); ap.add_argument("--only")
ap.add_argument("--decap-max", type=float, default=2.5)
ap.add_argument("--channel-slack", type=float, default=2.0)
ap.add_argument("--return-mm", type=float, default=4.0, help="参考板（参考飞控板）信号孔到最近地孔：中位 1.96、75%% 2.69、90%% 4.02 mm；警告取 90%% 档，gnd_stitch 按 1 mm 补")
a = ap.parse_args()

b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
P = json.load(open(a.plan, encoding="utf-8")) if a.plan and a.plan != "-" else {"channels": []}
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P_: (round((P_.x - o.x) / 1e6, 3), round(-(P_.y - o.y) / 1e6, 3))
ki = lambda xy: pcbnew.VECTOR2I(int(o.x + xy[0] * 1e6), int(o.y - xy[1] * 1e6))
box = list(map(float, a.box.split(","))) if a.box else None
inbox = lambda xy: box is None or (box[0] <= xy[0] <= box[1] and box[2] <= xy[1] <= box[3])
netre = re.compile(a.nets) if a.nets else None
only = set(a.only.split(",")) if a.only else None
want = lambda k: only is None or k in only
out = []


def warn(kind, net, at, detail, key=None):
    """key 默认按网和位置；按网整体统计的（channel）要给不随线挪动而变的 key，不然批过的例外一改线就对不上"""
    out.append({"kind": kind, "net": net, "at": [round(at[0], 2), round(at[1], 2)], "detail": detail,
                "key": key or f"{kind}|{net}|{round(at[0], 1)},{round(at[1], 1)}"})


tracks = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T]
vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
sel = lambda n: netre is None or netre.search(n)

# ---- isolation：隔离带 ----
# 隔离带在设计意图的 barriers 里（intent_draft 起草、用户确认）：[{"ref", "rect": [x0,x1,y0,y1], "domains", "layers"}]
# 任何网的线、孔进了隔离带都报。隔离侧的线走出本域铺铜去连接器，参考设计里很常见，不算问题（11-14 核对过）。
if want("isolation"):
    inr = lambda r, xy: r[0] <= xy[0] <= r[1] and r[2] <= xy[1] <= r[3]
    for bar in I.get("barriers", []):
        if not bar.get("confirmed"):
            continue
        rect, ref = bar["rect"], bar.get("ref", "")
        lays = set(bar.get("layers") or [])
        for t in tracks + vias:
            n = t.GetNetname()
            if not sel(n):
                continue
            is_via = t.Type() == pcbnew.PCB_VIA_T
            if lays and not is_via and pcbnew.LayerName(t.GetLayer()) not in lays:
                continue
            S, E = t.GetStart(), t.GetEnd()
            for f in (0.0, 0.25, 0.5, 0.75, 1.0):
                xy = tw(pcbnew.VECTOR2I(int(S.x + (E.x - S.x) * f), int(S.y + (E.y - S.y) * f)))
                if inr(rect, xy) and inbox(xy):
                    what = "孔" if is_via else f"{pcbnew.LayerName(t.GetLayer())} 上的线"
                    warn("isolation", n, xy, f"{what}进了 {ref} 的隔离带（{' / '.join(bar.get('domains', []))}）")
                    break

# ---- decap ----
# 电流从电源孔进来，沿铜走到脚和电容。按沿线路径长度判先到谁（不是直线距离）：
# 孔 → 电容 → 脚这样连的，到脚的路径要经过电容，路径更长，不报。
# 沿线走不到的（靠铺铜连、或在别的层经主干绕远），退回直线距离判。
import heapq


def copper_graph(net):
    """这个网的线、孔、焊盘连成图：节点是孔、焊盘、线头，边是线段（长度 mm）"""
    ts = [t for t in tracks if t.GetNetname() == net]
    vs = [v for v in vias if v.GetNetname() == net]
    ps = [p for fp in b.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
    adj = collections.defaultdict(list)

    def node(P, L):
        for v in vs:
            if (v.GetPosition() - P).EuclideanNorm() <= v.GetWidth(pcbnew.F_Cu) / 2:
                return ("v", v.m_Uuid.AsString())
        for p in ps:
            if p.IsOnLayer(L) and p.HitTest(P):
                return ("p", p.m_Uuid.AsString())
        return ("x", L, round(P.x / 1e4), round(P.y / 1e4))
    ends = []
    for t in ts:
        a_, b_ = node(t.GetStart(), t.GetLayer()), node(t.GetEnd(), t.GetLayer())
        ln = t.GetLength() / 1e6
        adj[a_].append((b_, ln)); adj[b_].append((a_, ln))
        ends.append((t, a_, t.GetStart())); ends.append((t, b_, t.GetEnd()))
        # 线从孔上穿过（线头不在孔上）也是连着的
        seg = pcbnew.SEG(t.GetStart(), t.GetEnd())
        for v in vs:
            k = ("v", v.m_Uuid.AsString())
            if k in (a_, b_) or seg.Distance(v.GetPosition()) > v.GetWidth(pcbnew.F_Cu) / 2:
                continue
            for Q, q in ((t.GetStart(), a_), (t.GetEnd(), b_)):
                d = (Q - v.GetPosition()).EuclideanNorm() / 1e6
                adj[k].append((q, d)); adj[q].append((k, d))
    # 孔打在焊盘上（盘中孔）：孔和焊盘是一体的
    for v in vs:
        for p in ps:
            if p.HitTest(v.GetPosition()):
                k, q = ("v", v.m_Uuid.AsString()), ("p", p.m_Uuid.AsString())
                adj[k].append((q, 0.0)); adj[q].append((k, 0.0))
    # T 接头：线头落在同层另一根线中间
    for t, nd, P in ends:
        if nd[0] != "x":
            continue
        for u in ts:
            if u is t or u.GetLayer() != t.GetLayer():
                continue
            seg = pcbnew.SEG(u.GetStart(), u.GetEnd())
            if seg.Distance(P) <= u.GetWidth() / 2:
                for Q in (u.GetStart(), u.GetEnd()):
                    d = (Q - P).EuclideanNorm() / 1e6
                    q = node(Q, u.GetLayer())
                    adj[nd].append((q, d)); adj[q].append((nd, d))
    return adj, vs, ps


INNER = [L for L in b.GetEnabledLayers().CuStack() if L not in (pcbnew.F_Cu, pcbnew.B_Cu)]


def is_entry(v, net):
    """孔接着同网的内层线或内层铺铜"""
    P, r = v.GetPosition(), v.GetWidth(pcbnew.F_Cu) / 2
    for t in tracks:
        if t.GetNetname() == net and t.GetLayer() in INNER and pcbnew.SEG(t.GetStart(), t.GetEnd()).Distance(P) <= r:
            return True
    for z in b.Zones():
        if z.GetNetname() == net and not z.GetIsRuleArea():
            for L in z.GetLayerSet().CuStack():
                if L in INNER and z.HitTestFilledArea(L, P):
                    return True
    return False


def path_len(adj, src):
    dist = {src: 0.0}
    hq = [(0.0, src)]
    while hq:
        d, u = heapq.heappop(hq)
        if d > dist.get(u, 1e9):
            continue
        for w, ln in adj.get(u, []):
            if d + ln < dist.get(w, 1e9):
                dist[w] = d + ln
                heapq.heappush(hq, (d + ln, w))
    return dist


if want("decap_order") or want("decap_far"):
    def pad_of(refpin):
        r, num = refpin.split(".", 1)
        fp = b.FindFootprintByReference(r)
        for p in fp.Pads():
            if p.GetNumber() == num:
                return p
    graphs = {}
    for d in I.get("decaps", []):
        n = d["net"]
        if not sel(n):
            continue
        fp = b.FindFootprintByReference(d["cap"])
        cpads = [p for p in fp.Pads() if p.GetNetname() == n]
        r_, num_ = d["pin"].split(".", 1)
        ppads = [p for p in b.FindFootprintByReference(r_).Pads() if p.GetNumber() == num_]
        # 同号多焊盘（功率管的大漏极盘和小脚、散热盘分块）取最近的一对。距离量电容焊盘中心到引脚焊盘外框：
        # 大焊盘（4 mm 的漏极盘）按中心量会把贴着盘边的电容算成很远
        def to_box(pt, pad):
            bb = pad.GetBoundingBox()
            x0, x1 = sorted(((bb.GetLeft() - o.x) / 1e6, (bb.GetRight() - o.x) / 1e6))
            y0, y1 = sorted((-(bb.GetTop() - o.y) / 1e6, -(bb.GetBottom() - o.y) / 1e6))
            return math.hypot(max(x0 - pt[0], 0, pt[0] - x1), max(y0 - pt[1], 0, pt[1] - y1))
        cpad, ppad = min(((c, p) for c in cpads for p in ppads), key=lambda cp: to_box(tw(cp[0].GetPosition()), cp[1]))
        cxy, pxy = tw(cpad.GetPosition()), tw(ppad.GetPosition())
        edge_dist = to_box(cxy, ppad)
        # 警告记在孔的位置，孔可以离脚/电容 3 mm：框外扩 3 mm 再判，不然孔在框里、电容在框外时，
        # 这条警告查不到，会被当成“复查消失”关掉（连待批的例外一起）
        near_box = box is None or any(box[0] - 3 <= q[0] <= box[1] + 3 and box[2] - 3 <= q[1] <= box[3] + 3 for q in (cxy, pxy))
        if not near_box:
            continue
        dist = math.dist(cxy, pxy)
        # 小焊盘：边距 + 0.5 和中心距差不多，取中心距（阈值 decap_max 原本按中心距定）；大焊盘：边距 + 0.5 小得多
        far_d = min(dist, edge_dist + 0.5)
        if want("decap_far") and far_d > a.decap_max:
            # key 不带坐标：电容挪了位置还是同一个问题，挪好后复查能关掉
            warn("decap_far", n, cxy, f"{d['cap']} 离它服务的 {d['pin']} {far_d:.2f} mm（> {a.decap_max}）",
                 key=f"decap_far|{d['cap']}|{d['pin']}")
        if want("decap_order") and dist > 0.8:
            if n not in graphs:
                graphs[n] = copper_graph(n)
            adj, vs, _ = graphs[n]
            kc_, kp_ = ("p", cpad.m_Uuid.AsString()), ("p", ppad.m_Uuid.AsString())
            # 这组附近（离脚或电容 3 mm 内）的电源入口孔：电流要先到电容。
            # 入口孔 = 接着内层（主干层）铜的孔；只在表层之间中转的孔不是电流来的地方，不查
            for v in vs:
                if not is_entry(v, n):
                    continue
                vxy = tw(v.GetPosition())
                dv_c, dv_p = math.dist(vxy, cxy), math.dist(vxy, pxy)
                if min(dv_c, dv_p) >= 3.0:
                    continue
                pl = path_len(adj, ("v", v.m_Uuid.AsString()))
                if kc_ in pl and kp_ in pl:
                    if pl[kp_] + 0.3 < pl[kc_]:
                        warn("decap_order", n, vxy, f"电源孔沿线到 {d['pin']} {pl[kp_]:.2f} mm、到电容 {d['cap']} "
                                                    f"{pl[kc_]:.2f} mm：电流先到脚后到电容")
                elif dv_p + 0.3 < dv_c and (kc_ in pl or kp_ in pl or not pl.keys() - {("v", v.m_Uuid.AsString())}):
                    # 只有一头沿线走得到、或孔上没接线：按直线距离判
                    warn("decap_order", n, vxy, f"电源孔离 {d['pin']} {dv_p:.2f} mm、离电容 {d['cap']} {dv_c:.2f} mm"
                                                f"（直线，沿线到不了两头）：电流先到脚后到电容")

# ---- channel ----
# 通道是规划时画的直线走廊，实际线要先进扇出、绕开障碍，所以走廊外扩 slack mm，
# 按网统计：这个网在通道层上的线有超过 30% 的长度在走廊外才报；专用通道里别的网超过 2 mm 才报。
if want("channel"):
    for ch in P.get("channels", []):
        poly = pcbnew.SHAPE_LINE_CHAIN()
        for xy in ch["corridor"]:
            poly.Append(ki(xy))
        poly.SetClosed(True)
        ps = pcbnew.SHAPE_POLY_SET(poly)
        ps.Inflate(int(a.channel_slack * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 5000)
        nets = set(ch.get("nets", []))
        lay = ch["layer"]
        out_len = collections.Counter(); tot_len = collections.Counter(); intr = collections.Counter(); where = {}
        for t in tracks:
            if pcbnew.LayerName(t.GetLayer()) != lay:
                continue
            n = t.GetNetname()
            S, E = t.GetStart(), t.GetEnd()
            mid = pcbnew.VECTOR2I(int((S.x + E.x) / 2), int((S.y + E.y) / 2))
            if not inbox(tw(mid)) or not sel(n):
                continue
            L = t.GetLength() / 1e6
            inside = ps.Contains(mid)
            if n in nets:
                tot_len[n] += L
                if not inside:
                    out_len[n] += L; where[n] = tw(mid)
            elif inside and ch.get("exclusive", False):
                intr[n] += L; where.setdefault(("x", n), tw(mid))
        for n, L in out_len.items():
            if tot_len[n] >= 6 and L / tot_len[n] > 0.3 and ch.get("strict", True):
                warn("channel", n, where[n], f"{ch['group']} 组在 {lay} 上有 {L:.1f}/{tot_len[n]:.1f} mm 跑出了规划通道（外扩 {a.channel_slack} mm 后）",
                     key=f"channel|{n}|out|{ch['group']}|{lay}")
        for n, L in intr.items():
            if L > 2:
                warn("channel", n, where[("x", n)], f"在 {ch['group']} 组 {lay} 的专用通道里走了 {L:.1f} mm", key=f"channel|{n}|in|{ch['group']}|{lay}")

# ---- return via ----
if want("return_via"):
    gnds = {g for g in I.get("gnd_domains", {})}
    gv = [(tw(v.GetPosition()), v.GetNetname()) for v in vias if v.GetNetname() in gnds]
    pwr = set(I.get("power", {}))
    for v in vias:
        n = v.GetNetname()
        if n in gnds or n in pwr or not n or not sel(n):
            continue
        xy = tw(v.GetPosition())
        if not inbox(xy):
            continue
        if not any(math.dist(xy, g[0]) <= a.return_mm for g in gv):
            warn("return_via", n, xy, f"换层孔 {a.return_mm} mm 内没有地孔")

# ---- diff pair layer ----
if want("pair_split"):
    lens = collections.defaultdict(collections.Counter)
    for t in tracks:
        lens[t.GetNetname()][pcbnew.LayerName(t.GetLayer())] += t.GetLength() / 1e6
    for p_, n_ in I.get("diff_pairs", []):
        if not (sel(p_) or sel(n_)) or not lens[p_] or not lens[n_]:
            continue
        diff = sum(abs(lens[p_][L] - lens[n_][L]) for L in set(lens[p_]) | set(lens[n_]))
        tot = sum(lens[p_].values()) + sum(lens[n_].values())
        if tot and diff / tot > 0.2:
            warn("pair_split", p_, [0, 0], f"差分对 {p_}/{n_} 各层长度不一致 {diff:.1f} mm / 共 {tot:.1f} mm")
            out[-1]["key"] = f"pair_split|{p_}"

json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
c = collections.Counter(x["kind"] for x in out)
print(json.dumps({"总数": len(out), **c}, ensure_ascii=False))
