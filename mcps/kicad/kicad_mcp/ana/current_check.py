"""电源线载流核算：按设计意图里每个电源网的电流，查线宽和换层孔够不够。KiCad 自带 python，板子须 10.0 格式。
  current_check.py board.kicad_pcb intent.json out.json [--dt 10] [--plating 0.025]
线宽：I = k·ΔT^0.44·A^0.725（A 平方 mil，k=0.048），温升 ΔT 默认 10 °C。内层按 IPC-2152 的结论和外层用同一条
     曲线（内层上下有平面导热，IPC-2221 的内层 k=0.024 过于保守）；--ipc2221 时内层用 0.024。
     按拓扑分：把网的线、孔、焊盘连成图；一段线断开后两侧里只有一侧可能有电源来路时，按另一侧的负载算：只挂电容/
     测试点按 1 个 branch_a，只挂 k 个芯片按 k 个 branch_a（不超过整网），只挂同一接插件的几只脚按脚数比例分整网电流，
     挂了电感/二极管/保险丝等（可能串在主路上）按整网电流。
     铜厚取叠层（设计意图 stackup.layers 优先），外层加电镀 0.01 mm。
孔：孔壁当一圈内层导体，A = π·孔径·镀铜厚；一组孔（1.2 mm 内同网的孔）的载流是单孔乘个数。
铺铜不查（面积大，按线算的要求一定满足）。
"""
import argparse
import collections
import json
import math
import os
import sys

import pcbnew

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import impedance as IMP  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("out")
ap.add_argument("--dt", type=float, default=10.0)
ap.add_argument("--plating", type=float, default=0.025, help="孔壁镀铜厚 mm（板厂常规 18~25 µm）")
ap.add_argument("--ipc2221", action="store_true")
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: [round((P.x - o.x) / 1e6, 2), round(-(P.y - o.y) / 1e6, 2)]
SL = pcbnew.BOARD.GetStandardLayerName
MIL = 0.0254

stack = IMP.stackup_of(a.board, I)
cu = {x["name"]: x["t"] for x in stack if x["kind"] == "copper"}
names = [x["name"] for x in stack if x["kind"] == "copper"]
outer = {names[0], names[-1]} if names else {"F.Cu", "B.Cu"}


def capacity(width_mm, t_mm, external):
    k = 0.048 if (external or not a.ipc2221) else 0.024
    A = (width_mm / MIL) * (t_mm / MIL)
    return k * a.dt ** 0.44 * A ** 0.725


def min_width(i_a, t_mm, external):
    k = 0.048 if (external or not a.ipc2221) else 0.024
    A = (i_a / (k * a.dt ** 0.44)) ** (1 / 0.725)       # 平方 mil
    return round(A / (t_mm / MIL) * MIL, 3)


def via_capacity(drill_mm):
    A = math.pi * (drill_mm / MIL) * (a.plating / MIL)
    return 0.048 * a.dt ** 0.44 * A ** 0.725


LIGHT = ("C", "TP")            # 不过直流的：电容、测试点
LOAD = ("U", "IC")             # 一个芯片的电源脚（可带它自己的电容、电阻）
CONN = ("J", "P", "CN", "USB", "X")   # 接插件


def _prefix(ref):
    m = ""
    for ch in ref:
        if ch.isalpha():
            m += ch
        else:
            break
    return m.upper()


