"""KiCad 板子出图（给 agent 看）。用 KiCad 自带 Python 运行：
  "C:/Program Files/KiCad/10.0/bin/python.exe" view.py board.kicad_pcb -o out.png [选项]

坐标：AD/孪生同一套，原点 = 板子辅助原点（AD 原点），mm，y 向上。
选项：
  --layers F.Cu,In2.Cu   要画的铜层（按给的顺序从下往上叠），默认全部铜层
  --box x0,x1,y0,y1      只画这个框（mm）
  --nets REGEX           高亮匹配的网，其余变淡
  --drc drc.json         kicad-cli pcb drc 的 json：画飞线（未连接）和错误点
  --refs                 标位号
  --mirror               从底面看（左右镜像）
  --ppmm 40              每 mm 像素数；默认按 3000 px 宽自动
  --grid 1               网格间距 mm，默认自动
  --overlay out.json     叠加 route_api.py 的试布结果
"""
import argparse, json, math, os, re, sys
import pcbnew
from PIL import Image, ImageDraw, ImageFont

COL = {  # KiCad 默认配色附近，略调深
    "F.Cu": (200, 52, 52), "In1.Cu": (127, 200, 127), "In2.Cu": (206, 125, 44),
    "In3.Cu": (79, 203, 203), "In4.Cu": (219, 98, 139), "B.Cu": (77, 127, 196),
}
NAME_ALIAS = {"F.Cu": "TOP", "In1.Cu": "PWR1", "In2.Cu": "L3", "In3.Cu": "L4", "In4.Cu": "PWR2", "B.Cu": "BOT"}
ERR = pcbnew.ERROR_INSIDE
MAXERR = 2000  # nm


