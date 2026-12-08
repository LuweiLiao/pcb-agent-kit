"""命令行调 kicad-pcb 的工具（MCP 没加载时用，效果一样，状态也记在同一个 .kicad_agent/ 里）。
  venv/Scripts/python kicad_mcp/kcli.py --pcb 板子.kicad_pcb --socket 套接字 工具名 '{"参数": 值}'
  venv/Scripts/python kicad_mcp/kcli.py ... 工具名 @args.json   参数多、带反斜杠时写进文件
  venv/Scripts/python kicad_mcp/kcli.py --list            列出工具和说明
返回图片的工具（view、plan_draft）打印图片路径，用 Read 看。
"""
import argparse
import inspect
import json
import os
import sys

ap = argparse.ArgumentParser()
ap.add_argument("--pcb"); ap.add_argument("--socket")
ap.add_argument("--list", action="store_true")
ap.add_argument("tool", nargs="?"); ap.add_argument("args", nargs="?", default="{}")
a = ap.parse_args()
if a.pcb:
    os.environ["KICAD_PCB"] = a.pcb
if a.socket:
    os.environ["KICAD_API_SOCKET"] = a.socket
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")
import server as S  # noqa: E402

tools = {t.name: t for t in S.mcp._tool_manager.list_tools()}
if a.list or not a.tool:
    for n, t in tools.items():
        print(f"{n}{inspect.signature(t.fn)}\n    {(t.description or '').strip().splitlines()[0]}")
    sys.exit(0)
if a.tool not in tools:
    sys.exit(f"没有这个工具：{a.tool}")
def _readj(p):
    raw = open(p, "rb").read()
    for enc in ("utf-8-sig", "gbk"):
        try:
            return _loads(raw.decode(enc))
        except UnicodeDecodeError:
            pass
    raise SystemExit("参数文件既不是 UTF-8 也不是 GBK")


def _loads(t):
    r"""JSON 不认 \+ \. \d 这类正则转义：解析失败时把不合法的反斜杠转义补成 \\ 再试一次"""
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        import re
        return json.loads(re.sub(r'\\(?![\\/"bfnrtu])', r'\\\\', t))


kw = _readj(a.args[1:]) if a.args.startswith("@") else _loads(a.args)
out = tools[a.tool].fn(**kw)
if hasattr(out, "path") and out.path:
    print("图：", out.path)
else:
    print(out)
