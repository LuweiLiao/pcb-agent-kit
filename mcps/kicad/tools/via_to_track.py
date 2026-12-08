"""焊盘打孔接到另一层同网的线上：沿那一层同网线每隔 step 取一个孔位，逐个试布，挑干净且最短的。
  via_to_track.py U1.3 F.Cu [--r 2.5] [--step 0.1] [--width 0.381] [--mode mark] [--commit]
起点层取焊盘所在层（贴片）；孔打在目标层线上，所以目标层不用再走线。只试不落线，--commit 才落线。
"""
import argparse, json, math, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_commands_pb2 as bc
from board import board_types_pb2 as btypes
from common.commands import editor_commands_pb2 as ec
from common.types import base_types_pb2 as bt
from common.types import enums_pb2 as en


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pad"); ap.add_argument("layer", help="目标层，如 F.Cu / In4.Cu")
    ap.add_argument("--at", help="起点在焊盘上的位置 x,y（孪生 mm），默认焊盘坐标点")
    ap.add_argument("--side", default="B.Cu")
    ap.add_argument("--r", type=float, default=2.5)
    ap.add_argument("--step", type=float, default=0.1)
    ap.add_argument("--width", type=float)
    ap.add_argument("--mode", default="mark")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--commit", action="store_true")
    a = ap.parse_args()

    k = ra.KiCad(ra.DEFAULT_SOCKET)
    doc = k.board()
    cv = ra.Coords(k.call(bc.GetBoardOrigin(board=doc, type=bc.BOT_DRILL), bt.Vector2))
    ref, num = a.pad.split(".", 1)

    # 焊盘的网和位置
    fps = k.call(ec.GetItems(header=bt.ItemHeader(document=doc), types=[en.KOT_PCB_FOOTPRINT]), ec.GetItemsResponse)
    net = pos = None
    for it in fps.items:
        fp = btypes.FootprintInstance(); it.Unpack(fp)
        if fp.reference_field.text.text.text != ref:
            continue
        for x in fp.definition.items:
            if x.Is(btypes.Pad.DESCRIPTOR):
                p = btypes.Pad(); x.Unpack(p)
                if p.number == num:
                    net, pos = p.net.name, cv.to_twin(p.position)
    if net is None:
        sys.exit(f"找不到焊盘 {a.pad}")
    start_at = tuple(map(float, a.at.split(","))) if a.at else pos

    # 目标层同网的线
    trk = k.call(ec.GetItems(header=bt.ItemHeader(document=doc), types=[en.KOT_PCB_TRACE]), ec.GetItemsResponse)
    L = ra.layer_enum(a.layer)
    cands = set()
    for it in trk.items:
        t = btypes.Track(); it.Unpack(t)
        if t.net.name != net or t.layer != L:
            continue
        p0, p1 = cv.to_twin(t.start), cv.to_twin(t.end)
        n = max(1, int(math.dist(p0, p1) / a.step))
        for i in range(n + 1):
            q = (round(p0[0] + (p1[0] - p0[0]) * i / n, 4), round(p0[1] + (p1[1] - p0[1]) * i / n, 4))
            if 0.25 <= math.dist(q, start_at) <= a.r:
                cands.add(q)
    cands = sorted(cands, key=lambda q: math.dist(q, start_at))
    print(f"{a.pad} {net} 起点 {start_at}，{a.layer} 上同网线取到 {len(cands)} 个孔位")

    res = []
    for q in cands:
        r = {"start": {"pad": a.pad, "at": list(start_at)}, "layer": a.side,
             "waypoints": [{"at": list(q), "via": a.layer}], "end": {"at": list(q)}}
        if a.width:
            r["width"] = a.width
        plan = {"mode": a.mode, "routes": [r]}
        out = ra.report(plan, k.call(ra.build_request(plan, doc, cv, True), bc.RouteTracksResponse), cv)[0]
        res.append((q, out, plan))
    ok = sorted([x for x in res if x[1]["status"] == "OK"], key=lambda x: x[1]["length_mm"])
    print(f"干净 {len(ok)} / {len(res)}")
    for q, out, _ in ok[: a.top]:
        print(f"  孔 {q}  长 {out['length_mm']} mm  段 {len(out['segments'])}")
    if not ok:
        from collections import Counter
        c = Counter()
        for _, out, _ in res:
            for v in out.get("violations", []):
                c[(v["kind"], v["net"], v["footprint"], v["layer"])] += 1
            if out.get("failure"):
                c[("失败", out["failure"][:50], "", "")] += 1
        print("  挡路的：", c.most_common(6))
    if a.commit and ok:
        plan = ok[0][2]
        out = ra.report(plan, k.call(ra.build_request(plan, doc, cv, False), bc.RouteTracksResponse), cv)[0]
        print("落线", out["status"], "孔", ok[0][0], "新建", out["created"])


if __name__ == "__main__":
    main()
