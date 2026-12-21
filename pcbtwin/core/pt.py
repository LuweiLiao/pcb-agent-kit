"""pcbtwin 布线工具：agent 接单时只用这一个命令，每个子命令几秒内出结果。
板目录通过环境变量 PT_BOARD 或 --board 指定（默认 boards/default）。坐标 mm、板中心原点、y 向上。

  pt.py lock status                     查看全板写锁、剩余秒数和排队人数
  pt.py lock run NAME [--wait 120] [--ttl 120] -- 命令 参数...   取锁后运行，自动续期、释放
  pt.py lock acquire NAME [--wait 120] [--ttl 120]             手动取锁，令牌放入 PT_LOCK_TOKEN
  pt.py lock renew | release            手动续期或释放，仅持锁者可用
  pt.py wait                          等网页消息（≤570 s）；打印一条 JSON。退出码 0=有消息 2=超时 3=已有人在等
  pt.py say  "文字"                    在网页对话里回一句（就像在 Claude Code 里回话）
  pt.py bga  REF [行数]                  BGA 焊盘网格（找出线通道用）
  pt.py look NET [NET..]              这组网的事实：焊盘(层/坐标/尺寸/所属器件)、AD 现有线和孔、周围 2 mm 内别的网的铜、分类依据
  pt.py new  SC NET [NET..]           从 work 复制方案 SC，并声明这些网“重画”（不再计 AD 原来的线）
  pt.py tr   SC NET LAYER W x1,y1 x2,y2 [..]    画一段折线（端点离同网焊盘/孔中心 ≤0.05 自动吸附）
  pt.py via  SC NET x,y               打一个孔（落在同网焊盘上 = 盘中孔）
  pt.py rm   SC ID [ID..] | rm SC --net NET     删对象 / 删方案里这根网的全部对象
  pt.py adobj NET [NET..]             列 AD 原有的线/弧/孔（带下标 t#/a#/v#），决定哪些保留、哪些拆
  pt.py drop SC t12 a3 v40 r7 ..      在方案里只拆掉这些 AD 原有对象（线 t / 弧 a / 孔 v / 铜皮 r）；--undo 恢复
  pt.py region SC NET LAYER x,y x,y x,y ..   实心铜皮（多边形；多脚并联/双孔换层用）
  pt.py ls   SC [NET..]               列方案里的线和孔（id、层、点）
  pt.py meas SC NET [NET..]           逐网：线长、段数、孔数、换层、转角角度、非 45° 倍数的拐角、线头是否落中心、连通
  pt.py clr  SC NET.. [--min 0.1]      新线/孔到别的网的铜边距（只量距离，不是 DRC）
  pt.py shot SC NET [NET..] [--layer L] [--zoom Z] [--name N]  截图：组全图 + 每个焊盘/孔附近放大图，打印文件路径
  pt.py prop SC "名字" "说明" [--metrics '{json}'] [--shot 路径]   交方案（metrics 不给就用 meas 的结果）
  pt.py done                          告诉网页这一单结束（不交方案时用）
"""
import argparse
import json
import math
import os
import subprocess
import sys

for _s in (sys.stdout, sys.stderr):      # Windows 控制台默认 GBK，统一 UTF-8
    try:
        _s.reconfigure(encoding="utf-8")
    except Exception:
        pass
import urllib.error
import urllib.parse
import urllib.request

CORE = os.path.dirname(os.path.abspath(__file__))
H = os.path.dirname(CORE)
BOARD = os.environ.get('PT_BOARD', 'boards/default')
_options = sys.argv[:sys.argv.index('--')] if '--' in sys.argv else sys.argv
if '--board' in _options:
    i = sys.argv.index('--board'); BOARD = sys.argv[i + 1]; del sys.argv[i:i + 2]
BD = BOARD if os.path.isabs(BOARD) else os.path.join(H, BOARD)
SHOTS = os.path.join(BD, 'state', 'shots')


def url():
    r = subprocess.run([sys.executable, '-I', os.path.join(CORE, 'twin_ctl.py'), 'url', BD],
                       capture_output=True, text=True, encoding='utf-8')
    u = r.stdout.strip()
    if not u.startswith('http'):
        sys.exit('孪生服务没在跑：python -I twin_ctl.py start ' + BOARD)
    return u.rstrip('/')


