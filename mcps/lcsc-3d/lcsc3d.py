"""立创 3D 模型工具：查封装、下载 STEP、对齐到自己的封装坐标。server.py 把这些函数包成 MCP 工具，也可直接 import。

接口来源：seishinkouki/lceda_step_downloader（STEP 下载）、lceda.cn 产品接口（封装焊盘和模型摆放）。
坐标统一用 mm、y 向上、以封装原点为原点。
"""
import json
import math
import re
import urllib.request
from pathlib import Path

# 只给 "Mozilla/5.0" 会被立创防火墙拦（lceda.cn 回 418，easyeda.com 回 403），要带全浏览器请求头
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Referer": "https://pro.lceda.cn/editor",
    "Origin": "https://pro.lceda.cn",
}
STEP_URLS = ("https://modules.lceda.cn/qAxj6KHrDKw4blvCG8QJPs7Y/{}", "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/{}")
PRODUCT_URLS = ("https://lceda.cn/api/products/{}/components?version=6.5.22", "https://easyeda.com/api/products/{}/components?version=6.5.22")
UNIT = 0.254  # 立创标准版坐标单位 10 mil


def _get(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=timeout) as r:
        return r.read()


def lookup(lcsc_id):
    """按 C 号查立创封装：焊盘（编号、坐标、尺寸）和 3D 模型摆放（uuid、旋转）。"""
    err = None
    for u in PRODUCT_URLS:
        try:
            r = json.loads(_get(u.format(lcsc_id)))["result"]
            break
        except Exception as e:
            err = e
    else:
        raise RuntimeError(f"{lcsc_id}: 产品接口不可用: {err}")
    pkg = r["packageDetail"]
    ds = pkg["dataStr"]
    hx, hy = float(ds["head"]["x"]), float(ds["head"]["y"])
    pads, model = [], None
    for sh in ds["shape"]:
        f = sh.split("~")
        if f[0] == "PAD":
            pads.append({"number": f[8], "x": round((float(f[2]) - hx) * UNIT, 4), "y": round(-(float(f[3]) - hy) * UNIT, 4),
                         "w": round(float(f[4]) * UNIT, 3), "h": round(float(f[5]) * UNIT, 3)})
        elif f[0] == "SVGNODE":
            a = json.loads(f[1])["attrs"]
            model = {"uuid": a.get("uuid"), "title": a.get("title"), "rotation": a.get("c_rotation", "0,0,0")}
    pads.sort(key=lambda p: (len(p["number"]), p["number"]))
    return {"lcsc_id": lcsc_id, "mpn": r.get("title"), "footprint": pkg.get("title"), "pads": pads, "model": model}


def download(uuid, out_path):
    """按模型 uuid 下载 STEP，校验文件头后写入 out_path。"""
    err = None
    for u in STEP_URLS:
        try:
            b = _get(u.format(uuid), timeout=120)
            if b.startswith(b"ISO-10303"):
                p = Path(out_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b)
                return {"path": str(p), "bytes": len(b), "uuid": uuid}
            err = "不是 STEP: " + b[:60].decode("latin-1")
        except Exception as e:
            err = e
    raise RuntimeError(f"{uuid}: 下载失败: {err}")


def _bbox(shape, optimal=False):
    from OCP.Bnd import Bnd_Box
    from OCP.BRepBndLib import BRepBndLib
    b = Bnd_Box()
    if optimal:
        BRepBndLib.AddOptimal_s(shape, b, False, False)
    else:
        BRepBndLib.Add_s(shape, b, False)
    a, c = b.CornerMin(), b.CornerMax()
    return a.X(), a.Y(), a.Z(), c.X(), c.Y(), c.Z()


