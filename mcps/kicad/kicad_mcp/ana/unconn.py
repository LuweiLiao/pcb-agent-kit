"""每个网的焊盘分成几组互不连通（组数减 1 = 还差几个连接）。KiCad 自带 python，板子须 10.0 格式。
  unconn.py board.kicad_pcb out.json [网名 ...]     不给网名就算全部网
删线前后各跑一次，比一下就知道删线有没有把网删断。铺铜按文件里存的填充算（存盘前要先重铺）。
"""
import json
import sys

import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
want = set(sys.argv[3:])
b.BuildConnectivity()
c = b.GetConnectivity()
c.RecalculateRatsnest()
out = {}
nets = {str(n): ni.GetNetCode() for n, ni in b.GetNetsByName().items() if str(n) and (not want or str(n) in want)}
pads = {}
for fp in b.GetFootprints():
    for p in fp.Pads():
        if p.GetNetname() in nets:
            pads.setdefault(p.GetNetname(), []).append(p)
# 按焊盘分组：GetConnectedItems 给出和这个焊盘连通的全部铜（含铺铜），组数减 1 就是还差的连接数
for name, ps in pads.items():
    seen, groups = set(), 0
    for p in ps:
        k = p.m_Uuid.AsString()
        if k in seen:
            continue
        groups += 1
        seen.add(k)
        for q in c.GetConnectedItems(p):
            seen.add(q.m_Uuid.AsString())
    out[name] = groups - 1
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False)
print(json.dumps({k: v for k, v in out.items() if v}, ensure_ascii=False))