U = None


def api(method, path, body=None, timeout=30, token=None):
    global U
    U = U or url()
    data = json.dumps(body, ensure_ascii=False).encode('utf-8') if body is not None else None
    headers = {'Content-Type': 'application/json; charset=utf-8'}
    if token is None:
        token = os.environ.get('PT_LOCK_TOKEN')
    if token is not None and method != 'GET':
        headers['X-PCBTwin-Lock'] = token
    req = urllib.request.Request(U + path, data=data, method=method, headers=headers)
    try:
        return json.load(urllib.request.urlopen(req, timeout=timeout))
    except urllib.error.HTTPError as e:
        txt = e.read().decode('utf-8', 'replace')
        try:
            result = {'http': e.code, **json.loads(txt)}
        except ValueError:
            result = {'http': e.code, 'error': txt[:300]}
        if method != 'GET' or path == '/api/lock':
            P(result)
            raise SystemExit(1) from None
        return result


def P(x):
    print(json.dumps(x, ensure_ascii=False) if not isinstance(x, str) else x)


def cmd_lock(args):
    parser = argparse.ArgumentParser(prog='pt lock', description='全板写锁，时长单位为秒')
    subs = parser.add_subparsers(dest='op', required=True)
    for op in ('status', 'release', 'renew', 'acquire', 'run'):
        sub = subs.add_parser(op)
        if op in ('acquire', 'run'):
            sub.add_argument('owner')
            sub.add_argument('--ttl', type=int, default=120, help='有效期 1-600')
            sub.add_argument('--wait', type=int, default=120, help='最长等待 0-590')
    split = args.index('--') if '--' in args else len(args)
    opt = parser.parse_args(args[:split])
    if opt.op == 'status':
        return P(api('GET', '/api/lock'))
    if opt.op in ('release', 'renew'):
        return P(api('POST', '/api/lock/' + opt.op, {}))

    command = args[split + 1:]
    if opt.op == 'run' and not command:
        parser.error('run 需要 -- 命令 [参数...]')
    if not 0 <= opt.wait <= 590 or not 1 <= opt.ttl <= 600:
        parser.error('等待范围 0-590 秒，有效期范围 1-600 秒')
    request = {'owner': opt.owner, 'ttl': opt.ttl, 'wait': opt.wait}
    grant = api('POST', '/api/lock/acquire', request, timeout=opt.wait + 10)
    if opt.op == 'acquire':
        return P(grant)
    token = grant['token']
    try:
        env = dict(os.environ, PT_BOARD=BD, PT_LOCK_TOKEN=token)
        child = subprocess.Popen(command, env=env)
        try:
            while True:
                try:
                    code = child.wait(timeout=grant['ttl'] / 3)
                    break
                except subprocess.TimeoutExpired:
                    api('POST', '/api/lock/renew', {}, timeout=min(10, grant['ttl'] / 3), token=token)
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    finally:
        api('POST', '/api/lock/release', {}, token=token)
    raise SystemExit(code)


def pt(s):
    x, y = s.split(',')
    return [float(x), float(y)]


def q(sc):
    return urllib.parse.quote(sc)


# ---------- 板数据 ----------
_B = None


def board():
    global _B
    _B = _B or api('GET', '/api/board')
    return _B


def _pad_rot(c, p):
    """焊盘在板上的实际转角（同网页画法 app.js eachPad：pa = arot - vrot，网页坐标系 y 向上，逆时针为正）。"""
    return (p.get('arot', 0) or 0) % 360      # 网页 eachPad：pa = arot + vr - vrot，摆位没改时 vr = vrot，所以就是 arot


def pads_of(nets):
    out = []
    for ref, c in board()['comps'].items():
        for p in c['pads']:
            if p['net'] in nets:
                out.append({'net': p['net'], 'ref': ref, 'pin': p['pin'], 'layers': p['layers'], 'x': round(p['ax'], 4), 'y': round(p['ay'], 4),
                            'w': p['w'], 'h': p['h'], 'rot': _pad_rot(c, p), 'shape': p.get('shape'), 'side': c['side'], 'pkg': c['pkg']})
    return out


def design(sc):
    return api('GET', f'/api/scenario/{q(sc)}/design')


