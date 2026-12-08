"""相邻信号层上下重叠平行走线（宽边耦合，串扰比同层并排还大）。KiCad 自带 python，板子须 10.0 格式。
  stacked.py board.kicad_pcb out.json [--layers In2.Cu,In3.Cu] [--offset 0.3] [--angle 10] [--min 1.0]
两层上不同网的两段线，方向差小于 angle 度、横向偏开小于 offset mm（几乎正上正下）、重叠长度超过 min mm 的记一条。
不给 --layers 时查叠层里所有相邻的两层（地层、电源层上的线也算）。
"""
import argparse
import collections
import json
import math

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("out")
ap.add_argument("--layers"); ap.add_argument("--offset", type=float, default=0.3)
ap.add_argument("--angle", type=float, default=10.0); ap.add_argument("--min", type=float, default=1.0)
ap.add_argument("--skip", default="^(GND|GNDE)$", help="不查的网（正则）")
a = ap.parse_args()
import re
skip = re.compile(a.skip)
b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda x, y: [round((x - o.x) / 1e6, 2), round(-(y - o.y) / 1e6, 2)]
SL = pcbnew.BOARD.GetStandardLayerName
CU = list(b.GetEnabledLayers().CuStack())
if a.layers:
    names = a.layers.split(",")
    pairs = [(b.GetLayerID(names[i]), b.GetLayerID(names[i + 1])) for i in range(len(names) - 1)]
else:
    pairs = [(CU[i], CU[i + 1]) for i in range(len(CU) - 1)]
segs = collections.defaultdict(list)
for t in b.GetTracks():
    if t.Type() == pcbnew.PCB_TRACE_T and not skip.search(t.GetNetname()):
        S, E = t.GetStart(), t.GetEnd()
        segs[t.GetLayer()].append((t.GetNetname(), (S.x / 1e6, S.y / 1e6), (E.x / 1e6, E.y / 1e6)))

CELL = 2.0
out = []
tot = collections.Counter()
for L1, L2 in pairs:
    grid = collections.defaultdict(list)
    for s in segs[L2]:
        (x1, y1), (x2, y2) = s[1], s[2]
        for gx in range(int(min(x1, x2) // CELL), int(max(x1, x2) // CELL) + 1):
            for gy in range(int(min(y1, y2) // CELL), int(max(y1, y2) // CELL) + 1):
                grid[(gx, gy)].append(s)
    for n1, A, B in segs[L1]:
        dx, dy = B[0] - A[0], B[1] - A[1]
        ln = math.hypot(dx, dy)
        if ln < a.min:
            continue
        ux, uy = dx / ln, dy / ln
        cand = set()
        for gx in range(int(min(A[0], B[0]) // CELL) - 1, int(max(A[0], B[0]) // CELL) + 2):
            for gy in range(int(min(A[1], B[1]) // CELL) - 1, int(max(A[1], B[1]) // CELL) + 2):
                cand.update(grid.get((gx, gy), []))
        for n2, C, D in cand:
            if n2 == n1:
                continue
            ex, ey = D[0] - C[0], D[1] - C[1]
            l2 = math.hypot(ex, ey)
            if l2 < 1e-6:
                continue
            ang = math.degrees(math.acos(min(1, abs(ux * ex + uy * ey) / l2)))
            if ang > a.angle:
                continue
            # 把 C、D 投到 AB 上：横向偏开和沿向重叠
            pc = ((C[0] - A[0]) * ux + (C[1] - A[1]) * uy, (C[0] - A[0]) * -uy + (C[1] - A[1]) * ux)
            pd = ((D[0] - A[0]) * ux + (D[1] - A[1]) * uy, (D[0] - A[0]) * -uy + (D[1] - A[1]) * ux)
            if max(abs(pc[1]), abs(pd[1])) > a.offset:
                continue
            lo, hi = max(0, min(pc[0], pd[0])), min(ln, max(pc[0], pd[0]))
            ov = hi - lo
            if ov < a.min:
                continue
            mx, my = A[0] + ux * (lo + hi) / 2, A[1] + uy * (lo + hi) / 2
            at = tw(mx * 1e6, my * 1e6)
            key = f"stacked|{'|'.join(sorted((n1, n2)))}|{SL(L1)}|{SL(L2)}"
            out.append({"kind": "stacked", "net": n1, "at": at, "other": n2, "len": round(ov, 2),
                        "detail": f"{SL(L1)} 的 {n1} 和 {SL(L2)} 的 {n2} 上下重叠平行 {ov:.1f} mm（宽边耦合）",
                        "key": key})
            tot[(SL(L1), SL(L2))] += ov
# 同一对网合并成一条
merged = {}
for x in out:
    m = merged.setdefault(x["key"], dict(x, len=0.0))
    m["len"] += x["len"]
for m in merged.values():
    m["len"] = round(m["len"], 1)
    m["detail"] = m["detail"].split(" 上下重叠平行")[0] + f" 上下重叠平行共 {m['len']} mm（宽边耦合）"
res = sorted(merged.values(), key=lambda m: -m["len"])
json.dump(res, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps({"各层对重叠mm": {f"{k[0]}/{k[1]}": round(v, 1) for k, v in tot.items()},
                  "网对": len(res), "总mm": round(sum(tot.values()), 1)}, ensure_ascii=False))
for m in res[:15]:
    print(f"  {m['len']:5.1f}  {m['detail']}  @{m['at']}")