def poly_points(chain):
    return [(chain.CPoint(i).x, chain.CPoint(i).y) for i in range(chain.PointCount())]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("board"); ap.add_argument("-o", "--out", required=True)
    ap.add_argument("--layers"); ap.add_argument("--box"); ap.add_argument("--nets")
    ap.add_argument("--drc"); ap.add_argument("--refs", action="store_true")
    ap.add_argument("--mirror", action="store_true")
    ap.add_argument("--ppmm", type=float); ap.add_argument("--grid", type=float)
    ap.add_argument("--width", type=int, default=3000)
    ap.add_argument("--overlay", help="route_api.py 输出的 JSON：把试布的线叠上去（绿=干净，橙=有冲突，红叉=冲突点）")
    a = ap.parse_args()

    b = pcbnew.LoadBoard(a.board)
    if os.environ.get("KW_DIR"):  # 别的工程：图例用板子自己的层名
        NAME_ALIAS.update({pcbnew.LayerName(l): b.GetLayerName(l) for l in b.GetEnabledLayers().CuStack()})
    org = b.GetDesignSettings().GetAuxOrigin()
    ox, oy = org.x, org.y
    tw = lambda X, Y: ((X - ox) / 1e6, -(Y - oy) / 1e6)  # KiCad nm → 孪生 mm

    if a.layers:
        layer_names = a.layers.split(",")
    else:  # 底层先画，顶层最后
        layer_names = [n for n in reversed([pcbnew.LayerName(l) for l in b.GetEnabledLayers().CuStack()]) if n != "In1.Cu"]  # PWR1 是整块 GND 平面，总览里不画
    lid = {n: b.GetLayerID(n) for n in layer_names}

    bb = b.GetBoardEdgesBoundingBox()
    if a.box:
        x0, x1, y0, y1 = map(float, a.box.split(","))
    else:
        x0, y1 = tw(bb.GetX(), bb.GetY()); x1, y0 = tw(bb.GetRight(), bb.GetBottom())
        x0 -= 0.5; x1 += 0.5; y0 -= 0.5; y1 += 0.5
    ppmm = a.ppmm or a.width / (x1 - x0)
    W, H = int((x1 - x0) * ppmm), int((y1 - y0) * ppmm)
    margin_l, margin_t = 70, 40
    IW, IH = W + margin_l + 10, H + margin_t + 30

    def px(X, Y):  # KiCad nm → 像素
        x, y = tw(X, Y)
        u = (x - x0) * ppmm
        if a.mirror:
            u = W - u
        return (margin_l + u, margin_t + (y1 - y) * ppmm)

    hl = re.compile(a.nets) if a.nets else None
    def alpha_for(net):
        if not hl:
            return 200
        return 255 if hl.search(net or "") else 35

    base = Image.new("RGBA", (IW, IH), (255, 255, 255, 255))
    fnt = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", max(11, int(ppmm * 0.35)) if ppmm > 30 else 12)
    fnt_s = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 12)

    # 板框
    edge = Image.new("RGBA", (IW, IH), (0, 0, 0, 0)); de = ImageDraw.Draw(edge)
    for d in b.GetDrawings():
        if d.GetLayer() == pcbnew.Edge_Cuts:
            ps = pcbnew.SHAPE_POLY_SET(); d.TransformShapeToPolygon(ps, pcbnew.Edge_Cuts, 0, MAXERR, ERR)
            for i in range(ps.OutlineCount()):
                de.polygon([px(*p) for p in poly_points(ps.Outline(i))], fill=(60, 60, 60, 255))
    base = Image.alpha_composite(base, edge.point(lambda v: v // 12))  # 板子范围淡灰底

    holes = []
    for name in layer_names:
        L = lid[name]; c = COL.get(name, (120, 120, 120))
        im = Image.new("RGBA", (IW, IH), (0, 0, 0, 0)); dr = ImageDraw.Draw(im)
        def fill(ps, net):
            al = alpha_for(net)
            for i in range(ps.OutlineCount()):
                pts = [px(*p) for p in poly_points(ps.Outline(i))]
                if len(pts) > 2:
                    dr.polygon(pts, fill=c + (al,))
                for h in range(ps.HoleCount(i)):
                    hp = [px(*p) for p in poly_points(ps.Hole(i, h))]
                    if len(hp) > 2:
                        dr.polygon(hp, fill=(0, 0, 0, 0))
        for z in b.Zones():
            if z.IsOnLayer(L) and not z.GetIsRuleArea() and z.IsFilled():
                fill(z.GetFilledPolysList(L), z.GetNetname())
        for t in b.GetTracks():
            if t.IsOnLayer(L):
                ps = pcbnew.SHAPE_POLY_SET(); t.TransformShapeToPolygon(ps, L, 0, MAXERR, ERR)
                fill(ps, t.GetNetname())
                if t.Type() == pcbnew.PCB_VIA_T and name == layer_names[-1]:
                    holes.append((t.GetPosition(), t.GetDrillValue()))
        for fp in b.GetFootprints():
            for p in fp.Pads():
                if p.IsOnLayer(L) and p.FlashLayer(L):
                    fill(p.GetEffectivePolygon(L, ERR), p.GetNetname())
                if name == layer_names[-1] and p.HasHole():
                    holes.append((p.GetPosition(), min(p.GetDrillSize().x, p.GetDrillSize().y)))
        base = Image.alpha_composite(base, im)
    dr = ImageDraw.Draw(base)
    for pos, dia in holes:
        X, Y = px(pos.x, pos.y); r = dia / 2e6 * ppmm
        if r >= 0.6:
            dr.ellipse([X - r, Y - r, X + r, Y + r], fill=(255, 255, 255, 255))

    # 飞线和 DRC 错误
    if a.drc:
        d = json.load(open(a.drc, encoding="utf-8"))
        to_nm = lambda p: (p["x"] * 1e6, p["y"] * 1e6)
        for u in d.get("unconnected_items", []):
            it = u["items"]
            if len(it) >= 2:
                net = re.search(r"\[(.*?)\]", it[0].get("description", ""))
                if hl and not (net and hl.search(net.group(1))):
                    continue
                dr.line([px(*to_nm(it[0]["pos"])), px(*to_nm(it[1]["pos"]))], fill=(230, 0, 230, 255), width=2)
        for v in d.get("violations", []):
            if v["type"] in ("clearance", "shorting_items", "tracks_crossing"):
                X, Y = px(*to_nm(v["items"][0]["pos"]))
                dr.ellipse([X - 6, Y - 6, X + 6, Y + 6], outline=(255, 0, 0, 255), width=2)
            elif v["type"].startswith("rule_"):  # rulecheck.py 的结果：橙色方框 + 类型名
                if hl and not hl.search(v["items"][0].get("description", "")):
                    continue
                X, Y = px(*to_nm(v["items"][0]["pos"]))
                dr.rectangle([X - 6, Y - 6, X + 6, Y + 6], outline=(255, 120, 0, 255), width=2)
                dr.text((X + 8, Y - 8), v["type"][5:], fill=(200, 80, 0, 255), font=fnt)

    if a.refs:
        for fp in b.GetFootprints():
            X, Y = px(fp.GetPosition().x, fp.GetPosition().y)
            if margin_l <= X <= margin_l + W and margin_t <= Y <= margin_t + H:
                dr.text((X, Y), fp.GetReference(), fill=(0, 0, 0, 255), font=fnt, anchor="mm",
                        stroke_width=2, stroke_fill=(255, 255, 255, 255))

    # 试布结果（route_api.py / try_routes.py 的输出）：线段画成黑边亮色，冲突点画红叉
    if a.overlay:
        tnm = lambda xy: (ox + xy[0] * 1e6, oy - xy[1] * 1e6)
        ov = json.load(open(a.overlay, encoding="utf-8"))
        routes = ov if isinstance(ov, list) else [x["route"] for x in ov.get("ok", [])[:1]]
        for r in routes:
            ok = r.get("status") == "OK"
            col = (0, 170, 0, 255) if ok else (255, 140, 0, 255)
            for L, p0, p1, w in r.get("segments", []):
                lw = max(3, int(w * ppmm))
                dr.line([px(*tnm(p0)), px(*tnm(p1))], fill=(0, 0, 0, 255), width=lw + 4)
                dr.line([px(*tnm(p0)), px(*tnm(p1))], fill=col, width=lw)
            for pos, *_ in r.get("vias", []):
                X, Y = px(*tnm(pos)); rr = 0.2 * ppmm
                dr.ellipse([X - rr, Y - rr, X + rr, Y + rr], outline=(0, 0, 0, 255), fill=col, width=2)
            for v in r.get("violations", []):
                X, Y = px(*tnm(v["at"])); s = 8
                dr.line([(X - s, Y - s), (X + s, Y + s)], fill=(255, 0, 0, 255), width=3)
                dr.line([(X - s, Y + s), (X + s, Y - s)], fill=(255, 0, 0, 255), width=3)

    # 坐标网格（孪生 mm）
    span = x1 - x0
    g = a.grid or next(s for s in (0.5, 1, 2, 5, 10, 20) if span / s <= 25)
    gx = math.ceil(x0 / g) * g
    while gx <= x1 + 1e-9:
        u = (gx - x0) * ppmm; u = W - u if a.mirror else u
        dr.line([(margin_l + u, margin_t), (margin_l + u, margin_t + H)], fill=(0, 0, 0, 40), width=1)
        dr.text((margin_l + u, margin_t - 4), f"{gx:g}", fill=(0, 0, 0, 255), font=fnt_s, anchor="mb")
        gx += g
    gy = math.ceil(y0 / g) * g
    while gy <= y1 + 1e-9:
        v = (y1 - gy) * ppmm
        dr.line([(margin_l, margin_t + v), (margin_l + W, margin_t + v)], fill=(0, 0, 0, 40), width=1)
        dr.text((margin_l - 6, margin_t + v), f"{gy:g}", fill=(0, 0, 0, 255), font=fnt_s, anchor="rm")
        gy += g
    leg = "  ".join(f"{NAME_ALIAS.get(n, n)}" for n in reversed(layer_names))
    title = f"层: {leg}" + (f"   高亮: {a.nets}" if a.nets else "") + ("   (底面视角)" if a.mirror else "") + f"   网格 {g:g} mm"
    dr.text((margin_l, IH - 6), title, fill=(0, 0, 0, 255), font=fnt_s, anchor="lb")
    x = margin_l + dr.textlength(title, font=fnt_s) + 20
    for n in reversed(layer_names):
        dr.rectangle([x, IH - 20, x + 14, IH - 8], fill=COL.get(n, (120, 120, 120)) + (255,))
        dr.text((x + 18, IH - 6), NAME_ALIAS.get(n, n), fill=(0, 0, 0, 255), font=fnt_s, anchor="lb")
        x += 70
    base.convert("RGB").save(a.out)
    print(a.out, base.size, f"box=({x0:.2f},{x1:.2f},{y0:.2f},{y1:.2f}) ppmm={ppmm:.1f}")


if __name__ == "__main__":
    main()