# ---------- 子命令 ----------
def cmd_look(nets):
    nets = set(nets)
    b = board()
    cls = api('GET', '/api/nets')['nets']
    pads = pads_of(nets)
    print('== 分类'); [print(f'  {n}: {cls.get(n, {}).get("cat")} / {cls.get(n, {}).get("group")} | {cls.get(n, {}).get("why")}') for n in sorted(nets)]
    print('== 焊盘'); [print(f'  {p["net"]:14} {p["ref"]}.{p["pin"]:4} {p["side"]} {"/".join(p["layers"])} ({p["x"]}, {p["y"]}) {p["w"]}x{p["h"]} rot{p["rot"]} {p["pkg"]}') for p in sorted(pads, key=lambda p: (p['net'], p['ref']))]
    print('== AD 现有线/孔')
    for t in b['tracks']:
        if t[1] in nets:
            print(f'  线 {t[1]:14} {t[0]} ({t[2]:.4f},{t[3]:.4f})→({t[4]:.4f},{t[5]:.4f}) w{t[6]}')
    for v in b['vias']:
        if v[4] in nets:
            print(f'  孔 {v[4]:14} ({v[0]},{v[1]}) d{v[2]} {v[5]}-{v[6]}')
    xs = [p['x'] for p in pads] or [0]; ys = [p['y'] for p in pads] or [0]
    x0, x1, y0, y1 = min(xs) - 2, max(xs) + 2, min(ys) - 2, max(ys) + 2
    print(f'== 范围 x {x0:.2f}~{x1:.2f}  y {y0:.2f}~{y1:.2f} 内别的网的铜和器件')
    inb = lambda x, y: x0 <= x <= x1 and y0 <= y <= y1
    for t in b['tracks']:
        if t[1] not in nets and (inb(t[2], t[3]) or inb(t[4], t[5])):
            print(f'  线 {t[1]:14} {t[0]} ({t[2]:.3f},{t[3]:.3f})→({t[4]:.3f},{t[5]:.3f})')
    for v in b['vias']:
        if v[4] not in nets and inb(v[0], v[1]):
            print(f'  孔 {v[4]:14} ({v[0]},{v[1]})')
    near = sorted({ref for ref, c in b['comps'].items() if inb(c['x'], c['y'])})
    print('  器件:', ' '.join(f'{r}({b["comps"][r]["side"]})' for r in near))
    print('  层:', ' '.join(f'{L["name"]}={L["ad_name"]}' for L in b['layer_info']))


def cmd_bga(ref, rows=None):
    """BGA 焊盘网格：行（y 从大到小）× 列（x 从小到大），每格 引脚:网名缩写；G=GND，P=电源（端口网）。"""
    b = board(); c = b['comps'][ref]
    cls = api('GET', '/api/nets')['nets']
    xs = sorted({round(p['ax'], 3) for p in c['pads']}); ys = sorted({round(p['ay'], 3) for p in c['pads']}, reverse=True)
    m = {(round(p['ax'], 3), round(p['ay'], 3)): p for p in c['pads']}
    def tag(p):
        if not p: return '.'
        n = p['net'] or ''
        if n == 'GND': return p['pin'] + ':G'
        if cls.get(n, {}).get('cat') == '电源': return p['pin'] + ':P'
        return p['pin'] + ':' + (n.replace('NetU1_', '').replace('NetCN', 'C')[:5] if n else '-')
    print('       ' + ''.join(f'{x:>9.2f}' for x in xs))
    for y in ys[: int(rows)] if rows else ys:
        print(f'{y:6.2f} ' + ''.join(f'{tag(m.get((x, y))):>9}' for x in xs))


def _pt_rect(px, py, cx, cy, w, h, rot):
    """点到旋转矩形（焊盘）边的距离，点在里面为 0。"""
    a = -math.radians(rot or 0)
    dx, dy = px - cx, py - cy
    lx, ly = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
    ox, oy = max(abs(lx) - w / 2, 0), max(abs(ly) - h / 2, 0)
    return math.hypot(ox, oy)


def _seg_seg(a, b, c, d):
    def ps(p, a, b):
        vx, vy = b[0] - a[0], b[1] - a[1]; L2 = vx * vx + vy * vy
        t = 0 if L2 == 0 else max(0, min(1, ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / L2))
        return math.dist(p, (a[0] + t * vx, a[1] + t * vy))
    return min(ps(a, c, d), ps(b, c, d), ps(c, a, b), ps(d, a, b))


