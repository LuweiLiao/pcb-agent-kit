"""从板子起草设计意图（KiCad 自带 python，板子须 10.0 格式）。
  intent_draft.py board.kicad_pcb out.json
自动推断，全是“草稿”：网的角色、地域与隔离域、差分对、总线、电源、去耦电容和它服务的脚、模块、叠层。
推断不了的（电流、阻抗目标、主干层）留空，等用户填。
"""
import collections
import json
import math
import re
import sys

import time
import pcbnew
T0 = time.time()
def tick(m):
    print(f'[{time.time() - T0:6.1f}s] {m}', file=sys.stderr, flush=True)

b = pcbnew.LoadBoard(sys.argv[1])
o = b.GetDesignSettings().GetAuxOrigin()
tw = lambda P: (round((P.x - o.x) / 1e6, 3), round(-(P.y - o.y) / 1e6, 3))
CU = list(b.GetEnabledLayers().CuStack())
LNAME = {L: pcbnew.LayerName(L) for L in CU}

pads = collections.defaultdict(list)          # net -> [(ref.pin, (x,y), layer名, fp)]
fp_nets = collections.defaultdict(set)
for fp in b.GetFootprints():
    for p in fp.Pads():
        n = p.GetNetname()
        if not n:
            continue
        lay = "通孔" if p.HasHole() else LNAME.get(p.GetLayer(), "?")
        pads[n].append((f"{fp.GetReference()}.{p.GetNumber()}", tw(p.GetPosition()), lay))
        fp_nets[fp.GetReference()].add(n)

# ---- 地域：每个 GND 开头的网，看它的铺铜在哪些层、外形多大 ----
gnd_nets = sorted(n for n in pads if re.match(r"^GND", n))
zones_by_net = collections.defaultdict(list)
for z in b.Zones():
    if z.GetIsRuleArea() or z.IsTeardropArea():
        continue
    zones_by_net[z.GetNetname()].append(z)
area = {}
for g in gnd_nets:
    # 不做并集（大铺铜外形求并很慢），留各块外形，判断点在不在里面时逐块看
    outs, lays = [], set()
    for z in zones_by_net.get(g, []):
        outs.append(z.Outline())
        lays |= {LNAME[L] for L in z.GetLayerSet().CuStack() if L in LNAME}
    area[g] = (outs, sorted(lays), max((x.Area() / 1e12 for x in outs), default=0.0))
main_gnd = max(gnd_nets, key=lambda g: area[g][2]) if gnd_nets else None

domains = {}
for g in gnd_nets:
    ps, lays, a = area[g]
    domains[g] = {"main": g == main_gnd, "zone_layers": lays, "area_mm2": round(a, 1), "nets": []}

def inside(outs, xy):
    v = pcbnew.VECTOR2I(int(o.x + xy[0] * 1e6), int(o.y - xy[1] * 1e6))
    return any(x.Contains(v) for x in outs)

# 隔离域：一个网的焊盘全落在某个非主地的铺铜外形里，就算这个域的网
for n, ps_ in pads.items():
    if n in gnd_nets:
        continue
    for g in gnd_nets:
        if g == main_gnd or area[g][2] < 1:
            continue
        if all(inside(area[g][0], p[1]) for p in ps_):
            domains[g]["nets"].append(n)
            break

# 网名带 @后缀 的，归到同后缀的地（GND-ISO@RC、GND@EBB 这类）
for n in pads:
    if "@" in n and n not in gnd_nets:
        suf = n.split("@", 1)[1]
        for g in gnd_nets:
            if g.endswith("@" + suf) and n not in domains[g]["nets"]:
                domains[g]["nets"].append(n)
# 机壳地：名字是 GNDE / CHASSIS / SHIELD 的标出来，不当隔离域
for g in gnd_nets:
    domains[g]["chassis"] = bool(re.match(r"^(GNDE|CHASSIS|SHIELD|PE)", g))

# ---- 差分对 ----
names = set(pads)
pairs = []
for n in sorted(names):
    for a_, b_ in (("+", "-"), ("DP", "DM"), ("_P", "_N"), ("-H", "-L")):
        if a_ in n:
            m = n[::-1].replace(a_[::-1], b_[::-1], 1)[::-1]
            if m in names and m != n:
                pairs.append([n, m])
                break

# ---- 总线：按最后一个 “-” 前的前缀分组 ----
SIG = re.compile(r"^(MOSI|MISO|SCK|CLK|CS\d*|CMD|D\d|TX\d*|RX\d*|SDA|SCL|H|L|TXD\d|RXD\d|IO\d+|TX-EN|CRS-DV|MDC|MDIO|REF-CLK|RST)$")
groups = collections.defaultdict(list)
for n in names:
    if "-" in n and not n.startswith(("GND", "+", "Net")):
        pre, suf = n.rsplit("-", 1)
        if SIG.match(suf):
            groups[pre].append(n)
        elif "-" in pre:
            pre2, suf2 = pre.rsplit("-", 1)
            if SIG.match(f"{suf2}-{suf}"):
                groups[pre2].append(n)
