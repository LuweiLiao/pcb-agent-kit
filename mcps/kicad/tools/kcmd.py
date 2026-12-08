"""API 小命令：
  kcmd.py save                 保存打开的板子
  kcmd.py refill               重新铺铜
  kcmd.py fragments [--delete] 列出（并删除）长度 < 5 µm 的线段
"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_types_pb2 as btypes
from common.commands import editor_commands_pb2 as ec
from common.commands import project_commands_pb2 as pc
from common.types import base_types_pb2 as bt
from common.types import enums_pb2 as en
from google.protobuf.empty_pb2 import Empty

k = ra.KiCad(ra.DEFAULT_SOCKET)
doc = k.board()
cmd = sys.argv[1]
if cmd == "save":
    k.call(pc.SaveDocument(document=doc), Empty)
    print("已保存", doc.board_filename)
elif cmd == "refill":
    from board import board_commands_pb2 as bc
    k.call(bc.RefillZones(board=doc), Empty)
    print("已重新铺铜")
elif cmd == "fragments":
    rsp = k.call(ec.GetItems(header=bt.ItemHeader(document=doc), types=[en.KOT_PCB_TRACE]), ec.GetItemsResponse)
    bad = []
    for it in rsp.items:
        t = btypes.Track()
        it.Unpack(t)
        dx = t.end.x_nm - t.start.x_nm
        dy = t.end.y_nm - t.start.y_nm
        if dx * dx + dy * dy < 5000 ** 2:
            bad.append(t)
            print("碎段", t.id.value, t.net.name, (dx, dy))
    if bad and "--delete" in sys.argv:
        r = k.call(ec.DeleteItems(header=bt.ItemHeader(document=doc), item_ids=[t.id for t in bad]),
                   ec.DeleteItemsResponse)
        print("删除", len(r.deleted_items))
    print("共", len(bad))
