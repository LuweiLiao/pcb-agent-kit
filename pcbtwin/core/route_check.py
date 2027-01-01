'''连通性和剩余飞线（只判几何接触，不做 DRC）：给 twin-core 前端的 /design/check 和 /metrics 用，格式照 twin-core。
铜 = PcbDoc 现有铜（board.json 的 tracks/vias）+ 孪生设计铜（方案 route 字段）。
同网的焊盘、线段、过孔按接触并成块：线端点落在同层焊盘里（含半线宽）、线段之间相接、过孔压在线段上或焊盘里。
块之间按焊盘最小生成树出剩余飞线（Prim，同块的焊盘距离当 0）。
python -I tools/route_check.py <板目录>     打印汇总
'''
import json
import math
import os
import re
import sys
import time

_POWER_CTRL_EXCLUDE_SRC = (
    r"(?!.*(?:^|[_-])(?:EN|DIS|DET|MON|SEL|RST|CTRL|CTL|SENSE|VSENSE|SNS|FAULT|FLAG|"
    r"PG|OK|STAT|SW|FB|GATE|DRV|SHDN|ON|OFF|INT|NINT|IRQ|RDY|ALERT|LED)(?:$|[_-]))"
)
_POWER_ADC_EXCLUDE_SRC = r"(?!.*(?:^|[_-])ADC(?:$|[_-]))"
_GND_NET_BODY_SRC = (
    r"(?:[A-Z0-9]+[_-])*(?:GND|PGND|AGND|DGND|HGND|HVGND|SGND|CGND|EARTH|CHASSIS|"
    r"VSS|AVSS|DVSS|PVSS)"
    r"(?:\d+V\d*|\d+(?:\.\d+)?V|\d+P\d+|\d+|[_-][A-Z0-9]+)*"
    r"|(?:PE|FG)"
    r"|(?:[A-Z0-9]+[_-])*SHIELD(?:[_-][A-Z0-9]+)*"
)
_POWER_RAIL_BODY_SRC = (
    r"(?:[A-Z0-9]+[_-])*(?:VCC(?:IN|IO\d*)?|VDD(?:A|Q|D|H|L|IO|CR|\d+A?|\d+TXRX\d*)?|"
    r"VBAT\d*|VBATT|VIN|VOUT|VBUSC?|VM|VMOT|VPWR|VSYS|VCORE|VCAP|"
    r"AVCC|AVDD|DVDD|PVDD|PVCC|DVCC|IOVDD|VREF|VDDIO|VCCA|VCCD|"
    r"VANA|VDIG|VIO|VAUX|VDRV|VREG|VSUP|DCBUS|DC[_-]?IN|LDO\d*|PWR|POWER)"
    r"(?:\d+V\d*[A-Z]?|\d+(?:\.\d+)?V|\d+P\d+|\d+|[_-][A-Z0-9]+(?:\.[0-9]+)?)*"
    r"|(?:[A-Z0-9]+[_-])*(?:[ADPM+-]?\d+(?:\.\d+)?V\d*|V\d+P\d+)(?:[_-][A-Z0-9]+)*"
    r"|[ADPM]\d+\.\d+(?:[_-][A-Z0-9]+)*"
    r"|(?:V[_-])?BAT\d*"
    r"|(?:(?:[A-Z0-9]+[_-])*(?:V?BAT\d*|VBATT|VIN|VOUT|VBUS|VCC|VDD|AVDD|DVDD|VREF|VLED[_-]?P|AVDD[_-]?P|PWR|VSYS|SYS|LIPO|CELL)|B)\+"
)

GND_PLANE_NET_RE = re.compile(
    r"^"
    + _POWER_CTRL_EXCLUDE_SRC
    + r"(?:[A-Z0-9]+[_-])*(?:GND[AD]?|PGND|AGND|DGND|HGND|HVGND|SGND|CGND|"
    r"VSS[AD]?|AVSS|DVSS|PVSS|EARTH|CHASSIS)(?:[_-][A-Z0-9]+|\d+)*$",
    re.IGNORECASE,
)

