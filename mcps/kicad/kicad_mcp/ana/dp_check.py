"""差分对检查：每对实测的线宽、间距、耦合比例、两根长度差，按叠层算差分阻抗，和目标比。
KiCad 自带 python，板子须 10.0 格式。
  dp_check.py board.kicad_pcb intent.json out.json [--rules rules.json]
目标阻抗、长度差上限取设计意图的 impedance 节：{"pairs": {"ETH-TX": {"zdiff": 100, "skew_mm": 1.0}}, "single": {...}}；
没写的按名字给常用值（USB 90 Ω/0.15 mm，以太网 100 Ω/1 mm，CAN 120 Ω/5 mm，其他差分 100 Ω/1 mm），报告里标“默认”。
阻抗模型是 KiCad 的传输线计算（impedance.py），和嘉立创计算器比约 ±3%；外层铜按电镀后加厚 0.01 mm。
"""
import argparse
import collections
import json
import math
import os
import re
import sys

import pcbnew

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import impedance as IMP  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("intent"); ap.add_argument("out")
ap.add_argument("--tol", type=float, default=0.10, help="阻抗容差（比例）")
ap.add_argument("--plating", type=float, default=0.01, help="外层电镀加厚 mm")
ap.add_argument("--er-pp", type=float, default=None, help="覆盖 PP 介电常数（校准用）")
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
I = json.load(open(a.intent, encoding="utf-8"))
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: [round((P.x - o.x) / 1e6, 2), round(-(P.y - o.y) / 1e6, 2)]
SL = pcbnew.BOARD.GetStandardLayerName

stack = IMP.stackup_of(a.board, I)
cu_names = [x["name"] for x in stack if x["kind"] == "copper"]
for x in stack:
    if x["kind"] == "copper" and x["name"] in (cu_names[0], cu_names[-1]):
        x["t"] += a.plating
    if a.er_pp and x["kind"] == "dielectric" and "PP" in x.get("material", "").upper():
        x["er"] = a.er_pp
# 平面层：铺铜占板面一半以上的铜层
outline = pcbnew.SHAPE_POLY_SET(); b.GetBoardPolygonOutlines(outline, True)
area = collections.Counter()
for z in b.Zones():
    if not z.GetIsRuleArea() and z.IsFilled():
        for L in z.GetLayerSet().CuStack():
            area[SL(L)] += z.GetFilledPolysList(L).Area()
planes = {L for L, v in area.items() if v > 0.5 * outline.Area()}

imp_cfg = (I.get("impedance") or {}).get("pairs", {}) if isinstance(I.get("impedance"), dict) else {}


def target_of(p, n):
    base = re.sub(r"[+-]$|_?[PN]$", "", p)
    if base in imp_cfg:
        return imp_cfg[base], "设计意图"
    u = p.upper()
    if "USB" in u:
        return {"zdiff": 90, "skew_mm": 0.15}, "默认"
    if "ETH" in u or "MDI" in u or "RJ45" in u:
        return {"zdiff": 100, "skew_mm": 1.0}, "默认"
    if "CAN" in u:
        return {"zdiff": None, "skew_mm": 5.0}, "默认（CAN 速率低、线短，不控阻抗）"
    return {"zdiff": 100, "skew_mm": 1.0}, "默认"


tracks = collections.defaultdict(list)
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_TRACE_T:
        tracks[t.GetNetname()].append(t)


def seg_gap(t, others):
    """t 和同层另一根平行线的边距，以及两者沿走向重叠的长度（mm）。只算平行且有重叠的那一段：
    以前拿 t 的中点去量，长段的中点常落在对方短段的端头外，量出的间距偏大。返回 (边距, 重叠长) 或 None"""
    S, E = t.GetStart(), t.GetEnd()
    dx1, dy1 = E.x - S.x, E.y - S.y
    l1 = math.hypot(dx1, dy1)
    if l1 <= 0:
        return None
    ux, uy = dx1 / l1, dy1 / l1
    hits = []
    for u in others:
        if u.GetLayer() != t.GetLayer():
            continue
        A, B = u.GetStart(), u.GetEnd()
        dx2, dy2 = B.x - A.x, B.y - A.y
        l2 = math.hypot(dx2, dy2)
        if l2 <= 0 or abs(dx1 * dx2 + dy1 * dy2) / (l1 * l2) <= 0.98:
            continue
        # u 两端投影到 t 的走向上，求和 [0, l1] 的重叠
        pa = (A.x - S.x) * ux + (A.y - S.y) * uy
        pb = (B.x - S.x) * ux + (B.y - S.y) * uy
        ov = min(l1, max(pa, pb)) - max(0.0, min(pa, pb))
        if ov <= 0:
            continue
        perp = abs((A.x - S.x) * uy - (A.y - S.y) * ux)
        g = perp / 1e6 - (t.GetWidth() + u.GetWidth()) / 2e6
        hits.append((g, ov / 1e6))
    if not hits:
        return None
    g = min(h[0] for h in hits)
    # 对方常是几段折线各和 t 平行一部分：间距差不多（差 0.05 mm 以内）的重叠加起来，最多到 t 的全长
    ov = min(l1 / 1e6, sum(o for gg, o in hits if gg <= g + 0.05))
    return g, ov


