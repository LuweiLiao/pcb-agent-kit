'''PcbDoc(Altium 二进制) -> 布线孪生网页用的 board.json（离线只读，不碰 Altium）。
坐标约定：
  板中心为原点 mm，y 向上；板中心取板框外接矩形中心。
  焊盘同时存绝对坐标 ax/ay/arot 和器件局部坐标 lx/ly/lrot：abs = pos + R(vrot)·(sx·lx, ly)，sx = 底面 -1 否则 1；vrot 顶面 = rot，底面 = -rot。
层：不写死层号，按 Board6 的叠层链（LAYERnNEXT，从 Top=1 走到 Bottom=32）取铜层顺序，命名 TOP / L2.. / BOT，
    AD 层名（Top Layer、L2-GND ...）和 AD 内部层号一起写进 layer_info，写回 AD 时用。
schema 与 twin-core 的 board.json 相同（comps/nets/outline/tracks/arcs/vias/regions），另加 compregions、layer_info，
器件另带绝对坐标丝印框 aoutline（网页直接画）。
用法：python -I tools/build_board.py <板目录>            读 <板目录>/twin.json 里的 pcbdoc，写 <板目录>/board.json
      python -I tools/build_board.py <PcbDoc> <out board.json>
'''
import collections
import json
import math
import os
import re
import struct
import sys

import olefile

H = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, H)
from pcbtwin.core import pcbdoc as P  # noqa: E402

MIL = 0.0254
U = MIL / 10000          # PcbDoc 内部单位 1/10000 mil -> mm
NONE16 = 0xFFFF
MULTI = 74               # 多层（通孔焊盘）
SILK = {33: 'TOP', 34: 'BOT'}   # 顶/底丝印层号


def board6(o):
    t = o.openstream('Board6/Data').read().decode('latin-1')
    d = {}
    for kv in t.split('|'):
        if '=' in kv:
            k, v = kv.split('=', 1)
            d.setdefault(k, v)
    return d


def stack_of(b6):
    '''叠层链：从 1 (Top) 顺着 LAYERnNEXT 走到 32 (Bottom)。返回 [(AD 层号, AD 层名, 孪生层名)]。'''
    chain, i, seen = [], 1, set()
    while i and i not in seen:
        seen.add(i)
        chain.append(i)
        if i == 32:
            break
        i = int(b6.get('LAYER%dNEXT' % i, '0') or 0)
    if chain[-1] != 32:
        chain.append(32)
    out = []
    for k, n in enumerate(chain):
        name = 'TOP' if n == 1 else 'BOT' if n == 32 else 'L%d' % (k + 1)
        out.append((n, b6.get('LAYER%dNAME' % n, ''), name))
    return out


def arc_pts(s, e, c, sa, ea, step=10):
    '''圆弧从 s 到 e（圆心 c，SA/EA 只用来判方向）：返回 s 和 e 之间的折点，不含两端。（照 twin-core）'''
    a0 = math.atan2(s[1] - c[1], s[0] - c[0])
    a1 = math.atan2(e[1] - c[1], e[0] - c[0])
    r = math.hypot(s[0] - c[0], s[1] - c[1])
    ccw = (a1 - a0) % (2 * math.pi)
    span = math.radians(abs(ea - sa) % 360 or 360)
    sw = ccw if abs(ccw - span) <= abs(2 * math.pi - ccw - span) else ccw - 2 * math.pi
    n = max(2, int(abs(math.degrees(sw)) / step))
    return [(c[0] + r * math.cos(a0 + sw * k / n), c[1] + r * math.sin(a0 + sw * k / n)) for k in range(1, n)]


def _mil(s):
    return float(re.sub('[a-z]+$', '', s.strip()) or 0) * MIL


