"""按用户的布线宗旨检查（规矩检查 rulecheck.py 之外的“整体”项）。KiCad 自带 python，板子须 10.0 格式。
  principles.py board.kicad_pcb [--rules rules.json] [-o out.json] [--max 10]
查的项：
  （rules.json 的 accept 里 type 为 power_single_via 的例外不报）
  电源主干   每个电源网各层的铜（线面积 + 铺铜面积），占得最多的层当主干；主干占比低于 trunk_min 的报出来
  分支单孔   电源网换层处只有 1 个孔（1 mm 内的同网孔算一组；只接细线的孔当检测线，不算）
  信号孔数   信号线孔数超过 signal_vias 的
  绕路       走线总长 / 焊盘最小生成树 超过 detour 的（只看全部走完的网，焊盘间距太短的不算）
  总线并排   按名字前缀分组（TELEM1-RX/TX…），查同组是不是同一层、孔数是否一致、是否挨着走
规则文件（rules.json）里可以配：power_nets、trunk_min、signal_vias、detour、bus_extra、bus_exclude、bus_gap。
"""
import argparse, collections, json, math, re
import pcbnew

ap = argparse.ArgumentParser()
ap.add_argument("board"); ap.add_argument("--rules"); ap.add_argument("-o", "--out")
ap.add_argument("--max", type=int, default=10)
ap.add_argument("--unconnected", help="DRC json：没走完的网不查绕路")
a = ap.parse_args()
CFG = {"power_nets": r"^([+]\d|VDD|VCC|VBUS$|USB_VBUS$|PWM-VDD$)", "trunk_min": 0.6,
       "power_min_width": 0.381, "signal_vias": 2, "detour": 1.8, "detour_min_mm": 3.0,
       "bus_extra": [], "bus_exclude": r"^(GND|Net[A-Z]+\d+_\d+)$", "bus_gap": 1.0, "via_group_mm": 1.0}
WIDTH, ACCEPT = [], []
if a.rules:
    r = json.load(open(a.rules, encoding="utf-8"))
    CFG.update({k: v for k, v in r.items() if k in CFG})
    WIDTH, ACCEPT = r.get("width", []), r.get("accept", [])


def min_width(net):
    """这个网的线宽要求；细于它的线当检测线/信号看"""
    for w in WIDTH:
        if re.search(w["nets"], net):
            return w["min"]
    return CFG["power_min_width"]


def accepted(kind, net, at):
    for ac in ACCEPT:
        if ac["type"] == kind and re.search(ac.get("net", ".*"), net) and (
                "box" not in ac or (ac["box"][0] <= at[0] <= ac["box"][1] and ac["box"][2] <= at[1] <= ac["box"][3])):
            return ac.get("why", "")
    return None

b = pcbnew.LoadBoard(a.board)
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3))
NAME = {L: pcbnew.BOARD.GetStandardLayerName(L) for L in b.GetEnabledLayers().CuStack()}
is_power = lambda n: bool(re.search(CFG["power_nets"], n))

tracks = collections.defaultdict(list); vias = collections.defaultdict(list)
for t in b.GetTracks():
    (vias if t.Type() == pcbnew.PCB_VIA_T else tracks)[t.GetNetname()].append(t)
pads = collections.defaultdict(list)
for fp in b.GetFootprints():
    for p in fp.Pads():
        if p.GetNetname():
            pads[p.GetNetname()].append(p)
unrouted = set()
if a.unconnected:
    for u in json.load(open(a.unconnected, encoding="utf-8")).get("unconnected_items", []):
        m = re.search(r"\[(.*?)\]", u["items"][0]["description"])
        if m:
            unrouted.add(m.group(1))
seglen = lambda t: math.hypot(t.GetEnd().x - t.GetStart().x, t.GetEnd().y - t.GetStart().y) / 1e6
report = {}
lines = []
say = lambda s="": lines.append(s)


def via_groups(net):
    """同网 via_group_mm 以内的孔连成一组"""
    vs = vias[net]; par = list(range(len(vs)))
    find = lambda i: i if par[i] == i else find(par[i])
    for i in range(len(vs)):
        for j in range(i + 1, len(vs)):
            if math.hypot(vs[i].GetPosition().x - vs[j].GetPosition().x, vs[i].GetPosition().y - vs[j].GetPosition().y) <= CFG["via_group_mm"] * 1e6:
                par[find(i)] = find(j)
    g = collections.defaultdict(list)
    for i, v in enumerate(vs):
        g[find(i)].append(v)
    return list(g.values())


def attached_widths(net, v):
    P = v.GetPosition(); out = []
    for t in tracks[net]:
        for E in (t.GetStart(), t.GetEnd()):
            if abs(E.x - P.x) < 2000 and abs(E.y - P.y) < 2000:
                out.append(t.GetWidth() / 1e6)
    return out


zones = [z for z in b.Zones() if not z.GetIsRuleArea() and z.IsFilled()]