POWER_RAIL_NET_RE = re.compile(
    r"^"
    + _POWER_CTRL_EXCLUDE_SRC
    + _POWER_ADC_EXCLUDE_SRC
    + r"(?:"
    + _POWER_RAIL_BODY_SRC
    + r")$",
    re.IGNORECASE,
)

POWER_OR_GND_NET_RE = re.compile(
    r"^"
    + _POWER_CTRL_EXCLUDE_SRC
    + r"(?:"
    + _GND_NET_BODY_SRC
    + r"|"
    + _POWER_ADC_EXCLUDE_SRC
    + r"(?:"
    + _POWER_RAIL_BODY_SRC
    + r"))$",
    re.IGNORECASE,
)


def is_gnd_plane_net(n):
    s = str(n or '').strip()
    return bool(s and GND_PLANE_NET_RE.match(s))


def is_power(n):
    s = str(n or '').strip()
    if not s:
        return False
    return is_gnd_plane_net(s) or bool(POWER_RAIL_NET_RE.match(s))


def _seg_dist(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2)) if L2 else 0.0
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _point_in_or_near_poly(pt, ring, tol=0.0):
    px, py = float(pt[0]), float(pt[1])
    xs = [float(q[0]) for q in ring]
    ys = [float(q[1]) for q in ring]
    if px < min(xs) - tol or px > max(xs) + tol or py < min(ys) - tol or py > max(ys) + tol:
        return False
    n = len(ring)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = float(ring[i][0]), float(ring[i][1])
        xj, yj = float(ring[j][0]), float(ring[j][1])
        if _seg_dist((px, py), (xi, yi), (xj, yj)) <= tol:
            return True
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi + 1e-30) + xi):
            inside = not inside
        j = i
    return inside


def _in_pad(p, pt, tol=0.0):
    poly = p.get('poly')
    if poly and len(poly) >= 3:
        return _point_in_or_near_poly(pt, poly, tol=tol)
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
        cx_b = float(c.get('x', 0.0))
        cy_b = float(c.get('y', 0.0))
        mir_b = bool(c.get('mirror', False))
        rot_b = float(c.get('rot', 0.0)) % 360.0
        vrot_b = float(c.get('vrot', (-rot_b if mir_b else rot_b) % 360.0))
        vr_b = math.radians(vrot_b)
        cv_b, sv_b = math.cos(vr_b), math.sin(vr_b)
        sx_b = -1.0 if mir_b else 1.0
        for p in c['pads']:
            if not p.get('net'):
                continue
            lx, ly = float(p.get('lx', 0.0)), float(p.get('ly', 0.0))
            ax = cx + sx * lx * cv - ly * sv
            ay = cy + sx * lx * sv + ly * cv
            lrot = float(p.get('lrot', 0.0))
            arot = ((rot - lrot) if mir else (rot + lrot)) % 360.0
            np = dict(p, ax=round(ax, 4), ay=round(ay, 4), arot=arot)
            if p.get('poly') and len(p['poly']) >= 3:
                new_poly = []
                for q in p['poly']:
                    dx_p = float(q[0]) - cx_b
                    dy_p = float(q[1]) - cy_b
                    lx_p = sx_b * (dx_p * cv_b + dy_p * sv_b)
                    ly_p = -dx_p * sv_b + dy_p * cv_b
                    new_poly.append([
                        round(cx + sx * lx_p * cv - ly_p * sv, 4),
                        round(cy + sx * lx_p * sv + ly_p * cv, 4),
                    ])
                np['poly'] = new_poly
            if not p.get('th'):
                np['layers'] = ['BOT' if mir else 'TOP']
            pads_of.setdefault(p['net'], []).append(np)
    return pads_of


def _ring_abs_area(ring):
    acc = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        acc += x1 * y2 - x2 * y1
    return abs(acc) * 0.5