def branch_tracks(net):
    """按拓扑找“支路”上的线：把这个网的线、孔、焊盘连成图，删掉一根线会把图断成两半（桥）时，
    看焊盘少的那一半挂了什么——只有电容/测试点，或只有一个芯片（加它的电容电阻）——就算支路。
    返回 {支路线 uuid: 要过几个支路电流}。铺铜不进图（铺铜连着的都算主干，偏保守）。"""
    pads = [(p, f"{fp.GetReference()}.{p.GetNumber()}", fp.GetReference())
            for fp in b.GetFootprints() for p in fp.Pads() if p.GetNetname() == net]
    conn_pins = collections.Counter(r for _, _, r in pads)
    vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == net]
    trs = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T and t.GetNetname() == net]

    def node(P, layer):
        for v in vias:
            if (v.GetPosition() - P).EuclideanNorm() <= v.GetWidth(pcbnew.F_Cu) / 2 + 1000:
                return "v:" + v.m_Uuid.AsString()
        for p, name, _ in pads:
            if p.IsOnLayer(layer) and p.HitTest(P, 1000):
                return "p:" + name
        return f"x:{layer}:{round(P.x / 5000)},{round(P.y / 5000)}"

    edges = []
    adj = collections.defaultdict(list)
    for i, t in enumerate(trs):
        u, v = node(t.GetStart(), t.GetLayer()), node(t.GetEnd(), t.GetLayer())
        edges.append((u, v))
        adj[u].append((v, i))
        adj[v].append((u, i))
    # 同一个焊盘的多个名字（同号多焊盘，如 USB-C 的 A4/B9）不合并，保守
    sys.setrecursionlimit(10000)
    tin, low, timer, bridges = {}, {}, [0], set()

    def dfs(u, pe):
        tin[u] = low[u] = timer[0]
        timer[0] += 1
        for v, ei in adj[u]:
            if ei == pe:
                continue
            if v in tin:
                low[u] = min(low[u], tin[v])
            else:
                dfs(v, ei)
                low[u] = min(low[u], low[v])
                if low[v] > tin[u]:
                    bridges.add(ei)
    for u in list(adj):
        if u not in tin:
            dfs(u, -1)

    def side(start, cut):
        seen, st = {start}, [start]
        while st:
            u = st.pop()
            for v, ei in adj[u]:
                if ei != cut and v not in seen:
                    seen.add(v)
                    st.append(v)
        return {x[2:] for x in seen if x.startswith("p:")}

    def loads(pset):
        """这一侧要过几个支路电流：只挂电容/测试点算 1；只挂 k 个芯片（可带电容、电阻）算 k；
        有接插件、电感、二极管、保险丝、管子等（可能是电源来路或串联在主路上）返回 None，按整网电流"""
        refs = {x.split(".")[0] for x in pset}
        heavy = [r for r in refs if not _prefix(r).startswith(LIGHT) and _prefix(r) != "R"]
        if not heavy:
            return 1
        if all(_prefix(r).startswith(LOAD) for r in heavy):
            return len(heavy)
        # 只有同一个接插件的几只脚（如 USB-C 的 4 只 VBUS）：电流在这个网的各脚之间分，按脚数比例
        if len(heavy) == 1 and _prefix(heavy[0]) in CONN:
            mine = sum(1 for x in pset if x.split(".")[0] == heavy[0])
            return ("frac", mine / max(1, conn_pins.get(heavy[0], 1)))
        return None


    # 去掉桥以后的连通块就是“环”（两层并走、孔对等）。不选“根”（没有电源来路的信息，选根会随机），而是看方向：
    # 桥断开后的两侧，哪侧可能有来路（loads 为 None：接插件、电感、二极管等）。只有一侧可能有来路时，桥上的电流
    # 就是另一侧的负载；两侧都可能有来路就按整网。环里的线同理：看环通出去的各个方向，只有一个方向可能有来路时，
    # 环里的电流是环本身加其余方向的负载。
    par = {u: u for u in adj}

    def find(x):
        while par[x] != x:
            par[x] = par[par[x]]
            x = par[x]
        return x
    for ei, (u, v) in enumerate(edges):
        if ei not in bridges:
            par[find(u)] = find(v)
    comp_pads = collections.defaultdict(set)
    for u in adj:
        if u.startswith("p:"):
            comp_pads[find(u)].add(u[2:])
    far = {}   # (桥, 从哪一端看) -> 另一端那一侧的焊盘
    for ei in bridges:
        u, v = edges[ei]
        far[(ei, u)] = side(v, ei)
        far[(ei, v)] = side(u, ei)

    def need_of(pset_list):
        """几组焊盘合起来要过多少：先合并（同一芯片的几只脚只算一个），再按 loads 判；有来路 → None"""
        u_ = set()
        for ps in pset_list:
            u_ |= set(ps)
        return loads(u_)

    cls_bridge, cls_comp = {}, {}
    for ei in bridges:
        u, v = edges[ei]
        a_, b_ = far[(ei, v)], far[(ei, u)]   # a_ 是 u 那一侧，b_ 是 v 那一侧
        ka, kb = need_of([a_]), need_of([b_])
        if ka is not None and kb is not None:
            cls_bridge[ei] = ka if len(a_) <= len(b_) else kb
        else:
            cls_bridge[ei] = ka if ka is not None else kb   # 两侧都可能有来路时为 None（整网）
    by_comp = collections.defaultdict(list)
    for ei in bridges:
        u, v = edges[ei]
        by_comp[find(u)].append(far[(ei, u)])
        by_comp[find(v)].append(far[(ei, v)])
    for c in {find(u) for u in adj}:
        outs = by_comp.get(c, [])
        src = [f for f in outs if need_of([f]) is None]
        if len(src) == 1:
            rest = [f for f in outs if f is not src[0]]
            cls_comp[c] = need_of([comp_pads[c]] + rest)
        elif not src:
            # 没有哪个方向像来路：来路就在环里（如接插件、稳压器输出在环上），按环外挂的负载里最大的一侧算是不对的，保守按整网
            cls_comp[c] = None if need_of([comp_pads[c]]) is None else need_of([comp_pads[c]] + outs)
        else:
            cls_comp[c] = None
    out_ = {}
    for ei, (u, v) in enumerate(edges):
        t = trs[ei]
        k = cls_bridge.get(ei) if ei in bridges else cls_comp.get(find(u))
        # 两孔换层的孔对之间的短连线：两孔并联分流，连线本身电流小，按一个支路算
        if u.startswith("v:") and v.startswith("v:") and t.GetLength() <= 1.2e6:
            k = 1
        if k:
            out_[t.m_Uuid.AsString()] = k
    return out_


