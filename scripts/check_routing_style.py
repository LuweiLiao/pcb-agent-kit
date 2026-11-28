#!/usr/bin/env python3
"""Check routed copper against the routing style rules (references/routing.md "走线规范").
Reads a snapshot, never writes or connects to EDA.

Screening aid only. It knows generic geometry, not this board's footprints, copper areas,
pad shapes or channels, so it gives false alarms and misses things (hugging a pin row, exit
direction, blocking another net's channel, wrong trunk layer). Zero findings is NOT a pass:
every net still has to be reviewed by eye, segment by segment, on highlighted net images and
native EDA screenshots, and every finding here must be confirmed or dismissed on the image.

Usage: python check_routing_style.py snapshot.json [--nets N1,N2] [--allow-90] [--json out.json]

snapshot.json (from the current saved/reloaded design, any EDA, unit mm):
  {"unit": "mm",
   "tracks": [{"net": "5V", "layer": "L2", "x1": 0, "y1": 0, "x2": 1, "y2": 0, "w": 0.381}, ...],
   "vias":   [{"net": "5V", "x": 1, "y": 0, "d": 0.4}, ...],          # through vias
   "pads":   [{"ref": "C1", "name": "1", "net": "5V", "layer": "top", # "all": through-hole
               "x": 1, "y": 0, "w": 0.3, "h": 0.3, "rot": 0}, ...]}

Findings (one line each, worst first):
  偏心接孔      track end inside a via but not on its centre
  偏心接焊盘    track end inside a pad but off the pad centre line (perpendicular to its long axis)
  边沿搭接      track touches a via/pad only with its width, the end point is outside the copper
  直角          90 degree corner on a track path (rule: 45 degree corners only, unless --allow-90)
  锐角          corner sharper than 90 degrees
  小台阶        short link (< 3 x width) between two parallel segments: a jog / step
  碎线          segment shorter than its width, or zero length
  共线可合并    two collinear segments meeting at a free node: one straight line drawn as two
  重叠          collinear segments of one net on one layer that overlap
  换层又换回    a stretch on layer B that only joins vias whose other side is the same layer A
                (trunk left A and came back): route it on A unless an obstacle is named
"""
import json, math, sys, collections

TOL = 0.01


def load(fn):
    s = json.load(open(fn, encoding='utf-8'))
    if s.get('unit', 'mm') != 'mm':
        sys.exit('unit must be mm')
    return s


def seglen(t):
    return math.hypot(t['x2'] - t['x1'], t['y2'] - t['y1'])


def pad_box(p):
    w, h = p.get('w', 0), p.get('h', 0)
    r = round(p.get('rot', 0)) % 180
    if r == 90:
        w, h = h, w
    elif r not in (0,):
        a = math.radians(p.get('rot', 0))
        c, s = abs(math.cos(a)), abs(math.sin(a))
        w, h = w * c + h * s, w * s + h * c
    return w, h


def on_layer(p, layer):
    return p.get('layer', 'all') in ('all', 'multi', layer)


