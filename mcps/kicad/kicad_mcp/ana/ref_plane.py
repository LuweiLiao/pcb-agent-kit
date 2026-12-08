"""关键信号的参考平面：每段线下面（叠层里最近的平面层）有没有整块铜、有没有跨分割。
KiCad 自带 python，板子须 10.0 格式（铺铜要先重铺再存盘）。
  ref_plane.py board.kicad_pcb intent.json out.json [--nets REGEX] [--step 0.2] [--min-void 0.5]
平面层：铺铜填充占板面积一半以上的铜层（多数板子是地层和电源层）。参考层上的电源线也算参考铜。线在自己焊盘上、和进自己换层孔让位圈的那一小段不算。每层线的参考层取叠层里离它最近的平面层
（一样近就两层都算，有一层盖住就行）。
  void   这段线正下方参考层没有铜（挖空、缝隙、板边外），连续超过 min-void mm 才算
  split  参考层的铜在线下面换了网（比如 GND 到 +5V、主地到隔离地），线跨了分割
只查关键信号：设计意图里的差分对、总线、射频网（--nets 可另给）。
"""
import argparse
import collections
import json
import math
import re

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("out")
ap.add_argument("--nets"); ap.add_argument("--step", type=float, default=0.2)
ap.add_argument("--min-void", type=float, default=0.5)
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: [round((P.x - o.x) / 1e6, 2), round(-(P.y - o.y) / 1e6, 2)]
SL = pcbnew.BOARD.GetStandardLayerName
CU = list(b.GetEnabledLayers().CuStack())

if a.nets:
    rx = re.compile(a.nets)
    want = {str(n) for n in b.GetNetsByName().keys() if rx.search(str(n))}
else:
    want = set(I.get("rf_nets") or [])
    for p in I.get("diff_pairs") or []:
        want |= set(p)
    for g in (I.get("buses") or {}).values():
        want |= set(g)

outline = pcbnew.SHAPE_POLY_SET()
b.GetBoardPolygonOutlines(outline, True)
board_area = outline.Area()
fills = collections.defaultdict(list)   # 层 -> [(网, 填充)]
area = collections.Counter()
for z in b.Zones():
    if z.GetIsRuleArea() or not z.IsFilled():
        continue
    for L in z.GetLayerSet().CuStack():
        ps = z.GetFilledPolysList(L)
        fills[L].append((z.GetNetname(), ps))
        area[L] += ps.Area()
planes = [L for L in CU if area[L] > 0.5 * board_area]
# 参考层上的电源线也是参考铜（主干用线走的板子，和用铺铜的板子要一样算）；按网名记，地和电源之间换了算跨分割
pwr = set(I.get("power") or {})
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_TRACE_T and t.GetNetname() in pwr:
        ps = pcbnew.SHAPE_POLY_SET()
        t.TransformShapeToPolygon(ps, t.GetLayer(), 0, 2000, pcbnew.ERROR_INSIDE)
        fills[t.GetLayer()].append((t.GetNetname(), ps))
idx = {L: i for i, L in enumerate(CU)}


def refs_of(L):
    if L in planes and len(planes) == 1:
        return []
    cand = [(abs(idx[P] - idx[L]), P) for P in planes if P != L]
    if not cand:
        return []
    d0 = min(c[0] for c in cand)
    return [P for d, P in cand if d == d0]


def under(P, refs):
    """参考层在这点的铜的网（取第一层盖住的）；都没盖住返回 None"""
    for R in refs:
        for n, ps in fills[R]:
            if ps.Contains(P):
                return n
    return None


# 线在自己焊盘上的那一段是焊盘的铜，不算“线下无参考”（大焊盘比如 SMA 中心针，从焊盘中心出线固定会报）
own_pads = collections.defaultdict(list)
for fp in b.GetFootprints():
    for p in fp.Pads():
        if p.GetNetname() in want:
            for L in p.GetLayerSet().CuStack():
                own_pads[(p.GetNetname(), L)].append(p.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE))