def cmd_clr(sc, nets, lim=0.1):
    """新画的线/孔到别的网的铜边距（mm）：焊盘、线、孔。只是量距离，不是 DRC。"""
    d = design(sc); b = board(); nets = set(nets)
    rep = set(d.get('replace_nets', []))
    pads = [(p['net'], set(p['layers']), p['ax'], p['ay'], p['w'], p['h'], p.get('arot', 0), f"{r}.{p['pin']}")
            for r, c in b['comps'].items() for p in c['pads']]
    dt = set(d.get('drop_ad', {}).get('tracks', [])); dv = set(d.get('drop_ad', {}).get('vias', []))
    trs = [(t[1], t[0], (t[2], t[3]), (t[4], t[5]), t[6], f'AD t{i}') for i, t in enumerate(b['tracks']) if t[1] not in rep and i not in dt]
    trs += [(t['net'], t['layer'], tuple(x), tuple(y), t['w'], t['id']) for t in d['tracks'] for x, y in zip(t['pts'], t['pts'][1:])]
    vs = [(v[4], v[0], v[1], v[2], f'AD v{i}') for i, v in enumerate(b['vias']) if v[4] not in rep and i not in dv] + [(v['net'], v['x'], v['y'], v['d'], v['id']) for v in d['vias']]
    worst = []
    mine = [(t['net'], t['layer'], tuple(x), tuple(y), t['w'], t['id']) for t in d['tracks'] if t['net'] in nets for x, y in zip(t['pts'], t['pts'][1:])]
    for n, L, a, c, w, i in mine:
        steps = max(2, int(math.dist(a, c) / 0.02))
        samp = [(a[0] + (c[0] - a[0]) * k / steps, a[1] + (c[1] - a[1]) * k / steps) for k in range(steps + 1)]
        for pn, pls, x, y, pw, ph, pr, nm in pads:
            if pn == n or L not in pls or min(math.dist(q, (x, y)) for q in (a, c)) > 3 + math.dist(a, c):
                continue
            g = min(_pt_rect(q[0], q[1], x, y, pw, ph, pr) for q in samp) - w / 2
            worst.append((round(g, 3), i, n, L, '焊盘 ' + nm + ' ' + str(pn)))
        for tn, tL, ta, tc, tw, ti in trs:
            if tn == n or tL != L:
                continue
            g = _seg_seg(a, c, ta, tc) - w / 2 - tw / 2
            worst.append((round(g, 3), i, n, L, f'线 {ti} {tn}'))
        for vn, x, y, vd, vi in vs:
            if vn == n:
                continue
            g = min(math.dist(q, (x, y)) for q in samp) - w / 2 - vd / 2
            worst.append((round(g, 3), i, n, L, f'孔 {vi} {vn} ({x},{y})'))
    for v in d['vias']:
        if v['net'] not in nets:
            continue
        for pn, pls, x, y, pw, ph, pr, nm in pads:
            if pn != v['net'] and math.dist((x, y), (v['x'], v['y'])) < 2:
                worst.append((round(_pt_rect(v['x'], v['y'], x, y, pw, ph, pr) - v['d'] / 2, 3), v['id'], v['net'], '全层', '焊盘 ' + nm + ' ' + str(pn)))
        for tn, tL, ta, tc, tw, ti in trs:
            if tn != v['net']:
                g = _seg_seg((v['x'], v['y']), (v['x'], v['y']), ta, tc) - v['d'] / 2 - tw / 2
                worst.append((round(g, 3), v['id'], v['net'], tL, f'线 {ti} {tn}'))
    worst.sort()
    per = {}
    for g, i, n, L, what in worst:
        per.setdefault(n, (g, i, L, what))
    for n in sorted(nets):
        if n in per:
            g, i, L, what = per[n]; print(f'{n:12} 最小边距 {g:.3f} mm  ({i} {L} ↔ {what})')
    bad = [x for x in worst if x[0] < float(lim)]
    for g, i, n, L, what in bad[:30]:
        print(f'   ! {g:.3f} < {lim}  {n} {i} {L} ↔ {what}')
    if not bad:
        print(f'全部 ≥ {lim} mm')


