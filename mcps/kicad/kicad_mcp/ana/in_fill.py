"""这些点是不是落在同网铺铜的填充里。KiCad 自带 python，板子须 10.0 格式（存盘前先重铺）。
  in_fill.py board.kicad_pcb points.json out.json      points: [{"net", "layer": "F.Cu", "at": [x, y], "margin": 0.2}]
margin：点周围这么大半径都要在铺铜里（线头伸进铺铜要有一点重叠才算连上）。输出同样顺序的 true/false 列表。
"""
import json
import sys

import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
pts = json.load(open(sys.argv[2], encoding="utf-8"))
o = b.GetDesignSettings().GetAuxOrigin()
ki = lambda xy: pcbnew.VECTOR2I(int(o.x + xy[0] * 1e6), int(o.y - xy[1] * 1e6))
fills = {}
for z in b.Zones():
    if z.GetIsRuleArea() or not z.IsFilled():
        continue
    for L in z.GetLayerSet().CuStack():
        fills.setdefault((z.GetNetname(), pcbnew.BOARD.GetStandardLayerName(L)), []).append(z.GetFilledPolysList(L))
out = []
for p in pts:
    c = ki(p["at"])
    m = int(p.get("margin", 0.2) * 1e6)
    probe = [c] + [pcbnew.VECTOR2I(c.x + dx, c.y + dy) for dx, dy in ((m, 0), (-m, 0), (0, m), (0, -m))]
    out.append(any(all(ps.Contains(q) for q in probe) for ps in fills.get((p["net"], p["layer"]), [])))
json.dump(out, open(sys.argv[3], "w", encoding="utf-8"))
print(sum(out), "/", len(out))
