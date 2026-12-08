"""lcsc-3d MCP：立创 3D 模型查询、下载、对齐。实现都在 lcsc3d.py。"""
import os
import sys
from pathlib import Path

# OCCT 写 STEP 时直接往 fd 1 打统计信息，会污染 stdio 协议：协议走原 stdout 的副本，fd 1 改到 stderr
_proto = os.dup(1)
os.dup2(2, 1)
sys.stdout = os.fdopen(_proto, "w", encoding="utf-8", newline="\n")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.fastmcp import FastMCP

import lcsc3d

mcp = FastMCP("lcsc-3d", instructions=(
    "把立创（LCSC/嘉立创）器件的 3D 模型取下来并对齐到自己的封装。给封装补模型时优先用 lcsc_3d_fit，它按焊盘编号定方向，"
    "避免 1 脚转错；只要原始文件才用 lcsc_3d_download。结果里 warnings 非空或 residual_mm 明显大于焊盘尺寸时，不要直接挂到封装上。"
    "坐标单位 mm，y 向上，原点是封装原点。输出的 STEP 已在封装坐标系内，Altium 里用 lib_link_3d_model 以 0/0/0 偏移链接。"))


@mcp.tool()
def lcsc_3d_lookup(lcsc_id: str) -> dict:
    """按 C 号（如 C485916）查立创封装的焊盘和 3D 模型摆放，不下载文件。"""
    return lcsc3d.lookup(lcsc_id)


@mcp.tool()
def lcsc_3d_download(lcsc_id: str, out_path: str) -> dict:
    """按 C 号下载立创原始 STEP 到 out_path（不旋转、不移动）。"""
    info = lcsc3d.lookup(lcsc_id)
    if not info["model"] or not info["model"]["uuid"]:
        raise RuntimeError(f"{lcsc_id}: 立创库没有 3D 模型")
    return {**lcsc3d.download(info["model"]["uuid"], out_path), "model": info["model"], "footprint": info["footprint"]}


@mcp.tool()
def lcsc_3d_fit(lcsc_id: str, out_path: str, target_pads: list[dict], slice_z: float = 0.05) -> dict:
    """下载并对齐到自己的封装，生成可直接以 0/0/0 偏移链接的 STEP。

    target_pads 是自己封装的焊盘 [{"number":"1","x":-1.1,"y":0.65},...]，单位 mm。按焊盘编号定方向，
    按焊盘包围盒中心定 XY，底面抬到 z=0。原始文件另存为 <out_path 去扩展名>_raw.step。
    """
    return lcsc3d.fit(lcsc_id, out_path, target_pads, slice_z)


@mcp.tool()
def step_inspect(path: str, slice_z: float = 0.05) -> dict:
    """读 STEP 的包围盒，并在离底面 slice_z mm 处切片，列出落脚块的中心和尺寸（mm）。"""
    return lcsc3d.inspect(path, slice_z)


@mcp.tool()
def step_align(src: str, out: str, rz: float = 0, dx: float = 0, dy: float = 0, dz: str = "bottom") -> dict:
    """手动对齐 STEP：绕 Z 转 rz 度，再平移 dx/dy/dz（mm），保留颜色。dz 填 "bottom" 表示底面抬到 z=0。"""
    return lcsc3d.align(src, out, rz, dx, dy, dz)


if __name__ == "__main__":
    mcp.run()