def outline_of(d):
    '''Board6 的板框顶点（KIND=1 为圆弧：本顶点到下一顶点，圆心 CX/CY）-> 点列 mm（文档坐标）。'''
    n = 0
    while 'VX%d' % n in d:
        n += 1
    v = [(_mil(d['VX%d' % i]), _mil(d['VY%d' % i])) for i in range(n)]
    pts = []
    for i in range(n - 1):          # 最后一个顶点 = 第一个，闭合不重复
        pts.append(v[i])
        if d.get('KIND%d' % i) == '1':
            pts += arc_pts(v[i], v[i + 1], (_mil(d['CX%d' % i]), _mil(d['CY%d' % i])), float(d['SA%d' % i]), float(d['EA%d' % i]))
    return pts


def comps_of(d, raw, ox, oy):
    '''Components6 -> comps。vrot：顶面 = rot，底面 = -rot；adrot/adx/ady 是 AD 原值，写回 AD 用。'''
    comps = {}
    for c, r in zip(d['components'], raw):
        mir = c['side'] == 'bottom'
        rot = c['rot'] % 360
        comps[c['ref']] = {'pkg': c['fp'], 'comment': c['comment'], 'side': 'BOT' if mir else 'TOP',
                           'x': round(c['x'] - ox, 4), 'y': round(c['y'] - oy, 4),
                           'rot': rot, 'mirror': mir, 'vrot': (-rot if mir else rot) % 360, 'adrot': rot,
                           'adx': r.get('X', ''), 'ady': r.get('Y', ''), 'locked': r.get('LOCKED') == 'TRUE', 'pads': []}
    return comps


def add_pads(d, comps, ox, oy, CU, LAYERS):
    '''Pads6 -> 每个器件的 pads（绝对坐标 ax/ay/arot + 局部坐标 lx/ly/lrot）。返回不属于任何器件的焊盘数。'''
    stray = 0
    for p in d['pads']:
        c = comps.get(p['ref'])
        if c is None:
            stray += 1
            continue
        th = p['hole'] > 1e-6
        shp = 'rect' if p['shape'] != 1 else ('circle' if abs(p['w'] - p['h']) < 1e-4 else 'oval')
        ax, ay = p['x'] - ox, p['y'] - oy
        vr = math.radians(c['vrot'])
        dx, dy = ax - c['x'], ay - c['y']
        lx0 = dx * math.cos(vr) + dy * math.sin(vr)
        ly0 = -dx * math.sin(vr) + dy * math.cos(vr)
        arot = p['rot'] % 360
        lay = list(LAYERS) if (th or p['layer'] == MULTI) else [CU.get(p['layer'], 'TOP')]
        c['pads'].append({'pin': p['name'], 'net': p['net'] or '', 'layers': lay,
                          'th': th, 'hole': round(p['hole'], 4) if th else 0, 'ax': round(ax, 4), 'ay': round(ay, 4), 'arot': arot,
                          'shape': shp, 'w': round(p['w'], 4), 'h': round(p['h'], 4),
                          'lx': round((-1 if c['mirror'] else 1) * lx0, 4), 'ly': round(ly0, 4),
                          'lrot': ((c['rot'] - arot) if c['mirror'] else (arot - c['rot'])) % 360})
    return stray


