"""平面层：铺铜填充占板面一半以上的铜层。KiCad 自带 python，板子须 10.0 格式。
  planes.py board.kicad_pcb out.json
"""
import collections
import json
import sys

import pcbnew

b = pcbnew.LoadBoard(sys.argv[1])
outline = pcbnew.SHAPE_POLY_SET()
b.GetBoardPolygonOutlines(outline, True)
area = collections.Counter()
for z in b.Zones():
    if not z.GetIsRuleArea() and z.IsFilled():
        for L in z.GetLayerSet().CuStack():
            area[pcbnew.BOARD.GetStandardLayerName(L)] += z.GetFilledPolysList(L).Area()
json.dump(sorted(L for L, v in area.items() if v > 0.5 * outline.Area()), open(sys.argv[2], "w"))
