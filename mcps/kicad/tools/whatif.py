"""在板子副本上做“假如”：删线/孔、加线、挪器件，存成新文件给 freespace/maze 用。KiCad 自带 python，板子须 10.0 格式。
  whatif.py in.kicad_pcb edits.json out.kicad_pcb
edits.json:
  {"delete": [{"net": "CAN1-H", "box": [x0, x1, y0, y1], "layer": "In2.Cu"(可选), "vias": true}],   # 两端都在框内的线、框内的孔
   "add":    [{"net": "CAN1-L", "layer": "In2.Cu", "from": [x, y], "to": [x, y], "width": 0.1524}],
   "via":    [{"net": "X", "at": [x, y]}],
   "move":   [{"refs": ["U10", "R59"], "d": [dx, dy]}]}                 # 孪生坐标 mm，y 向上
"""
import json, sys
import pcbnew

src, edits, dst = sys.argv[1:4]
E = json.load(open(edits, encoding="utf-8"))
b = pcbnew.LoadBoard(src)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: ((P.x - o.x) / 1e6, -(P.y - o.y) / 1e6)
ki = lambda x, y: pcbnew.VECTOR2I(int(round(o.x + x * 1e6)), int(round(o.y - y * 1e6)))
LID = {pcbnew.BOARD.GetStandardLayerName(L): L for L in b.GetEnabledLayers().CuStack()}
inb = lambda p, bx: bx[0] - 1e-6 <= p[0] <= bx[1] + 1e-6 and bx[2] - 1e-6 <= p[1] <= bx[3] + 1e-6

ALL = list(b.GetTracks())
kill = {}
for d in E.get("delete", []):
    for t in ALL:
        if t.GetNetname() != d["net"]:
            continue
        if t.Type() == pcbnew.PCB_VIA_T:
            if d.get("vias", True) and inb(tw(t.GetPosition()), d["box"]):
                kill[t.m_Uuid.AsString()] = t
        elif (not d.get("layer") or t.GetLayer() == LID[d["layer"]]) and inb(tw(t.GetStart()), d["box"]) and inb(tw(t.GetEnd()), d["box"]):
            kill[t.m_Uuid.AsString()] = t
for t in kill.values():
    b.Remove(t)
n_del = len(kill)
nets = b.GetNetsByName()
for s in E.get("add", []):
    t = pcbnew.PCB_TRACK(b); t.SetStart(ki(*s["from"])); t.SetEnd(ki(*s["to"]))
    t.SetLayer(LID[s["layer"]]); t.SetWidth(int(s.get("width", 0.1524) * 1e6)); t.SetNet(nets[s["net"]]); b.Add(t)
for s in E.get("via", []):
    v = pcbnew.PCB_VIA(b); v.SetPosition(ki(*s["at"])); v.SetDrill(int(s.get("drill", 0.3) * 1e6))
    v.SetWidth(int(s.get("size", 0.4) * 1e6)); v.SetNet(nets[s["net"]]); b.Add(v)
for m in E.get("move", []):
    dx, dy = m["d"]
    for r in m["refs"]:
        b.FindFootprintByReference(r).Move(pcbnew.VECTOR2I(int(round(dx * 1e6)), int(round(-dy * 1e6))))
b.Save(dst)
print(f"删 {n_del}，加线 {len(E.get('add', []))}，加孔 {len(E.get('via', []))}，挪 {sum(len(m['refs']) for m in E.get('move', []))} 个器件 -> {dst}")
