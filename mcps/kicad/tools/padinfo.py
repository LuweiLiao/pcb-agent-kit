"""焊盘真实铜的形心、外框、层（孪生坐标 mm）。KiCad 自带 python，板子须为 10.0 格式。
  padinfo.py board.kicad_pcb U11.4 U9.3 ...
"""
import sys
import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda x, y: (round((x - o.x) / 1e6, 3), round(-(y - o.y) / 1e6, 3))
for spec in sys.argv[2:]:
    ref, num = spec.split(".", 1)
    fp = b.FindFootprintByReference(ref)
    for p in fp.Pads():
        if p.GetNumber() != num:
            continue
        L = list(p.GetLayerSet().CuStack())[0]
        ch = p.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE).Outline(0)
        pts = [(ch.CPoint(i).x, ch.CPoint(i).y) for i in range(ch.PointCount())]
        A = cx = cy = 0.0
        for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]):
            c = x0 * y1 - x1 * y0
            A += c; cx += (x0 + x1) * c; cy += (y0 + y1) * c
        cx, cy = cx / (3 * A), cy / (3 * A)
        bb = ch.BBox()
        x0, y1 = tw(bb.GetX(), bb.GetY()); x1, y0 = tw(bb.GetRight(), bb.GetBottom())
        print(f"{spec:9s} {p.GetNetname():16s} {b.GetLayerName(L):12s} 形心 {tw(cx, cy)}  坐标点 {tw(p.GetPosition().x, p.GetPosition().y)}  "
              f"框 x {x0}..{x1} y {y0}..{y1}")