def via_conn_layers(v, n):
    """孔在哪些层接了同网的铜：线头落在孔上或线穿过孔、铺铜盖住孔、孔在焊盘里"""
    P, r = v.GetPosition(), v.GetWidth(pcbnew.F_Cu) / 2
    got = set()
    for t in tracks[n]:
        # 线头落在孔上，或线从孔上穿过（KiCad 也算连上）
        if pcbnew.SEG(t.GetStart(), t.GetEnd()).Distance(P) <= r:
            got.add(t.GetLayer())
    for z in zones:
        if z.GetNetname() == n:
            for L in z.GetLayerSet().CuStack():
                if z.HitTestFilledArea(L, P):
                    got.add(L)
    for p in pads.get(n, []):
        if p.HitTest(P):
            got |= set(p.GetLayerSet().CuStack())
    return got


# ---- 1. 电源主干 + 2. 分支单孔 ----
pnets = sorted(n for n in set(tracks) | set(pads) if is_power(n))
say("== 电源主干（各层铜面积 mm²，线 + 铺铜）")
power = {}
single = []
for n in pnets:
    area = collections.Counter()
    for t in tracks[n]:
        area[NAME[t.GetLayer()]] += seglen(t) * t.GetWidth() / 1e6
    for z in zones:
        if z.GetNetname() == n:
            for L in z.GetLayerSet().CuStack():
                area[NAME[L]] += z.GetFilledPolysList(L).Area() / 1e12
    tot = sum(area.values())
    if tot <= 0:
        continue
    trunk, ta = area.most_common(1)[0]
    groups = via_groups(n)
    cls = collections.Counter()
    for g in groups:
        wide = set()
        for v in g:
            P = v.GetPosition()
            for t in tracks[n]:
                for E in (t.GetStart(), t.GetEnd()):
                    if abs(E.x - P.x) < 2000 and abs(E.y - P.y) < 2000 and t.GetWidth() / 1e6 >= min_width(n) - 1e-4:
                        wide.add(NAME[t.GetLayer()])
            for z in zones:
                if z.GetNetname() == n:
                    for L in z.GetLayerSet().CuStack():
                        if z.HitTestFilledArea(L, P):
                            wide.add(NAME[L])
        if not wide:
            cls["检测线"] += 1
            continue
        kind = "分支" if trunk in wide or len(wide) == 1 else "主干外换层"
        cls[kind] += 1
        # 两孔组里只算两层（以上）都接了铜的孔：第二个孔只在一层接上，电流过不去，等于单孔（DRC 报 via_dangling）
        eff = [v for v in g if len(via_conn_layers(v, n)) >= 2]
        if len(eff) < 2:
            at = tw(g[0].GetPosition()); why = accepted("power_single_via", n, at)
            if why is None:
                single.append({"net": n, "at": at, "layers": sorted(wide), "kind": kind,
                               **({"note": f"组里 {len(g)} 个孔，只有 {len(eff)} 个两层都接上"} if len(g) >= 2 else {})})
    power[n] = {"trunk": trunk, "share": ta / tot, "area": dict(area), "via_groups": dict(cls)}
    flag = "  ← 主干不集中" if ta / tot < CFG["trunk_min"] else ""
    say(f"  {n:16s} 主干 {trunk:6s} {ta / tot:5.0%}  " + " ".join(f"{k}:{v:.1f}" for k, v in area.most_common()) +
        f"  孔组 {dict(cls)}{flag}")
say(f"== 电源换层只有 1 个孔：{len(single)}")
for s in single[:a.max * 3]:
    say(f"  {s['net']:16s} ({s['at'][0]:.3f}, {s['at'][1]:.3f})  接 {','.join(s['layers'])}  {s['kind']}  {s.get('note', '')}")
report["power"] = power; report["power_single_via"] = single

# ---- 3. 信号孔数 ----
sig = sorted(((n, len(v)) for n, v in vias.items() if n and n != "GND" and not is_power(n) and len(v) > CFG["signal_vias"]),
             key=lambda x: -x[1])
say(f"== 信号线孔数超过 {CFG['signal_vias']}：{len(sig)} 根")
say("  " + "  ".join(f"{n}:{c}" for n, c in sig[:a.max * 3]))
report["signal_vias"] = sig


# ---- 4. 绕路 ----
def mst(pts):
    if len(pts) < 2:
        return 0.0
    inn = [False] * len(pts); d = [math.inf] * len(pts); d[0] = 0; tot = 0.0
    for _ in pts:
        i = min((j for j in range(len(pts)) if not inn[j]), key=lambda j: d[j]); inn[i] = True; tot += d[i]
        for j in range(len(pts)):
            if not inn[j]:
                d[j] = min(d[j], math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]))
    return tot / 1e6


det = []
for n, ts in tracks.items():
    if not n or n == "GND" or is_power(n) or n in unrouted or len(pads[n]) < 2 or len(pads[n]) > 30:
        continue
    m = mst([(p.GetPosition().x, p.GetPosition().y) for p in pads[n]])
    if m < CFG["detour_min_mm"]:
        continue
    L = sum(seglen(t) for t in ts)
    if L / m > CFG["detour"]:
        det.append((n, round(L, 2), round(m, 2), round(L / m, 2), len(vias[n])))