def copper(o, d, ox, oy, CU):
    '''走线、圆弧、过孔、铜区、板内开槽。
    tracks=[层,网,x1,y1,x2,y2,线宽]，arcs=[层,网,cx,cy,r,sa,ea,线宽]，
    vias=[x,y,盘径,孔径,网,起层,止层]，regions=[层,网,点列,孔]，cutouts=[点列...]；
    compregions=封装里用 region 画的焊盘铜 {ref,net,layer,pts}。'''
    r = lambda v: round(v, 4)
    tracks = [[CU[t['layer']], t['net'] or '', r(t['x1'] - ox), r(t['y1'] - oy), r(t['x2'] - ox), r(t['y2'] - oy), r(t['w'])]
              for t in d['tracks'] if t['layer'] in CU]
    arcs = [[CU[a['layer']], a['net'] or '', r(a['cx'] - ox), r(a['cy'] - oy), r(a['r']), round(a['sa'], 4), round(a['ea'], 4), r(a['w'])]
            for a in d.get('arcs', []) if a['layer'] in CU]
    vias = [[r(v['x'] - ox), r(v['y'] - oy), r(v['dia']), r(v['hole']), v['net'] or '', CU.get(v['l1'], 'TOP'), CU.get(v['l2'], 'BOT')]
            for v in d['vias']]
    nets = d['nets']
    pol = P.text_records(o.openstream('Polygons6/Data').read()) if o.exists('Polygons6/Data') else []
    regions, creg, cutouts = [], [], []
    b = o.openstream('Regions6/Data').read() if o.exists('Regions6/Data') else b''
    i = 0
    while i + 5 <= len(b):
        n = struct.unpack_from('<I', b, i + 1)[0]
        rec = b[i + 5:i + 5 + n]
        i += 5 + n
        layer = rec[0]
        net, poly, comp = struct.unpack_from('<HHH', rec, 3)
        pl = struct.unpack_from('<I', rec, 18)[0]
        props = dict(kv.split('=', 1) for kv in rec[22:22 + pl].decode('latin-1').rstrip('\0').split('|') if '=' in kv)
        kind = props.get('KIND', '0')
        rest = rec[22 + pl:]
        nv = struct.unpack_from('<I', rest, 0)[0]
        pts = []
        for k in range(nv):
            x, y = struct.unpack_from('<dd', rest, 4 + 16 * k)
            pts.append([r(x * U - ox), r(y * U - oy)])
        if kind == '1' or props.get('ISBOARDCUTOUT', '').upper() == 'TRUE':
            if len(pts) >= 3:
                cutouts.append(pts)
            continue
        if kind != '0' or layer not in CU:
            continue
        name = ''
        if net != NONE16 and net < len(nets):
            name = nets[net] or ''
        elif poly != NONE16 and poly < len(pol) and pol[poly].get('NET', '').isdigit() and int(pol[poly]['NET']) < len(nets):
            name = nets[int(pol[poly]['NET'])] or ''
        if comp != NONE16 and comp < len(d['components']) and layer in (1, 32):
            creg.append({'ref': d['components'][comp]['ref'], 'net': name, 'layer': CU[layer], 'pts': pts})
        else:
            regions.append([CU[layer], name, pts, []])
    stats = {'tracks_by_layer': dict(collections.Counter(t[0] for t in tracks)),
             'arcs_by_layer': dict(collections.Counter(a[0] for a in arcs)),
             'regions_by_layer': dict(collections.Counter(g[0] for g in regions)),
             'compregions_by_layer': dict(collections.Counter(g['layer'] for g in creg)),
             'cutouts': len(cutouts)}
    return tracks, arcs, vias, regions, creg, cutouts, stats


def silk_outlines(d, comps, ox, oy):
    '''器件丝印框（局部坐标，已含底面 x 镜像，同 twin-core 的约定）+ 绝对坐标 aoutline。
    本面丝印层上属于该器件的线端点 + 焊盘矩形角点，求凸包外扩 0.05 mm；没有丝印线的器件只用焊盘凸包。'''
    from shapely.geometry import MultiPoint
    refs = [c['ref'] for c in d['components']]
    silk = collections.defaultdict(list)
    for t in d['tracks']:
        if t['layer'] in SILK and t['comp'] != NONE16 and t['comp'] < len(refs):
            ref = refs[t['comp']]
            if ref in comps and SILK[t['layer']] == comps[ref]['side']:
                silk[ref] += [(t['x1'] - ox, t['y1'] - oy), (t['x2'] - ox, t['y2'] - oy)]
    n_silk = n_fb = 0
    for ref, c in comps.items():
        ap = []
        for p in c['pads']:
            a = math.radians(p['arot'])
            ca, sa = math.cos(a), math.sin(a)
            for kx, ky in ((1, 1), (1, -1), (-1, 1), (-1, -1)):
                u, v = kx * p['w'] / 2, ky * p['h'] / 2
                ap.append((p['ax'] + u * ca - v * sa, p['ay'] + u * sa + v * ca))
        sp = silk.get(ref, [])
        n_silk += bool(sp)
        n_fb += not sp
        allp = sp + ap
        if len(allp) < 3:
            c['outline'], c['aoutline'] = [], []
            continue
        hull = MultiPoint(allp).convex_hull.buffer(0.05, 1)
        vr = math.radians(c['vrot'])
        cv, sv = math.cos(vr), math.sin(vr)
        sx = -1 if c['mirror'] else 1
        loc, ab = [], []
        for x, y in list(hull.exterior.coords)[:-1]:
            dx, dy = x - c['x'], y - c['y']
            loc.append([round(sx * (dx * cv + dy * sv), 4), round(-dx * sv + dy * cv, 4)])
            ab.append([round(x, 4), round(y, 4)])
        c['outline'], c['aoutline'] = loc, ab
    return {'with_silk': n_silk, 'pads_only': n_fb}


