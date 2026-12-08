"""找空位：某个网的孔能放哪里、某层能走多宽的线。KiCad 自带 python，板子须 10.0 格式。
  freespace.py board.kicad_pcb x0,x1,y0,y1 --net VBUS [--ignore NET ...] [--via 0.4] [--clr 0.127] [--res 0.02]
               [--near x,y ...] [--track In3.Cu:0.1524] [-o out.png]
做法：每层把“别的网”的铜按（孔半径+间距）外扩后画成位图，所有层取并集，剩下的白点就是能放孔的位置。
PWR1 的 GND 铺铜会重新铺，不算障碍。--track 另外给出这一层走这么宽的线时的可走区域。
--near 列出离这些点最近的可放孔位置。
"""
import argparse, math, sys, time
T0 = time.time()
tick = lambda m: print(f"[{time.time()-T0:6.1f}s] {m}", file=sys.stderr, flush=True)
import pcbnew

# 会重新铺的铜不算障碍：默认是 In1.Cu（默认主地平面）；设了 KW_REFILL（网名正则）就按网名判断，所有层都算
import os as _os, re as _re
_REFILL = _re.compile(_os.environ["KW_REFILL"]) if _os.environ.get("KW_REFILL") else None
def zone_is_obstacle(z, L):
    if _REFILL is not None:
        return not _REFILL.search(z.GetNetname())
    return L != pcbnew.In1_Cu
from PIL import Image, ImageDraw, ImageChops, ImageFont

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("box")
ap.add_argument("--net", required=True)
ap.add_argument("--ignore", nargs="*", default=[], help="当作不存在的网（准备重布的）")
ap.add_argument("--via", type=float, default=0.4)
ap.add_argument("--clr", type=float, default=0.127)
ap.add_argument("--res", type=float, default=0.02, help="mm/像素")
ap.add_argument("--near", nargs="*", default=[])
ap.add_argument("--track", action="append", default=[], help="层:线宽，如 In3.Cu:0.1524")
ap.add_argument("--edge", type=float, default=0.2, help="离板边")
ap.add_argument("--drill", type=float, default=0.3, help="新孔孔径（算孔边到孔边）")
ap.add_argument("--h2h", type=float, default=0.25, help="孔边到孔边")
ap.add_argument("--own", choices=["free", "pad-ok", "block"], default="free",
                help="同网的铜：free 不算障碍（旧做法）；block 同网焊盘和孔也避开（孔不打进焊盘、孔和孔留孔距）；"
                     "pad-ok 同网焊盘可以打（允许盘中孔），同网孔仍留孔距")
ap.add_argument("-o", "--out")
a = ap.parse_args()

x0, x1, y0, y1 = map(float, a.box.split(","))
b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
W, H = int((x1 - x0) / a.res) + 1, int((y1 - y0) / a.res) + 1
px = lambda X, Y: (((X - o.x) / 1e6 - x0) / a.res, (y1 + (Y - o.y) / 1e6) / a.res)
CU = list(b.GetEnabledLayers().CuStack())
ERR = pcbnew.ERROR_INSIDE

# 框外扩 1 mm 内的东西才看
bx = pcbnew.BOX2I(pcbnew.VECTOR2I(int(o.x + (x0 - 1) * 1e6), int(o.y - (y1 + 1) * 1e6)),
                  pcbnew.VECTOR2L(int((x1 - x0 + 2) * 1e6), int((y1 - y0 + 2) * 1e6)))


def shapes(L):
    """这一层所有铜：(网名, SHAPE_POLY_SET)"""
    out = []
    for t in b.GetTracks():
        if t.IsOnLayer(L) and t.GetBoundingBox().Intersects(bx):
            ps = pcbnew.SHAPE_POLY_SET(); t.TransformShapeToPolygon(ps, L, 0, 2000, ERR)
            out.append((t.GetNetname(), ps))
    for fp in b.GetFootprints():
        if not fp.GetBoundingBox().Intersects(bx):
            continue
        for p in fp.Pads():
            if p.IsOnLayer(L) and p.FlashLayer(L):
                out.append((p.GetNetname(), p.GetEffectivePolygon(L, ERR)))
    for z in b.Zones():
        if z.IsOnLayer(L) and not z.GetIsRuleArea() and zone_is_obstacle(z, L) and z.IsFilled():
            out.append((z.GetNetname(), z.GetFilledPolysList(L)))
    return out