def inspect(path, slice_z=0.05):
    """STEP 的包围盒，以及离底面 slice_z mm 处切出的落脚块（中心、尺寸）。"""
    from OCP.STEPControl import STEPControl_Reader
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.gp import gp_Pnt
    rd = STEPControl_Reader()
    if int(rd.ReadFile(str(path))) != 1:
        raise RuntimeError(f"读不了 STEP: {path}")
    rd.TransferRoots()
    shape = rd.OneShape()
    x1, y1, z1, x2, y2, z2 = _bbox(shape)
    slab = BRepPrimAPI_MakeBox(gp_Pnt(x1 - 1, y1 - 1, z1 - 0.01), gp_Pnt(x2 + 1, y2 + 1, z1 + slice_z)).Shape()
    boxes = []
    ex = TopExp_Explorer(shape, TopAbs_SOLID)
    while ex.More():
        cm = BRepAlgoAPI_Common(ex.Current(), slab).Shape()
        e2 = TopExp_Explorer(cm, TopAbs_SOLID)
        while e2.More():
            a, b, _, c, d, _ = _bbox(e2.Current())
            boxes.append([a, b, c, d])
            e2.Next()
        ex.Next()
    merged = True
    while merged:
        merged = False
        for i in range(len(boxes)):
            for j in range(i + 1, len(boxes)):
                a, b = boxes[i], boxes[j]
                if a[0] <= b[2] + 0.01 and b[0] <= a[2] + 0.01 and a[1] <= b[3] + 0.01 and b[1] <= a[3] + 0.01:
                    boxes[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
                    del boxes[j]
                    merged = True
                    break
            if merged:
                break
    feet = [{"x": round((r[0] + r[2]) / 2, 3), "y": round((r[1] + r[3]) / 2, 3), "w": round(r[2] - r[0], 3), "h": round(r[3] - r[1], 3)} for r in boxes]
    return {"bbox": {"x": [round(x1, 3), round(x2, 3)], "y": [round(y1, 3), round(y2, 3)], "z": [round(z1, 3), round(z2, 3)]}, "feet": feet}


def align(src, out, rz=0.0, dx=0.0, dy=0.0, dz="bottom"):
    """绕 Z 转 rz 度再平移（mm），保留颜色。dz="bottom" 表示把底面抬到 z=0。"""
    from OCP.STEPCAFControl import STEPCAFControl_Reader, STEPCAFControl_Writer
    from OCP.STEPControl import STEPControl_AsIs
    from OCP.TDocStd import TDocStd_Document
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.XCAFDoc import XCAFDoc_DocumentTool
    from OCP.collections import Sequence_TDF_Label as Labels
    from OCP.TopLoc import TopLoc_Location
    from OCP.gp import gp_Trsf, gp_Ax1, gp_Pnt, gp_Dir, gp_Vec
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.TopoDS import TopoDS_Compound
    from OCP.BRep import BRep_Builder

    def read(path):
        doc = TDocStd_Document(TCollection_ExtendedString("XmlXCAF"))
        rd = STEPCAFControl_Reader()
        rd.SetColorMode(True)
        rd.SetNameMode(True)
        if rd.ReadFile(str(path)) != IFSelect_RetDone or not rd.Transfer(doc):
            raise RuntimeError(f"读不了 STEP: {path}")
        return doc

    def compound(tool, labels):
        bb = BRep_Builder()
        c = TopoDS_Compound()
        bb.MakeCompound(c)
        for lb in labels:
            bb.Add(c, tool.GetShape_s(lb))
        return c

    doc = read(src)
    st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    free = Labels()
    st.GetFreeShapes(free)
    labels = [free.Value(i + 1) for i in range(free.Length())]
    rot = gp_Trsf()
    rot.SetRotation(gp_Ax1(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), math.radians(float(rz)))
    z = -_bbox(compound(st, labels).Moved(TopLoc_Location(rot)), True)[2] if dz == "bottom" else float(dz)
    tr = gp_Trsf()
    tr.SetTranslation(gp_Vec(float(dx), float(dy), z))
    assy = st.NewShape()
    for lb in labels:
        st.AddComponent(assy, lb, TopLoc_Location(tr.Multiplied(rot)))
    st.UpdateAssemblies()
    wr = STEPCAFControl_Writer()
    wr.SetColorMode(True)
    wr.SetNameMode(True)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    if not wr.Transfer(assy, STEPControl_AsIs) or wr.Write(str(out)) != IFSelect_RetDone:
        raise RuntimeError(f"写不了 STEP: {out}")
    d2 = read(out)
    s2 = XCAFDoc_DocumentTool.ShapeTool_s(d2.Main())
    f2 = Labels()
    s2.GetFreeShapes(f2)
    cl = Labels()
    XCAFDoc_DocumentTool.ColorTool_s(d2.Main()).GetColors(cl)
    x1, y1, z1, x2, y2, z2 = _bbox(compound(s2, [f2.Value(i + 1) for i in range(f2.Length())]), True)
    return {"path": str(out), "colours": cl.Length(), "dz": round(z, 4),
            "bbox": {"x": [round(x1, 3), round(x2, 3)], "y": [round(y1, 3), round(y2, 3)], "z": [round(z1, 3), round(z2, 3)]}}


_ROT = {0: lambda x, y: (x, y), 90: lambda x, y: (-y, x), 180: lambda x, y: (-x, -y), 270: lambda x, y: (y, -x)}


def footprint_rotation(lcsc_pads, target_pads):
    """按焊盘编号求立创封装转到目标封装的角度，返回 (角度, 均方根误差 mm)。只比中心差，不要求原点相同。"""
    t = {str(p["number"]): (float(p["x"]), float(p["y"])) for p in target_pads}
    pts = [(float(p["x"]), float(p["y"]), t[p["number"]]) for p in lcsc_pads if p["number"] in t]
    if len(pts) < 2:
        raise ValueError("目标封装和立创封装几乎没有相同的焊盘编号")
    best = None
    for ang, f in _ROT.items():
        rot = [f(x, y) for x, y, _ in pts]
        ox = sum(b[0] - a[0] for a, (_, _, b) in zip(rot, pts)) / len(pts)
        oy = sum(b[1] - a[1] for a, (_, _, b) in zip(rot, pts)) / len(pts)
        e = math.sqrt(sum((a[0] + ox - b[0]) ** 2 + (a[1] + oy - b[1]) ** 2 for a, (_, _, b) in zip(rot, pts)) / len(pts))
        if best is None or e < best[1]:
            best = (ang, e)
    return best


def fit(lcsc_id, out_path, target_pads, slice_z=0.05, max_rms_mm=0.35):
    """下载立创模型并对齐到自己的封装：按焊盘编号定方向（保证 1 脚朝向），按焊盘中心定 XY，底面抬到 z=0。

    target_pads: [{"number","x","y"}...]，自己封装的焊盘（mm）。
    返回方向、偏移和复核：每个落脚块到最近焊盘的距离。residual_mm 大或 warnings 非空时不要直接用。
    """
    info = lookup(lcsc_id)
    if not info["model"] or not info["model"]["uuid"]:
        raise RuntimeError(f"{lcsc_id}: 立创库没有 3D 模型")
    out = Path(out_path)
    raw = out.with_name(out.stem + "_raw.step")
    download(info["model"]["uuid"], raw)
    rx, ry, rz0 = (float(v) for v in info["model"]["rotation"].split(","))
    warnings = []
    if rx or ry:
        warnings.append(f"立创模型还绕 X/Y 转了 {rx}/{ry} 度，这里只处理 Z，需要人工核对")
    ang, rms = footprint_rotation(info["pads"], target_pads)
    if rms > max_rms_mm:
        warnings.append(f"立创封装和目标封装焊盘差异大（RMS {rms:.3f} mm），方向判断可能不可靠")
    rz = (rz0 + ang) % 360
    tx = [float(p["x"]) for p in target_pads]
    ty = [float(p["y"]) for p in target_pads]
    cx, cy = (min(tx) + max(tx)) / 2, (min(ty) + max(ty)) / 2
    first = out.with_name(out.stem + "_tmp.step")
    box = align(raw, first, rz, 0, 0, "bottom")["bbox"]
    dx, dy = cx - sum(box["x"]) / 2, cy - sum(box["y"]) / 2
    res = align(raw, out, rz, dx, dy, "bottom")
    first.unlink(missing_ok=True)
    check = inspect(out, slice_z)
    # 比最大焊盘还大一倍的切片是本体贴底（TSSOP、SOT 常见），不是引脚，不参与残差
    big = 2 * max(max(p["w"], p["h"]) for p in info["pads"])
    legs = [f for f in check["feet"] if max(f["w"], f["h"]) <= big]
    dist = [min(math.hypot(f["x"] - float(p["x"]), f["y"] - float(p["y"])) for p in target_pads) for f in legs]
    if len(legs) < 2:
        warnings.append("底面没有切出分开的落脚块（常见于无引脚封装本体贴底），脚位靠方向和中心保证，需要看图核对")
    return {"lcsc_id": lcsc_id, "mpn": info["mpn"], "lcsc_footprint": info["footprint"], "model_title": info["model"]["title"],
            "raw_path": str(raw), "path": str(out), "lcsc_rotation_z": rz0, "footprint_rotation": ang, "pad_rms_mm": round(rms, 3),
            "applied_rz": rz, "dx": round(dx, 4), "dy": round(dy, 4), "dz": res["dz"], "bbox": res["bbox"], "colours": res["colours"],
            "foot_count": len(legs), "body_contacts": len(check["feet"]) - len(legs), "pad_count": len(target_pads),
            "residual_mm": round(max(dist), 3) if dist else None, "warnings": warnings}
