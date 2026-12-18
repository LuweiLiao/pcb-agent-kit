'''连通性和剩余飞线（只判几何接触，不做 DRC）：给 twin-core 前端的 /design/check 和 /metrics 用，格式照 twin-core。
铜 = PcbDoc 现有铜（board.json 的 tracks/vias）+ 孪生设计铜（方案 route 字段）。
同网的焊盘、线段、过孔按接触并成块：线端点落在同层焊盘里（含半线宽）、线段之间相接、过孔压在线段上或焊盘里。
块之间按焊盘最小生成树出剩余飞线（Prim，同块的焊盘距离当 0）。
python -I tools/route_check.py <板目录>     打印汇总
'''
import json
import math
import os
import sys
import time

POWER = ('+', 'VDD', 'VBUS', 'VCAP', 'VREF')      # 只用于把飞线长度分成信号/电源两项


def is_power(n):
    return n == 'GND' or n.upper().startswith(POWER)


def _seg_dist(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2)) if L2 else 0.0
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _in_pad(p, pt, tol=0.0):
    a = -math.radians(p['arot'])
    dx, dy = pt[0] - p['ax'], pt[1] - p['ay']
    u = dx * math.cos(a) - dy * math.sin(a)
    v = dx * math.sin(a) + dy * math.cos(a)
    if p['shape'] == 'circle':
        return math.hypot(u, v) <= p['w'] / 2 + tol
    return abs(u) <= p['w'] / 2 + tol and abs(v) <= p['h'] / 2 + tol


def _arc_segments(arc, steps=12):
    """Discretize a copper arc into polyline segments for connectivity checks."""
    if isinstance(arc, dict):
        lay, cx, cy, rad, sa, ea, w = (
            arc['layer'], arc['cx'], arc['cy'], arc['r'], arc['sa'], arc['ea'], arc['w']
        )
        net = arc['net']
    else:
        lay, net, cx, cy, rad, sa, ea, w = arc[:8]
    span = (ea - sa) % 360.0
    if span <= 1e-6:
        span = 360.0
    n = max(2, int(math.ceil(span / (360.0 / max(steps, 12)))))
    pts = [
        (cx + rad * math.cos(math.radians(sa + span * k / n)),
         cy + rad * math.sin(math.radians(sa + span * k / n)))
        for k in range(n + 1)
    ]
    return [(net, lay, a, b, w) for a, b in zip(pts, pts[1:])]


def effective_pads(board, placements=None):
    """Return pad list per net, applying optional component placement overrides.

    Fixes the classic twin bug where moved components kept stale pad coordinates.
    """
    pl = placements or {}
    pads_of = {}
    for ref, c in board.get('comps', {}).items():
        ov = pl.get(ref)
        if ov is None:
            for p in c['pads']:
                if p.get('net'):
                    pads_of.setdefault(p['net'], []).append(p)
            continue
        cx = float(ov.get('x', c['x']))
        cy = float(ov.get('y', c['y']))
        mir = bool(ov.get('mirror', c.get('mirror', False)))
        rot = float(ov.get('rot', c.get('rot', 0.0))) % 360.0
        vrot = float(ov.get('vrot', (-rot if mir else rot) % 360.0))
        vr = math.radians(vrot)
        cv, sv = math.cos(vr), math.sin(vr)
        sx = -1.0 if mir else 1.0
        for p in c['pads']:
            if not p.get('net'):
                continue
            lx, ly = float(p.get('lx', 0.0)), float(p.get('ly', 0.0))
            ax = cx + sx * lx * cv - ly * sv
            ay = cy + sx * lx * sv + ly * cv
            lrot = float(p.get('lrot', 0.0))
            arot = ((rot - lrot) if mir else (rot + lrot)) % 360.0
            np = dict(p, ax=round(ax, 4), ay=round(ay, 4), arot=arot)
            if not p.get('th'):
                np['layers'] = ['BOT' if mir else 'TOP']
            pads_of.setdefault(p['net'], []).append(np)
    return pads_of