def cmd_new(sc, nets):
    r = api('POST', '/api/scenario/work/copy', {'to': sc, 'replace_nets': nets})
    if not r.get('ok'):
        P(r); sys.exit(1)
    if nets and 'replace_nets' not in r:  # 旧服务分两步完成
        api('POST', f'/api/scenario/{q(sc)}/design/replace_nets', {'nets': nets})
    P({'ok': True, 'scenario': sc, 'replace_nets': nets})


def cmd_tr(sc, net, layer, w, pts):
    P(api('POST', f'/api/scenario/{q(sc)}/design/track', {'net': net, 'layer': layer, 'w': float(w), 'pts': [pt(s) for s in pts]}))


def cmd_via(sc, net, xy):
    x, y = pt(xy)
    P(api('POST', f'/api/scenario/{q(sc)}/design/via', {'net': net, 'x': x, 'y': y}))


def cmd_rm(sc, args):
    if args and args[0] == '--net':
        P(api('POST', f'/api/scenario/{q(sc)}/design/delete_net', {'net': args[1]}))
    else:
        P(api('POST', f'/api/scenario/{q(sc)}/design/delete', {'ids': args}))


def cmd_adobj(nets):
    b = board(); ns = set(nets)
    for i, t in enumerate(b['tracks']):
        if t[1] in ns:
            print(f'  t{i:<6} 线 {t[1]:16} {t[0]:4} w{t[6]} ({t[2]:.4f},{t[3]:.4f})->({t[4]:.4f},{t[5]:.4f})')
    for i, a in enumerate(b['arcs']):
        if a[1] in ns:
            print(f'  a{i:<6} 弧 {a[1]:16} {a[0]:4} c({a[2]:.4f},{a[3]:.4f}) r{a[4]} {a[5]}..{a[6]}')
    for i, r in enumerate(b['regions']):
        if r[1] in ns:
            xs = [p[0] for p in r[2]]; ys = [p[1] for p in r[2]]
            print(f'  r{i:<6} 铜皮 {r[1]:16} {r[0]:4} x[{min(xs):.3f},{max(xs):.3f}] y[{min(ys):.3f},{max(ys):.3f}] {len(r[2])}点')
    for i, v in enumerate(b['vias']):
        if v[4] in ns:
            print(f'  v{i:<6} 孔 {v[4]:16} ({v[0]:.4f},{v[1]:.4f}) {v[5]}-{v[6]}')


def cmd_drop(sc, ids):
    undo = '--undo' in ids
    ids = [i for i in ids if i != '--undo']
    body = {'tracks': [int(i[1:]) for i in ids if i[0] == 't'], 'arcs': [int(i[1:]) for i in ids if i[0] == 'a'],
            'vias': [int(i[1:]) for i in ids if i[0] == 'v'], 'regions': [int(i[1:]) for i in ids if i[0] == 'r']}
    if undo:
        cur = design(sc).get('drop_ad', {})
        body = {k: sorted(set(cur.get(k, [])) - set(body[k])) for k in body}
        body['add'] = False
    P(api('POST', f'/api/scenario/{q(sc)}/design/drop_ad', body))


def cmd_ls(sc, nets):
    d = design(sc)
    print('重画的网:', d.get('replace_nets', []))
    for t in d['tracks']:
        if not nets or t['net'] in nets:
            print(f'  {t["id"]:5} 线 {t["net"]:14} {t["layer"]:4} w{t["w"]} ' + ' '.join(f'({x},{y})' for x, y in t['pts']))
    for v in d['vias']:
        if not nets or v['net'] in nets:
            print(f'  {v["id"]:5} 孔 {v["net"]:14} ({v["x"]},{v["y"]}) d{v["d"]}')


