"""列框内焊盘：pads.py board x0,x1,y0,y1 [网名正则]"""
import sys, re
import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
x0, x1, y0, y1 = [float(v) for v in sys.argv[2].split(",")]
pat = re.compile(sys.argv[3]) if len(sys.argv) > 3 else None
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda x, y: (round((x - o.x) / 1e6, 4), round(-(y - o.y) / 1e6, 4))
rows = []
for fp in b.GetFootprints():
    for p in fp.Pads():
        x, y = tw(p.GetPosition().x, p.GetPosition().y)
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            continue
        n = p.GetNetname()
        if pat and not pat.search(n):
            continue
        L = list(p.GetLayerSet().CuStack())
        if not L:
            continue   # 只在锡膏/阻焊层的焊盘（如散热焊盘上的分块钢网），没有铜
        ln = b.GetLayerName(L[0]) if len(L) == 1 else "TH"
        s = p.GetSize(L[0]) if hasattr(p, "GetSize") else None
        try:
            sz = (round(s.x / 1e6, 2), round(s.y / 1e6, 2))
        except Exception:
            sz = ""
        rows.append((n, fp.GetReference() + "." + p.GetNumber(), x, y, ln, sz, round(fp.GetOrientationDegrees())))
rows.sort()
for r in rows:
    print(f"{r[0]:16s} {r[1]:8s} ({r[2]:8.4f},{r[3]:8.4f}) {r[4]:6s} {r[5]} rot{r[6]}")