def holes():
    """所有孔（孔对孔、孔对铜都要算）：(网名, 圆心, 半径 mm)"""
    hs = []
    for t in b.GetTracks():
        if t.Type() == pcbnew.PCB_VIA_T and t.GetBoundingBox().Intersects(bx):
            hs.append((t.GetNetname(), t.GetPosition(), t.GetDrillValue() / 2e6))
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.HasHole() and fp.GetBoundingBox().Intersects(bx):
                hs.append((p.GetNetname(), p.GetPosition(), min(p.GetDrillSize().x, p.GetDrillSize().y) / 2e6))
    return hs


def draw_mask(items, grow):
    im = Image.new("1", (W, H), 0); dr = ImageDraw.Draw(im)
    for net, ps in items:
        if (net == a.net and net) or net in a.ignore:
            continue
        g = pcbnew.SHAPE_POLY_SET(ps)
        g.Inflate(int(grow * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
        for i in range(g.OutlineCount()):
            ch = g.Outline(i)
            pts = [px(ch.CPoint(k).x, ch.CPoint(k).y) for k in range(ch.PointCount())]
            if len(pts) > 2:
                dr.polygon(pts, fill=1)
            for h in range(g.HoleCount(i)):
                hc = g.Hole(i, h)
                hp = [px(hc.CPoint(k).x, hc.CPoint(k).y) for k in range(hc.PointCount())]
                if len(hp) > 2:
                    dr.polygon(hp, fill=0)
    return im


r = a.via / 2
via_block = Image.new("1", (W, H), 0)
per_layer = {}
for L in CU:
    items = shapes(L)
    per_layer[L] = items
    m_ = draw_mask(items, r + a.clr)
    via_block = ImageChops.logical_or(via_block, m_)
# 同网的焊盘：不允许盘中孔时，孔不能落进焊盘（孔边离焊盘边留 0.05）
if a.own == "block":
    own_pads = []
    for L in CU:
        for fp in b.GetFootprints():
            if fp.GetBoundingBox().Intersects(bx):
                for p in fp.Pads():
                    if p.GetNetname() == a.net and p.IsOnLayer(L) and p.FlashLayer(L) and not p.HasHole():
                        own_pads.append(("", p.GetEffectivePolygon(L, ERR)))
    via_block = ImageChops.logical_or(via_block, draw_mask(own_pads, r + 0.05))
# 孔对孔：孔边距 h2h（板厂常用 0.25），按孔外扩；own 不是 free 时同网的孔也算
dr = ImageDraw.Draw(via_block)
HS = holes()
for net, c, hr in HS:
    if net in a.ignore or (net == a.net and net and a.own == "free"):
        continue
    R = (hr + a.drill / 2 + a.h2h) / a.res
    X, Y = px(c.x, c.y)
    dr.ellipse([X - R, Y - R, X + R, Y + R], fill=1)
# 板边
edge = Image.new("1", (W, H), 1); de = ImageDraw.Draw(edge)
outline = pcbnew.SHAPE_POLY_SET()
b.GetBoardPolygonOutlines(outline, True)
outline.Deflate(int((r + a.edge) * 1e6), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, 2000)
for i in range(outline.OutlineCount()):
    ch = outline.Outline(i)
    de.polygon([px(ch.CPoint(k).x, ch.CPoint(k).y) for k in range(ch.PointCount())], fill=0)
    for h in range(outline.HoleCount(i)):
        hc = outline.Hole(i, h)
        de.polygon([px(hc.CPoint(k).x, hc.CPoint(k).y) for k in range(hc.PointCount())], fill=1)
via_block = ImageChops.logical_or(via_block, edge)

free = [(i % W, i // W) for i, v in enumerate(via_block.get_flattened_data() if hasattr(via_block, 'get_flattened_data') else via_block.getdata()) if not v]
to_mm = lambda u, v: (round(x0 + u * a.res, 3), round(y1 - v * a.res, 3))
print(f"{a.net}：框 {x0}..{x1} × {y0}..{y1}，孔 {a.via} 间距 {a.clr}，能放孔的点 {len(free)} 个（{a.res} mm 网格）")
for s in a.near:
    tx, ty = map(float, s.split(","))
    best = sorted(free, key=lambda q: math.hypot(to_mm(*q)[0] - tx, to_mm(*q)[1] - ty))
    picks = []
    for q in best:
        m = to_mm(*q)
        if all(math.hypot(m[0] - p[0], m[1] - p[1]) > 0.15 for p in picks):
            picks.append(m)
        if len(picks) == 5:
            break
    print(f"  离 ({tx},{ty}) 最近：", "  ".join(f"{p} 距 {math.hypot(p[0]-tx, p[1]-ty):.2f}" for p in picks))

if a.out:
    f = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 13)
    UP = max(1, int(round(40 * a.res)))  # 放大到约 40 像素/mm

    def panel(mask, free_rgb, block_rgb, title):
        im = Image.new("RGB", (W, H), free_rgb)
        im.paste(block_rgb, mask=mask)
        im = im.resize((W * UP, H * UP), Image.NEAREST)
        d = ImageDraw.Draw(im)
        k = UP / a.res
        g = 0.5 if (x1 - x0) < 15 else 1
        v = math.ceil(x0 / g) * g
        while v <= x1:
            u = (v - x0) * k; d.line([(u, 0), (u, H * UP)], fill=(150, 150, 150)); d.text((u + 2, 16), f"{v:g}", fill=(0, 0, 0), font=f); v += g
        v = math.ceil(y0 / g) * g
        while v <= y1:
            w_ = (y1 - v) * k; d.line([(0, w_), (W * UP, w_)], fill=(150, 150, 150)); d.text((2, w_ + 2), f"{v:g}", fill=(0, 0, 0), font=f); v += g
        for fp in b.GetFootprints():
            X, Y = px(fp.GetPosition().x, fp.GetPosition().y)
            if 0 <= X < W and 0 <= Y < H:
                d.text((X * UP, Y * UP), fp.GetReference(), fill=(0, 0, 200), font=f, anchor="mm")
        for s_ in a.near:
            tx, ty = map(float, s_.split(","))
            X, Y = (tx - x0) * k, (y1 - ty) * k
            d.line([(X - 6, Y - 6), (X + 6, Y + 6)], fill=(0, 0, 0), width=2); d.line([(X - 6, Y + 6), (X + 6, Y - 6)], fill=(0, 0, 0), width=2)
        d.rectangle([0, 0, W * UP, 15], fill=(255, 255, 255)); d.text((4, 0), title, fill=(0, 0, 0), font=f)
        return im

    panels = [panel(via_block, (255, 255, 255), (235, 120, 120), f"{a.net} 孔 {a.via}：白=能放")]
    for spec in a.track:
        ln, w = spec.split(":")
        L = b.GetLayerID(ln)
        m = draw_mask(per_layer.get(L, None) or shapes(L), float(w) / 2 + a.clr)
        panels.append(panel(m, (150, 215, 150), (200, 200, 200), f"{ln}（{b.GetLayerName(L)}）线宽 {w}：绿=能走"))
    cols = min(len(panels), 2)
    rows = (len(panels) + cols - 1) // cols
    pw, ph = panels[0].size
    out = Image.new("RGB", (cols * pw + (cols - 1) * 8, rows * ph + (rows - 1) * 8), (60, 60, 60))
    for n, im in enumerate(panels):
        out.paste(im, ((n % cols) * (pw + 8), (n // cols) * (ph + 8)))
    out.save(a.out)
    print("图", a.out, out.size)