buses = {k: sorted(v) for k, v in groups.items() if len(v) >= 2}

# ---- 电源 ----
power = {}
for n, ps_ in pads.items():
    if re.match(r"^([+]|VDD|VCC|VBUS|V_)", n) and len(ps_) >= 2:
        power[n] = {"pads": len(ps_), "voltage_v": None, "current_a": None, "trunk_layer": None,
                    "domain": next((g for g, d in domains.items() if n in d["nets"]), main_gnd)}

# ---- 去耦：两脚电容，一脚接地类、一脚接电源，配到最近的同电源 IC 脚 ----
ics = {fp.GetReference(): fp for fp in b.GetFootprints() if re.match(r"^U\d", fp.GetReference())}
decaps = []
for fp in b.GetFootprints():
    ref = fp.GetReference()
    if not re.match(r"^C\d", ref) or len(fp.Pads()) != 2:
        continue
    nn = [p.GetNetname() for p in fp.Pads()]
    g = [x for x in nn if x in gnd_nets]
    pw = [x for x in nn if x in power]
    if len(g) != 1 or len(pw) != 1:
        continue
    pp = [p for p in fp.Pads() if p.GetNetname() == pw[0]][0]
    best = None
    for u, ufp in ics.items():
        for up in ufp.Pads():
            if up.GetNetname() == pw[0]:
                d = math.dist(tw(up.GetPosition()), tw(pp.GetPosition()))
                if best is None or d < best[0]:
                    best = (d, f"{u}.{up.GetNumber()}")
    if best and best[0] < 6:
        decaps.append({"cap": ref, "net": pw[0], "gnd": g[0], "pin": best[1], "dist_mm": round(best[0], 2),
                       "same_side": fp.IsFlipped() == ics[best[1].split(".")[0]].IsFlipped()})

# ---- 模块：每个 IC 加直接相连的两脚件（不经电源和地）、配给它的去耦 ----
modules = []
taken = set()
for u in sorted(ics, key=lambda r: -len(ics[r].Pads())):
    sig = {p.GetNetname() for p in ics[u].Pads()} - set(power) - set(gnd_nets) - {""}
    refs = {u}
    for fp in b.GetFootprints():
        r = fp.GetReference()
        if r in taken or r in ics or len(fp.Pads()) > 4:
            continue
        if fp_nets[r] & sig:
            refs.add(r)
    refs |= {d["cap"] for d in decaps if d["pin"].split(".")[0] == u}
    refs -= taken - {u}
    taken |= refs
    nets_owned = sorted(n for n in set().union(*(fp_nets[r] for r in refs))
                        if n not in gnd_nets and n not in power and all(p[0].split(".")[0] in refs for p in pads[n]))
    x = [tw(b.FindFootprintByReference(r).GetPosition()) for r in refs]
    modules.append({"name": u, "anchor": u, "value": ics[u].GetValue(), "refs": sorted(refs), "nets_owned": nets_owned,
                    "center": [round(sum(p[0] for p in x) / len(x), 2), round(sum(p[1] for p in x) / len(x), 2)],
                    "owner": None})

# 连接器（J/P/CN 开头、3 脚以上）自己算一个模块，不被别的模块吸进去
for fp in b.GetFootprints():
    r = fp.GetReference()
    if re.match(r"^(J|P|CN|USB)\d", r) and len(fp.Pads()) >= 3 and not any(r in m["refs"] for m in modules):
        x = tw(fp.GetPosition())
        modules.append({"name": r, "anchor": r, "value": fp.GetValue(), "refs": [r], "nets_owned": [],
                        "center": [x[0], x[1]], "owner": None, "connector": True})
conn_refs = {m["name"] for m in modules if m.get("connector")}
# 没归到模块的器件：沿信号网（不经电源和地）往外找，最多 3 跳，归到先碰到的模块；碰不到的按距离归最近的 IC
owner = {r: m["name"] for m in modules for r in m["refs"]}
net_refs = collections.defaultdict(set)
for r, ns in fp_nets.items():
    for n in ns:
        if n not in power and n not in gnd_nets:
            net_refs[n].add(r)
for fp in b.GetFootprints():
    r = fp.GetReference()
    if r in owner:
        continue
    seen, front, hit = {r}, [r], None
    for _ in range(3):
        nxt = []
        for x in front:
            for n in fp_nets[x]:
                if n in power or n in gnd_nets:
                    continue
                for y in net_refs[n]:
                    if y in owner and hit is None and y not in conn_refs:
                        hit = owner[y]
                    if y not in seen:
                        seen.add(y); nxt.append(y)
        if hit:
            break
        front = nxt
    if hit is None and ics:
        pos = tw(fp.GetPosition())
        hit = min(ics, key=lambda u: math.dist(tw(ics[u].GetPosition()), pos))
        hit = owner.get(hit, hit)
    if hit:
        owner[r] = hit
        next(m for m in modules if m["name"] == hit)["refs"].append(r)
