"""阻抗计算：调 KiCad 的传输线模型（tools/transline_cli/transline.dll，源码 common/transline_calculations）。
  impedance.py check board.kicad_pcb intent.json out.json      按叠层算设计意图里各网的实际阻抗，对照目标
  impedance.py width stackup.json layer z0 [--diff s]          反算线宽（stackup.json 的格式见 stackup_of）
python 用 ctypes 调 DLL，所以 KiCad 自带 python 和 venv 都能用（都是 64 位）。

叠层取板子里的 stackup（KiCad 存在 .kicad_pcb 里）；介电常数、厚度没填的，用设计意图 stackup 节里的值，
再没有就用嘉立创常用值（PP 4.1、芯板 4.6）。外层算微带线（带阻焊），内层算带状线（两侧取最近的平面层）。
"""
import ctypes
import json
import os
import sys

DLL = ctypes.CDLL(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tools", "transline_cli", "transline.dll"))
DLL.transline_calc.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_char_p), ctypes.c_char_p, ctypes.c_int]


def calc(*args):
    a = [b"x"] + [str(x).encode() for x in args]
    arr = (ctypes.c_char_p * len(a))(*a)
    buf = ctypes.create_string_buffer(512)
    DLL.transline_calc(len(a), arr, buf, 512)
    return json.loads(buf.value.decode())


def z_single(geom, w):
    """geom: {"kind": "ms", "h", "t", "er", "mask_t", "mask_er"} 或 {"kind": "sl", "h", "a", "t", "er"}"""
    if geom["kind"] == "ms":
        return calc("ms", w, geom["h"], geom["t"], geom["er"], geom.get("mask_t", 0.015), geom.get("mask_er", 3.8))["z0"]
    return calc("sl", w, geom["h"], geom["a"], geom["t"], geom["er"])["z0"]


def z_diff(geom, w, s):
    """差分阻抗 = 2 × 奇模阻抗（KiCad 的耦合微带线分析不填 Z_DIFF，自己算）"""
    if geom["kind"] == "ms":
        r = calc("cms", w, s, geom["h"], geom["t"], geom["er"], geom.get("mask_t", 0.015), geom.get("mask_er", 3.8))
        return r["zdiff"] or 2 * r["z0o"]
    return calc("csl", w, s, geom["h"], geom["t"], geom["er"])["zdiff"]


def solve_w(f, target, lo=0.03, hi=1.5):
    """线越宽阻抗越低：二分出 f(w) = target 的 w（mm）"""
    for _ in range(60):
        mid = (lo + hi) / 2
        if f(mid) > target:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 4)


def stackup_of(board_path, intent):
    """从板子文件的 (stackup ...) 段读叠层（KiCad 的 python 没开放叠层对象）：
    [{"kind": "copper", "name": "F.Cu", "t"} / {"kind": "dielectric", "t", "er", "material"} / {"kind": "mask", "t", "er"}]"""
    import re
    # 设计意图里写了板厂叠层（stackup.layers，格式同返回值）就用它：导入的板子叠层常常是占位值
    lay = ((intent or {}).get("stackup") or {}).get("layers")
    if lay:
        return [dict(x) for x in lay]
    txt = open(board_path, encoding="utf-8").read()
    i = txt.find("(stackup")
    if i < 0:
        return []
    depth, j = 0, i
    while j < len(txt):
        if txt[j] == "(":
            depth += 1
        elif txt[j] == ")":
            depth -= 1
            if depth == 0:
                break
        j += 1
    body = txt[i:j]
    out = []
    # 每个 (layer "名" ...) 块；介质层里可能有多个 addsublayer，这里按整层取
    for m in re.finditer(r'\(layer "([^"]+)"(.*?)(?=\n\s*\(layer "|\Z)', body, re.S):
        name, blk = m.group(1), m.group(2)
        tp = (re.search(r'\(type "([^"]+)"\)', blk) or [None, ""])[1]
        th = float((re.search(r"\(thickness ([\d.]+)", blk) or [None, "0"])[1])
        er = float((re.search(r"\(epsilon_r ([\d.]+)", blk) or [None, "0"])[1]) or None
        mat = (re.search(r'\(material "([^"]*)"\)', blk) or [None, ""])[1]
        if tp == "copper":
            out.append({"kind": "copper", "name": name, "t": th})
        elif tp in ("core", "prepreg"):
            out.append({"kind": "dielectric", "t": th, "er": er or (4.1 if tp == "prepreg" else 4.6),
                        "material": f"{tp} {mat}".strip()})
        elif "Mask" in tp or "mask" in tp:
            out.append({"kind": "mask", "t": th or 0.015, "er": er or 3.8})
    return out


def geom_of(stack, layer, planes):
    """layer 上走线的几何：外层是微带线，参考最近的平面层；内层是带状线，上下各取最近的平面层"""
    cu = [i for i, x in enumerate(stack) if x["kind"] == "copper"]
    names = [stack[i]["name"] for i in cu]
    k = names.index(layer)
    me = stack[cu[k]]

    def diel(i0, i1):
        ds = [x for x in stack[min(i0, i1) + 1:max(i0, i1)] if x["kind"] == "dielectric"]
        h = sum(x["t"] for x in ds)
        er = sum(x["t"] * x["er"] for x in ds) / h if h else 4.2
        return h, er, sum(x["t"] for x in stack[min(i0, i1) + 1:max(i0, i1)] if x["kind"] == "copper")

    up = [j for j in range(k - 1, -1, -1) if names[j] in planes]
    dn = [j for j in range(k + 1, len(names)) if names[j] in planes]
    outer = k in (0, len(names) - 1)
    if outer:
        ref = (dn or up)[0]
        h, er, _ = diel(cu[k], cu[ref])
        mask = next((x for x in (stack if k == 0 else stack[::-1]) if x["kind"] == "mask"), {"t": 0.015, "er": 3.8})
        return {"kind": "ms", "h": h, "t": me["t"], "er": er, "mask_t": mask["t"], "mask_er": mask["er"],
                "ref": names[ref]}
    if not up or not dn:
        ref = (dn or up)[0]
        h, er, _ = diel(cu[k], cu[ref])
        return {"kind": "sl", "h": 2 * h + me["t"], "a": h, "t": me["t"], "er": er, "ref": names[ref],
                "note": "只有一侧有平面层，按对称带状线近似"}
    h1, er1, c1 = diel(cu[up[0]], cu[k])
    h2, er2, c2 = diel(cu[k], cu[dn[0]])
    H = h1 + h2 + me["t"] + c1 + c2
    return {"kind": "sl", "h": H, "a": h1 + c1, "t": me["t"], "er": (er1 * h1 + er2 * h2) / (h1 + h2),
            "ref": f"{names[up[0]]}/{names[dn[0]]}"}


if __name__ == "__main__" and sys.argv[1] == "selftest":
    # 嘉立创 JLC061611-3313A：L1 1oz(0.035)，PP 3313 0.092，参考 L2；阻抗计算器给 50 Ω 单端 5.62 mil
    g = {"kind": "ms", "h": 0.092, "t": 0.035, "er": 4.1, "mask_t": 0.015, "mask_er": 3.8}
    w = solve_w(lambda w: z_single(g, w), 50.0)
    print("JLC 50 Ω 外层：算出", w, "mm =", round(w / 0.0254, 2), "mil（嘉立创 5.62 mil）")
    for er in (3.9, 4.0, 4.1, 4.2, 4.3, 4.4):
        g["er"] = er
        print(" er", er, "w50", round(solve_w(lambda w: z_single(g, w), 50.0) / 0.0254, 2), "mil")