def _build_region_poly(outer, holes=None):
    """Build a valid Shapely polygon for a copper region, subtracting valid holes."""
    from shapely.geometry import Polygon

    outer_pts = [(float(p[0]), float(p[1])) for p in outer]
    if len(outer_pts) < 3:
        return None
    valid_holes = []
    if holes and isinstance(holes, (list, tuple)):
        for h in holes:
            if not isinstance(h, (list, tuple)) or len(h) < 3:
                continue
            hp = [(float(p[0]), float(p[1])) for p in h]
            if _ring_abs_area(hp) > 1e-9:
                valid_holes.append(hp)
    try:
        poly = Polygon(outer_pts, valid_holes or None).buffer(0)
    except Exception:
        poly = Polygon(outer_pts).buffer(0)
        for hp in valid_holes:
            try:
                sub = Polygon(hp).buffer(0)
                if not sub.is_empty:
                    poly = poly.difference(sub)
            except Exception:
                continue
        poly = poly.buffer(0)
    return None if poly.is_empty else poly


def _pad_geom(p):
    """Return a Shapely geometry matching `_in_pad` (custom polygon, circle, or rotated rectangle)."""
    from shapely.affinity import rotate
    from shapely.geometry import Point, Polygon, box

    poly = p.get('poly')
    if poly and len(poly) >= 3:
        g = Polygon([(float(q[0]), float(q[1])) for q in poly]).buffer(0)
        if not g.is_empty and g.area > 1e-9:
            return g
    ax, ay = float(p['ax']), float(p['ay'])
    w = max(float(p.get('w', 0.0)), 1e-4)
    h = max(float(p.get('h', w)), 1e-4)
    if p.get('shape') == 'circle':
        return Point(ax, ay).buffer(w / 2.0, quad_segs=16)
    g = box(ax - w / 2.0, ay - h / 2.0, ax + w / 2.0, ay + h / 2.0)
    arot = float(p.get('arot', 0.0)) % 360.0
    if abs(arot) > 1e-6:
        g = rotate(g, arot, origin=(ax, ay))
    return g


def _bboxes_within(b1, b2, tol):
    return not (
        b1[2] + tol < b2[0]
        or b2[2] + tol < b1[0]
        or b1[3] + tol < b2[1]
        or b2[3] + tol < b1[1]
    )


def copper_regions(board, design):
    """Return hole-aware solid copper polygons per net: `{net: [(layer, Polygon)]}`.

    Handles `board['regions']` and `design['regions']` symmetrically (including `GND`
    when explicit `GND` regions exist) while honoring `replace_nets` and `drop_ad`.
    """
    skip = set((design or {}).get('replace_nets', []))
    drop = (design or {}).get('drop_ad', {})
    dr = set(drop.get('regions', []))
    regs_by_net = {}

    for i, reg in enumerate(board.get('regions', [])):
        if i in dr:
            continue
        if isinstance(reg, dict):
            lay = str(reg.get('layer') or '')
            net = str(reg.get('net') or '')
            pts = reg.get('pts') or []
            holes = reg.get('holes') or []
        elif len(reg) >= 3:
            lay = str(reg[0] or '')
            net = str(reg[1] or '')
            pts = reg[2] or []
            holes = reg[3] if len(reg) >= 4 else []
        else:
            continue
        if not net or not lay or net in skip or len(pts) < 3:
            continue
        poly = _build_region_poly(pts, holes)
        if poly is not None:
            regs_by_net.setdefault(net, []).append((lay, poly))

    for reg in (design or {}).get('regions', []):
        if isinstance(reg, dict):
            lay = str(reg.get('layer') or '')
            net = str(reg.get('net') or '')
            pts = reg.get('pts') or []
            holes = reg.get('holes') or []
        elif len(reg) >= 3:
            lay = str(reg[0] or '')
            net = str(reg[1] or '')
            pts = reg[2] or []
            holes = reg[3] if len(reg) >= 4 else []
        else:
            continue
        if not net or not lay or len(pts) < 3:
            continue
        poly = _build_region_poly(pts, holes)
        if poly is not None:
            regs_by_net.setdefault(net, []).append((lay, poly))

    return regs_by_net


