"""整板打分：和参考板逐项比，给出“完成了没有、像不像老工程师”的数字。KiCad 自带 python，板子须 10.0 格式。
  evaluate.py mine.kicad_pcb ref.kicad_pcb intent.json rules.json out.json [--drc mine_drc.json]

分三类（每项都给 我的 / 参考 两个数）：
  完成度   非 GND 未连接、铜类 DRC 错误（要先跑 DRC 给 --drc）
  走线质量 信号总长、信号孔、每网孔数 >2 的网、绕线比 >1.8 的网、总线平均并排比例、
           电源分支单孔换层、电源先到脚后到电容（decap_order）
  回流     地孔总数、信号换层孔到最近地孔的距离（中位 / 90%）
"""
import argparse
import collections
import json
import math
import os
import re
import subprocess
import sys

import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("mine"); ap.add_argument("ref"); ap.add_argument("intent"); ap.add_argument("rules"); ap.add_argument("out")
ap.add_argument("--drc")
a = ap.parse_args()
I = json.load(open(a.intent, encoding="utf-8"))
HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "tools")
gnds = set(I.get("gnd_domains", {}))
pwr = set(I.get("power", {}))


def principles(board):
    out = board + ".pr.json"
    subprocess.run([sys.executable, os.path.join(TOOLS, "principles.py"), board, "--rules", a.rules, "-o", out, "--max", "0"],
                   capture_output=True, stdin=subprocess.DEVNULL)
    return json.load(open(out, encoding="utf-8"))


def intent_issues(board):
    out = board + ".ic.json"
    plan = os.path.join(os.path.dirname(a.intent), "plan.json")
    subprocess.run([sys.executable, os.path.join(HERE, "intent_check.py"), board, a.intent, plan if os.path.exists(plan) else "-",
                    out, "--only", "decap_order"], capture_output=True, stdin=subprocess.DEVNULL)
    return json.load(open(out, encoding="utf-8"))


def stats(path):
    b = pcbnew.LoadBoard(path)
    tr = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_TRACE_T]
    vs = [t for t in b.GetTracks() if t.Type() == pcbnew.PCB_VIA_T]
    sig = lambda n: n and n not in gnds and n not in pwr
    s_len = sum(t.GetLength() for t in tr if sig(t.GetNetname())) / 1e6
    s_vias = [v for v in vs if sig(v.GetNetname())]
    gv = [v.GetPosition() for v in vs if v.GetNetname() in gnds]
    dist = sorted(min((math.hypot(v.GetPosition().x - q.x, v.GetPosition().y - q.y) for q in gv), default=1e9) / 1e6 for v in s_vias)
    q = lambda f: round(dist[int(f * (len(dist) - 1))], 2) if dist else None
    pr = principles(path)
    bus = [g["side_by_side"] for g in pr.get("bus", {}).values()]
    return {
        "信号总长 mm": round(s_len, 1),
        "信号孔": len(s_vias),
        "孔数>2 的信号网": len([1 for n, c in pr.get("signal_vias", []) if n not in gnds]),
        "绕线比>1.8 的网": len(pr.get("detour", [])),
        "总线平均并排": round(sum(bus) / len(bus), 2) if bus else None,
        "电源分支单孔换层": len([x for x in pr.get("power_single_via", []) if x.get("kind") == "分支"]),
        "电流先到脚后到电容": len(intent_issues(path)),
        "地孔": len(gv),
        "信号孔到地孔 中位 mm": q(0.5),
        "信号孔到地孔 90% mm": q(0.9),
    }


mine, ref = stats(a.mine), stats(a.ref)
rows = [(k, mine[k], ref[k]) for k in mine]
if a.drc and os.path.exists(a.drc):
    d = json.load(open(a.drc, encoding="utf-8"))
    un = collections.Counter()
    for u in d.get("unconnected_items", []):
        m = re.search(r"\[(.*?)\]", u["items"][0]["description"])
        un["GND" if m and m.group(1) in gnds else "非GND"] += 1
    cu = sum(1 for v in d["violations"] if v["type"] in ("clearance", "shorting_items", "tracks_crossing", "hole_clearance",
                                                          "hole_to_hole", "copper_edge_clearance"))
    rows = [("非 GND 未连接（DRC）", un["非GND"], 0), ("铜类 DRC 错误", cu, None)] + rows
json.dump(rows, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=0)
w = max(len(r[0]) for r in rows)
print(f"{'项目':{w}s}  {'我的':>10s}  {'参考':>10s}")
for k, m, r in rows:
    print(f"{k:{w}s}  {str(m):>10s}  {str(r):>10s}")
