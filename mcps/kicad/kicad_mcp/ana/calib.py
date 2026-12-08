# 从参考板量阈值：信号换层孔到最近地孔的距离分布
import sys, math, json, pcbnew
b = pcbnew.LoadBoard(sys.argv[1]); I = json.load(open(sys.argv[2], encoding="utf-8"))
g = set(I["gnd_domains"]); pw = set(I["power"])
vs = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
gv = [v.GetPosition() for v in vs if v.GetNetname() in g]
d = []
for v in vs:
    n = v.GetNetname()
    if n in g or n in pw or not n: continue
    p = v.GetPosition()
    d.append(min(math.hypot(p.x - q.x, p.y - q.y) for q in gv) / 1e6)
d.sort()
q = lambda f: round(d[int(f * (len(d) - 1))], 2)
print("信号孔", len(d), "到最近地孔 mm：中位", q(.5), "75%", q(.75), "90%", q(.9), "最大", round(d[-1], 2))