def copper(board, design):
    '''按网分好的段和孔：segs[net] = [(层, a, b, w)]，vias[net] = [(x, y, d)]。

    实心铜区（含孔洞与 GND 铜区）通过 `copper_regions(board, design)` 以真实多边形
    参与连通性判断，不再退化为外边界 + 质心辐条（避免跨孔洞误连与内部焊盘漏连）。
    '''
    segs, vias = {}, {}
    skip = set((design or {}).get('replace_nets', []))   # 方案里重画的网：不计 AD 现有的铜
    drop = (design or {}).get('drop_ad', {})               # 只拆 AD 原有的部分对象（按 board.json 下标）
    dt, da, dv = set(drop.get('tracks', [])), set(drop.get('arcs', [])), set(drop.get('vias', []))
    for i, t in enumerate(board.get('tracks', [])):
        if i in dt:
            continue
        if isinstance(t, dict):
            net = str(t.get('net') or '')
            if net in skip:
                continue
            lay = str(t.get('layer') or '')
            w = float(t.get('w', 0.0))
            segs_spec = t.get('segs')
            added_from_segs = False
            if segs_spec:
                for sg in segs_spec:
                    if not sg:
                        continue
                    if sg[0] == 'L' and len(sg) >= 5:
                        segs.setdefault(net, []).append(
                            (lay, (float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4])), w)
                        )
                        added_from_segs = True
                    elif sg[0] == 'A' and len(sg) >= 6:
                        cx, cy, rad, a0, a1 = (float(sg[k]) for k in range(1, 6))
                        if max(abs(a0), abs(a1)) <= 2.0 * math.pi + 1e-3:
                            sa_r, ea_r = (a0, a1) if a1 > a0 else (a1, a0)
                            sa_d, ea_d = math.degrees(sa_r), math.degrees(ea_r)
                        else:
                            sa_d, ea_d = a0, a1
                        for n_a, l_a, p0, p1, w_a in _arc_segments((lay, net, cx, cy, rad, sa_d, ea_d, w)):
                            segs.setdefault(n_a, []).append((l_a, p0, p1, w_a))
                        added_from_segs = True
            if not added_from_segs:
                for a, b in zip(t.get('pts', []), t.get('pts', [])[1:]):
                    segs.setdefault(net, []).append((lay, tuple(a), tuple(b), w))
        elif t[1] not in skip:
            segs.setdefault(t[1], []).append((t[0], (t[2], t[3]), (t[4], t[5]), t[6]))
    for i, a in enumerate(board.get('arcs', [])):
        if i in da:
            continue
        net_key = str(a.get('net') or '') if isinstance(a, dict) else a[1]
        if net_key not in skip:
            for net, lay, p0, p1, w in _arc_segments(a):
                segs.setdefault(net, []).append((lay, p0, p1, w))
    for i, v in enumerate(board.get('vias', [])):
        if i in dv:
            continue
        if isinstance(v, dict):
            net = str(v.get('net') or '')
            if net not in skip:
                vias.setdefault(net, []).append((float(v['x']), float(v['y']), float(v['d'])))
        elif v[4] not in skip:
            vias.setdefault(v[4], []).append((v[0], v[1], v[2]))
    for t in (design or {}).get('tracks', []):
        if isinstance(t, dict):
            net = str(t.get('net') or '')
            lay = str(t.get('layer') or '')
            w = float(t.get('w', 0.0))
            segs_spec = t.get('segs')
            added_from_segs = False
            if segs_spec:
                for sg in segs_spec:
                    if not sg:
                        continue
                    if sg[0] == 'L' and len(sg) >= 5:
                        segs.setdefault(net, []).append(
                            (lay, (float(sg[1]), float(sg[2])), (float(sg[3]), float(sg[4])), w)
                        )
                        added_from_segs = True
                    elif sg[0] == 'A' and len(sg) >= 6:
                        cx, cy, rad, a0, a1 = (float(sg[k]) for k in range(1, 6))
                        if max(abs(a0), abs(a1)) <= 2.0 * math.pi + 1e-3:
                            sa_r, ea_r = (a0, a1) if a1 > a0 else (a1, a0)
                            sa_d, ea_d = math.degrees(sa_r), math.degrees(ea_r)
                        else:
                            sa_d, ea_d = a0, a1
                        for n_a, l_a, p0, p1, w_a in _arc_segments((lay, net, cx, cy, rad, sa_d, ea_d, w)):
                            segs.setdefault(n_a, []).append((l_a, p0, p1, w_a))
                        added_from_segs = True
            if not added_from_segs:
                for a, b in zip(t.get('pts', []), t.get('pts', [])[1:]):
                    segs.setdefault(net, []).append((lay, tuple(a), tuple(b), w))
        elif len(t) >= 7:
            segs.setdefault(str(t[1]), []).append((str(t[0]), (float(t[2]), float(t[3])), (float(t[4]), float(t[5])), float(t[6])))
    for a in (design or {}).get('arcs', []):
        for net, lay, p0, p1, w in _arc_segments(a):
            segs.setdefault(net, []).append((lay, p0, p1, w))
    for v in (design or {}).get('vias', []):
        if isinstance(v, dict):
            vias.setdefault(str(v.get('net') or ''), []).append((float(v['x']), float(v['y']), float(v['d'])))
        elif len(v) >= 5:
            vias.setdefault(str(v[4]), []).append((float(v[0]), float(v[1]), float(v[2])))
    return segs, vias


