"""布线规则流：按进度每过 10% 停下来，按全部宗旨复盘一遍。KiCad 自带 python 运行。
  flow.py status                看进度；到了新的 10% 档就生成复盘单（drc_tmp/review/review_NN.md），并提示先复盘
  flow.py done "复盘结论"       复盘做完，记下结论（board/flow_log.md），放行到下一个 10%
进度 = 1 - 非 GND 未连接数 / 非 GND 应连接数（应连接数 = 每个网焊盘数 - 1 之和）。
未连接数取 tools/check.sh 最近一次的 DRC 结果 drc_tmp/now/now.json，所以先跑 check.sh 再跑这个。
"""
import collections, datetime, json, os, re, subprocess, sys
import pcbnew

ROOT = os.environ.get("KICAD_WORK_DIR", ".")
# 换工程：KW_DIR 工程目录、KW_TMP 临时目录、KW_GND 不计进度的地网（正则）
PROJ = os.environ.get("KW_DIR", os.path.join(ROOT, "board"))
TMP = os.environ.get("KW_TMP", f"{ROOT}/drc_tmp")
GND_RE = re.compile(os.environ.get("KW_GND", "^GND$"))
# KW_SCOPE：只算这个文件里列出的网（json 数组）；KW_STEP：每多少个百分点复盘一次，默认 10
SCOPE = set(json.load(open(os.environ["KW_SCOPE"], encoding="utf-8"))) if os.environ.get("KW_SCOPE") else None
STEP = int(os.environ.get("KW_STEP", "10"))
# KW_REGION：只算这些框里的（json 文件，[[x0,x1,y0,y1],...]，板内坐标 mm）：焊盘在框里才计数，未连接两头都在框里才算
REGION = json.load(open(os.environ["KW_REGION"], encoding="utf-8")) if os.environ.get("KW_REGION") else None
BOARD = f"{TMP}/cur.kicad_pcb"
DRC = f"{TMP}/now/now.json"
STATE = f"{PROJ}/flow.json"
LOG = f"{PROJ}/flow_log.md"
REVIEW = f"{TMP}/review"
PY = sys.executable

CHECKLIST = [
    ("电源主干一层", "每个电源网的主干是不是留在一层？主干占比低的，是迫不得已还是可以收回到一层？"),
    ("分支两孔", "给电路供电的分支换层处是不是两个孔？单孔的逐个看：补孔，还是有理由（检测线、盘中孔）写进 accept？"),
    ("信号少孔", "孔多的信号线，能不能同层走完？"),
    ("少绕路", "绕得远的线，打一个孔能不能省掉绕路？是不是前面的线或器件挡着？"),
    ("总线并排", "SPI/SDIO/I2C/串口/CAN 各组是不是同一层、挨着走、孔数一致？散开的能不能收拢？"),
    ("用户规矩", "45°、90° 只在 T 接头、无锐角、线头在焊盘/孔中心、无碎线、线宽、不走 IC 肚子底下、不贴脚、孔 0.4/0.3：有没有新出现的？"),
    ("回头改", "前面布的线、定的局，有没有现在看来该改的？换层、改道、挪器件能不能让剩下的线更好走？列出要改的和预计收益。"),
    ("剩下的", "剩下没连的线，各自卡在哪里？下一个 10% 先做哪些？"),
]


def progress():
    b = pcbnew.LoadBoard(BOARD)
    o = b.GetDesignSettings().GetAuxOrigin()
    def inreg(x, y):  # KiCad mm 坐标
        if REGION is None:
            return True
        x, y = x - o.x / 1e6, -(y - o.y / 1e6)
        return any(x0 <= x <= x1 and y0 <= y <= y1 for x0, x1, y0, y1 in REGION)
    n_pads = collections.Counter()
    for fp in b.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname() and not GND_RE.search(p.GetNetname()) and (SCOPE is None or p.GetNetname() in SCOPE) and inreg(p.GetPosition().x / 1e6, p.GetPosition().y / 1e6):
                n_pads[p.GetNetname()] += 1
    total = sum(c - 1 for c in n_pads.values() if c >= 2)
    d = json.load(open(DRC, encoding="utf-8"))
    un = collections.Counter()
    for u in d.get("unconnected_items", []):
        m = re.search(r"\[(.*?)\]", u["items"][0]["description"])
        if m and m.group(1) and not GND_RE.search(m.group(1)) and (SCOPE is None or m.group(1) in SCOPE) and all(inreg(i["pos"]["x"], i["pos"]["y"]) for i in u["items"][:2]):
            un[m.group(1)] += 1
    left = sum(un.values())
    return 1 - left / total if total else 1.0, total, left, un


def load_state():
    return json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {"reviewed": -1, "pending": None}


def run(args):
    r = subprocess.run([PY] + args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return "\n".join(l for l in r.stdout.splitlines() if "leak" not in l)


cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
st = load_state()
if cmd == "status":
    pct, total, left, un = progress()
    step = int(pct * 100 + 1e-6) // STEP * STEP
    print(f"进度 {pct:.1%}（非 GND 应连接 {total}，还差 {left}）；上次复盘到 {st['reviewed']}% 档")
    st["progress"] = pct; st["left"] = left
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    if st.get("pending") is not None:
        print(f"还有一份没做完的复盘：{st['pending']}，先复盘，再 flow.py done \"结论\"")
        sys.exit(2)
    if step > st["reviewed"]:
        os.makedirs(REVIEW, exist_ok=True)
        path = f"{REVIEW}/review_{step:02d}.md"
        rc = run([f"{ROOT}/tools/rulecheck.py", BOARD, "--rules", f"{PROJ}/rules.json", "--max", "6"] +
                 (["--base", f"{TMP}/base/rc.json"] if os.path.exists(f"{TMP}/base/rc.json") else []))
        pr = run([f"{ROOT}/tools/principles.py", BOARD, "--rules", f"{PROJ}/rules.json",
                  "--unconnected", DRC, "--max", "8"])
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"# 复盘 {step}%（{datetime.datetime.now():%Y-%m-%d %H:%M}）\n\n")
            f.write(f"进度 {pct:.1%}，非 GND 还差 {left} 个连接：{', '.join(f'{k}×{v}' for k, v in un.most_common())}\n\n")
            f.write("## 逐条回答（每条都要答，答“没问题”也要写依据）\n\n")
            for i, (k, q) in enumerate(CHECKLIST, 1):
                f.write(f"{i}. **{k}**：{q}\n   - 答：\n")
            f.write("\n## 规矩检查\n\n```\n" + rc + "\n```\n\n## 宗旨检查\n\n```\n" + pr + "\n```\n")
        st["pending"] = path
        json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"到 {step}% 档了，复盘单：{path}")
        print("先逐条复盘（该回头改的就改），再 flow.py done \"结论\"")
        sys.exit(2)
    print("还没到下一个 10% 档，接着做")
elif cmd == "done":
    if st.get("pending") is None:
        sys.exit("没有待做的复盘")
    note = " ".join(sys.argv[2:]).strip()
    if not note:
        sys.exit("要写复盘结论")
    step = int(re.search(r"review_(\d+)", st["pending"]).group(1))
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"\n## {step}% 复盘（{datetime.datetime.now():%Y-%m-%d %H:%M}）\n\n{note}\n\n复盘单：{st['pending']}\n")
    st["reviewed"] = step; st["pending"] = None
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"{step}% 复盘已记下，放行")