for m in modules:
    m["refs"] = sorted(set(m["refs"]))
    m["nets_owned"] = sorted(n for n in set().union(*(fp_nets[r] for r in m["refs"]))
                             if n not in gnd_nets and n not in power and all(p[0].split(".")[0] in m["refs"] for p in pads[n]))

# ---- 射频：碰到天线（A 开头位号）或名字带 RF/ANT 的网 ----
rf = sorted(n for n, ps_ in pads.items() if re.search(r"RF|ANT", n) or any(re.match(r"^A\d", p[0]) for p in ps_))
rf = [n for n in rf if n not in gnd_nets]

# ---- 隔离带：器件两侧焊盘属于不同地域，取两组焊盘铜边之间、两组重叠范围内的空隙 ----
dom_of = {}
for g, d in domains.items():
    dom_of[g] = g
    for n in d["nets"]:
        dom_of[n] = g
barriers = []
for fp in b.GetFootprints():
    side = collections.defaultdict(list)
    for p in fp.Pads():
        n = p.GetNetname()
        if n and not p.HasHole():
            side[dom_of.get(n, main_gnd)].append(p)
    if len(side) < 2 or len(fp.Pads()) < 4 or not re.match(r"^U\d", fp.GetReference()):
        continue
    (ga, pa), (gb, pb) = sorted(side.items(), key=lambda kv: -len(kv[1]))[:2]
    def edges(ps):
        bb = [p.GetBoundingBox() for p in ps]
        x0_ = min(q.GetLeft() for q in bb); x1_ = max(q.GetRight() for q in bb)
        y0_ = min(q.GetTop() for q in bb); y1_ = max(q.GetBottom() for q in bb)
        (l, t), (r, bt_) = tw(pcbnew.VECTOR2I(x0_, y0_)), tw(pcbnew.VECTOR2I(x1_, y1_))
        return min(l, r), max(l, r), min(t, bt_), max(t, bt_)
    A, B = edges(pa), edges(pb)
    gx = max(B[0] - A[1], A[0] - B[1]); gy = max(B[2] - A[3], A[2] - B[3])
    if max(gx, gy) < 1.0:
        continue
    # 取两排焊盘之间空隙的中间 60%（贴着焊盘的一段是各自一侧的线常走的地方，参考板也这么走）
    if gx >= gy:
        lo, hi = (A[1], B[0]) if A[1] < B[0] else (B[1], A[0])
        m = (hi - lo) * 0.2
        rect = [lo + m, hi - m, max(A[2], B[2]), min(A[3], B[3])]
    else:
        lo, hi = (A[3], B[2]) if A[3] < B[2] else (B[3], A[2])
        m = (hi - lo) * 0.2
        rect = [max(A[0], B[0]), min(A[1], B[1]), lo + m, hi - m]
    if rect[0] < rect[1] and rect[2] < rect[3]:
        barriers.append({"ref": fp.GetReference(), "value": fp.GetValue(), "domains": [ga, gb],
                         "rect": [round(v, 2) for v in rect], "layers": [pcbnew.LayerName(fp.GetLayer())], "confirmed": False,
                         "note": "自动猜的候选：两排焊盘空隙的中间 60%、器件所在层。猜不准（参考飞控板在 U9 肚子下打了地孔），要对照器件手册的隔离距离改 rect，用户确认后把 confirmed 设成 true 才参与检查"})

# ---- 叠层 ----
# 板子里的叠层 python 读不全（导入的 AD 板通常也没填），由用户按板厂资料填：
stack = {"source": None, "board_thickness_mm": round(pcbnew.ToMM(b.GetDesignSettings().GetBoardThickness()), 3),
         "copper_oz": None, "dielectrics": None}

layers = [{"name": LNAME[L], "board_name": b.GetLayerName(L), "use": None, "direction": None} for L in CU]
out = {
    "confirmed": False,
    "note": "自动起草，用户确认前只当参考。null 表示未知。",
    "layers": layers,
    "stackup": stack,
    "main_gnd": main_gnd,
    "gnd_domains": domains,
    "power": power,
    "diff_pairs": pairs,
    "buses": buses,
    "rf_nets": rf,
    "decaps": decaps,
    "modules": modules,
    "impedance": [],
    "barriers": barriers,
    "process": {"via_in_pad": None, "note": "盘中孔能不能用（要树脂塞孔）、最小孔、盲埋孔：按板厂和用户定，null 表示没定，不能用"},
}
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(json.dumps({"地域": {g: (len(d["nets"]), d["zone_layers"]) for g, d in domains.items()}, "主地": main_gnd,
                  "电源": list(power), "差分对": len(pairs), "总线": {k: len(v) for k, v in buses.items()},
                  "去耦": len(decaps), "模块": len(modules), "射频网": rf, "隔离带": [(x["ref"], x["domains"], x["rect"]) for x in barriers]}, ensure_ascii=False))