def pt_seg(px, py, t):
    ax, ay, bx, by = t['x1'], t['y1'], t['x2'], t['y2']
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    u = 0 if L == 0 else max(0, min(1, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(ax + u * dx - px, ay + u * dy - py)


def main():
    a = sys.argv[1:]
    if not a:
        sys.exit(__doc__)
    s = load(a[0])
    nets = None
    if '--nets' in a:
        nets = set(a[a.index('--nets') + 1].split(','))
    allow90 = '--allow-90' in a
    T = [t for t in s.get('tracks', []) if t.get('net') and (nets is None or t['net'] in nets)]
    V = [v for v in s.get('vias', []) if v.get('net') and (nets is None or v['net'] in nets)]
    P = [p for p in s.get('pads', []) if p.get('net') and (nets is None or p['net'] in nets)]
    F = []

    def add(kind, net, layer, x, y, note=''):
        F.append({'kind': kind, 'net': net, 'layer': layer, 'x': round(x, 3), 'y': round(y, 3), 'note': note})

    # end points on vias / pads
    ends = collections.defaultdict(list)  # (net, layer, rx, ry) -> [(track idx, end)]
    for i, t in enumerate(T):
        L = seglen(t)
        if L < TOL:
            add('碎线', t['net'], t['layer'], t['x1'], t['y1'], '零长度')
        elif L < t['w'] - TOL:
            add('碎线', t['net'], t['layer'], t['x1'], t['y1'], f'长 {L:.3f} < 线宽 {t["w"]:.3f}')
        for e, (x, y) in enumerate(((t['x1'], t['y1']), (t['x2'], t['y2']))):
            ends[(t['net'], t['layer'], round(x / TOL), round(y / TOL))].append((i, e))
            for v in V:
                if v['net'] != t['net']:
                    continue
                d = math.hypot(x - v['x'], y - v['y'])
                if TOL < d < v['d'] / 2:
                    add('偏心接孔', t['net'], t['layer'], x, y, f'离孔心 {d:.3f}（孔 {v["x"]:.3f},{v["y"]:.3f}）')
            for p in P:
                if p['net'] != t['net'] or not on_layer(p, t['layer']):
                    continue
                w, h = pad_box(p)
                dx, dy = x - p['x'], y - p['y']
                if abs(dx) <= w / 2 + TOL and abs(dy) <= h / 2 + TOL:
                    off = abs(dy) if w >= h else abs(dx)
                    if off > TOL:
                        add('偏心接焊盘', t['net'], t['layer'], x, y, f'{p["ref"]}.{p["name"]} 偏离中心线 {off:.3f}')
    # edge-only touches
    for t in T:
        hw = t['w'] / 2
        for v in V:
            if v['net'] != t['net']:
                continue
            if min(math.hypot(t['x1'] - v['x'], t['y1'] - v['y']), math.hypot(t['x2'] - v['x'], t['y2'] - v['y'])) < v['d'] / 2:
                continue
            if pt_seg(v['x'], v['y'], t) < v['d'] / 2 + hw - TOL and pt_seg(v['x'], v['y'], t) > TOL:
                add('边沿搭接', t['net'], t['layer'], v['x'], v['y'], '线从孔边擦过/只靠线宽搭上')
        for p in P:
            if p['net'] != t['net'] or not on_layer(p, t['layer']):
                continue
            w, h = pad_box(p)
            inside = [abs(x - p['x']) <= w / 2 + TOL and abs(y - p['y']) <= h / 2 + TOL for x, y in ((t['x1'], t['y1']), (t['x2'], t['y2']))]
            if any(inside):
                continue
            d = pt_seg(p['x'], p['y'], t)
            if d < max(w, h) / 2 + hw - TOL:
                # end outside the pad but copper overlaps it
                cx = max(p['x'] - w / 2, min(p['x'] + w / 2, (t['x1'] + t['x2']) / 2))
                cy = max(p['y'] - h / 2, min(p['y'] + h / 2, (t['y1'] + t['y2']) / 2))
                if pt_seg(cx, cy, t) < hw - TOL:
                    add('边沿搭接', t['net'], t['layer'], p['x'], p['y'], f'{p["ref"]}.{p["name"]} 线端不在焊盘内')
    # nodes: corners, jogs, collinear joins
    def on_obj(net, layer, x, y):
        for v in V:
            if v['net'] == net and math.hypot(x - v['x'], y - v['y']) < v['d'] / 2:
                return True
        for p in P:
            if p['net'] == net and on_layer(p, layer):
                w, h = pad_box(p)
                if abs(x - p['x']) <= w / 2 + TOL and abs(y - p['y']) <= h / 2 + TOL:
                    return True
        return False

    def dirv(t, e):  # unit vector leaving the node along track t
        if e == 0:
            dx, dy = t['x2'] - t['x1'], t['y2'] - t['y1']
        else:
            dx, dy = t['x1'] - t['x2'], t['y1'] - t['y2']
        L = math.hypot(dx, dy) or 1
        return dx / L, dy / L

    for (net, layer, rx, ry), lst in ends.items():
        x, y = rx * TOL, ry * TOL
        lst = [(i, e) for i, e in lst if seglen(T[i]) >= TOL]
        if len(lst) != 2:
            continue
        (i, ei), (j, ej) = lst
        u, w = dirv(T[i], ei), dirv(T[j], ej)
        ang = math.degrees(math.acos(max(-1, min(1, u[0] * w[0] + u[1] * w[1]))))  # 180 = straight
        turn = 180 - ang
        free = not on_obj(net, layer, x, y)
        if turn < 1 and free:
            add('共线可合并', net, layer, x, y)
        elif 80 < turn < 100 and not allow90:
            add('直角', net, layer, x, y)
        elif turn > 100:
            add('锐角', net, layer, x, y, f'转 {turn:.0f}°')
    # jogs: short segment whose two neighbours are parallel
    for k, t in enumerate(T):
        L = seglen(t)
        if L < TOL or L >= 3 * t['w']:
            continue
        nb = []
        for e, (x, y) in enumerate(((t['x1'], t['y1']), (t['x2'], t['y2']))):
            o = [(i, ee) for i, ee in ends[(t['net'], t['layer'], round(x / TOL), round(y / TOL))] if i != k and seglen(T[i]) >= TOL]
            if len(o) == 1:
                nb.append(dirv(T[o[0][0]], o[0][1]))
        if len(nb) == 2 and abs(nb[0][0] * nb[1][1] - nb[0][1] * nb[1][0]) < 0.02:
            add('小台阶', t['net'], t['layer'], (t['x1'] + t['x2']) / 2, (t['y1'] + t['y2']) / 2, f'台阶段长 {L:.3f}')
    # overlaps
    by = collections.defaultdict(list)
    for t in T:
        by[(t['net'], t['layer'])].append(t)
    for (net, layer), ts in by.items():
        for i in range(len(ts)):
            for j in range(i + 1, len(ts)):
                a1, a2 = ts[i], ts[j]
                if seglen(a1) < TOL or seglen(a2) < TOL:
                    continue
                L1 = seglen(a1)
                ux, uy = (a1['x2'] - a1['x1']) / L1, (a1['y2'] - a1['y1']) / L1
                # same line: both ends of a2 within TOL of a1's infinite line
                if any(abs((q[0] - a1['x1']) * uy - (q[1] - a1['y1']) * ux) > TOL for q in ((a2['x1'], a2['y1']), (a2['x2'], a2['y2']))):
                    continue
                p0, p1 = sorted(((a2['x1'] - a1['x1']) * ux + (a2['y1'] - a1['y1']) * uy, (a2['x2'] - a1['x1']) * ux + (a2['y2'] - a1['y1']) * uy))
                ov = min(L1, p1) - max(0, p0)
                if ov > TOL:
                    add('重叠', net, layer, a2['x1'], a2['y1'], f'同网同层共线重叠 {ov:.3f}')
    # layer hop: stretch on B joining only vias whose other side is the same layer A
    for net in sorted({t['net'] for t in T}):
        ts = [t for t in T if t['net'] == net]
        vs = [v for v in V if v['net'] == net]
        layers = sorted({t['layer'] for t in ts})
        for B in layers:
            tb = [t for t in ts if t['layer'] == B]
            par = list(range(len(tb)))

            def f(i):
                while par[i] != i:
                    par[i] = par[par[i]]
                    i = par[i]
                return i
            for i in range(len(tb)):
                for j in range(i + 1, len(tb)):
                    a1, a2 = tb[i], tb[j]
                    if min(pt_seg(a2['x1'], a2['y1'], a1), pt_seg(a2['x2'], a2['y2'], a1), pt_seg(a1['x1'], a1['y1'], a2), pt_seg(a1['x2'], a1['y2'], a2)) < (a1['w'] + a2['w']) / 4:
                        par[f(i)] = f(j)
            groups = collections.defaultdict(list)
            for i in range(len(tb)):
                groups[f(i)].append(tb[i])
            for g in groups.values():
                if any(on_layer(p, B) and any(abs(x - p['x']) <= pad_box(p)[0] / 2 + TOL and abs(y - p['y']) <= pad_box(p)[1] / 2 + TOL for t in g for x, y in ((t['x1'], t['y1']), (t['x2'], t['y2']))) for p in P if p['net'] == net):
                    continue
                gv = [v for v in vs if any(pt_seg(v['x'], v['y'], t) < v['d'] / 2 for t in g)]
                if len(gv) < 2:
                    continue
                other = []
                for v in gv:
                    ls = {t['layer'] for t in ts if t['layer'] != B and pt_seg(v['x'], v['y'], t) < v['d'] / 2}
                    ls |= {p.get('layer') for p in P if p['net'] == net and p.get('layer') not in ('all', None) and abs(v['x'] - p['x']) <= pad_box(p)[0] / 2 and abs(v['y'] - p['y']) <= pad_box(p)[1] / 2}
                    other.append(ls)
                common = set.intersection(*other) if other else set()
                if common:
                    L = sum(seglen(t) for t in g)
                    add('换层又换回', net, B, gv[0]['x'], gv[0]['y'], f'{B} 段 {L:.1f} mm 两端孔都回到 {"/".join(sorted(common))}，{len(gv)} 孔')
    order = ['偏心接孔', '偏心接焊盘', '边沿搭接', '换层又换回', '直角', '锐角', '小台阶', '碎线', '重叠', '共线可合并']
    F.sort(key=lambda f: (order.index(f['kind']), f['net'], f['layer']))
    cnt = collections.Counter(f['kind'] for f in F)
    print('合计', len(F), dict(cnt))
    for f in F:
        print(f"{f['kind']:6s} {f['net']:18s} {f['layer']:12s} ({f['x']:.2f},{f['y']:.2f}) {f['note']}")
    if '--json' in a:
        json.dump(F, open(a[a.index('--json') + 1], 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    return 1 if F else 0


if __name__ == '__main__':
    sys.exit(main())