def copper(board, design):
    '''按网分好的段和孔：segs[net] = [(层, a, b, w)]，vias[net] = [(x, y, d)]。'''
    segs, vias = {}, {}
    skip = set((design or {}).get('replace_nets', []))   # 方案里重画的网：不计 AD 现有的铜
    drop = (design or {}).get('drop_ad', {})               # 只拆 AD 原有的部分对象（按 board.json 下标）
    dt, da, dv = set(drop.get('tracks', [])), set(drop.get('arcs', [])), set(drop.get('vias', []))
    dr = set(drop.get('regions', []))
    for i, reg in enumerate(board.get('regions', [])):
        lay, net, pts = reg[0], reg[1], reg[2]
        if not net or net == 'GND' or net in skip or i in dr or len(pts) < 3:
            continue
        ring = list(pts) + [pts[0]]
        for p0, p1 in zip(ring, ring[1:]):
            segs.setdefault(net, []).append((lay, tuple(p0), tuple(p1), 0.10))
        cx = sum(q[0] for q in pts) / len(pts); cy = sum(q[1] for q in pts) / len(pts)
        for p0 in pts:
            segs.setdefault(net, []).append((lay, (cx, cy), tuple(p0), 0.10))
    for i, t in enumerate(board.get('tracks', [])):
        if t[1] not in skip and i not in dt:
            segs.setdefault(t[1], []).append((t[0], (t[2], t[3]), (t[4], t[5]), t[6]))
    for i, a in enumerate(board.get('arcs', [])):
        if a[1] not in skip and i not in da:
            for net, lay, p0, p1, w in _arc_segments(a):
                segs.setdefault(net, []).append((lay, p0, p1, w))
    for i, v in enumerate(board.get('vias', [])):
        if v[4] not in skip and i not in dv:
            vias.setdefault(v[4], []).append((v[0], v[1], v[2]))
    for t in (design or {}).get('tracks', []):
        for a, b in zip(t['pts'], t['pts'][1:]):
            segs.setdefault(t['net'], []).append((t['layer'], tuple(a), tuple(b), t['w']))
    for a in (design or {}).get('arcs', []):
        for net, lay, p0, p1, w in _arc_segments(a):
            segs.setdefault(net, []).append((lay, p0, p1, w))
    for reg in (design or {}).get('regions', []):
        pts = reg['pts'] if isinstance(reg, dict) else reg[2]
        lay = reg['layer'] if isinstance(reg, dict) else reg[0]
        net = reg['net'] if isinstance(reg, dict) else reg[1]
        if len(pts) >= 3 and net:
            ring = list(pts) + [pts[0]]
            for p0, p1 in zip(ring, ring[1:]):
                segs.setdefault(net, []).append((lay, tuple(p0), tuple(p1), 0.10))
            cx = sum(p[0] for p in pts) / len(pts)
            cy = sum(p[1] for p in pts) / len(pts)
            for p0 in pts:
                segs.setdefault(net, []).append((lay, (cx, cy), tuple(p0), 0.10))
    for v in (design or {}).get('vias', []):
        vias.setdefault(v['net'], []).append((v['x'], v['y'], v['d']))
    return segs, vias


def _seg_hits_pad(p, a, b, tol):
    """线段任一点落进焊盘（按 0.03 mm 取点）。"""
    n = max(1, int(math.dist(a, b) / 0.03))
    return any(_in_pad(p, (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n), tol) for k in range(n + 1))


def net_rats(pads, S, V):
    '''一根网：返回 (块数, 剩余飞线 [(a, b)])。'''
    nP, nS = len(pads), len(S)
    par = list(range(nP + nS + len(V)))

    def f(i):
        while par[i] != i:
            par[i] = par[par[i]]
            i = par[i]
        return i

    def u(i, j):
        par[f(i)] = f(j)
    for j, (L, a, b, w) in enumerate(S):
        for i, p in enumerate(pads):
            if L in p['layers'] and _seg_hits_pad(p, a, b, w / 2):     # 线从焊盘上穿过也算接上（铜是连着的）
                u(nP + j, i)
        for k, (x, y, d) in enumerate(V):
            if _seg_dist((x, y), a, b) <= d / 2 + w / 2:
                u(nP + j, nP + nS + k)
        for k in range(j + 1, nS):
            L2, c, e, w2 = S[k]
            if L2 != L:
                continue
            tol = max(w, w2) / 2 + 1e-3
            if min(_seg_dist(a, c, e), _seg_dist(b, c, e), _seg_dist(c, a, b), _seg_dist(e, a, b)) <= tol:
                u(nP + j, nP + k)
    for k, (x, y, d) in enumerate(V):
        for i, p in enumerate(pads):
            if _in_pad(p, (x, y), d / 2):
                u(nP + nS + k, i)
    g = [f(i) for i in range(nP)]
    groups = len(set(g))
    if groups <= 1:
        return groups, []
    # Prim：同块距离 0，只输出跨块的边
    xy = [(p['ax'], p['ay']) for p in pads]
    INF = float('inf')
    best = [INF] * nP
    frm = [-1] * nP
    inT = [False] * nP
    best[0] = 0.0
    out = []
    for _ in range(nP):
        i = min((k for k in range(nP) if not inT[k]), key=lambda k: best[k])
        inT[i] = True
        if frm[i] >= 0 and g[frm[i]] != g[i]:
            out.append((xy[frm[i]], xy[i]))
        for k in range(nP):
            if not inT[k]:
                d = 0.0 if g[k] == g[i] else math.dist(xy[i], xy[k])
                if d < best[k]:
                    best[k], frm[k] = d, i
    return groups, out