det.sort(key=lambda x: -(x[1] - x[2]))
say(f"== 绕路（走线长 / 焊盘直连长 > {CFG['detour']}）：{len(det)} 根，按多绕的长度排")
for n, L, m, r, nv in det[:a.max]:
    say(f"  {n:18s} 走 {L:6.2f} mm  直连 {m:6.2f}  ×{r}  孔 {nv}")
report["detour"] = det


# ---- 5. 总线并排 ----
SIGTOK = re.compile(r"^(SCL|SDA|RX|TX|CTS|RTS|H|L|MOSI|MISO|SCK|SCLK|CS|NSS|CLK|CMD|D\d|DAT\d|P|N|\d+)$")


def bus_key(n):
    if n[-1] in "+-":                      # 差分对 ETH-RX+ / ETH-RX-
        return n[:-1]
    if n[-1] in "PN" and (n[:-1] + ("N" if n[-1] == "P" else "P")) in tracks:   # ETH-RXP / ETH-RXN
        return n[:-1]
    toks = re.split(r"[-_]", n)
    keep = [t for t in toks if not SIGTOK.match(t.rstrip("+-"))]
    return "-".join(keep) if len(keep) < len(toks) else None


groups = collections.defaultdict(list)
for n in tracks:
    if not n or re.search(CFG["bus_exclude"], n) or is_power(n):
        continue
    k = bus_key(n)
    if k:
        groups[k].append(n)
for g in CFG["bus_extra"]:
    groups[g["name"]] = [n for n in tracks if re.search(g["nets"], n)]
groups = {k: sorted(v) for k, v in groups.items() if len(v) >= 2}

CELL = 500000
grid = collections.defaultdict(list)
for n, ts in tracks.items():
    for t in ts:
        s, e = t.GetStart(), t.GetEnd()
        for gx in range(min(s.x, e.x) // CELL, max(s.x, e.x) // CELL + 1):
            for gy in range(min(s.y, e.y) // CELL, max(s.y, e.y) // CELL + 1):
                grid[(gx, gy)].append(t)


def pdist(px_, py_, t):
    A, B = t.GetStart(), t.GetEnd(); dx, dy = B.x - A.x, B.y - A.y; L2 = dx * dx + dy * dy
    u = 0 if L2 == 0 else max(0, min(1, ((px_ - A.x) * dx + (py_ - A.y) * dy) / L2))
    return math.hypot(px_ - A.x - u * dx, py_ - A.y - u * dy)


def side_by_side(n, mates):
    """n 的走线有多少比例旁边 bus_gap 以内有同组别的线（同一层）"""
    gap = CFG["bus_gap"] * 1e6; tot = hit = 0.0
    for t in tracks[n]:
        L = seglen(t); k = max(1, int(L / 0.2))
        for i in range(k):
            u = (i + 0.5) / k
            x = t.GetStart().x + u * (t.GetEnd().x - t.GetStart().x); y = t.GetStart().y + u * (t.GetEnd().y - t.GetStart().y)
            near = False
            for gx in range(int(x - gap) // CELL, int(x + gap) // CELL + 1):
                for gy in range(int(y - gap) // CELL, int(y + gap) // CELL + 1):
                    for q in grid.get((gx, gy), []):
                        if q.GetNetname() in mates and q.GetLayer() == t.GetLayer() and pdist(x, y, q) <= gap:
                            near = True; break
                    if near:
                        break
                if near:
                    break
            tot += L / k; hit += (L / k) if near else 0
    return hit / tot if tot else 0.0


say(f"== 总线并排（同组线在同一层、{CFG['bus_gap']} mm 内并排的比例）")
bus = {}
for k in sorted(groups):
    mem = groups[k]
    info = []
    for n in mem:
        lens = collections.Counter()
        for t in tracks[n]:
            lens[NAME[t.GetLayer()]] += seglen(t)
        dom = lens.most_common(1)[0][0] if lens else "-"
        info.append((n, dom, len(vias[n]), side_by_side(n, set(mem) - {n}), round(sum(lens.values()), 1)))
    doms = {d for _, d, _, _, _ in info}; vset = {v for _, _, v, _, _ in info}
    par = sum(s for *_, s, _ in info) / len(info)
    issues = []
    if len(doms) > 1:
        issues.append("主要走线层不同")
    if max(vset) - min(vset) > 1:
        issues.append("孔数差得多")
    if par < 0.5:
        issues.append("大部分没并排")
    bus[k] = {"members": [dict(net=n, layer=d, vias=v, side_by_side=round(s, 2), length=l) for n, d, v, s, l in info],
              "side_by_side": round(par, 2), "issues": issues}
    say(f"  {k:12s} 并排 {par:4.0%}  {'；'.join(issues) or 'OK'}   " +
        "  ".join(f"{n}[{d} 孔{v} {s:.0%}]" for n, d, v, s, _ in info))
report["bus"] = bus

print("\n".join(lines))
if a.out:
    json.dump(report, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("结果", a.out)