def measure(sc, nets):
    d = design(sc)
    rep = set(d.get('replace_nets', []))
    b = board()
    ck = api('GET', f'/api/scenario/{q(sc)}/design/check')
    res = {}
    for n in nets:
        segs = []      # (层, a, b, w, 来源)
        dt = set(d.get('drop_ad', {}).get('tracks', [])); dv = set(d.get('drop_ad', {}).get('vias', []))
        if n not in rep:
            segs += [(t[0], (t[2], t[3]), (t[4], t[5]), t[6], f'AD t{i}') for i, t in enumerate(b['tracks']) if t[1] == n and i not in dt]
        for t in d['tracks']:
            if t['net'] == n:
                segs += [(t['layer'], tuple(a), tuple(c), t['w'], t['id']) for a, c in zip(t['pts'], t['pts'][1:])]
        vias = ([(v[0], v[1]) for i, v in enumerate(b['vias']) if v[4] == n and i not in dv] if n not in rep else []) + [(v['x'], v['y']) for v in d['vias'] if v['net'] == n]
        L = sum(math.dist(a, c) for _, a, c, _, _ in segs)
        layers = sorted({s[0] for s in segs})
        # 转角：同层首尾相接的两段
        bad_ang, angs = [], []
        for i, (l1, a1, b1, _, s1) in enumerate(segs):
            for l2, a2, b2, _, s2 in segs[i + 1:]:
                if l1 != l2:
                    continue
                for p, u, v in ((b1, a1, b2), (b1, a1, a2), (a1, b1, b2), (a1, b1, a2)):
                    other = b2 if v is b2 else a2
                    joint = a2 if v is b2 else b2
                    if math.dist(p, joint) > 1e-3:
                        continue
                    d1 = (u[0] - p[0], u[1] - p[1]); d2 = (other[0] - p[0], other[1] - p[1])
                    n1, n2 = math.hypot(*d1), math.hypot(*d2)
                    if n1 < 1e-6 or n2 < 1e-6:
                        continue
                    ang = math.degrees(math.acos(max(-1, min(1, (d1[0] * d2[0] + d1[1] * d2[1]) / n1 / n2))))
                    turn = round(180 - ang, 1)
                    if turn > 0.5:
                        angs.append(turn)
                        if abs(turn - 45) > 1 and abs(turn - 90) > 1 and abs(turn - 135) > 1 or turn > 91:
                            bad_ang.append({'at': [round(p[0], 4), round(p[1], 4)], 'turn': turn, 'segs': [s1, s2]})
        # 线头：没接到别的段、也不在焊盘/孔中心的端点
        pads = [(p['x'], p['y'], set(p['layers'])) for p in pads_of({n})]
        ends = []
        for l1, a, c, _, s in segs:
            for e in (a, c):
                on_seg = sum(1 for l2, a2, c2, _, _ in segs if l2 == l1 and (math.dist(e, a2) < 1e-3 or math.dist(e, c2) < 1e-3))
                if on_seg > 1:
                    continue
                # T 接：端点落在同网同层另一段的中心线上，算接好了
                if any(_seg_seg(e, e, a2, c2) < 0.005 for l2, a2, c2, _, s2 in segs if l2 == l1 and (a2, c2) != (a, c)):
                    continue
                dp = min([math.dist(e, (x, y)) for x, y, ls in pads if l1 in ls] + [9])
                dv = min([math.dist(e, v) for v in vias] + [9])
                if min(dp, dv) > 0.01:
                    ends.append({'at': [round(e[0], 4), round(e[1], 4)], 'layer': l1, 'seg': s, 'to_pad_centre_mm': round(min(dp, dv), 3)})
        res[n] = {'长 mm': round(L, 3), '段': len(segs), '孔': len(vias), '层': layers, '转角': angs,
                  '问题转角': bad_ang, '线头不在中心': ends, '出焊盘不垂直': _pad_exit(segs, pads_of({n})), '连通': ck.get('net_map', {}).get(n)}
    return res


def _pad_exit(segs, pads):
    """从焊盘中心出来的第一段：方向要沿焊盘的长/短边（0°/90°），而且拐点要在焊盘外（垂直出焊盘边，不斜切）。"""
    bad = []
    for p in pads:
        c = (p['x'], p['y'])
        for L, a, b, w, s in segs:
            if L not in p['layers']:
                continue
            for e, o in ((a, b), (b, a)):
                if math.dist(e, c) > 0.01:
                    continue
                ang = (math.degrees(math.atan2(o[1] - e[1], o[0] - e[0])) - (p.get('rot') or 0)) % 90
                if min(ang, 90 - ang) > 1:
                    bad.append({'pad': f"{p['ref']}.{p['pin']}", 'seg': s, 'why': f'斜着出焊盘（{ang:.0f}°）'})
                elif _pt_rect(o[0], o[1], p['x'], p['y'], p['w'], p['h'], p.get('rot')) < w / 2:
                    bad.append({'pad': f"{p['ref']}.{p['pin']}", 'seg': s, 'why': '在焊盘里面就拐弯了'})
    return bad


