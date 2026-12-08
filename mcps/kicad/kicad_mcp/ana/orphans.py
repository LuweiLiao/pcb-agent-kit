"""删线之前算：删掉这些线以后，哪些孔会变成什么都不连的孤孔（这种孔 KiCad 会把网改掉，常被改成 GND）。
KiCad 自带 python，板子须 10.0 格式。
  orphans.py board.kicad_pcb ids.json out.json
孤孔：同网的线（删掉的除外）没有一头落在孔上，孔心也不在同网焊盘上。
"""
import json
import sys

import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
dele = set(json.load(open(sys.argv[2], encoding="utf-8")))
tracks = [t for t in b.GetTracks() if t.Type() != pcbnew.PCB_VIA_T]
vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
ends = {}
for t in tracks:
    if t.m_Uuid.AsString() in dele:
        continue
    for p in (t.GetStart(), t.GetEnd()):
        ends.setdefault(t.GetNetname(), []).append(p)
pads = {}
for fp in b.GetFootprints():
    for p in fp.Pads():
        pads.setdefault(p.GetNetname(), []).append(p)
TOL = 2000  # nm
out = []
for v in vias:
    if v.m_Uuid.AsString() in dele:
        continue
    n, c = v.GetNetname(), v.GetPosition()
    # 只看被删的线碰到的孔
    touched = any(t.m_Uuid.AsString() in dele and t.GetNetname() == n and
                  any(abs(p.x - c.x) <= TOL and abs(p.y - c.y) <= TOL for p in (t.GetStart(), t.GetEnd())) for t in tracks)
    if not touched:
        continue
    if any(abs(p.x - c.x) <= v.GetWidth(pcbnew.F_Cu) // 2 and abs(p.y - c.y) <= v.GetWidth(pcbnew.F_Cu) // 2 for p in ends.get(n, [])):
        continue
    if any(p.HitTest(c) for p in pads.get(n, [])):
        continue
    out.append(v.m_Uuid.AsString())
json.dump(out, open(sys.argv[3], "w", encoding="utf-8"))
print(len(out))
