"""给扇出用的焊盘几何：每个脚的中心、外端点、朝外方向。KiCad 自带 python，板子须 10.0 格式。
  fanout_geom.py board.kicad_pcb REF out.json
"""
import json
import sys

import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
fp = b.FindFootprintByReference(sys.argv[2])
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: ((P.x - o.x) / 1e6, -(P.y - o.y) / 1e6)
cx, cy = tw(fp.GetPosition())
rows = []
for p in fp.Pads():
    if p.HasHole():
        continue
    x, y = tw(p.GetPosition())
    bb = p.GetBoundingBox()
    w, h = bb.GetWidth() / 1e6, bb.GetHeight() / 1e6
    dx, dy = x - cx, y - cy
    if abs(dx) >= abs(dy):
        d = (1 if dx > 0 else -1, 0)
        tip = (x + d[0] * w / 2, y)
        pitch_axis = "y"
    else:
        d = (0, 1 if dy > 0 else -1)
        tip = (x, y + d[1] * h / 2)
        pitch_axis = "x"
    rows.append({"pin": p.GetNumber(), "net": p.GetNetname(), "at": [round(x, 4), round(y, 4)],
                 "tip": [round(tip[0], 4), round(tip[1], 4)], "dir": d, "size": [round(w, 3), round(h, 3)],
                 "layer": "B.Cu" if p.IsOnLayer(pcbnew.B_Cu) and not p.IsOnLayer(pcbnew.F_Cu) else "F.Cu", "pitch_axis": pitch_axis})
json.dump({"ref": sys.argv[2], "center": [cx, cy], "side": "B.Cu" if fp.IsFlipped() else "F.Cu", "pads": rows},
          open(sys.argv[3], "w", encoding="utf-8"), ensure_ascii=False)
print(len(rows))