def check(board, design, placements=None, *, with_clearance=False, min_clearance_mm=0.10, exclude_gnd=False):
    '''前端 /design/check 的格式：summary + items + rats；另加 net_map（每网状态，网络树用）和 rats_gnd。'''
    t0 = time.time()
    segs, vias = copper(board, design)
    pads_of = effective_pads(board, placements)
    rats, rats_gnd, state = [], [], {}
    sig_mm = pwr_mm = 0.0
    for n, ps in pads_of.items():
        if len(ps) < 2:
            state[n] = 'single'
            continue
        groups, rs = net_rats(ps, segs.get(n, []), vias.get(n, []))
        state[n] = 'done' if groups == 1 else ('part' if groups < len(ps) else 'none')
        for a, b in rs:
            item = [n, [round(a[0], 4), round(a[1], 4)], [round(b[0], 4), round(b[1], 4)]]
            (rats_gnd if n == 'GND' else rats).append(item)     # GND 单列：twin-core 的飞线本来就不画 GND
            L = math.dist(a, b)
            if is_power(n):
                pwr_mm += L
            else:
                sig_mm += L
    cnt = {k: sum(1 for v in state.values() if v == k) for k in ('done', 'part', 'none', 'single')}
    summary = {
        'net_state': cnt,
        'open_connections': len(rats) + len(rats_gnd),
        'err': 0,
        'warn': 0,
        'by_kind': {},
        'signal_ratsnest_mm': round(sig_mm, 2),
        'power_ratsnest_mm': round(pwr_mm, 2),
        'drc_checked': False,
        'drc_note': 'check() only verifies connectivity/ratsnest; run clearance-check for copper shorts and spacing',
    }
    items = []
    out = {
        'summary': summary,
        'items': items,
        'rats': rats,
        'rats_gnd': rats_gnd,
        'net_map': state,
        'drc_checked': False,
        'drc_note': summary['drc_note'],
    }
    if with_clearance:
        from pcbtwin.checks.clearance import check_clearance

        clr = check_clearance(
            board,
            design,
            placements=placements,
            min_clearance_mm=min_clearance_mm,
            exclude_gnd=exclude_gnd,
        )
        by_kind = {}
        if clr['short_count']:
            by_kind['SHORT'] = clr['short_count']
        if clr['clearance_violation_count']:
            by_kind['CLEARANCE'] = clr['clearance_violation_count']
        summary['err'] = clr['violation_count']
        summary['by_kind'] = by_kind
        summary['drc_checked'] = True
        summary['drc_note'] = (
            f"full-layer clearance-check executed (min_clearance={min_clearance_mm:.3f}mm, exclude_gnd={exclude_gnd})"
        )
        summary['global_min_clearance_with_gnd_mm'] = clr['global_min_clearance_with_gnd_mm']
        summary['global_min_clearance_no_gnd_mm'] = clr['global_min_clearance_no_gnd_mm']
        out['items'] = clr['violations']
        out['drc_checked'] = True
        out['drc_note'] = summary['drc_note']
        out['clearance'] = clr
    out['sec'] = round(time.time() - t0, 3)
    return out


def metrics(ck):
    '''twin-core showMetrics 要的字段；摆件类指标（模块束、碰撞、挪件）这块板不算，填 0 / 空。'''
    s = ck['summary']
    return {'signal_ratsnest_mm': s['signal_ratsnest_mm'], 'power_ratsnest_mm': s['power_ratsnest_mm'], 'ratsnest_crossings': 0,
            'module_bundle_len': 0, 'module_bundle_crossings': 0, 'collisions': [], 'cn_backside': [], 'moved_parts': 0,
            'bundle_crossing_top': []}


if __name__ == '__main__':
    bd = sys.argv[1]
    B = json.load(open(os.path.join(bd, 'board.json'), encoding='utf-8'))
    sp = os.path.join(bd, 'scenarios', 'work.json')
    D = json.load(open(sp, encoding='utf-8')).get('route') if os.path.exists(sp) else None
    ck = check(B, D)
    print(json.dumps(ck['summary'], ensure_ascii=False), 'rats', len(ck['rats']), 'gnd', len(ck['rats_gnd']), 'sec', ck['sec'])
