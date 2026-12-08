"""挪器件（API MoveFootprints）。默认只试，--commit 才落到板子上。孪生坐标 mm，y 向上。
  place.py U10:0,-1 R59:0,-1 ...         相对挪 dx,dy
  place.py U10@28.448,-6.0               挪到绝对位置
  place.py U10:0,-1/90                   挪完再转 90°（逆时针，从顶面看）；U10@x,y/=180 设成绝对 180°
  选项：--commit 落线  --allow 有新冲突也落  --all 连挪之前就有的冲突也列出来
输出：每个器件的新位置、冲突（新出现的在前）、挪开后脱开的线和孔。
"""
import argparse, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_commands_pb2 as bc
from common.types import base_types_pb2 as bt

ap = argparse.ArgumentParser()
ap.add_argument("moves", nargs="+")
ap.add_argument("--commit", action="store_true"); ap.add_argument("--allow", action="store_true")
ap.add_argument("--all", action="store_true")
a = ap.parse_args()

k = ra.KiCad(ra.DEFAULT_SOCKET)
doc = k.board()
cv = ra.Coords(k.call(bc.GetBoardOrigin(board=doc, type=bc.BOT_DRILL), bt.Vector2))
req = bc.MoveFootprints(board=doc, dry_run=not a.commit, allow_collisions=a.allow)
for s in a.moves:
    m = re.fullmatch(r"([^:@/]+)(?:([:@])(-?[\d.]+),(-?[\d.]+))?(?:/(=?)(-?[\d.]+))?", s)
    if not m:
        sys.exit(f"看不懂 {s}")
    ref, kind, x, y, absrot, rot = m.groups()
    mv = req.moves.add(reference=ref)
    if kind == ":":
        mv.delta.x_nm = int(round(float(x) * 1e6)); mv.delta.y_nm = int(round(-float(y) * 1e6))
    elif kind == "@":
        cv.to_ki((float(x), float(y)), mv.position)
    if rot is not None:
        (mv.orientation if absrot else mv.rotation).value_degrees = float(rot)
if a.commit:
    import flowui
    flowui.report("place", "挪 " + " ".join(a.moves)[:120])
r = k.call(req, bc.MoveFootprintsResponse)
ST = {bc.FMS_OK: "OK", bc.FMS_COLLISIONS: "有新冲突", bc.FMS_FAILED: "失败"}
print(("已落到板子上" if r.applied else "只试，板子没变") + f"（{len(r.results)} 个器件）")
for x in r.results:
    p = cv.to_twin(x.position)
    new = [c for c in x.collisions if not c.already_there]
    old = [c for c in x.collisions if c.already_there]
    print(f"  {x.reference:6s} {ST.get(x.status, x.status):6s} 到 ({p[0]:.3f}, {p[1]:.3f}) {x.orientation.value_degrees:.1f}°"
          f"  新冲突 {len(new)}  原有 {len(old)}  脱开 {len(x.detached_items)}  {x.failure_reason}")
    for c in new + (old if a.all else []):
        q = cv.to_twin(c.position)
        who = f"{c.footprint}.{c.pad}" if c.item_kind == "pad" else (c.footprint or c.item.value[:8])
        mine = f"{x.reference}.{c.pad}" if c.pad else x.reference
        tag = "原有" if c.already_there else "新"
        if c.item_kind == "courtyard":
            print(f"      [{tag}] 外框和 {c.footprint} 重叠 @({q[0]:.3f}, {q[1]:.3f}) {ra.layer_name(c.layer)}")
        else:
            print(f"      [{tag}] {mine} ↔ {c.item_kind} {who} {c.item_net} {ra.layer_name(c.layer)} "
                  f"@({q[0]:.3f}, {q[1]:.3f}) {c.actual.value_nm / 1e6:.3f}<{c.required.value_nm / 1e6:.3f}")
    if x.detached_items:
        print("      脱开:", ",".join(i.value[:8] for i in x.detached_items))