def cmd_meas(sc, nets):
    r = measure(sc, nets)
    for n, v in r.items():
        print(f'{n}: 长 {v["长 mm"]} mm  段 {v["段"]}  孔 {v["孔"]}  层 {"/".join(v["层"])}  转角 {v["转角"]}  连通 {v["连通"]}')
        for a in v['问题转角']:
            print('   ! 转角', a)
        for e in v['线头不在中心']:
            print('   ! 线头', e)
        for e in v['出焊盘不垂直']:
            print('   ! 出焊盘', e)
    if len(r) > 1:
        Ls = [v['长 mm'] for v in r.values()]
        print(f'组内长度差 {max(Ls) - min(Ls):.3f} mm')


def cmd_shot(sc, nets, layer=None, zoom=None, name=None):
    os.makedirs(SHOTS, exist_ok=True)
    pads = pads_of(set(nets))
    d = design(sc)
    pts = [(p['x'], p['y']) for p in pads] + [tuple(a) for t in d['tracks'] if t['net'] in nets for a in t['pts']]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    span = max(max(xs) - min(xs), max(ys) - min(ys), 1.5)
    z = float(zoom) if zoom else max(20, min(140, 700 / span))
    L = layer or (d['tracks'][0]['layer'] if d['tracks'] else 'TOP')
    base = name or f'{sc}'
    views = [('all', cx, cy, z, False)]
    # 放大：每个焊盘（去重 0.3 mm 内）
    seen = []
    for p in pads:
        if all(math.dist((p['x'], p['y']), s) > 0.3 for s in seen):
            seen.append((p['x'], p['y']))
            views.append((f'{p["ref"]}.{p["pin"]}', p['x'], p['y'], max(z * 2.5, 160), False))
    views = views[:9]
    js = json.dumps({'u': U or url(), 'sc': sc, 'nets': list(nets), 'L': L, 'views': views,
                     'dir': SHOTS.replace('\\', '/'), 'base': base}, ensure_ascii=False)
    script = r'''
const A = %s;
const spaces = await listTaskSpaces();
// 复用已打开孪生页面的 agent space（导航会被 SSE 长连接卡住，所以只在页面里切方案和视图，不重新加载）
let task = null, page = null;
for (const s of spaces.filter((x) => x.ownership === 'agent')) {
  const t = await taskSpace(s.id);
  for (const tb of await t.tabs()) if (tb.url.startsWith(A.u) && tb.label) { task = t; page = t.page(tb.label); break; }
  if (page) break;
}
if (!page) {
  task = await taskSpace('pcbtwin-shots'); page = (await task.pages())[0];
  page.goto(A.u + '/?a=' + encodeURIComponent(A.sc), { timeout: 60000 }).catch(() => {});
}
await page.waitForFunction(() => window.twin && window.twin.ready === true, undefined, { timeout: 60000 });
const out = [];
for (const [tag, x, y, z] of A.views) {
  await page.evaluate(async ({ sc, nets, L, x, y, z }) => {
    if (window.twinCore.panes.A.name !== sc) {
      if (window.twinCore.openScenario) await window.twinCore.openScenario(sc);
      else { const sel = document.getElementById('scA'); sel.value = sc; sel.dispatchEvent(new Event('change')); await new Promise((r) => setTimeout(r, 900)); }
    }
    if (window.twinCore.panes.A.name !== sc) throw new Error('切不到方案 ' + sc);
    const c = document.getElementById('showCu'); if (c && !c.checked) { c.checked = true; c.dispatchEvent(new Event('change')); }
    window.twin.pick(nets); window.twin.layer(L, false);
    const v = window.twinCore.view; v.s = z; v.ox = x * (v.side === 'bot' ? -1 : 1); v.oy = y; window.twinCore.drawAll();
  }, { sc: A.sc, nets: A.nets, L: A.L, x, y, z });
  await page.waitForTimeout(350);
  const f = `${A.dir}/${A.base}-${tag.replace(/[^\w.-]/g, '_')}.png`;
  await page.screenshot({ path: f });
  out.push(f);
}
console.log('PTSHOTS' + JSON.stringify(out));
''' % js
    r = subprocess.run(['ego-browser', 'nodejs'], input=script, capture_output=True, text=True, encoding='utf-8')
    if r.returncode:
        print(r.stdout[-800:], r.stderr[-1500:]); sys.exit(1)
    for line in (r.stdout + chr(10) + r.stderr).splitlines():   # ego 的 console.log 走 stderr
        if 'PTSHOTS' in line:
            for f in json.loads(line.split('PTSHOTS', 1)[1]):
                print(f)