res = []
for p, n in I.get("diff_pairs", []):
    tp, tn = tracks.get(p, []), tracks.get(n, [])
    if not tp or not tn:
        continue
    tgt, src = target_of(p, n)
    lp, ln = sum(t.GetLength() for t in tp) / 1e6, sum(t.GetLength() for t in tn) / 1e6
    coupled = collections.defaultdict(float)
    gaps = collections.defaultdict(list)
    widths = collections.defaultdict(list)
    for t in tp:
        r = seg_gap(t, tn)
        L = SL(t.GetLayer())
        widths[L].append((t.GetLength() / 1e6, t.GetWidth() / 1e6))
        if r is not None and r[0] < 4 * t.GetWidth() / 1e6 + 0.3:
            coupled[L] += r[1]
            gaps[L].append((r[1], r[0]))
    layers = {}
    worst = None
    for L, ws in widths.items():
        tot = sum(x[0] for x in ws)
        w = max(ws)[1] if ws else 0
        w = sorted(ws, key=lambda x: -x[0])[0][1]       # 最长那段的线宽当主线宽
        g_list = gaps.get(L, [])
        gap = sorted(g_list, key=lambda x: -x[0])[0][1] if g_list else None
        if L not in cu_names:
            continue
        geom = IMP.geom_of(stack, L, planes)
        z = IMP.z_diff(geom, w, gap) if gap and gap > 0.02 else None
        wt = IMP.solve_w(lambda x: IMP.z_diff(geom, x, gap if gap else 0.2), tgt["zdiff"], lo=0.05, hi=1.0) if tgt.get("zdiff") else None
        layers[L] = {"长mm": round(tot, 2), "耦合mm": round(coupled.get(L, 0), 2), "线宽": w,
                     "间距": round(gap, 3) if gap else None, "差分阻抗": round(z, 1) if z else None,
                     "参考": geom["ref"], "该用线宽": wt, "按间距": round(gap if gap else 0.2, 3)}
        if z and tgt.get("zdiff") and (worst is None or abs(z - tgt["zdiff"]) > abs(worst - tgt["zdiff"])):
            worst = z
    issues = []
    if worst and tgt.get("zdiff") and abs(worst - tgt["zdiff"]) > a.tol * tgt["zdiff"]:
        issues.append(f"差分阻抗 {worst:.0f} Ω，目标 {tgt['zdiff']} Ω（{src}）")
    skew = abs(lp - ln)
    if skew > tgt["skew_mm"]:
        issues.append(f"两根长度差 {skew:.2f} mm，上限 {tgt['skew_mm']} mm（{src}）")
    cp = sum(v["耦合mm"] for v in layers.values()) / max(lp, 1e-6)
    res.append({"warn": [{"kind": "impedance" if "阻抗" in x else "skew", "net": p, "at": tw(tp[0].GetStart()),
                          "detail": f"{p}/{n}：{x}", "key": f"{'impedance' if '阻抗' in x else 'skew'}|{p}"} for x in issues],
                "pair": [p, n], "target": tgt, "source": src, "len": [round(lp, 2), round(ln, 2)],
                "skew": round(skew, 2), "coupled_ratio": round(cp, 2), "layers": layers, "issues": issues,
                "at": tw(tp[0].GetStart())})
json.dump({"planes": sorted(planes), "pairs": res}, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(f"平面层 {sorted(planes)}；差分对 {len(res)}，有问题 {sum(1 for r in res if r['issues'])}")
for r in res:
    ls = "; ".join(f"{L} w{v['线宽']} s{v['间距']} Z{v['差分阻抗']}（该用 w{v['该用线宽']}@s{v['按间距']}）" for L, v in r["layers"].items())
    print(f"  {r['pair'][0]:16s} 目标 {r['target']['zdiff'] or '不控'}Ω 长 {r['len']} 差 {r['skew']} 耦合 {r['coupled_ratio']:.0%}  {ls}  {'；'.join(r['issues'])}")
