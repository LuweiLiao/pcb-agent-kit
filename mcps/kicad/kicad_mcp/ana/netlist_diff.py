"""和基线板比网表和器件：每个焊盘的网、每个器件的位号/值/封装/面/位置。KiCad 自带 python，两块板都要 10.0 格式。
  netlist_diff.py base.kicad_pcb now.kicad_pcb out.json
布线不应改任何焊盘的网；器件只应在记录过的挪件里动位置。
"""
import json
import sys

import pcbnew


def load(p):
    b = pcbnew.LoadBoard(p)
    o = b.GetDesignSettings().GetAuxOrigin()
    pads, fps = {}, {}
    for fp in b.GetFootprints():
        r = fp.GetReference()
        P = fp.GetPosition()
        fps[r] = {"value": fp.GetValue(), "fp": str(fp.GetFPID().GetLibItemName()),
                  "side": "B" if fp.IsFlipped() else "F",
                  "at": [round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3)],
                  "rot": round(fp.GetOrientationDegrees(), 1)}
        for p in fp.Pads():
            pads[f"{r}.{p.GetNumber()}#{p.m_Uuid.AsString()[:8]}"] = p.GetNetname()
    return pads, fps


bp, bf = load(sys.argv[1])
np_, nf = load(sys.argv[2])
# 焊盘按 位号.脚号 比（同号多焊盘时按 uuid 区分）
key = lambda k: k.split("#")[0]
bmap, nmap = {}, {}
for k, v in bp.items():
    bmap.setdefault(key(k), []).append(v)
for k, v in np_.items():
    nmap.setdefault(key(k), []).append(v)
net_diff = [{"pad": k, "base": sorted(bmap.get(k, [])), "now": sorted(nmap.get(k, []))}
            for k in sorted(set(bmap) | set(nmap)) if sorted(bmap.get(k, [])) != sorted(nmap.get(k, []))]
fp_missing = sorted(set(bf) - set(nf))
fp_added = sorted(set(nf) - set(bf))
fp_changed, fp_moved = [], []
for r in sorted(set(bf) & set(nf)):
    a, c = bf[r], nf[r]
    if (a["value"], a["fp"], a["side"]) != (c["value"], c["fp"], c["side"]):
        fp_changed.append({"ref": r, "base": a, "now": c})
    elif a["at"] != c["at"] or a["rot"] != c["rot"]:
        fp_moved.append({"ref": r, "from": a["at"], "to": c["at"], "rot": [a["rot"], c["rot"]]})
out = {"焊盘网不同": net_diff, "少了的器件": fp_missing, "多了的器件": fp_added,
       "值/封装/面变了": fp_changed, "挪过位置": fp_moved,
       "器件数": [len(bf), len(nf)], "焊盘数": [len(bp), len(np_)]}
json.dump(out, open(sys.argv[3], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps({k: (len(v) if isinstance(v, list) and k not in ("器件数", "焊盘数") else v) for k, v in out.items()},
                 ensure_ascii=False))
for m in fp_moved:
    print("  挪过", m["ref"], m["from"], "->", m["to"], m["rot"])
for d in net_diff[:20]:
    print("  网不同", d)
