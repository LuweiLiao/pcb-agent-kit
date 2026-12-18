"""KiCad PCB 布板 MCP 服务：把 pcb-design skill 的阶段流程和用户的布线宗旨装进工具里。

- 每个写操作（布线、打孔、铜皮、删除、挪件）照做，做完自动清碎线、存快照、按规则检查，
  新问题记进警告账本并在返回里列出来。约束方式按用户 11-13 的选择：落线但记警告。
- 阶段门：gate_submit 自动跑出口检查，交给用户；gate_confirm 只在用户明确同意后调用。
  本阶段还有未处理的警告时不能过门。
- 地孔按规则批量做（gnd_stitch），不逐个讨论。

启动参数（环境变量）：
  KICAD_PCB          工程的 .kicad_pcb（项目记录放在同目录 .kicad_agent/）
  KICAD_API_SOCKET   API 套接字，'gui' 表示连 KiCad 图形界面
"""
import collections
import json
import math
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from mcp.server.fastmcp import FastMCP, Image  # noqa: E402

import kc  # noqa: E402
import state  # noqa: E402

ROOT = os.path.dirname(HERE)
KPY = os.environ.get("KICAD_PYTHON", r"C:\Program Files\KiCad\10.0\bin\python.exe")
CLI = os.environ.get("KICAD_CLI", shutil.which("kicad-cli") or os.path.join(ROOT, "build", "cli.bat"))
TOOLS = os.path.join(ROOT, "tools")
ANA = os.path.join(HERE, "ana")

PCB = os.path.abspath(os.environ["KICAD_PCB"]) if os.environ.get("KICAD_PCB") else ""
SOCKET = os.environ.get("KICAD_API_SOCKET", "gui")

mcp = FastMCP("kicad-pcb", instructions=(
    "KiCad 布板工具。先 open_project 打开工程（或用环境变量预设），再调 status() 看当前阶段和该做什么；"
    "每个写操作的返回里有新警告，要处理（改掉，或 waive 写理由交用户批）。"
    "gate_confirm 只能在用户明确说同意之后调用。地孔用 gnd_stitch 批量做，不逐个讨论。坐标：板内 mm，y 向上。"))

_board = None
_proj = None


def board():
    global _board
    if _board is None:
        _board = kc.Board(SOCKET)
    return _board


def proj():
    global _proj
    if _proj is None:
        if not PCB or not os.path.exists(PCB):
            raise RuntimeError("还没打开工程：先 open_project(pcb)")
        _proj = state.Project(PCB)
    return _proj


