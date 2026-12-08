"""列孔在哪些层接了铜（线头落在孔上、同网铺铜盖住孔、孔在同网焊盘里），层名用 F.Cu/In1.Cu 这种标准名。KiCad 自带 python，板子须 10.0 格式。
  via_layers.py board.kicad_pcb out.json [--nets REGEX] [--only-dangling]
只接了一层的孔是“悬空孔”（DRC 的 via_dangling）：两孔并排换层时，第二个孔只在一层连上，
就起不到分流作用。输出每个孔的网、位置、接了哪些层、1.2 mm 内同网的孔（它的搭档）各接了哪些层。
"""
import argparse
import json
import re

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("out")
ap.add_argument("--nets"); ap.add_argument("--only-dangling", action="store_true")
a = ap.parse_args()
b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3))
netre = re.compile(a.nets) if a.nets else None
tracks = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T]
vias = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T and (netre is None or netre.search(t.GetNetname()))]
zones = [z for z in b.Zones() if not z.GetIsRuleArea() and z.IsFilled()]
pads = [p for fp in b.GetFootprints() for p in fp.Pads()]


def layers_of(v):
    n, c, r = v.GetNetname(), v.GetPosition(), v.GetWidth(pcbnew.F_Cu) / 2
    got = set()
    for t in tracks:
        if t.GetNetname() != n:
            continue
        if pcbnew.SEG(t.GetStart(), t.GetEnd()).Distance(c) <= r:   # 线头在孔上，或线从孔上穿过
            got.add(pcbnew.BOARD.GetStandardLayerName(t.GetLayer()))
    for z in zones:
        if z.GetNetname() != n:
            continue
        for L in z.GetLayerSet().CuStack():
            if z.GetFilledPolysList(L).Contains(c):
                got.add(pcbnew.BOARD.GetStandardLayerName(L))
    for p in pads:
        if p.GetNetname() == n and p.HitTest(c):
            for L in p.GetLayerSet().CuStack():
                got.add(pcbnew.BOARD.GetStandardLayerName(L))
    return sorted(got)


info = {v.m_Uuid.AsString(): (v, layers_of(v)) for v in vias}
out = []
for k, (v, ls) in info.items():
    if a.only_dangling and len(ls) >= 2:
        continue
    mates = []
    for k2, (w, ls2) in info.items():
        if k2 != k and w.GetNetname() == v.GetNetname() and (w.GetPosition() - v.GetPosition()).EuclideanNorm() <= 1.2e6:
            mates.append({"id": k2, "at": tw(w.GetPosition()), "layers": ls2})
    out.append({"id": k, "net": v.GetNetname(), "at": tw(v.GetPosition()), "layers": ls, "mates": mates})
json.dump(out, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
for x in out:
    print(x["net"], x["at"], x["layers"], [(m["at"], m["layers"]) for m in x["mates"]])
