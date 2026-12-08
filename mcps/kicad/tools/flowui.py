"""告诉 KiCad 现在在做哪一步（API SetAgentFlow），PCB 编辑器右边的“Agent Flow”面板会画成流程图。
  flowui.py STAGE "在做什么" [--note "为什么换到这一步"] [--progress 0.42] [--back]
  flowui.py show                      打印现在的状态和经过
  flowui.py sync                      按 flow.py 的进度和待做复盘更新面板（check.sh 最后会调）
STAGE 是 look/place/route/check/review（看现状/布局/布线/验收/复盘）。
往前面的步骤走（比如复盘 → 布局）会自动标成“回头改”，也可以用 --back 指定。
其它脚本用 report(stage, task, note=..., progress=...)，连不上 KiCad 时什么都不做，不影响主流程。
"""
import argparse, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import route_api as ra
from board import board_commands_pb2 as bc

STAGES = [("look", "看现状"), ("place", "布局"), ("route", "布线"), ("check", "验收"), ("review", "复盘")]
ORDER = {k: i for i, (k, _) in enumerate(STAGES)}


def _call(req):
    k = ra.KiCad(ra.DEFAULT_SOCKET)
    k.sock.recv_timeout = 3000
    req.board.CopyFrom(k.board())
    return k.call(req, bc.AgentFlowState)


def report(stage="", task="", note="", progress=None, back=None):
    """报告阶段；失败返回 None（不抛异常）"""
    try:
        cur = _call(bc.GetAgentFlow()).stage
        if back is None:
            back = bool(stage and cur and stage != cur and ORDER.get(stage, 99) < ORDER.get(cur, -1) and cur != "look")
        req = bc.SetAgentFlow(stage=stage, task=task, note=note, back=back)
        req.stages.extend(bc.AgentFlowStage(id=i, label=l) for i, l in STAGES)
        if progress is not None:
            req.progress = progress
        return _call(req)
    except Exception:
        return None


def show(st):
    lab = {s.id: s.label for s in st.stages}
    print(f"现在：{lab.get(st.stage, st.stage)}  {st.task}  进度 {st.progress:.1%}  {'面板已显示' if st.shown else '没有编辑器窗口显示'}")
    for e in st.history[-15:]:
        fr = getattr(e, "from")
        print(f"  {e.time}  {lab.get(fr, fr) or '开始'} → {lab.get(e.to, e.to)}{'（回头改）' if e.back else ''}  {e.note}")


def sync():
    """按 flow.py 记下的状态更新面板：有待做的复盘就切到“复盘”，否则只更新进度"""
    import json
    p = os.path.join(os.environ.get("KW_DIR") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "board"), "flow.json")
    st = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else {}
    prog = st.get("progress")
    if st.get("pending"):
        step = os.path.basename(st["pending"]).split("_")[-1].split(".")[0]
        return report("review", f"复盘 {step}%：8 条宗旨逐条答，该回头改的先改", note=f"进度到 {step}% 档", progress=prog)
    return report("", f"还差 {st.get('left', '?')} 个连接", progress=prog)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "sync":
        st = sync()
        if st is not None:
            show(st)
        sys.exit(0)
    if len(sys.argv) > 1 and sys.argv[1] == "show":
        st = _call(bc.GetAgentFlow()); show(st); sys.exit(0)
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=[k for k, _ in STAGES]); ap.add_argument("task", nargs="?", default="")
    ap.add_argument("--note", default=""); ap.add_argument("--progress", type=float); ap.add_argument("--back", action="store_true")
    a = ap.parse_args()
    st = report(a.stage, a.task, a.note, a.progress, True if a.back else None)
    if st is None:
        sys.exit("连不上 KiCad")
    show(st)
