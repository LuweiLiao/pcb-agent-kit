"""列出某点附近的铜（焊盘、线、孔），孪生坐标 mm。用 KiCad 自带 python：
  near.py board.kicad_pcb x y [r=0.8] [--net REGEX]
"""
import math, re, sys
import pcbnew

a = sys.argv[1:]
net_re = None
if "--net" in a:
    i = a.index("--net"); net_re = re.compile(a[i + 1]); del a[i:i + 2]
board, x, y = a[0], float(a[1]), float(a[2])
r = float(a[3]) if len(a) > 3 else 0.8
b = pcbnew.LoadBoard(board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3))
P = pcbnew.VECTOR2I(int(o.x + x * 1e6), int(o.y - y * 1e6))
rows = []


def dist_to(item, layer):
    sh = item.GetEffectiveShape(layer)
    return sh.GetClearance(pcbnew.SHAPE_CIRCLE(P, 0)) / 1e6 if sh else 9e9


for fp in b.GetFootprints():
    for p in fp.Pads():
        for L in p.GetLayerSet().CuStack():
            if not p.FlashLayer(L):
                continue
            d = dist_to(p, L)
            if d <= r:
                bb = p.GetEffectivePolygon(L, pcbnew.ERROR_INSIDE).BBox()
                rows.append((d, "焊盘", f"{fp.GetReference()}.{p.GetNumber()}", p.GetNetname(), b.GetLayerName(L),
                             f"中心 {tw(p.GetPosition())} 铜框 {round(bb.GetWidth()/1e6,3)}x{round(bb.GetHeight()/1e6,3)}"))
for t in b.GetTracks():
    for L in t.GetLayerSet().CuStack():
        d = dist_to(t, L)
        if d <= r:
            if t.Type() == pcbnew.PCB_VIA_T:
                rows.append((d, "孔", "", t.GetNetname(), "通孔", f"{tw(t.GetPosition())} {t.GetWidth(L)/1e6}/{t.GetDrillValue()/1e6}"))
                break
            rows.append((d, "线", "", t.GetNetname(), b.GetLayerName(L),
                         f"{tw(t.GetStart())}→{tw(t.GetEnd())} 宽 {t.GetWidth()/1e6}"))
for d, k, ref, net, L, info in sorted(rows):
    if net_re and not net_re.search(net):
        continue
    print(f"{d:6.3f}  {k:2s} {ref:10s} {net:16s} {L:13s} {info}")
