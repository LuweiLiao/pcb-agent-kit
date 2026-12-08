"""某个网（默认 GND）的铜分成几块互不连通的，列出最大那块以外的各块：含哪些焊盘、孔、线、铺铜（层）。
KiCad 自带 python，板子须 10.0 格式（存盘前要先重铺）。
  islands.py board.kicad_pcb out.json [--net GND]
DRC 对铺铜只报“Zone -- Zone 没连上”，位置是铺铜的起点，看不出是哪一块；用这个找到那一块里的焊盘和孔，
再就近补孔或补线。连通用 KiCad 自己的结果（GetConnectedItems），和 DRC 一致。
"""
import argparse
import json

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("out"); ap.add_argument("--net", default="GND")
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: [round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3)]
b.BuildConnectivity()
c = b.GetConnectivity()
N = a.net
items = [t for t in b.GetTracks() if t.GetNetname() == N] + \
        [p for fp in b.GetFootprints() for p in fp.Pads() if p.GetNetname() == N]
seen, groups = set(), []
for it in items:
    if it.m_Uuid.AsString() in seen:
        continue
    g = [it] + [x for x in c.GetConnectedItems(it) if x.GetNetname() == N]
    uniq = {x.m_Uuid.AsString(): x for x in g}
    seen |= set(uniq)
    groups.append(list(uniq.values()))
groups.sort(key=len, reverse=True)


def desc(x):
    cl = x.GetClass()
    if cl == "PAD":
        return {"焊盘": f"{x.GetParentFootprint().GetReference()}.{x.GetNumber()}", "at": tw(x.GetPosition())}
    if cl == "PCB_VIA":
        return {"孔": tw(x.GetPosition())}
    if cl == "ZONE":
        return {"铺铜": [pcbnew.BOARD.GetStandardLayerName(L) for L in x.GetLayerSet().CuStack()]}
    return {"线": pcbnew.BOARD.GetStandardLayerName(x.GetLayer()), "at": tw(x.GetStart())}


out = [[desc(x) for x in g] for g in groups[1:]]
json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(f"{N}：{len(groups)} 块，主块以外 {len(out)} 块")
for g in out:
    print("  " + json.dumps(g[:10], ensure_ascii=False))