def build(src):
    d = P.read(src)
    o = olefile.OleFileIO(src)
    b6 = board6(o)
    stack = stack_of(b6)
    CU = {n: name for n, _, name in stack}
    LAYERS = [name for _, _, name in stack]
    ol = outline_of(b6)
    xs, ys = [p[0] for p in ol], [p[1] for p in ol]
    ox, oy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
    raw = P.text_records(o.openstream('Components6/Data').read())
    comps = comps_of(d, raw, ox, oy)
    stray = add_pads(d, comps, ox, oy, CU, LAYERS)
    sstat = silk_outlines(d, comps, ox, oy)
    tracks, arcs, vias, regions, creg, cutouts, stats = copper(o, d, ox, oy, CU)
    o.close()
    nets = {}
    for ref, c in comps.items():
        for i, p in enumerate(c['pads']):
            if p['net']:
                nets.setdefault(p['net'], []).append([ref, p['pin'], i])     # [位号, 引脚, 该器件 pads 里的下标]
    org = (_mil(b6.get('ORIGINX', '0')), _mil(b6.get('ORIGINY', '0')))
    return {'source': os.path.abspath(src).replace('\\', '/'), 'mtime': os.path.getmtime(src), 'units': 'mm',
            'origin_note': 'board centre = outline bbox centre（PcbDoc ORIGIN 见 origin_ad_mil）',
            'origin_mil': [round(ox / MIL, 4), round(oy / MIL, 4)], 'origin_ad_mil': [round(v / MIL, 4) for v in org],
            'outline': [[round(x - ox, 4), round(y - oy, 4)] for x, y in ol], 'cutouts': cutouts,
            'layers': LAYERS, 'layer_info': [{'name': nm, 'ad_no': n, 'ad_name': adn} for n, adn, nm in stack],
            'comps': comps, 'nets': nets, 'tracks': tracks, 'arcs': arcs, 'vias': vias, 'regions': regions, 'compregions': creg,
            'stats': dict(stats, stray_pads=stray, **{'silk_' + k: v for k, v in sstat.items()})}


def main():
    a = sys.argv[1:]
    if len(a) == 1:
        cfg = json.load(open(os.path.join(a[0], 'twin.json'), encoding='utf-8'))
        src, dst = cfg['pcbdoc'], os.path.join(a[0], 'board.json')
    elif len(a) == 2:
        src, dst = a
    else:
        sys.exit(__doc__)
    out = build(src)
    tmp = dst + '.tmp'
    json.dump(out, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    os.replace(tmp, dst)
    s = out['stats']
    print('comps', len(out['comps']), 'pads', sum(len(c['pads']) for c in out['comps'].values()), 'stray_pads', s['stray_pads'],
          'nets', len(out['nets']), 'tracks', len(out['tracks']), 'vias', len(out['vias']), 'regions', len(out['regions']),
          'compregions', len(out['compregions']))
    print('layers', ' '.join('%s=%d(%s)' % (L['name'], L['ad_no'], L['ad_name']) for L in out['layer_info']))
    print('origin_mil', out['origin_mil'], 'ad_origin_mil', out['origin_ad_mil'], 'tracks_by_layer', s['tracks_by_layer'])


if __name__ == '__main__':
    main()