@mcp.tool()
def open_project(pcb: str, socket: str = "headless") -> str:
    """打开要布的板子。socket：'gui' 连已打开的 KiCad 图形界面（偏好设置里要开 API 服务）；
    'headless' 在板子目录起一个无界面服务（自编版 kicad-cli api-server）；也可以直接给套接字路径。
    项目记录（阶段、意图、规划、警告、日志）放在板子同目录的 .kicad_agent/。"""
    global PCB, SOCKET, _board, _proj
    pcb = os.path.abspath(pcb)
    if not os.path.exists(pcb):
        return f"没有这个文件：{pcb}"
    if socket == "headless":
        sock = os.path.join(os.path.dirname(pcb), "api.sock").replace("\\", "/")
        try:
            b = kc.Board(sock)
            if os.path.normcase(os.path.basename(b.doc.board_filename)) != os.path.normcase(os.path.basename(pcb)):
                return f"{sock} 上开着的是 {b.doc.board_filename}，不是这块板"
        except Exception:
            for f in os.listdir(os.path.dirname(pcb)):
                if f.startswith("~") and f.endswith(".lck"):
                    os.remove(os.path.join(os.path.dirname(pcb), f))
            log = open(os.path.join(os.path.dirname(pcb), "api-server.log"), "w")
            subprocess.Popen(["cmd", "/c", CLI, "api-server", pcb, "--socket", sock], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            for _ in range(90):
                time.sleep(2)
                try:
                    kc.Board(sock)
                    break
                except Exception:
                    pass
            else:
                return "无界面服务没起来，看 api-server.log"
        socket = sock
    PCB, SOCKET, _board, _proj = pcb, socket, None, None
    board()
    return status()


def snap_path():
    return os.path.join(proj().dir, "snap.kicad_pcb")


def run_kpy(script, *args, timeout=600):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", KW_REFILL="^GND")
    r = subprocess.run([KPY, script, *map(str, args)], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", env=env, timeout=timeout)
    keep = [ln for ln in (r.stdout + "\n" + r.stderr).splitlines()
            if ln.strip() and not any(s in ln.lower() for s in ("leak", "swig", "image handler"))]
    if r.returncode:
        raise RuntimeError(f"{os.path.basename(script)} 出错：\n" + "\n".join(keep[-25:]))
    return "\n".join(keep)


def run_cli(*args, timeout=900):
    r = subprocess.run(["cmd", "/c", CLI, *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    return r.returncode, (r.stdout + r.stderr)


def snapshot():
    """存盘，并降成 10.0 格式给分析脚本用"""
    board().save()
    sp = snap_path()
    if os.path.exists(sp):
        os.remove(sp)
    for _ in range(3):
        code, out = run_cli("pcb", "downgrade", "--target", "10.0", "-o", sp, PCB)
        if os.path.exists(sp):
            return sp
        time.sleep(2)
    raise RuntimeError("快照失败：" + out[-500:])


def rules_file():
    p = proj().p_rules
    if not os.path.exists(p):
        raise RuntimeError(f"缺 {p}（线宽、孔规格、宗旨参数）。先 rules_set 写好。")
    return p


def intent_file():
    p = proj().p_intent
    if not os.path.exists(p):
        raise RuntimeError("还没有设计意图。先 intent_draft，再和用户确认。")
    return p


def plan_file():
    p = proj().p_plan
    if not os.path.exists(p):
        proj().save_plan({"channels": [], "notes": []})
    return p


def bbox_of(points, pad=3.0):
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return [min(xs) - pad, max(xs) + pad, min(ys) - pad, max(ys) + pad]


def check_box(box, kinds=None):
    """快照后在框里跑规矩检查 + 宗旨检查 + 意图检查，返回问题列表（统一格式）"""
    sp = snapshot()
    bs = ",".join(f"{v:.2f}" for v in box)
    issues = []
    rc_out = os.path.join(proj().dir, "rc.json")
    run_kpy(os.path.join(TOOLS, "rulecheck.py"), sp, "--rules", rules_file(), f"--box={bs}", "-o", rc_out, "--max", "0")
    rc = json.load(open(rc_out, encoding="utf-8"))
    for it in rc.get("findings", []):
        if it.get("level") != "违规":
            continue
        at = it.get("at", [0, 0])
        issues.append({"kind": "rule:" + it["type"], "net": it.get("net", ""), "at": at,
                       "detail": f'{it.get("layer", "")} {it.get("msg", "")}',
                       "key": f'rule:{it["type"]}|{it.get("net", "")}|{round(at[0], 1)},{round(at[1], 1)}'})
    # 宗旨：电源分支单孔、信号孔多、绕路、总线不并排（principles.py 全板跑，单孔按框过滤）
    pr_out = os.path.join(proj().dir, "pr.json")
    run_kpy(os.path.join(TOOLS, "principles.py"), sp, "--rules", rules_file(), "-o", pr_out, "--max", "0")
    pr = json.load(open(pr_out, encoding="utf-8"))
    gnd = set(proj().intent().get("gnd_domains", {}))
    for it in pr.get("power_single_via", []):
        at = it["at"]
        if it.get("kind") == "分支" and box[0] <= at[0] <= box[1] and box[2] <= at[1] <= box[3]:
            issues.append({"kind": "power_single_via", "net": it["net"], "at": at,
                           "detail": "电源分支换层只有 1 个孔（宗旨：两个并排孔）",
                           "key": f'power_single_via|{it["net"]}|{round(at[0], 1)},{round(at[1], 1)}'})
    for net, n in pr.get("signal_vias", []):
        if net not in gnd:
            issues.append({"kind": "signal_vias", "net": net, "at": [0, 0], "detail": f"信号线打了 {n} 个孔",
                           "key": f"signal_vias|{net}"})
    for net, ln, direct, ratio, nv in pr.get("detour", []):
        issues.append({"kind": "detour", "net": net, "at": [0, 0],
                       "detail": f"走了 {ln} mm，直连 {direct} mm（×{ratio}），孔 {nv}", "key": f"detour|{net}"})
    for g, bd in pr.get("bus", {}).items():
        if bd.get("issues"):
            issues.append({"kind": "bus", "net": g, "at": [0, 0], "detail": "；".join(bd["issues"]), "key": f"bus|{g}"})
    # 相邻层信号线上下重叠平行（宽边耦合）：全板查，同一对网合计超过 2 mm 才记。电源、地不算（参考设计里
    # 电源主干和信号上下交叠很常见；参考飞控板信号对信号只有 1.6 mm）
    st_out = os.path.join(proj().dir, "stacked.json")
    pw = json.load(open(rules_file(), encoding="utf-8")).get("power_nets", "^$")
    run_kpy(os.path.join(ANA, "stacked.py"), sp, st_out, "--skip", f"^(GND.*|GNDE)$|{pw}", "--min", "0.5")
    for it in json.load(open(st_out, encoding="utf-8")):
        if it["len"] >= 2.0:
            issues.append({k: it[k] for k in ("kind", "net", "at", "detail", "key")})
    # 差分对阻抗和长度差、电源载流：布线阶段起查（设计意图里有叠层/电流时才有意义），全板查
    cur = proj().current_stage()
    if cur is None or cur["id"] >= 7:
        dp_out = os.path.join(proj().dir, "dp.json")
        run_kpy(os.path.join(ANA, "dp_check.py"), sp, intent_file(), dp_out)
        for r in json.load(open(dp_out, encoding="utf-8"))["pairs"]:
            issues += r.get("warn", [])
        cu_out = os.path.join(proj().dir, "current.json")
        run_kpy(os.path.join(ANA, "current_check.py"), sp, intent_file(), cu_out)
        issues += json.load(open(cu_out, encoding="utf-8"))["issues"]
    if kinds is not None and not kinds:
        return issues   # 本阶段不查意图类别（空列表），不是“全查”
    ic_out = os.path.join(proj().dir, "ic.json")
    args = [os.path.join(ANA, "intent_check.py"), sp, intent_file(), plan_file(), ic_out, f"--box={bs}"]
    if kinds:
        args += ["--only", ",".join(kinds)]
    run_kpy(*args)
    issues += json.load(open(ic_out, encoding="utf-8"))
    return issues


ROUTE_KINDS = ["isolation", "decap_order", "channel", "pair_split"]
BOARD_WIDE = ("signal_vias", "detour", "bus", "pair_split", "stacked", "impedance", "skew", "current")   # 这些是全板查的


def stage_kinds():
    """当前阶段要查的意图检查：摆件前（5 及以前）不查；去耦距离从布局（6）起查；回流孔（return_via）到覆铜阶段（8）才查，布线阶段地孔还没打"""
    cur = proj().current_stage()
    sid = cur["id"] if cur else 9
    if sid <= 5:
        return []   # 还没摆件，器件可能都在板外，去耦距离没有意义
    if sid == 6:
        return ["decap_far", "decap_order"]
    return ROUTE_KINDS + (["return_via"] if sid >= 8 else [])


def heal_and_clean(box=None):
    """清碎线（< 10 µm）、对齐差几 µm 的线头（只动 box 里的），返回 (碎线数, 对齐过的网)"""
    b = board()
    frag = b.fragments()
    if frag:
        b.delete(frag, "agent: 清碎线")
    healed = b.heal(box=box)
    return len(frag), healed


ALL_INTENT_KINDS = {"isolation", "decap_order", "decap_far", "channel", "return_via", "pair_split"}


def close_unchecked(kinds):
    """本阶段不查的意图类别：没处理的旧警告先关掉，到查它的阶段再重新查"""
    w = proj().warnings()
    n = 0
    for x in w:
        if x["status"] in ("open", "waiver_requested") and x["kind"] in ALL_INTENT_KINDS - set(kinds):
            x.update(status="gone", closed=state.now(), how="本阶段不查这一类，到查它的阶段重新查")
            n += 1
    if n:
        proj()._save(proj().p_warn, w)
    return n


COPPER_DRC = ("clearance", "hole_clearance", "hole_to_hole", "shorting_items", "tracks_crossing", "copper_edge_clearance")


def drc_copper_issues(box, rerun=True):
    """跑一次 DRC（重铺铜），返回框里的铜类问题（间距、短路、孔距），统一成警告格式。rerun=False 读上次的结果"""
    p = run_drc() if rerun else os.path.join(proj().dir, "drc.json")
    if not p or not os.path.exists(p):
        return []
    d = json.load(open(p, encoding="utf-8"))
    cv = board().cv
    out = []
    for v in d["violations"]:
        if v["type"] not in COPPER_DRC:
            continue
        its = v["items"]
        pos = its[0]["pos"]
        at = [round((pos["x"] * 1e6 - cv.ox) / 1e6, 3), round(-(pos["y"] * 1e6 - cv.oy) / 1e6, 3)]
        if not (box[0] <= at[0] <= box[1] and box[2] <= at[1] <= box[3]):
            continue
        import re as _re
        nets = [(_re.search(r"\[(.*?)\]", i["description"]) or [None, ""])[1] for i in its]
        out.append({"kind": "drc:" + v["type"], "net": nets[0], "at": at,
                    "detail": v["description"][:90] + " | " + " / ".join(i["description"][:45] for i in its),
                    "key": f"drc:{v['type']}|{'|'.join(sorted(i.get('uuid', '') for i in its))}", "_nets": nets})
    return out


def after_write(kind, what, why, box, nets=(), drc=False):
    """写操作之后：清碎线、对齐线头、检查、记警告、记日志。
    返回里分开列：这次写的网上的问题（本次新警告），和框里别的网原来就有的问题。"""
    nfrag, healed = heal_and_clean(box)
    board().refill()   # 线头伸进铺铜的，铺铜要重铺才算接上（约 1 秒）
    allowed, cur = proj().write_allowed(kind)
    kinds = stage_kinds()
    close_unchecked(kinds)
    issues = check_box(box, kinds)
    if drc:
        dr = drc_copper_issues(box)
        for x in dr:
            if set(x.pop("_nets")) & set(nets):
                x["net"] = next((n for n in set(x.get("_nets_keep", [])) & set(nets)), x["net"])
            issues.append(x)
    if not allowed:
        issues.append({"kind": "out_of_stage", "net": "", "at": [0, 0],
                       "detail": f"现在是第 {cur['id']} 阶段（{cur['name']}），这个阶段不该做 {kind}",
                       "key": f"out_of_stage|{kind}|{cur['id']}"})
    new = proj().add_warnings(issues, source=what)
    keys = {i["key"] for i in issues}
    gone = proj().close_warnings(keys, set(kinds) | {"rule:*", "power_single_via"},
                                 f"框 {[round(v, 1) for v in box]}", box=box, board_wide=BOARD_WIDE)
    if drc:
        # DRC 是全板跑的：全板还在的铜类问题之外，旧的 drc 警告都关掉（不只框里的）
        still = {x["key"] for x in drc_copper_issues([-1e4, 1e4, -1e4, 1e4], rerun=False)} | keys
        gone += proj().close_warnings(still, {"drc:*"}, "全板 DRC 复查", box=None)
    nets = set(nets)
    mine = [w for w in new if not nets or w["net"] in nets or w["kind"] == "out_of_stage"
            or (w["kind"].startswith("drc:") and any(n in w["detail"] for n in nets))]
    others = [w for w in new if w not in mine]
    proj().log(what, why, f"本次新警告 {len(mine)}，框内原有 {len(others)}，复查消失 {gone}，删碎线 {nfrag}，对齐线头的网 {healed}")
    brief = lambda ws: [{k: w[k] for k in ("id", "kind", "net", "at", "detail")} for w in ws]
    return {"本次新警告": brief(mine), "框内别的网原来就有的问题": [f"#{w['id']} {w['kind']} {w['net']}" for w in others],
            "复查后消失的旧警告": gone, "删掉的碎线": nfrag, "对齐过线头的网": healed,
            "提醒": "本次新警告要处理：改掉；或 waive(id, 理由) 交用户批。" if mine else ""}


# ======================= 看 =======================

@mcp.tool()
def status() -> str:
    """当前阶段、该做什么、未处理的警告、最近的日志。每次开工先调它。"""
    p = proj()
    cur = p.current_stage()
    ow = p.open_warnings()
    lines = [f"板子：{PCB}", f"项目记录：{p.dir}"]
    if cur is None:
        lines.append("全部布板阶段已确认。")
    else:
        lines.append(f"当前阶段：{cur['id']} {cur['name']}（状态 {cur['status']}，门 {cur['gate']}）")
        lines.append("本阶段允许的写操作：" + ", ".join(sorted(state.STAGE_WRITES.get(cur["id"], set()))) or "无")
        lines.append("出口自查：")
        for c in cur["exit_checks"]:
            lines.append(f"  [{c['result'] or '待查'}] {c['item']}  {c['value'] or ''}")
    lines.append(f"未处理警告 {len(ow)} 条" + (f"（最早几条：{[(w['id'], w['kind'], w['net']) for w in ow[:8]]}）" if ow else ""))
    lines.append("设计意图：" + ("已确认" if p.intent().get("confirmed") else "未确认（先 intent_draft，再给用户确认）"))
    pl = p.plan()
    lines.append(f"通道规划：{len(pl.get('channels', []))} 条" + ("，已确认" if pl.get("confirmed") else "，未确认"))
    if os.path.exists(p.p_log):
        tail = open(p.p_log, encoding="utf-8").read().strip().splitlines()[-6:]
        lines.append("最近日志：\n" + "\n".join(tail))
    return "\n".join(lines)


@mcp.tool()
def view(box: list[float], layers: list[str] | None = None, nets: str | None = None, refs: bool = True,
         ratsnest: bool = False, width: int = 1400) -> Image:
    """出图看板子。box=[x0,x1,y0,y1]（板内 mm）；layers 如 ["F.Cu"]，不给就全部；nets 正则，高亮这些网
    （默认高亮除 GND 外的全部，铺铜不挡线）；ratsnest=True 画飞线。"""
    sp = snapshot()
    out = os.path.join(proj().dir, "view.png")
    args = [os.path.join(TOOLS, "view.py"), sp, "-o", out, f"--box={','.join(map(str, box))}",
            "--nets", nets or "^(?!GND$)", "--width", str(width)]
    if layers:
        args += ["--layers", ",".join(layers)]
    if refs:
        args.append("--refs")
    if ratsnest:
        drc = os.path.join(proj().dir, "drc.json")
        if os.path.exists(drc):
            args += ["--drc", drc]
    run_kpy(*args)
    return Image(path=out)


@mcp.tool()
def pads(box: list[float], nets: str | None = None) -> str:
    """列框里所有焊盘：网、位号.脚号、精确坐标、层、尺寸、器件转角。"""
    sp = snapshot()
    args = [os.path.join(TOOLS, "pads.py"), sp, ",".join(map(str, box))]
    if nets:
        args.append(nets)
    return run_kpy(*args)


@mcp.tool()
def near(x: float, y: float, r: float = 0.8, nets: str | None = None) -> str:
    """列某点附近的铜：焊盘、线、孔，带距离和网。"""
    sp = snapshot()
    args = [os.path.join(TOOLS, "near.py"), sp, x, y, r]
    if nets:
        args += ["--net", nets]
    return run_kpy(*args)


def run_drc():
    """存盘后在副本上重铺铜跑 DRC（不动原板），返回报告路径"""
    snapshot()
    import shutil
    drc = os.path.join(proj().dir, "drc.json")
    tmpd = os.path.join(proj().dir, "drc")
    os.makedirs(tmpd, exist_ok=True)
    for ext in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
        src = os.path.splitext(PCB)[0] + ext
        if os.path.exists(src):
            shutil.copy(src, os.path.join(tmpd, "b" + ext))
    if os.path.exists(drc):
        os.remove(drc)
    run_cli("pcb", "drc", "--refill-zones", "--format", "json", "-o", drc, os.path.join(tmpd, "b.kicad_pcb"))
    return drc if os.path.exists(drc) else None


@mcp.tool()
def evaluate(ref_pcb: str) -> str:
    """整板打分，和参考板逐项比：完成度（非 GND 未连接、铜类 DRC 错误）、走线质量（信号总长、孔、
    孔多的网、绕线、总线并排、电源单孔、电流先到脚后到电容）、回流（地孔数、信号孔到地孔距离）。
    ref_pcb 要 10.0 格式（KiCad 10 能打开的）。数字只是必要条件，不等于合格。"""
    drc = run_drc()
    out = os.path.join(proj().dir, "eval.json")
    txt = run_kpy(os.path.join(ANA, "evaluate.py"), snap_path(), ref_pcb, intent_file(), rules_file(), out,
                  *(["--drc", drc] if drc else []))
    proj().log("整板打分", "", " | ".join(txt.splitlines())[:400])
    return txt


@mcp.tool()
def todo(box: list[float] | None = None, nets: str | None = None) -> str:
    """还没连上的连接（跑一次 DRC 取未连接项）。box 给了就只列两头都在框里的。"""
    drc = run_drc()
    if not drc:
        return "DRC 没跑出来"
    import re as _re
    d = json.load(open(drc, encoding="utf-8"))
    cv = board().cv
    rows = []
    for u in d.get("unconnected_items", []):
        it = u["items"][:2]
        net = (_re.search(r"\[(.*?)\]", it[0]["description"]) or [None, "?"])[1]
        if nets and not _re.search(nets, net):
            continue
        pts = [((i["pos"]["x"] * 1e6 - cv.ox) / 1e6, -(i["pos"]["y"] * 1e6 - cv.oy) / 1e6) for i in it]
        if box and not all(box[0] <= p[0] <= box[1] and box[2] <= p[1] <= box[3] for p in pts):
            continue
        short = lambda s: _re.sub(r" \[.*?\]| on .*$", "", s).replace("Pad ", "").replace(" of ", "@")
        rows.append(f"{net:18s} {short(it[0]['description'])} ({pts[0][0]:.2f},{pts[0][1]:.2f}) -- "
                    f"{short(it[1]['description'])} ({pts[1][0]:.2f},{pts[1][1]:.2f})")
    txt = f"还差 {len(rows)} 个连接\n" + "\n".join(sorted(rows))
    # 铺铜对铺铜的未连接，DRC 给的位置是铺铜起点，看不出是哪一块：按连通分块列出那一块里的焊盘和孔
    zone_nets = sorted({r.split()[0] for r in rows if r.count("Zone") >= 1})
    if zone_nets:
        sp = snap_path()
        for zn in zone_nets:
            of = os.path.join(proj().dir, "islands.json")
            txt += "\n" + run_kpy(os.path.join(ANA, "islands.py"), sp, of, "--net", zn)
        txt += "\n（上面是和主块不连通的几块，在块里的焊盘或孔旁补孔/补线接到主块）"
    return txt


@mcp.tool()
def find_path(plan: dict) -> str:
    """多层找路（A*），只给候选，不落线。plan 格式见 tools/maze.py 开头（box、layers、routes…）。
    返回能直接给 route 的计划。找到的路要自己看图判断，不能当成合格证据。"""
    bx = plan.get("box")
    if not bx or (bx[1] - bx[0]) * (bx[3] - bx[2]) > 30 * 30:
        return "find_path 要给 box，且面积不超过 30×30 mm（太大会跑几分钟）。分段找，或者先想好途经点直接 route。"
    plan = dict(plan)
    plan.setdefault("res", 0.1)
    sp = snapshot()
    pin = os.path.join(proj().dir, "maze_in.json")
    pout = os.path.join(proj().dir, "maze_out.json")
    json.dump(plan, open(pin, "w", encoding="utf-8"), ensure_ascii=False)
    try:
        txt = run_kpy(os.path.join(TOOLS, "maze.py"), sp, pin, "-o", pout, timeout=120)
    except subprocess.TimeoutExpired:
        return "找路超过 2 分钟，停了。缩小 box、减少层或根数再试。"
    return txt + "\n计划：\n" + open(pout, encoding="utf-8").read()


# ======================= 意图、规则、规划 =======================

@mcp.tool()
def intent_draft() -> str:
    """从板子自动起草设计意图（网的角色、地域与隔离域、差分对、总线、电源、去耦配对、模块）。
    写到 .kicad_agent/intent.json，confirmed=false。之后逐项和用户核对，用 intent_set 改。"""
    sp = snapshot()
    out = run_kpy(os.path.join(ANA, "intent_draft.py"), sp, proj().p_intent)
    proj().log("起草设计意图", "", proj().p_intent)
    return out + f"\n已写 {proj().p_intent}。电流、主干层、叠层、阻抗要用户给。"


@mcp.tool()
def intent_get(section: str | None = None) -> str:
    """读设计意图（整份，或某一节：layers/stackup/gnd_domains/power/diff_pairs/buses/rf_nets/decaps/modules/impedance）。"""
    d = proj().intent()
    return json.dumps(d.get(section) if section else d, ensure_ascii=False, indent=1)


@mcp.tool()
def intent_set(section: str, value: dict | list, user_quote: str = "") -> str:
    """改设计意图的一节。section='confirmed' 且 value={"by": ...} 表示用户确认了整份意图，
    这时 user_quote 必须是用户原话。"""
    d = proj().intent()
    if section == "confirmed":
        if not user_quote.strip():
            return "确认设计意图要附用户原话（user_quote）。"
        d["confirmed"] = True
        d["confirmed_by"] = {"quote": user_quote, "at": state.now()}
    else:
        d[section] = value
        d["confirmed"] = False
    proj().save_intent(d)
    proj().log(f"改设计意图：{section}", user_quote)
    return "已写入" + ("，意图已确认" if d.get("confirmed") else "（改动后需要用户重新确认）")


@mcp.tool()
def rules_set(rules: dict) -> str:
    """写宗旨/规矩参数（rulecheck.py 和 principles.py 用的 rules.json：default_width、width、power_nets、
    vias、ic_refs、accept 等）。改了要告诉用户。"""
    json.dump(rules, open(proj().p_rules, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    proj().log("改规矩参数", json.dumps(rules, ensure_ascii=False)[:300])
    return "已写入 " + proj().p_rules


@mcp.tool()
def plan_set(channels: list[dict], notes: list[str] | None = None) -> str:
    """写全板通道规划（第 5 阶段）。每条：{"group": "SPI4", "nets": [...], "layer": "In2.Cu",
    "corridor": [[x,y],...], "exclusive": true, "why": "..."}。exclusive=true 时别的网进来会警告，
    地孔也不会打进去。写完要出图交用户确认。"""
    p = proj()
    p.save_plan({"channels": channels, "notes": notes or [], "confirmed": False})
    p.log(f"写通道规划 {len(channels)} 条")
    return f"已写 {len(channels)} 条通道。下一步 view 出图，和分区一起交用户确认（gate_submit(5)）。"


@mcp.tool()
def plan_draft() -> Image:
    """起草全板通道规划：跨模块信号按“模块对 + 总线”分组，每组给走廊、建议层和理由，标出同层冲突。
    写到 .kicad_agent/plan_draft.json，返回示意图。草稿要自己改（层、走廊、哪些设成 exclusive），
    再 plan_set 写入、交用户确认。依据（参考飞控板校准，层 18/30、内外层 22/30 和参考一致）：
    两端都在同一面且走廊空 → 同面；两端相距 ≥ 18 mm → 内层，按层方向挑；其余挑器件少的外层。"""
    sp = snapshot()
    out = os.path.join(proj().dir, "plan_draft.json")
    png = os.path.join(proj().dir, "plan_draft.png")
    txt = run_kpy(os.path.join(ANA, "plan_draft.py"), sp, intent_file(), out, "--png", png)
    proj().log("起草通道规划", txt[:300])
    return Image(path=png)


@mcp.tool()
def plan_amend(group: str, why: str, layer: str | None = None, corridor: list[list[float]] | None = None,
               nets: list[str] | None = None, exclusive: bool | None = None, index: int = 0,
               drop: bool = False) -> str:
    """布线时发现规划的通道走不通（被已有线隔断、两头脚序相反要分层等），提出改通道。改动立即生效
    （之后按新通道检查），同时记一条“规划改动”警告，过门前要用户批。why 写清原规划为什么不行。
    exclusive 改专用标记；同名的组有几个时 index 选第几个（从 0 起）；drop=True 删掉这条通道（已经没用的）。"""
    p = proj()
    pl = p.plan()
    same = [c for c in pl.get("channels", []) if c["group"] == group]
    ch = same[index] if index < len(same) else None
    if ch is not None and drop:
        pl["channels"].remove(ch)
        p.save_plan(pl)
        p.add_warnings([{"kind": "plan_amend", "net": group, "at": [0, 0], "detail": f"删掉 {group} 通道：{why}",
                         "key": f"plan_amend|{group}|{state.now()}"}], "plan_amend")
        p.log(f"删通道 {group}", why)
        return f"已删 {group}（第 {index} 个），这条改动要用户批"
    if ch is None:
        if not (layer and corridor and nets):
            return f"没有 {group} 这一组；新加一组要给 layer、corridor、nets"
        ch = {"group": group, "nets": nets, "layer": layer, "corridor": corridor, "exclusive": False}
        pl.setdefault("channels", []).append(ch)
        old = "新加"
    else:
        old = f"原来 {ch['layer']}"
        if layer:
            ch["layer"] = layer
        if corridor:
            ch["corridor"] = corridor
        if nets:
            ch["nets"] = nets
        if exclusive is not None:
            ch["exclusive"] = exclusive
    ch["amended"] = {"why": why, "at": state.now()}
    p.save_plan(pl)
    p.add_warnings([{"kind": "plan_amend", "net": group, "at": [0, 0],
                     "detail": f"{group} 通道改为 {ch['layer']}（{old}）：{why}", "key": f"plan_amend|{group}|{state.now()}"}],
                   "plan_amend")
    p.log(f"改通道 {group} -> {ch['layer']}", why)
    return f"已改 {group}，之后按新通道检查；这条改动要用户批（warnings 里的 plan_amend）"


@mcp.tool()
def via_spots(net: str, near: list[list[float]], diameter: float | None = None, drill: float | None = None,
              clearance: float = 0.1524, margin: float = 3.0) -> str:
    """找能打孔的位置：给几个想打孔的点，列出每个点附近最近的 5 个能放下 diameter 孔的位置
    （所有层都避开别的网的铜、孔和板边；GND 铺铜会重铺，不算障碍）。打孔前先用它，比一个个试布快。
    同网的孔也留孔距；同网焊盘只在设计意图允许盘中孔时才算能打。diameter/drill 不给时，
    电源网（rules 的 power_nets）按 0.635/0.4064，别的按 0.508/0.3048。"""
    import re as _re
    r = json.load(open(rules_file(), encoding="utf-8"))
    pw = bool(_re.search(r.get("power_nets", "^$"), net))
    diameter = diameter or (0.635 if pw else 0.508)
    drill = drill or (0.4064 if pw else 0.3048)
    own = "pad-ok" if (proj().intent().get("process") or {}).get("via_in_pad") else "block"
    sp = snapshot()
    # 点散得很开时，按 2×margin 聚成几簇分别算（以前取全部点的外包框，51 个点要 3 分钟）
    clusters = []
    for p_ in near:
        for c in clusters:
            if any(abs(p_[0] - q[0]) <= 2 * margin and abs(p_[1] - q[1]) <= 2 * margin for q in c):
                c.append(p_)
                break
        else:
            clusters.append([p_])
    outs = []
    for c in clusters:
        xs = [p[0] for p in c]
        ys = [p[1] for p in c]
        box = f" {min(xs) - margin:.2f},{max(xs) + margin:.2f},{min(ys) - margin:.2f},{max(ys) + margin:.2f}"
        outs.append(run_kpy(os.path.join(TOOLS, "freespace.py"), sp, box, "--net", net, "--via", diameter, "--drill", drill,
                            "--clr", clearance, "--own", own, "--res", 0.02, "--near", *[f" {x},{y}" for x, y in c]))
    return "\n".join(outs)


@mcp.tool()
def plan_get() -> str:
    """读通道规划。"""
    return json.dumps(proj().plan(), ensure_ascii=False, indent=1)


# ======================= 写 =======================

@mcp.tool()
def route(routes: list[dict], why: str, mode: str = "mark", commit: bool = False) -> str:
    """布线（PNS 推挤布线器）。routes 每根：{"start": "U1.82" 或 [x,y] 或 {"pad","at"}, "layer", "width",
    "via": [外径, 孔径], "waypoints": [[x,y], {"at":[x,y], "via": "B.Cu"}...], "end": ...}。
    mode：mark 严格按途经点只报冲突 / walk 自己绕 / shove 推开别的线。commit=False 只试。
    why 写这样走的理由（层、路径、孔），会进日志。commit 后自动清碎线并检查，返回新警告。"""
    plan = {"mode": mode, "routes": routes}
    res = board().route(plan, dry_run=not commit)
    brief = [{k: r.get(k) for k in ("net", "status", "length_mm", "failure", "violations")} |
             {"孔": len(r.get("vias", [])), "段": len(r.get("segments", []))} for r in res]
    if not commit:
        # 试布给出每段的层和起止点，落线前能核对几何。布线器接到同网已有的线上时会把那几段一起算进来，
        # 所以长度和段数可能比新画的多，看坐标分辨
        rd = lambda p: [round(p[0], 3), round(p[1], 3)]
        for b, r in zip(brief, res):
            b["线段"] = [f"{s[0]} {rd(s[1])}->{rd(s[2])} w{s[3]}" for s in r.get("segments", [])]
            b["孔位"] = [rd(v[0]) for v in r.get("vias", [])]
        return json.dumps({"试布": brief}, ensure_ascii=False, indent=1)
    pts = [s[1] for r in res for s in r.get("segments", [])] + [s[2] for r in res for s in r.get("segments", [])]
    box = bbox_of(pts) if pts else [-1, 1, -1, 1]
    rep = after_write("route", f"布线 {[r.get('net') for r in res]}", why, box, {r.get("net") for r in res})
    return json.dumps({"落线": brief, **rep}, ensure_ascii=False, indent=1)


@mcp.tool()
def fanout(ref: str, nets: list[str], to_layer: str, why: str, commit: bool = False,
           via: list[float] | None = None, width: float | None = None, first: float = 0.5, spread: float = 0.78,
           one_column: bool = False, inward: bool = False, shift: float = 0.0) -> str:
    """大芯片扇出：给 ref 上这些网的脚出线、打孔换到 to_layer，只做扇出，不连到远端。
    同一边上连续的脚排成扇形：每根先直着出焊盘，再 45° 斜到孔；孔排成一排，孔距 spread mm
    （默认 0.78，够 0.508 孔 + 6 mil 间距 + 线）；越靠两边的脚越早拐，斜线之间不打架。线宽 width 默认取规则里的
    信号线宽（rules.json 的 default_width）。one_column=True：一条边上选中的脚不管中间有没有空号，孔都排成等距的一列
    （适合要成组并排出去的总线）。inward=True 往芯片本体下面扇（外侧被挡时用；自己的网的孔在本体下不算违规）；
    shift 把整列孔沿脚排列方向平移 shift mm（避开旁边的孔或线）。
    脚距大于 spread 时直出不斜。全部一起试，冲突的脚报出来，可以挪到第二排（first 加大）再试。
    先 commit=False 看结果。via 默认 [0.508, 0.3048]。"""
    sp = snapshot()
    gj = os.path.join(proj().dir, "fanout_geom.json")
    run_kpy(os.path.join(ANA, "fanout_geom.py"), sp, ref, gj)
    g = json.load(open(gj, encoding="utf-8"))
    want = set(nets)
    pins = [p for p in g["pads"] if p["net"] in want]
    if not pins:
        return f"{ref} 上没有这些网的脚"
    via = via or [0.508, 0.3048]
    if width is None:
        width = json.load(open(rules_file(), encoding="utf-8")).get("default_width", 0.254)
    lat_of = lambda p: p["at"][1] if p["pitch_axis"] == "y" else p["at"][0]
    # 按边分组，再按连续段分
    edges = {}
    for p in pins:
        edges.setdefault(tuple(p["dir"]), []).append(p)
    allpads = {tuple(p["dir"]): sorted([q for q in g["pads"] if tuple(q["dir"]) == tuple(p["dir"])], key=lat_of) for p in pins}
    plans = []
    for k, ps in edges.items():
        ps.sort(key=lat_of)
        side = allpads[k]
        pitch = min((abs(lat_of(side[i + 1]) - lat_of(side[i])) for i in range(len(side) - 1)), default=1.0)
        runs, cur = [], [ps[0]]
        for q in ps[1:]:
            if one_column or (abs(lat_of(q) - lat_of(cur[-1])) <= pitch * 1.5 and len(cur) < 8):
                cur.append(q)
            else:
                runs.append(cur)
                cur = [q]
        runs.append(cur)
        dx, dy = k
        if inward:
            dx, dy = -dx, -dy
        ox, oy = abs(dy), abs(dx)
        sgn = 1 if (dx + dy) > 0 else -1          # 沿排列方向的坐标轴正方向
        for run in runs:
            n = len(run)
            m = (n - 1) / 2
            # 孔排成一列：中心对着这段脚的中心，孔距 spread；每个脚的横向偏移 = 孔的位置 - 脚的位置
            c0 = (lat_of(run[0]) + lat_of(run[-1])) / 2 + shift
            deltas = [(c0 + (j - m) * max(spread, pitch)) - lat_of(p) for j, p in enumerate(run)]
            dmax = max(abs(d) for d in deltas)
            for j, p in enumerate(run):
                d = deltas[j]
                knee = first + (dmax - abs(d))
                tip = p["tip"]
                kp = [round(tip[0] + dx * knee, 4), round(tip[1] + dy * knee, 4)]
                vp = [round(kp[0] + dx * abs(d) + ox * d, 4), round(kp[1] + dy * abs(d) + oy * d, 4)]
                wps = [kp] if abs(d) > 1e-6 else []
                wps.append({"at": vp, "via": to_layer})
                plans.append({"start": f"{ref}.{p['pin']}", "via": via, "width": width, "waypoints": wps,
                              "_pin": p})
    clean = [{k_: v for k_, v in r.items() if k_ != "_pin"} for r in plans]
    res = board().route({"mode": "mark", "routes": clean}, dry_run=True)
    good, skipped = [], []
    for r, x in zip(plans, res):
        if x["status"] == "OK" and not x.get("violations"):
            good.append({k_: v for k_, v in r.items() if k_ != "_pin"})
        else:
            v = (x.get("violations") or [{}])[0]
            skipped.append(f"{r['start']}({r['_pin']['net']}: {x.get('failure') or v.get('kind', '')} {v.get('net', '')})")
    pins = plans
    plans = good
    lines = [f"{ref}：{len(pins)} 个脚，能扇出 {len(plans)}，放不下 {len(skipped)}"]
    if skipped:
        lines.append("放不下的：" + ", ".join(skipped))
    if not commit:
        lines.append("孔位：" + "; ".join(f"{r['start']}→{r['waypoints'][-1]['at']}" for r in plans))
        lines.append("（只试了。commit=True 落线。）")
        return "\n".join(lines)
    res = board().route({"mode": "mark", "routes": plans}, dry_run=False)
    bad = [r for r in res if r["status"] != "OK"]
    pts = [r["waypoints"][-1]["at"] for r in plans]
    rep = after_write("route", f"{ref} 扇出 {len(plans)} 脚到 {to_layer}", why, bbox_of(pts), set(nets))
    lines.append(f"已落 {len(res) - len(bad)} 根" + (f"，失败 {len(bad)}" if bad else ""))
    return "\n".join(lines) + "\n" + json.dumps(rep, ensure_ascii=False, indent=1)


@mcp.tool()
def add_vias(vias: list[dict], why: str) -> str:
    """单独打孔（不连线）。每个：{"net", "at": [x,y], "diameter", "drill"}。电源换层两孔、补孔用。
    地孔一般用 gnd_stitch 批量做。孔建成自由孔，网不会被 KiCad 改掉；但孔压到别的网的线、孔时，
    KiCad 会把对方的网改成孔的网（短路），这种孔会撤回、对方的网改回来，并在返回里说明。"""
    before = board().nets_of()
    made = board().add_vias(vias, "agent: 打孔")
    ids = []
    for it in made:
        v = kc.btp.Via()
        it.Unpack(v)
        ids.append(v.id.value)
    board().refill()   # 改网发生在重算连通时（下一次提交或重铺），先重铺再回读
    after = board().nets_of()
    # 自己的孔网被改、或别人的线和孔被改了网：都是压到了别的铜
    mine_bad = [(v, i) for v, i in zip(vias, ids) if after.get(i) != v["net"]]
    changed = {k: n for k, n in before.items() if k in after and after[k] != n}
    if changed:
        rows = {r[0]: r for r in board().tracks_and_vias()}
        cpts = [rows[k][4] for k in changed if k in rows] + [rows[k][5] for k in changed if k in rows]
        for v, i in zip(vias, ids):
            if (v, i) not in mine_bad and any(math.dist(v["at"], q) < 1.5 for q in cpts):
                mine_bad.append((v, i))
    if mine_bad or changed:
        if mine_bad:
            board().delete([i for _, i in mine_bad], "agent: 撤回压到别的铜的孔")
        if changed:
            board().restore_nets(changed)
        board().refill()
        good = [v for v, i in zip(vias, ids) if (v, i) not in mine_bad]
        msg = "；".join(f"{v['at']} {v['net']}" for v, _ in mine_bad)
        extra = f"；被改了网又改回去的线/孔 {len(changed)} 个（{sorted(set(changed.values()))}）" if changed else ""
        rep = after_write("via", f"打孔 {len(good)} 个 {sorted({v['net'] for v in good})}（撤回 {len(mine_bad)} 个）", why,
                          bbox_of([v["at"] for v in vias]), {v["net"] for v in vias}, drc=True)
        return json.dumps({"撤回": f"{len(mine_bad)} 个孔压到了别的网的铜，已删掉：{msg}{extra}。"
                                   "换个位置（via_spots 找空位），孔边到别的铜要留够间距", **rep}, ensure_ascii=False, indent=1)
    rep = after_write("via", f"打孔 {len(vias)} 个 {sorted({v['net'] for v in vias})}", why,
                      bbox_of([v["at"] for v in vias]), {v["net"] for v in vias}, drc=True)
    # 自由孔压到别的网的线（那条线连着焊盘）时 KiCad 谁的网都不改，上面回读看不出来；看刚跑的 DRC：
    # 短路、间距、孔距问题里有新孔的，撤回
    hit = drc_hits_at([(v["at"], v["net"]) for v in vias])
    if hit:
        bad_ids = [i for (v, i) in zip(vias, ids) if any(math.dist(v["at"], h[0]) < 0.01 for h in hit)]
        board().delete(bad_ids, "agent: 撤回压到别的铜的孔")
        board().refill()
        proj().log(f"撤回 {len(bad_ids)} 个孔（DRC 报铜类问题）", "; ".join(f"{h[0]} {h[1]}" for h in hit))
        rep["撤回"] = (f"{len(bad_ids)} 个孔落板后 DRC 报短路/间距，已删掉：" + "；".join(f"{h[0]} {h[1]}" for h in hit)
                     + "。换个位置（via_spots 找空位）")
    return json.dumps(rep, ensure_ascii=False, indent=1)


def drc_hits_at(points):
    """最近一次 DRC（drc.json）里，铜类问题涉及这些位置上的孔的：[(位置, 说明)]"""
    p = os.path.join(proj().dir, "drc.json")
    if not os.path.exists(p):
        return []
    d = json.load(open(p, encoding="utf-8"))
    cv = board().cv
    out = []
    for v in d["violations"]:
        if v["type"] not in COPPER_DRC:
            continue
        for i in v["items"]:
            if not i["description"].startswith("Via"):
                continue
            q = ((i["pos"]["x"] * 1e6 - cv.ox) / 1e6, -(i["pos"]["y"] * 1e6 - cv.oy) / 1e6)
            for at, net in points:
                if math.dist(at, q) < 0.01 and f"[{net}]" in i["description"]:
                    out.append((list(at), v["description"][:80]))
    return out


@mcp.tool()
def add_zone(net: str, layer: str, outline: list[list[float]], why: str, priority: int = 10, name: str = "") -> str:
    """画铜皮（铺铜区）：连接器脚间整块铜、隔离侧的地/电源铜、大电流的铜面。outline 是多边形顶点
    [[x,y],...]。优先级高的先铺。画完自动重铺并检查。"""
    board().add_zone(net, layer, outline, priority, name or f"agent {net}")
    board().refill()
    return json.dumps(after_write("zone", f"画铜皮 {net}@{layer}", why, bbox_of(outline), {net}, drc=True), ensure_ascii=False, indent=1)


@mcp.tool()
def pair_fix(net: str | None = None, box: list[float] | None = None, commit: bool = False) -> str:
    """两孔并排换层的“半连”孔：组里第二个孔只在一层接了铜，电流过不去（DRC 报 via_dangling）。
    在它的搭档孔已经接上、它自己没接的层上，孔到孔连一根短线，让两个孔都两层接上。
    net 正则（默认 rules 的 power_nets），box 限范围。先 commit=False 看能连几处。"""
    import re as _re
    r = json.load(open(rules_file(), encoding="utf-8"))
    netre = net or r.get("power_nets", "^[+]")
    sp = snapshot()
    out = os.path.join(proj().dir, "via_layers.json")
    run_kpy(os.path.join(ANA, "via_layers.py"), sp, out, "--nets", netre)
    info = json.load(open(out, encoding="utf-8"))
    inb = lambda p: box is None or (box[0] <= p[0] <= box[1] and box[2] <= p[1] <= box[3])
    width = max(r.get("power_min_width", 0.381), r.get("default_width", 0.254))
    plans, seen = [], set()
    for v in info:
        if len(v["layers"]) >= 2 or not inb(v["at"]) or v["id"] in seen:
            continue
        mate = next((m for m in v["mates"] if len(m["layers"]) >= 2), None)
        if not mate:
            continue
        # 缺的层：搭档接了、自己没接的（内层主干、表层分支都可能）
        for L in sorted(set(mate["layers"]) - set(v["layers"]), key=lambda L: (not L.startswith("In"), L)):  # 先补内层（主干层）
            plans.append({"net": v["net"], "layer": L, "from": v, "to": mate,
                          "route": {"start": {"item": mate["id"], "at": mate["at"]}, "layer": L, "width": width,
                                    "end": {"item": v["id"], "at": v["at"]}}})
        seen.add(v["id"])
    if not plans:
        return "没有半连的孔"
    lines, ok = [], []
    for p in plans:
        res = board().route({"mode": "mark", "routes": [p["route"]]}, dry_run=True)[0]
        good = res["status"] == "OK"
        lines.append(f"{p['net']} {p['from']['at']} 只接 {p['from']['layers']}，搭档 {p['to']['at']}：在 {p['layer']} 连 "
                     f"{'能连' if good else '连不上 ' + (res.get('failure') or str(res.get('violations', ''))[:120])}")
        if good:
            ok.append(p)
    # 每个孔只补一层（够两层接上就行）：按孔去重，取第一个能连的层
    uniq = {}
    for p in ok:
        uniq.setdefault(p["from"]["id"], p)
    if not commit:
        return "\n".join(lines + [f"能补 {len(uniq)} 处。（只试了。commit=True 落线。）"])
    board().route({"mode": "mark", "routes": [p["route"] for p in uniq.values()]}, dry_run=False)
    pts = [p["from"]["at"] for p in uniq.values()] + [p["to"]["at"] for p in uniq.values()]
    rep = after_write("route", f"两孔组补连 {len(uniq)} 处", "两孔并排换层的第二个孔只接了一层，补短线让两孔都两层接上",
                      bbox_of(pts, 1.0), {p["net"] for p in uniq.values()})
    # 落线后回读：试布能连不等于落下去连上了（对齐线头可能把线头挪开）
    run_kpy(os.path.join(ANA, "via_layers.py"), snapshot(), out, "--nets", netre)
    still = [v for v in json.load(open(out, encoding="utf-8")) if v["id"] in uniq and len(v["layers"]) < 2]
    tail = f"补了 {len(uniq) - len(still)} 处" + (
        f"；回读还有 {len(still)} 个孔只接一层：{[(v['net'], v['at'], v['layers']) for v in still]}，要手动看" if still else "")
    return "\n".join(lines + [tail]) + "\n" + json.dumps(rep, ensure_ascii=False, indent=1)


@mcp.tool()
def zone_settings(net: str, why: str, clearance: float | None = None, min_thickness: float | None = None,
                  layers: list[str] | None = None) -> str:
    """改某个网的铺铜设置（不改形状）：clearance 铺铜到别的铜的间距（也是孔的让位圈），min_thickness 最细铜宽。
    layers 不给就改这个网的全部铺铜。改完重铺、跑 DRC。改设计规则类的东西要先得到用户同意。"""
    from google.protobuf.any_pb2 import Any as _Any
    zs = []
    for it in board().items([kc.en.KOT_PCB_ZONE]):
        z = kc.btp.Zone()
        it.Unpack(z)
        if z.type != kc.btp.ZT_COPPER or z.copper_settings.net.name != net:
            continue
        if layers and not any(kc.ra.layer_name(L) in layers for L in z.layers):
            continue
        if clearance is not None:
            z.copper_settings.clearance.value_nm = int(round(clearance * 1e6))
        if min_thickness is not None:
            z.copper_settings.min_thickness.value_nm = int(round(min_thickness * 1e6))
        zs.append(z)
    if not zs:
        return f"{net} 没有铺铜"

    def fn():
        anys = []
        for z in zs:
            a = _Any()
            a.Pack(z)
            anys.append(a)
        board().k.call(kc.ec.UpdateItems(header=board().header(), items=anys), kc.ec.UpdateItemsResponse)
    board()._commit(fn, f"agent: 改 {net} 铺铜设置")
    board().refill()
    rep = after_write("zone", f"改 {net} 铺铜 {len(zs)} 块：间距 {clearance} 最细 {min_thickness}", why,
                      [-1e3, 1e3, -1e3, 1e3], {net}, drc=True)
    return json.dumps({"改了": len(zs), **rep}, ensure_ascii=False, indent=1)


@mcp.tool()
def thermal_fix(commit: bool = False, width: float = 0.254, extra: float = 0.6) -> str:
    """热焊盘辐条不足（DRC starved_thermal）：焊盘被线和孔挤得只剩 0~1 根辐条接铺铜。从焊盘中心往外拉一根
    短线伸进铺铜，DRC 把这种线算一根辐条。每个焊盘按 8 个方向试，取第一个不碰别的铜、末端落在同网铺铜里的。"""
    import re as _re
    d = json.load(open(run_drc(), encoding="utf-8"))
    cv = board().cv
    to_b = lambda pos: ((pos["x"] * 1e6 - cv.ox) / 1e6, -(pos["y"] * 1e6 - cv.oy) / 1e6)
    pads_ = []
    for v in d["violations"]:
        if v["type"] != "starved_thermal":
            continue
        for i in v["items"]:
            m = _re.match(r"Pad (\S+) \[(.*?)\] of (\S+) on (.*)$", i["description"])
            if m:
                pads_.append({"ref": m.group(3), "num": m.group(1), "net": m.group(2), "at": to_b(i["pos"]),
                              "layer": "B.Cu" if "Bottom" in m.group(4) else "F.Cu"})
    if not pads_:
        return "没有辐条不足的焊盘"
    sp = snapshot()
    rows = run_kpy(os.path.join(TOOLS, "pads.py"), sp, "-10000,10000,-10000,10000")
    size = {}
    for ln in rows.splitlines():
        f = ln.split()
        mm = _re.search(r"\)\s+\S+.*\(([\d.]+),\s*([\d.]+)\)", ln)
        if len(f) >= 2 and mm:
            size[f[1]] = (float(mm.group(1)), float(mm.group(2)))
    lines, plans = [], []
    dirs = [(1, 0), (-1, 0), (0, 1), (0, -1), (0.7071, 0.7071), (-0.7071, 0.7071), (0.7071, -0.7071), (-0.7071, -0.7071)]
    # 先算每个方向的末端，一次查哪些末端落在同网铺铜里（伸不进铺铜的短线不算辐条，还是悬空线头）
    cands = []
    for p in pads_:
        w, h = size.get(f"{p['ref']}.{p['num']}", (0.6, 0.6))
        for ext in (extra, extra + 0.4, extra + 0.8):
            for dx, dy in dirs:
                L = (abs(dx) * w + abs(dy) * h) / 2 + ext
                cands.append((p, [round(p["at"][0] + dx * L, 4), round(p["at"][1] + dy * L, 4)]))
    pf, of = os.path.join(proj().dir, "in_fill_pts.json"), os.path.join(proj().dir, "in_fill.json")
    json.dump([{"net": p["net"], "layer": p["layer"], "at": e, "margin": width} for p, e in cands],
              open(pf, "w", encoding="utf-8"))
    run_kpy(os.path.join(ANA, "in_fill.py"), sp, pf, of)
    inside = json.load(open(of, encoding="utf-8"))
    for p in pads_:
        got = None
        for (q, end), ok in zip(cands, inside):
            if q is not p or not ok:
                continue
            rt = {"start": f"{p['ref']}.{p['num']}", "layer": p["layer"], "width": width, "waypoints": [end]}
            r = board().route({"mode": "mark", "routes": [rt]}, dry_run=True)[0]
            if r["status"] == "OK":
                got = rt
                break
        lines.append(f"{p['ref']}.{p['num']} {p['net']} {p['layer']}：" + (f"往 {got['waypoints'][0]} 拉一根" if got else "8 个方向、3 种长度都碰别的铜或伸不进铺铜"))
        if got:
            plans.append(got)
    if not commit or not plans:
        return "\n".join(lines + ["（只试了。commit=True 落线。）" if not commit else ""])
    board().route({"mode": "mark", "routes": plans}, dry_run=False)
    rep = after_write("route", f"热焊盘补辐条 {len(plans)} 处", "DRC 报 starved_thermal：从焊盘往铺铜拉短线当辐条",
                      bbox_of([q["waypoints"][0] for q in plans]), {p["net"] for p in pads_}, drc=True)
    left = sum(1 for v in json.load(open(os.path.join(proj().dir, "drc.json"), encoding="utf-8"))["violations"]
               if v["type"] == "starved_thermal")
    return "\n".join(lines + [f"补了 {len(plans)} 处，DRC 复查还剩 {left} 处"]) + "\n" + json.dumps(rep, ensure_ascii=False, indent=1)


@mcp.tool()
def impedance(layer: str, z0: float | None = None, zdiff: float | None = None, gap: float | None = None,
              width: float | None = None) -> str:
    """按叠层（设计意图 stackup.layers 优先，没有就读板子）算阻抗或反算线宽。用 KiCad 的传输线模型，
    和嘉立创计算器比约 ±3%。单端给 z0 反算线宽、或给 width 算 Z0；差分给 zdiff 和 gap 反算线宽、或给 width 和 gap 算。
    layer 如 "F.Cu"、"In2.Cu"。返回参考层、模型（微带/带状）和结果。"""
    sys.path.insert(0, ANA)
    import impedance as IMP
    import collections as _c
    stack = IMP.stackup_of(PCB, proj().intent())
    sp = snapshot()
    # 平面层：铺铜占板面一半以上的层（用官方 python 算，结果缓存）
    pl = os.path.join(proj().dir, "planes.json")
    run_kpy(os.path.join(ANA, "planes.py"), sp, pl)
    planes = set(json.load(open(pl, encoding="utf-8")))
    # 铺铜还没灌（布线前定线宽）时，按设计意图里标成平面的层算
    planes |= {L["name"] for L in proj().intent().get("layers", []) if L.get("use") == "plane"}
    g = IMP.geom_of(stack, layer, planes)
    out = {"层": layer, "模型": "微带线（外层）" if g["kind"] == "ms" else "带状线（内层）", "参考": g["ref"],
           "介质厚mm": round(g["h"], 4), "er": round(g["er"], 2)}
    if zdiff:
        s_ = gap or 0.2
        out.update(目标差分=zdiff, 间距=s_, 线宽=IMP.solve_w(lambda w: IMP.z_diff(g, w, s_), zdiff, 0.05, 1.0))
    elif z0:
        out.update(目标单端=z0, 线宽=IMP.solve_w(lambda w: IMP.z_single(g, w), z0, 0.05, 2.0))
    elif width and gap:
        out.update(线宽=width, 间距=gap, 差分阻抗=round(IMP.z_diff(g, width, gap), 1))
    elif width:
        out.update(线宽=width, 单端阻抗=round(IMP.z_single(g, width), 1))
    return json.dumps(out, ensure_ascii=False)


@mcp.tool()
def ref_plane(nets: str | None = None, min_void: float = 0.5) -> str:
    """关键信号（意图里的差分对、总线、射频）的参考平面：线正下方最近平面层有没有铜、有没有跨分割（地到电源、
    主地到隔离地）。常见原因是一列孔的让位圈连成长缝。返回总量和最长的几处，同时记警告（第 8 阶段起）。"""
    sp = snapshot()
    out = os.path.join(proj().dir, "ref_plane.json")
    args = [os.path.join(ANA, "ref_plane.py"), sp, intent_file(), out, "--min-void", min_void]
    if nets:
        args += ["--nets", nets]
    txt = run_kpy(*args)
    return txt


@mcp.tool()
def power_trunk(net: str, why: str, layer: str = "In4.Cu", width: float = 0.762, commit: bool = False,
                mode: str = "walk") -> str:
    """电源主干：把这个网在 layer 上的所有接入孔（两孔组算一个点）用最小生成树连起来，每条边用
    RouteTracks 在 layer 上走 width 宽的线（walk 模式自己绕障碍）。符合宗旨“主干一层到底”。
    先 commit=False 看每条边能不能走、多长；走不通的边要自己看图想办法（改孔位、换路）。
    主干长度 / 树总长 > 1.5 的边说明绕得厉害，要看。"""
    rows = [r for r in board().tracks_and_vias(net) if r[1] == "via"]
    if len(rows) < 2:
        return f"{net} 能用的孔不到 2 个"
    pts = [r[4] for r in rows]
    # 两孔组并成一个点（1.2 mm 内）；每个点记一个孔的 id，布线两头锚在孔上
    nodes = []
    for r in rows:
        for n_ in nodes:
            if math.dist(r[4], n_[0][4]) < 1.2:
                n_.append(r)
                break
        else:
            nodes.append([r])
    reps = [n_[0][4] for n_ in nodes]
    ids = [n_[0][0] for n_ in nodes]
    # Prim 最小生成树
    inside, edges = {0}, []
    while len(inside) < len(reps):
        best = min(((math.dist(reps[i], reps[j]), i, j) for i in inside for j in range(len(reps)) if j not in inside))
        edges.append(best)
        inside.add(best[2])
    routes = [{"start": {"item": ids[i], "at": list(reps[i])}, "end": {"item": ids[j], "at": list(reps[j])},
               "layer": layer, "width": width} for _, i, j in edges]
    # 一条边走不通就换窄一点（孔旁常卡在宽线的边上），再不行换这组的另一个孔
    done, res = [], []
    for (_, i, j), rt in zip(edges, routes):
        got = None
        for w in [width] + [x for x in (0.508, 0.381) if x < width]:
            for si in nodes[i]:
                for ej in nodes[j]:
                    cand = dict(rt, width=w, start={"item": si[0], "at": list(si[4])}, end={"item": ej[0], "at": list(ej[4])})
                    r = board().route({"mode": mode, "routes": done + [cand]}, dry_run=True)[-1]
                    if r["status"] == "OK":
                        got = (cand, r)
                        break
                if got:
                    break
            if got:
                break
        if got:
            done.append(got[0])
            res.append(dict(got[1], width=got[0]["width"]))
        else:
            res.append(dict(r, width=None))
    if commit and done:
        board().route({"mode": mode, "routes": done}, dry_run=False)
    lines = [f"{net}：{len(pts)} 个孔并成 {len(reps)} 个接入点，树 {len(edges)} 条边，直线总长 {sum(e[0] for e in edges):.1f} mm"]
    bad = 0
    for (d, i, j), r in zip(edges, res):
        ratio = r["length_mm"] / d if d > 0 and r["length_mm"] else 0
        flag = "" if r["status"] == "OK" and ratio < 1.5 else "  ← 看一下"
        bad += bool(flag)
        wtxt = f" 宽 {r['width']}" if r.get("width") and r["width"] != width else ""
        lines.append(f"  {reps[i]} → {reps[j]} 直线 {d:.1f} 走 {r['length_mm']:.1f} {r['status']}{wtxt} {r.get('failure') or ''}{flag}")
    if not commit:
        lines.append("（只试了。commit=True 落线。）")
        return "\n".join(lines)
    rep = after_write("route", f"电源主干 {net}@{layer}", why, bbox_of(reps, 1.0), {net})
    return "\n".join(lines) + "\n" + json.dumps(rep, ensure_ascii=False, indent=1)


@mcp.tool()
def list_items(net: str, box: list[float] | None = None) -> str:
    """列某网的线和孔（id、层、起止点、宽），用来删改。"""
    rows = board().tracks_and_vias(net)
    if box:
        rows = [r for r in rows if any(box[0] <= p[0] <= box[1] and box[2] <= p[1] <= box[3] for p in (r[4], r[5]))]
    return "\n".join(f"{r[0]} {r[1]:5s} {r[3]:7s} {r[4]} -> {r[5]} w{r[6]}" for r in rows) or "没有"


@mcp.tool()
def set_width(ids: list[str], width: float, why: str, commit: bool = False) -> str:
    """改已有线的线宽（不动走向），用于按载流/阻抗加宽或收窄。ids 是 list_items 给的线 id（可只写前 8 位）。
    先跑一次 DRC 做基线，改宽后再跑：这些线所在的网多出铜类 DRC 问题（撞别的铜）就整批改回原宽并列出撞了什么；
    commit=False 时无论结果都改回（只试）。加宽撞铜时，换成稍窄的宽度、或删了按新路线重画。"""
    rows = [r for r in board().tracks_and_vias() if r[1] == "track"]
    want = [r for r in rows if any(r[0] == i or r[0].startswith(i) for i in ids)]
    if not want:
        return "没找到这些线（id 从 list_items 取）"
    keep = {r[0] for r in want}
    objs = []
    for it in board().items([kc.en.KOT_PCB_TRACE]):
        t = kc.btp.Track()
        it.Unpack(t)
        if t.id.value in keep:
            objs.append(t)
    old_w = {t.id.value: t.width.value_nm for t in objs}
    nets = {t.net.name for t in objs}
    from google.protobuf.any_pb2 import Any as _Any

    def put(widths, msg):
        def fn():
            anys = []
            for t in objs:
                t.width.value_nm = widths[t.id.value]
                a = _Any()
                a.Pack(t)
                anys.append(a)
            board().k.call(kc.ec.UpdateItems(header=board().header(), items=anys), kc.ec.UpdateItemsResponse)
        board()._commit(fn, msg)
    box = bbox_of([p for r in want for p in (r[4], r[5])])
    snapshot()
    base = {x["key"] for x in drc_copper_issues([-1e4, 1e4, -1e4, 1e4])}
    put({k: int(round(width * 1e6)) for k in old_w}, f"agent: 改线宽 {width}")
    snapshot()
    now_ = drc_copper_issues([-1e4, 1e4, -1e4, 1e4])
    hit = [x for x in now_ if x["key"] not in base and set(x.get("_nets", [])) & nets]
    if hit or not commit:
        put(old_w, "agent: 改回线宽")
        board().refill()
        head = {"结果": ("撞铜，已整批改回" if hit else "只试，已改回"), "线": len(objs), "网": sorted(nets),
                "新铜类问题": [f"{x['kind']} @{x['at']} {x['detail'][:120]}" for x in hit]}
        return json.dumps(head, ensure_ascii=False, indent=1)
    rep = after_write("route", f"改线宽 {len(objs)} 段 → {width} mm {sorted(nets)}", why, box, nets, drc=False)
    return json.dumps({"结果": "已改", "线": len(objs), "网": sorted(nets), **rep}, ensure_ascii=False, indent=1)


@mcp.tool()
def delete_items(ids: list[str], why: str, keep_orphan_vias: bool = False) -> str:
    """按 id 删线、孔（id 从 list_items 取）。回头改的时候用。
    删掉线以后什么都不连的孔会一起删掉（不然 KiCad 会把它们的网改掉，常变成 GND）；
    要留着孔接着用就 keep_orphan_vias=True（马上从孔接线，否则孔会被改网）。"""
    rows = {r[0]: r for r in board().tracks_and_vias()}
    ids = [i for i in ids if i in rows] + [i for i in ids if i not in rows]
    nets = {rows[i][2] for i in ids if i in rows}
    uf = os.path.join(proj().dir, "unconn.json")

    def unc(sp):
        run_kpy(os.path.join(ANA, "unconn.py"), sp, uf, *sorted(n for n in nets if n))
        return json.load(open(uf, encoding="utf-8"))
    sp = snapshot()
    before = unc(sp) if nets else {}
    orphans = []
    if not keep_orphan_vias:
        idf, of = os.path.join(proj().dir, "del_ids.json"), os.path.join(proj().dir, "orphans.json")
        json.dump(ids, open(idf, "w", encoding="utf-8"))
        run_kpy(os.path.join(ANA, "orphans.py"), sp, idf, of)
        orphans = [i for i in json.load(open(of, encoding="utf-8")) if i not in ids]
    pts = [p for i in ids + orphans if i in rows for p in (rows[i][4], rows[i][5])]
    n = board().delete(ids + orphans, "agent: 删除")
    rep = after_write("delete", f"删除 {n} 个（含孤孔 {len(orphans)}）", why, bbox_of(pts) if pts else [-1, 1, -1, 1], nets)
    # 删线常常是为了重布，删断一会儿没关系，但要让 agent 一眼看到，别忘了接回去
    after = unc(snapshot()) if nets else {}
    broke = {k: after.get(k, 0) - before.get(k, 0) for k in after if after.get(k, 0) > before.get(k, 0)}
    head = {}
    if broke:
        head["删断了"] = (f"{'、'.join(f'{k} 多了 {v} 处没连上' for k, v in broke.items())}。"
                         "要马上重布接回去；接不回就把删掉的线按原样重画（list_items 前后对照）")
        proj().log(f"删线后断网：{broke}")
    return json.dumps({**head, "删了": n, "其中跟着删的孤孔": len(orphans), **rep}, ensure_ascii=False, indent=1)


@mcp.tool()
def gnd_stitch(box: list[float], net: str = "GND", commit: bool = False, pitch: float = 2.5) -> str:
    """按规则批量打地孔：IC 地脚和去耦电容地端 1 mm 内、信号换层孔 1 mm 内、铺铜里按 pitch 网格。
    避开别的网、专用通道和 IC 信号脚出线区。commit=False 只算出清单和数量。地孔不逐个讨论，
    报告里一句话说清数量即可。"""
    board().refill()
    sp = snapshot()
    out = os.path.join(proj().dir, "gnd.json")
    r = json.load(open(rules_file(), encoding="utf-8"))
    clr_map = json.dumps(r.get("clearance_overrides", {}))
    txt = run_kpy(os.path.join(ANA, "gnd_stitch.py"), sp, intent_file(), plan_file(), out,
                  f"--box={','.join(map(str, box))}", "--net", net, "--pitch", pitch, "--clr-map", clr_map)
    if not commit:
        return txt + "\n（只算了，没落板。commit=True 落板。）"
    vs = json.load(open(out, encoding="utf-8"))["vias"]
    if not vs:
        return txt
    dia, drill = r.get("gnd_via", [0.4572, 0.254])
    # 落板前后各跑一次 DRC，只看新冒出来的问题：牵涉新孔的间距/短路删掉；未连接变多（铺铜被切成孤岛）时，
    # 删掉新冒出来的未连接项附近的新孔。新孔按位置认（创建后 KiCad 可能换 id）。
    COPPER = ("clearance", "hole_clearance", "hole_to_hole", "shorting_items", "tracks_crossing", "copper_edge_clearance")
    cv = board().cv
    to_b = lambda pos: ((pos["x"] * 1e6 - cv.ox) / 1e6, -(pos["y"] * 1e6 - cv.oy) / 1e6)

    def drc_state():
        d = json.load(open(run_drc(), encoding="utf-8"))
        bad = {}
        for v in d["violations"]:
            if v["type"] in COPPER:
                k = (v["type"],) + tuple(sorted(i["description"] + str(round(i["pos"]["x"], 3)) + str(round(i["pos"]["y"], 3))
                                                for i in v["items"]))
                bad[k] = [i.get("uuid") for i in v["items"]]
        un = {}
        for u in d.get("unconnected_items", []):
            k = tuple(sorted(i["description"] + str(round(i["pos"]["x"], 3)) for i in u["items"][:2]))
            un[k] = [to_b(i["pos"]) for i in u["items"][:2]]
        return bad, un
    before_v = {x[0] for x in board().tracks_and_vias(net) if x[1] == "via"}
    bad0, un0 = drc_state()
    board().add_vias([{"net": v["net"], "at": v["at"], "diameter": dia, "drill": drill} for v in vs], "agent: 地孔")
    board().refill()
    planned = [tuple(v["at"]) for v in vs]
    new_rows = {x[0]: x for x in board().tracks_and_vias(net) if x[1] == "via" and x[0] not in before_v
                and any(math.dist(x[4], p) < 0.002 for p in planned)}
    new_ids = set(new_rows)
    bad1, un1 = drc_state()
    drop = set()
    pos_of = {vid: x[4] for vid, x in new_rows.items()}
    for k, ids in bad1.items():
        if k not in bad0:
            drop |= set(ids) & new_ids
    # 按 uuid 认不上的，按位置认：新孔离这条问题的任一对象位置 0.01 mm 内
    d_last = json.load(open(os.path.join(proj().dir, "drc.json"), encoding="utf-8"))
    for v in d_last["violations"]:
        if v["type"] in COPPER:
            for i in v["items"]:
                if "Via" in i["description"]:
                    p = to_b(i["pos"])
                    drop |= {vid for vid, q in pos_of.items() if math.dist(p, q) < 0.01}
    new_un = [pts for k, pts in un1.items() if k not in un0]
    for vid, x in new_rows.items():
        if any(math.dist(x[4], p) < 1.5 for pts in new_un for p in pts):
            drop.add(vid)
    if drop:
        board().delete(sorted(drop), "agent: 删掉出问题的地孔")
        board().refill()
    # 删完再复查：一次 DRC 里没报全的（全板一次打几十个孔时见过漏报），按位置再删，最多再查两轮
    for _ in range(2):
        left = {vid: q for vid, q in pos_of.items() if vid not in drop}
        d2 = json.load(open(run_drc(), encoding="utf-8"))
        more = set()
        for v in d2["violations"]:
            if v["type"] in COPPER:
                for i in v["items"]:
                    if "Via" in i["description"]:
                        p = to_b(i["pos"])
                        more |= {vid for vid, q in left.items() if math.dist(p, q) < 0.01}
        if not more:
            break
        board().delete(sorted(more), "agent: 删掉出问题的地孔（复查）")
        board().refill()
        drop |= more
    kept = len(new_ids) - len(drop)
    proj().log(f"地孔 {kept} 个 @ {box}（算出 {len(vs)}，删掉出问题的 {len(drop)}）", "按规则批量", txt)
    return txt + f"\n落了 {len(vs)} 个，DRC 复查删掉牵涉间距/短路/孤岛的 {len(drop)} 个，留下 {kept} 个，已重铺。"


@mcp.tool()
def place(moves: list[str], why: str, commit: bool = False) -> str:
    """挪/转器件（API MoveFootprints）。写法同 tools/place.py：["U10:0,-1", "R59@28.4,-6.0", "U10:0,0/90"]。
    commit=False 只试，报新冲突。"""
    import re as _re
    env = dict(os.environ, KICAD_API_SOCKET=SOCKET, PYTHONIOENCODING="utf-8")
    refs = {_re.split(r"[:@/]", m)[0] for m in moves}

    def pad_pts():
        pts_ = []
        pos = run_kpy(os.path.join(TOOLS, "pads.py"), snapshot(), "-10000,10000,-10000,10000")
        for ln in pos.splitlines():
            f = ln.split()
            if len(f) >= 2 and f[1].split(".")[0] in refs:
                mm = _re.search(r"\(\s*([-\d.]+),\s*([-\d.]+)\)", ln)
                if mm:
                    pts_.append((float(mm.group(1)), float(mm.group(2))))
        return pts_
    # 挪之前的位置也要进检查框：旧位置上的警告（去耦距离等）挪走后才能复查关掉
    old_pts = pad_pts() if commit else []
    args = [sys.executable, os.path.join(TOOLS, "place.py"), *moves] + (["--commit"] if commit else [])
    r = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", env=env)
    txt = r.stdout + r.stderr
    applied = commit and r.returncode == 0 and "已落到板子上" in r.stdout
    if commit and not applied:
        txt = ("【未落板】有冲突（或出错），器件都没动。看下面的冲突换位置，或先挪开挡路的件；"
               "确要压着冲突落下，要在 tools/place.py 加 --allow（不建议）。\n") + txt
    # 板内、占位重叠、飞线长度：API 只查铜冲突，这些离线算（试和落都算）
    pc_issues = []
    if r.returncode == 0:
        try:
            pc = _place_check(moves, applied)
            pc_issues = pc["issues"]
            txt += "\n" + _place_summary(pc)
        except Exception as e:   # noqa: BLE001
            txt += f"\n布局检查没跑成：{e}"
    if not applied:
        return txt
    # 挪件也和别的写操作一样：清碎线、检查、跑 DRC、记警告。框取挪动的器件挪前挪后的焊盘
    pts = old_pts + pad_pts()
    rep = after_write("place", f"挪件 {moves}", why, bbox_of(pts) if pts else [-1e3, 1e3, -1e3, 1e3], set(), drc=True)
    if pc_issues:
        new = proj().add_warnings(pc_issues, "place")
        rep["布局新警告"] = [f"#{w['id']} {w['detail']}" for w in new]
    return txt + "\n" + json.dumps(rep, ensure_ascii=False, indent=1)


def _place_check(moves, after_commit, all_parts=False):
    """跑 ana/place_check.py。after_commit 时板子已经挪好，只查这些器件，不再在内存里挪
    （挪前飞线长度这时已拿不到，前后两个数相同）。"""
    import re as _re
    out = os.path.join(proj().dir, "place_check.json")
    if after_commit:
        mv = [_re.split(r"[:@/]", m)[0] + ":0,0" for m in moves]
    else:
        mv = list(moves)
    run_kpy(os.path.join(ANA, "place_check.py"), snapshot(), out, *mv, *(["--all"] if all_parts else []))
    return json.load(open(out, encoding="utf-8"))


def _place_summary(pc):
    lines = [f"布局检查：板内/重叠问题 {len(pc['issues'])} 处；相关网飞线总长 {pc['ratsnest_before']} → {pc['ratsnest_after']} mm"]
    if "board_ratsnest" in pc:
        lines.append(f"  全板飞线总长（去 GND 和超过 40 脚的大网）{pc['board_ratsnest']} mm")
    if pc["offboard"]:
        lines.append(f"  还在板外的器件 {len(pc['offboard'])} 个：{' '.join(pc['offboard'][:60])}")
    for it in pc["issues"][:30]:
        lines.append(f"  [{it['kind']}] {it['detail']} @{it['at']}")
    ch = pc.get("nets_changed") or []
    if ch:
        pick = ch[:5] + ch[-5:] if len(ch) > 10 else ch
        lines.append("  变化最大的网（挪前→挪后 mm）：" + "；".join(f"{n} {a}→{b}" for n, a, b in pick))
    return "\n".join(lines)


@mcp.tool()
def place_check() -> str:
    """全板布局检查：所有器件是否在板框内、不压挖孔（锁定的接插件不查越界）、同面占位是否重叠、
    还有哪些器件在板外，以及全板飞线总长（去 GND 和超过 40 脚的大网）。结果记进警告账本。布局过门前必须跑。"""
    pc = _place_check([], False, all_parts=True)
    new = proj().add_warnings(pc["issues"], "place_check")
    gone = proj().close_warnings({it["key"] for it in pc["issues"]}, {"place_outside", "place_overlap"}, "place_check",
                                 board_wide=("place_outside", "place_overlap"))
    return _place_summary(pc) + f"\n新记警告 {len(new)}，消失 {gone}"


# ======================= 检查、警告、阶段门 =======================

@mcp.tool()
def check(box: list[float] | None = None) -> str:
    """在框里（不给就全板）重新跑规矩 + 意图检查，更新警告账本。"""
    if box is None:
        box = [-1000, 1000, -1000, 1000]
    kinds = stage_kinds()
    close_unchecked(kinds)
    issues = check_box(box, kinds)
    # 全板 DRC 的铜类问题也一起查（只跑一次，结果同时用来关掉已经不在的旧 drc 警告）
    issues += drc_copper_issues(box)
    new = proj().add_warnings(issues, "check")
    gone = proj().close_warnings({i["key"] for i in issues}, set(kinds) | {"rule:*", "power_single_via", "drc:*"},
                                 f"check {box}", box=box, board_wide=BOARD_WIDE)
    import collections
    return json.dumps({"问题": dict(collections.Counter(i["kind"] for i in issues)), "新记警告": len(new),
                       "消失": gone, "未处理总数": len(proj().open_warnings())}, ensure_ascii=False)


@mcp.tool()
def warnings(only_open: bool = True, kind: str | None = None) -> str:
    """列警告账本。"""
    w = proj().open_warnings() if only_open else proj().warnings()
    if kind:
        w = [x for x in w if x["kind"] == kind]
    return "\n".join(f"#{x['id']} [{x['status']}] {x['kind']} {x['net']} {x['at']} {x['detail']}" for x in w) or "没有"


@mcp.tool()
def waive(warning_id: int, reason: str, user_quote: str = "") -> str:
    """申请例外：这条警告不改，写清理由。没有 user_quote 时只标成“待用户批准”，过门前要用户批；
    用户已经明确同意时，user_quote 填用户原话，直接标成已批准。"""
    if user_quote.strip():
        proj().resolve(warning_id, "waived", reason, f"用户：{user_quote}")
        return "已按用户同意标为例外"
    w = proj().warnings()
    for x in w:
        if x["id"] == warning_id:
            x.update(status="waiver_requested", how=reason)
    proj()._save(proj().p_warn, w)
    return "已标为待用户批准"


@mcp.tool()
def gate_submit(stage: int, summary: str) -> str:
    """本阶段做完，交用户确认：汇总出口自查、未处理警告、待批例外。返回要交给用户的材料。
    出图证据要另外用 view 给用户看。"""
    p = proj()
    s = p.stage(stage)
    ow = p.open_warnings(stage)
    pending = [x for x in ow if x["status"] == "waiver_requested"]
    open_ = [x for x in ow if x["status"] == "open"]
    p.set_stage(stage, status="awaiting_confirm", summary=summary)
    p.log(f"第 {stage} 阶段交确认", summary)
    lines = [f"第 {stage} 阶段《{s['name']}》交确认", summary, "出口自查："]
    lines += [f"  [{c['result'] or '待查'}] {c['item']}  {c['value'] or ''}" for c in s["exit_checks"]]
    if open_:
        lines.append(f"还有 {len(open_)} 条未处理警告，不能过门：" +
                     "; ".join(f"#{x['id']} {x['kind']} {x['net']}" for x in open_[:12]))
    if pending:
        lines.append(f"待用户批准的例外 {len(pending)} 条：" +
                     "; ".join(f"#{x['id']} {x['kind']} {x['net']}：{x.get('how', '')}" for x in pending[:12]))
    return "\n".join(lines)


@mcp.tool()
def gate_check(stage: int, item_prefix: str, result: str, value: str = "", evidence: str = "") -> str:
    """填一项出口自查：result 为 pass/fail/na，value 写实测值，evidence 写证据位置。"""
    proj().set_check(stage, item_prefix, result, value, evidence)
    return "已记"


@mcp.tool()
def gate_confirm(stage: int, user_quote: str) -> str:
    """用户确认过门。只能在用户明确说同意之后调用，user_quote 填用户原话。
    有未处理警告或未批准的例外时拒绝。"""
    if not user_quote.strip():
        return "过门要附用户原话。"
    p = proj()
    ow = p.open_warnings(stage)
    if ow:
        return f"不能过门：还有 {len(ow)} 条未处理/待批准的警告（{[x['id'] for x in ow[:15]]}）。"
    p.set_stage(stage, status="done", confirmed={"by": user_quote, "at": state.now(), "revision": None})
    p.log(f"第 {stage} 阶段过门", user_quote)
    nxt = p.current_stage()
    return f"第 {stage} 阶段已确认。下一阶段：{nxt['id']} {nxt['name']}" if nxt else "全部阶段已确认。"


@mcp.tool()
def stage_inherit(stage: int, reason: str, user_quote: str) -> str:
    """接手已有板子时，某阶段沿用现状（比如布局已定、只做布线），标成已完成。要用户原话。"""
    if not user_quote.strip():
        return "沿用某阶段要附用户原话。"
    proj().set_stage(stage, status="done", inherited=reason,
                     confirmed={"by": user_quote, "at": state.now(), "revision": None})
    proj().log(f"第 {stage} 阶段沿用现状", reason + "；用户：" + user_quote)
    nxt = proj().current_stage()
    return f"已标沿用。当前阶段：{nxt['id']} {nxt['name']}" if nxt else "全部阶段已完成"


@mcp.tool()
def note(what: str, why: str = "") -> str:
    """记一条日志：决定、理由、放弃的方案。换会话、换人时靠它接着做。"""
    proj().log(what, why)
    return "已记"


if __name__ == "__main__":
    mcp.run()
