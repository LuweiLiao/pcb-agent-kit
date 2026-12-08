"""按网列出 / 删除线和孔（孪生坐标 mm）。
  kitems.py list NET [--box x0,x1,y0,y1] [--layer F.Cu]
  kitems.py delete NET [--box ...] [--layer ...] [--ids id1,id2]   框内（线段两端都在框内）或指定 id
"""
import argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_commands_pb2 as bc
from board import board_types_pb2 as btypes
from common.commands import editor_commands_pb2 as ec
from common.types import base_types_pb2 as bt
from common.types import enums_pb2 as en

ap = argparse.ArgumentParser()
ap.add_argument("cmd"); ap.add_argument("net")
ap.add_argument("--box"); ap.add_argument("--layer"); ap.add_argument("--ids")
a = ap.parse_args()
k = ra.KiCad(ra.DEFAULT_SOCKET)
doc = k.board()
cv = ra.Coords(k.call(bc.GetBoardOrigin(board=doc, type=bc.BOT_DRILL), bt.Vector2))
box = list(map(float, a.box.split(","))) if a.box else None
inb = lambda p: box is None or (box[0] <= p[0] <= box[1] and box[2] <= p[1] <= box[3])
rsp = k.call(ec.GetItems(header=bt.ItemHeader(document=doc), types=[en.KOT_PCB_TRACE, en.KOT_PCB_VIA, en.KOT_PCB_ARC]),
             ec.GetItemsResponse)
sel = []
for it in rsp.items:
    if it.Is(btypes.Via.DESCRIPTOR):
        v = btypes.Via(); it.Unpack(v)
        if v.net.name != a.net:
            continue
        p = cv.to_twin(v.position)
        if inb(p) and not a.layer:
            sel.append((v.id.value, f"孔 {p}"))
    else:
        t = btypes.Track() if it.Is(btypes.Track.DESCRIPTOR) else btypes.Arc()
        it.Unpack(t)
        if t.net.name != a.net:
            continue
        s, e = cv.to_twin(t.start), cv.to_twin(t.end)
        L = ra.layer_name(t.layer)
        if a.layer and L != a.layer:
            continue
        if inb(s) and inb(e):
            sel.append((t.id.value, f"线 {L} {s}->{e} 宽 {t.width.value_nm / 1e6}"))
if a.ids:
    want = set(a.ids.split(","))
    sel = [x for x in sel if x[0] in want or x[0][:8] in want]
for i, d in sel:
    print(i[:8], d)
print("共", len(sel))
if a.cmd == "delete" and sel:
    full = {x[0] for x in sel}
    r = k.call(ec.DeleteItems(header=bt.ItemHeader(document=doc),
                              item_ids=[bt.KIID(value=i) for i in full]), ec.DeleteItemsResponse)
    print("删除", len(r.deleted_items))