out = []
summary = {}
for n, info in (I.get("power") or {}).items():
    cur = info.get("current_a")
    if not cur:
        continue
    br = info.get("branch_a") or cur
    need = {L: min_width(cur, cu.get(L, 0.035) + (0.01 if L in outer else 0), L in outer) for L in names}
    need_br = {L: min_width(br, cu.get(L, 0.035) + (0.01 if L in outer else 0), L in outer) for L in names}
    thin = collections.defaultdict(float)
    segs = collections.defaultdict(list)
    where = {}
    leaf = branch_tracks(n)
    for t in b.GetTracks():
        if t.Type() != pcbnew.PCB_TRACE_T or t.GetNetname() != n:
            continue
        L = SL(t.GetLayer())
        w = t.GetWidth() / 1e6
        # 末端只挂电容/测试点、或只挂一个芯片的支路按分支电流算；在环里、或末端有接插件/电感/二极管等的按整网电流
        k = leaf.get(t.m_Uuid.AsString())
        if isinstance(k, tuple):
            i_t = cur * k[1]
        else:
            i_t = min(cur, k * br) if k else cur
        req = min_width(i_t, cu.get(L, 0.035) + (0.01 if L in outer else 0), L in outer)
        if w + 1e-4 < req:
            segs[L].append([t.m_Uuid.AsString()[:8], tw(t.GetStart()), tw(t.GetEnd()), w, round(i_t, 2), req])
            thin[L] += t.GetLength() / 1e6
            where.setdefault(L, (tw(t.GetStart()), w, req, i_t))
    for L, ln in thin.items():
        at, w, req, ic = where[L]
        out.append({"kind": "current", "net": n, "at": at,
                    "detail": f"{L} 上有 {ln:.1f} mm 线宽不够：{w} mm < {req} mm（这段 {ic} A，温升 {a.dt:.0f} °C）；"
                              + "段（id 起→止 宽/要求）：" + "；".join(f"{x[0]} {x[1]}→{x[2]} {x[3]}/{x[5]}" for x in segs[L][:8])
                              + ("…" if len(segs[L]) > 8 else ""),
                    "key": f"current|track|{n}|{L}", "segs": segs[L]})
    # 孔组
    vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() == n]
    groups, seen = [], set()
    for v in vias:
        k = v.m_Uuid.AsString()
        if k in seen:
            continue
        g = [w for w in vias if (w.GetPosition() - v.GetPosition()).EuclideanNorm() <= 1.2e6]
        seen |= {w.m_Uuid.AsString() for w in g}
        groups.append(g)
    weak = []
    for g in groups:
        capg = sum(via_capacity(v.GetDrillValue() / 1e6) for v in g)
        if capg + 1e-6 < br:
            weak.append((tw(g[0].GetPosition()), len(g), round(capg, 2)))
    for at, nv, capg in weak:
        out.append({"kind": "current", "net": n, "at": at,
                    "detail": f"换层 {nv} 个孔只能过 {capg} A，需要 {br} A（孔壁镀铜 {a.plating * 1000:.0f} µm）",
                    "key": f"current|via|{n}|{round(at[0], 1)},{round(at[1], 1)}"})
    summary[n] = {"电流A": cur, "分支A": br, "主干线宽要求": need, "细线": {L: round(v, 1) for L, v in thin.items()},
                  "孔组": len(groups), "孔组不够": len(weak),
                  "单孔载流A": {f"{d}": round(via_capacity(d), 2) for d in sorted({round(v.GetDrillValue() / 1e6, 4) for v in vias})}}
json.dump({"summary": summary, "issues": out}, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps({"查的电源": len(summary), "问题": len(out)}, ensure_ascii=False))
for n, s in summary.items():
    print(f"  {n:14s} {s['电流A']} A  要求 外层 {s['主干线宽要求'].get(names[0])} 内层 {s['主干线宽要求'].get(names[1]) if len(names) > 1 else ''} mm  "
          f"细线 {s['细线']}  孔组 {s['孔组']} 不够 {s['孔组不够']}  单孔 {s['单孔载流A']}")
