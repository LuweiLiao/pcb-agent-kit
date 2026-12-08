"""试布：一根网枚举“出孔位置 × 内层 × 进孔位置”，全部 dry_run，按结果排序。
  venv/Scripts/python tools/try_routes.py U2.22 U19.6 [--mode walk] [--r 1.2] [--step 0.4]
只读，不改板子。坐标为孪生 mm（AD 原点、y 向上）。
"""
import argparse, itertools, json, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_commands_pb2 as bc
from common.types import base_types_pb2 as bt
from common.commands import editor_commands_pb2 as ec
from common.types import enums_pb2 as en


def pad_pos(k, doc, cv, ref, num):
    """用 dry_run 一根零长线拿不到坐标，这里直接查焊盘"""
    from board import board_types_pb2 as btypes
    req = ec.GetItems(header=bt.ItemHeader(document=doc), types=[en.KOT_PCB_FOOTPRINT])
    rsp = k.call(req, ec.GetItemsResponse)
    for any_item in rsp.items:
        fp = btypes.FootprintInstance()
        any_item.Unpack(fp)
        if fp.reference_field.text.text.text != ref:
            continue
        for it in fp.definition.items:
            if it.Is(btypes.Pad.DESCRIPTOR):
                p = btypes.Pad()
                it.Unpack(p)
                if p.number == num:
                    return cv.to_twin(p.position)
    raise SystemExit(f"找不到焊盘 {ref}.{num}")


def ring(c, r, step):
    out = []
    n = int(r / step)
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            d = (i * i + j * j) ** 0.5 * step
            if 0.3 <= d <= r:
                out.append((round(c[0] + i * step, 3), round(c[1] + j * step, 3), d))
    return sorted(out, key=lambda t: t[2])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("start"); ap.add_argument("end")
    ap.add_argument("--mode", default="walk")
    ap.add_argument("--layers", default="In2.Cu,In3.Cu,In4.Cu")
    ap.add_argument("--side", default="B.Cu", help="两端焊盘所在层")
    ap.add_argument("--r", type=float, default=1.2, help="孔离焊盘最远 mm")
    ap.add_argument("--step", type=float, default=0.4)
    ap.add_argument("--max", type=int, default=12, help="每端最多试几个孔位")
    ap.add_argument("--socket", default=ra.DEFAULT_SOCKET)
    ap.add_argument("-o", "--out")
    a = ap.parse_args()

    k = ra.KiCad(a.socket)
    doc = k.board()
    cv = ra.Coords(k.call(bc.GetBoardOrigin(board=doc, type=bc.BOT_DRILL), bt.Vector2))
    s = pad_pos(k, doc, cv, *a.start.split(".", 1))
    e = pad_pos(k, doc, cv, *a.end.split(".", 1))
    vs = ring(s, a.r, a.step)[: a.max]
    ve = ring(e, a.r, a.step)[: a.max]
    print(f"{a.start} {s}  {a.end} {e}  出孔 {len(vs)} × 层 {len(a.layers.split(','))} × 进孔 {len(ve)}")

    results = []
    t0 = time.time()
    n = 0
    for (v1, L, v2) in itertools.product(vs, a.layers.split(","), ve):
        plan = {"mode": a.mode, "routes": [{
            "start": a.start, "layer": a.side,
            "waypoints": [{"at": [v1[0], v1[1]], "via": L}, {"at": [v2[0], v2[1]], "via": a.side}],
            "end": a.end}]}
        rsp = k.call(ra.build_request(plan, doc, cv, True), bc.RouteTracksResponse)
        r = ra.report(plan, rsp, cv)[0]
        n += 1
        results.append({"via1": v1[:2], "layer": L, "via2": v2[:2], "status": r["status"],
                        "length": r["length_mm"], "violations": len(r.get("violations", [])),
                        "failure": r.get("failure", ""), "route": r})
    dt = time.time() - t0
    ok = [x for x in results if x["status"] == "OK"]
    ok.sort(key=lambda x: x["length"])
    print(f"试了 {n} 种，{dt:.1f} s（每种 {dt / n * 1000:.0f} ms），干净的 {len(ok)} 种")
    for x in ok[:8]:
        print(f"  出孔 {x['via1']} → {x['layer']} → 进孔 {x['via2']}  长 {x['length']} mm  "
              f"段数 {len(x['route']['segments'])}")
    if not ok:
        from collections import Counter
        print("  失败原因：", Counter(x["status"] for x in results).most_common())
        best = sorted(results, key=lambda x: (x["status"] != "VIOLATIONS", x["violations"]))[:3]
        for x in best:
            print("  ", x["via1"], x["layer"], x["via2"], x["status"], x["violations"], x["failure"][:90])
    if a.out:
        json.dump({"ok": ok, "all": results}, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