def _seg_hits_pad(p, a, b, tol):
    """线段任一点落进焊盘（polygon 焊盘用精确几何距离，其余按 0.03 mm 取点）。"""
    poly = p.get('poly')
    if poly and len(poly) >= 3:
        from shapely.geometry import LineString

        return _pad_geom(p).distance(LineString([a, b])) <= tol
    n = max(1, int(math.dist(a, b) / 0.03))
    return any(_in_pad(p, (a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n), tol) for k in range(n + 1))


def net_rats(pads, S, V, regions=None):
    '''一根网：返回 (块数, 剩余飞线 [(a, b)])。'''
    R = regions or []
    nP, nS, nV, nR = len(pads), len(S), len(V), len(R)
    par = list(range(nP + nS + nV + nR))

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
    if nR:
        from shapely.geometry import LineString, Point

        reg_tol = 1e-3
        r_bounds = [poly.bounds for _, poly in R]
        pad_geoms = [_pad_geom(p) for p in pads]
        pad_bounds = [g.bounds for g in pad_geoms]
        seg_geoms = [LineString([a, b]) for _, a, b, _ in S]
        seg_bounds = [g.bounds for g in seg_geoms]
        via_pts = [Point(x, y) for x, y, _ in V]

        for r_idx, (r_lay, r_poly) in enumerate(R):
            r_node = nP + nS + nV + r_idx
            rb = r_bounds[r_idx]
            for i, p in enumerate(pads):
                if r_lay in p['layers'] and _bboxes_within(rb, pad_bounds[i], reg_tol):
                    if r_poly.distance(pad_geoms[i]) <= reg_tol:
                        u(r_node, i)
            for k, (x, y, d) in enumerate(V):
                vr = d / 2.0 + reg_tol
                if _bboxes_within(rb, (x, y, x, y), vr):
                    if r_poly.distance(via_pts[k]) <= vr:
                        u(r_node, nP + nS + k)
            for j, (L, _, _, w) in enumerate(S):
                if L != r_lay:
                    continue
                sw = w / 2.0 + reg_tol
                if _bboxes_within(rb, seg_bounds[j], sw):
                    if r_poly.distance(seg_geoms[j]) <= sw:
                        u(r_node, nP + j)
            for r2 in range(r_idx + 1, nR):
                r2_lay, r2_poly = R[r2]
                if r2_lay != r_lay:
                    continue
                if _bboxes_within(rb, r_bounds[r2], reg_tol):
                    if r_poly.distance(r2_poly) <= reg_tol:
                        u(r_node, nP + nS + nV + r2)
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
    regs_by_net = copper_regions(board, design)
    pads_of = effective_pads(board, placements)
    rats, rats_gnd, state = [], [], {}
    sig_mm = pwr_mm = 0.0
    for n, ps in pads_of.items():
        if len(ps) < 2:
            state[n] = 'single'
            continue
        groups, rs = net_rats(ps, segs.get(n, []), vias.get(n, []), regions=regs_by_net.get(n))
        state[n] = 'done' if groups == 1 else ('part' if groups < len(ps) else 'none')
        for a, b in rs:
            item = [n, [round(a[0], 4), round(a[1], 4)], [round(b[0], 4), round(b[1], 4)]]
            (rats_gnd if is_gnd_plane_net(n) else rats).append(item)     # GND 单列：twin-core 的飞线本来就不画 GND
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