# 线进自己的换层孔前那一小段，下面是这个孔在参考层上的让位圈：任何换层都有，不算问题
own_vias = collections.defaultdict(list)
zone_clr = max([z.GetLocalClearance() or 0 for z in b.Zones() if not z.GetIsRuleArea() and z.GetNetname() == I.get("main_gnd", "GND")] + [0]) / 1e6
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_VIA_T and t.GetNetname() in want:
        own_vias[t.GetNetname()].append((t.GetPosition(), (t.GetWidth(pcbnew.F_Cu) / 2e6 + zone_clr + 0.05) * 1e6))


def on_own_pad(n, L, P):
    if any((P - c).EuclideanNorm() <= R for c, R in own_vias.get(n, [])):
        return True
    return any(ps.Contains(P) for ps in own_pads.get((n, L), []))


out = []
stat = {}
for t in b.GetTracks():
    if t.Type() != pcbnew.PCB_TRACE_T or t.GetNetname() not in want:
        continue
    n, L = t.GetNetname(), t.GetLayer()
    refs = refs_of(L)
    if not refs:
        continue
    S, E = t.GetStart(), t.GetEnd()
    ln = (E - S).EuclideanNorm() / 1e6
    k = max(1, int(ln / a.step))
    st = stat.setdefault(n, {"len": 0.0, "void": 0.0, "split": 0, "refs": set()})
    st["len"] += ln
    st["refs"] |= {SL(R) for R in refs}
    prev, run, run_start = None, 0.0, None
    for i in range(k + 1):
        f = i / k
        P = pcbnew.VECTOR2I(int(S.x + (E.x - S.x) * f), int(S.y + (E.y - S.y) * f))
        if on_own_pad(n, L, P):
            continue
        u = under(P, refs)
        if u is None:
            run += ln / k if i else 0
            run_start = run_start or P
        else:
            if run >= a.min_void:
                st["void"] += run
                out.append({"kind": "ref_plane", "net": n, "at": tw(run_start),
                            "detail": f"{SL(L)} 上的线下面（{'/'.join(SL(R) for R in refs)}）有 {run:.1f} mm 没有参考铜",
                            "key": f"ref_plane|void|{n}|{SL(L)}|{tw(run_start)[0]:.0f},{tw(run_start)[1]:.0f}"})
            run, run_start = 0.0, None
            if prev is not None and u != prev:
                st["split"] += 1
                out.append({"kind": "ref_plane", "net": n, "at": tw(P),
                            "detail": f"{SL(L)} 上的线跨了参考层分割：{prev} → {u}（{'/'.join(SL(R) for R in refs)}）",
                            "key": f"ref_plane|split|{n}|{SL(L)}|{prev}|{u}"})
            prev = u
    if run >= a.min_void:
        st["void"] += run
        out.append({"kind": "ref_plane", "net": n, "at": tw(run_start),
                    "detail": f"{SL(L)} 上的线下面（{'/'.join(SL(R) for R in refs)}）有 {run:.1f} mm 没有参考铜",
                    "key": f"ref_plane|void|{n}|{SL(L)}|{tw(run_start)[0]:.0f},{tw(run_start)[1]:.0f}"})
# 同一处分割在一根网上只记一次
seen, dedup = set(), []
for x in out:
    if x["key"] not in seen:
        seen.add(x["key"]); dedup.append(x)
json.dump(dedup, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
tot = sum(s["len"] for s in stat.values()); vd = sum(s["void"] for s in stat.values())
print(json.dumps({"平面层": [SL(L) for L in planes], "查的网": len(stat), "总长mm": round(tot, 1),
                  "无参考mm": round(vd, 1), "跨分割次数": sum(s["split"] for s in stat.values()), "警告": len(dedup)},
                 ensure_ascii=False))
for n, s in sorted(stat.items(), key=lambda kv: -kv[1]["void"])[:15]:
    if s["void"] or s["split"]:
        print(f"  {n:18s} 长 {s['len']:.1f} 无参考 {s['void']:.1f} 跨分割 {s['split']}")