def cmd_prop(sc, name, text, metrics=None, shot=None):
    d = design(sc)
    nets = sorted({t['net'] for t in d['tracks']} | set(d.get('replace_nets', [])))
    if metrics is None:
        m = measure(sc, nets)
        metrics = {f'{n} 长 mm': v['长 mm'] for n, v in m.items()}
        metrics['过孔'] = sum(v['孔'] for v in m.values())
        if len(m) > 1:
            Ls = [v['长 mm'] for v in m.values()]
            metrics['长度差 mm'] = round(max(Ls) - min(Ls), 3)
    body = {'scenario': sc, 'name': name, 'text': text, 'metrics': metrics}
    if shot:
        body['shot'] = os.path.relpath(shot, BD) if os.path.isabs(shot) else shot
    P(api('POST', '/api/agent/proposal', body))


def opt(args, k, default=None):
    if k in args:
        i = args.index(k); v = args[i + 1]; del args[i:i + 2]; return v
    return default


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__); return
    c = a.pop(0)
    if c == 'lock':
        return cmd_lock(a)
    if c == 'wait':
        # 超时就接着等，直到真的有消息（或被停止/冲突）；总时长不超过 --max 秒（默认 560，留给 Bash 超时 600 s）
        import time as _t
        mx = float(opt(a, '--max', 560)); t0 = _t.time()
        while True:
            left = mx - (_t.time() - t0)
            if left < 20:
                sys.exit(2)
            r = subprocess.run([sys.executable, '-I', os.path.join(CORE, 'agent_wait.py'), BD, '--timeout', str(int(left))],
                               capture_output=True, text=True, encoding='utf-8')
            if r.returncode == 0 and r.stdout.strip().startswith('{'):
                print(r.stdout.strip()); sys.exit(0)
            if r.returncode in (1, 3):
                print(r.stdout.strip(), r.stderr.strip()); sys.exit(r.returncode)
            if 'cancel' in (r.stdout + r.stderr):
                print('网页按了停止等待'); sys.exit(4)
    if c == 'say':
        P(api('POST', '/api/agent/say', {'text': ' '.join(a)})); return
    if c == 'done':
        P(api('POST', '/api/agent/done', {})); return
    if c == 'look':
        return cmd_look(a)
    if c == 'bga':
        return cmd_bga(a[0], a[1] if len(a) > 1 else None)
    if c == 'clr':
        lim = opt(a, '--min', 0.1)
        return cmd_clr(a[0], a[1:], lim)
    if c == 'new':
        return cmd_new(a[0], a[1:])
    if c == 'tr':
        return cmd_tr(a[0], a[1], a[2], a[3], a[4:])
    if c == 'via':
        return cmd_via(a[0], a[1], a[2])
    if c == 'rm':
        return cmd_rm(a[0], a[1:])
    if c == 'ls':
        return cmd_ls(a[0], a[1:])
    if c == 'adobj':
        return cmd_adobj(a)
    if c == 'drop':
        return cmd_drop(a[0], a[1:])
    if c == 'region':
        return P(api('POST', f'/api/scenario/{q(a[0])}/design/region', {'net': a[1], 'layer': a[2], 'pts': [pt(x) for x in a[3:]]}))
    if c == 'meas':
        return cmd_meas(a[0], a[1:])
    if c == 'shot':
        L = opt(a, '--layer'); Z = opt(a, '--zoom'); N = opt(a, '--name')
        return cmd_shot(a[0], a[1:], L, Z, N)
    if c == 'prop':
        m = opt(a, '--metrics'); s = opt(a, '--shot')
        return cmd_prop(a[0], a[1], a[2], json.loads(m) if m else None, s)
    print(__doc__)


if __name__ == '__main__':
    main()
