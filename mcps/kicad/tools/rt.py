"""route_api.py 的短命令版，给我一根一根试用：
  rt.py plan.json [--commit]       默认只试；--commit 落线
输出一行一根：状态、长度、段/孔数、冲突（前 4 个）或失败原因。完整结果写 <plan>.out.json
"""
import json, os, subprocess, sys, time

here = os.path.dirname(os.path.abspath(__file__))
plan = sys.argv[1]
commit = "--commit" in sys.argv
out = os.path.splitext(plan)[0] + ".out.json"
args = [os.path.join(here, "..", "venv", "Scripts", "python.exe"), os.path.join(here, "route_api.py"), plan, "-o", out]
if not commit:
    args.append("--dry-run")
if commit:
    import flowui
    names = []
    try:
        names = [str(x.get("comment", ""))[:24] for x in json.load(open(plan, encoding="utf-8"))["routes"]]
    except Exception:
        pass
    flowui.report("route", f"落线 {os.path.basename(plan)}：" + "；".join(n for n in names if n)[:120])
t = time.time()
r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", env=dict(os.environ, PYTHONIOENCODING="utf-8"))
if r.returncode:
    print(r.stderr[-1500:]); sys.exit(1)
print(f"{'落线' if commit else '试布'} {(time.time() - t) * 1000:.0f} ms")
for x in json.load(open(out, encoding="utf-8")):
    v = x.get("violations", [])
    vs = "; ".join(f"{a['kind']}:{a['net']}{'@' + a['footprint'] if a['footprint'] else ''}/{a['layer']} "
                   f"{a['at']} {a['actual_mm']}<{a['required_mm']}" for a in v[:4])
    print(f"  {str(x['start'])[:28]:28s} → {str(x['end'])[:28]:28s} {x['status']:10s} 长 {x['length_mm']:6.2f} "
          f"段 {len(x['segments'])} 孔 {len(x['vias'])}  {vs}{x.get('failure', '')[:120]}")
