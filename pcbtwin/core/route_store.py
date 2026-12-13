'''走线设计的存储和增删（server.py 和命令行共用；只存不布，不做检查）。
设计存在方案文件的 "route" 字段：
  {"tracks": [{"id","net","layer","w","pts":[[x,y],...]}], "vias": [{"id","net","x","y","d","h"}], "regions": [...], "keep": "gnd", "next_id": n}
坐标 mm，同 board.json（板中心原点，y 向上）。端点离同网同层焊盘中心或同网过孔 <= SNAP 就吸到中心（同 rdesign._snap）。
python -I tools/route_store.py <scenario.json>     打印汇总
'''
import json
import math
import os
import sys

SNAP = 0.05
W_DEF = 0.1              # 默认线宽 mm（信号线；电源线宽由 agent 自己给）
VIA_D, VIA_H = 0.30, 0.15   # 全板一种孔：盘 0.30 / 孔 0.15（同 twin-core rgeom 11-23）
# 板目录 twin.json 里的 via_d / via_h 覆盖默认（不同板孔径不同，例如 8 层载板 0.40/0.30 mm）
try:
    _tj = json.load(open(os.path.join(os.environ.get('PT_BOARD', ''), 'twin.json'), encoding='utf-8'))
    VIA_D, VIA_H = float(_tj.get('via_d', VIA_D)), float(_tj.get('via_h', VIA_H))
except Exception:
    pass


def empty_design():
    return {'tracks': [], 'vias': [], 'regions': [], 'keep': 'gnd', 'next_id': 1}


def design_of(s):
    if 'route' not in s:
        s['route'] = empty_design()
    return s['route']


def load(path):
    if os.path.exists(path):
        return json.load(open(path, encoding='utf-8'))
    return {'name': 'work', 'route': empty_design()}


def save(path, s):
    tmp = path + '.tmp'
    json.dump(s, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def pad_centres(board):
    '''[(网, 层集合, (x, y))]：焊盘绝对坐标。'''
    out = []
    for c in board['comps'].values():
        for p in c['pads']:
            if p['net']:
                out.append((p['net'], set(p['layers']), (p['ax'], p['ay'])))
    return out


def _nid(d, p):
    i = d['next_id']
    d['next_id'] += 1
    return f'{p}{i}'


def _snap(board, d, net, layer, pt):
    best = None
    for n, ls, c in pad_centres(board):
        if n == net and layer in ls:
            dd = math.dist(c, pt)
            if dd <= SNAP and (best is None or dd < best[0]):
                best = (dd, c)
    for v in d['vias']:
        if v['net'] == net:
            dd = math.dist((v['x'], v['y']), pt)
            if dd <= SNAP and (best is None or dd < best[0]):
                best = (dd, (v['x'], v['y']))
    return [round(best[1][0], 4), round(best[1][1], 4)] if best else [round(pt[0], 4), round(pt[1], 4)]


def add_track(board, s, net, layer, pts, w=None):
    d = design_of(s)
    if layer not in board['layers']:
        raise ValueError(f'层 {layer} 不能走线')
    if net not in board['nets']:
        raise ValueError(f'没有这个网 {net}')
    pts = [list(map(float, p)) for p in pts]
    if len(pts) < 2:
        raise ValueError('一段线至少两个点')
    pts[0] = _snap(board, d, net, layer, pts[0])
    pts[-1] = _snap(board, d, net, layer, pts[-1])
    pts = [[round(x, 4), round(y, 4)] for x, y in pts]
    t = {'id': _nid(d, 't'), 'net': net, 'layer': layer, 'w': round(float(w) if w else W_DEF, 5), 'pts': pts}
    d['tracks'].append(t)
    return t


def add_region(board, s, net, layer, pts):
    '''实心铜皮（多边形，mm）。'''
    d = design_of(s)
    if len(pts) < 3:
        raise ValueError('铜皮至少 3 个点')
    r = {'id': _nid(d, 'r'), 'net': net, 'layer': layer, 'pts': [[round(float(x), 4), round(float(y), 4)] for x, y in pts]}
    d['regions'].append(r)
    return r


def add_via(board, s, net, x, y, dia=None, hole=None, snap_pad=True):
    d = design_of(s)
    if net not in board['nets']:
        raise ValueError(f'没有这个网 {net}')
    x, y = float(x), float(y)
    if snap_pad:                 # 盘中孔：靠近同网焊盘中心就落到中心
        for n, _, c in pad_centres(board):
            if n == net and math.dist(c, (x, y)) <= SNAP:
                x, y = c
                break
    v = {'id': _nid(d, 'v'), 'net': net, 'x': round(x, 4), 'y': round(y, 4),
         'd': float(dia) if dia else VIA_D, 'h': float(hole) if hole else VIA_H}
    d['vias'].append(v)
    return v


def delete(s, ids):
    d = design_of(s)
    ids = set(ids)
    n0 = len(d['tracks']) + len(d['vias']) + len(d['regions'])
    d['tracks'] = [t for t in d['tracks'] if t['id'] not in ids]
    d['vias'] = [v for v in d['vias'] if v['id'] not in ids]
    d['regions'] = [r for r in d['regions'] if r['id'] not in ids]
    return n0 - (len(d['tracks']) + len(d['vias']) + len(d['regions']))


def delete_net(s, net):
    d = design_of(s)
    return delete(s, [o['id'] for o in d['tracks'] + d['vias'] + d['regions'] if o['net'] == net])


def set_pts(board, s, tid, pts):
    '''改一段线的折点（端点照样吸附，同 rdesign.set_pts）。'''
    d = design_of(s)
    for t in d['tracks']:
        if t['id'] == tid:
            pts = [list(map(float, p)) for p in pts]
            pts[0] = _snap(board, d, t['net'], t['layer'], pts[0])
            pts[-1] = _snap(board, d, t['net'], t['layer'], pts[-1])
            t['pts'] = [[round(x, 4), round(y, 4)] for x, y in pts]
            return t
    raise KeyError(tid)


def summary(s):
    d = design_of(s)
    L = sum(math.dist(a, b) for t in d['tracks'] for a, b in zip(t['pts'], t['pts'][1:]))
    return {'tracks': len(d['tracks']), 'vias': len(d['vias']), 'regions': len(d['regions']),
            'nets': len({o['net'] for o in d['tracks'] + d['vias']}), 'len_mm': round(L, 3)}


def export_ad(board, s, nets=None):
    '''写回 AD 的清单（同 twin-core rdesign.export_ad）：坐标/线宽 mil（AD 文档坐标 = 板中心原点 + origin_mil），
    层给 AD 层名（按 board.json layer_info，不写死）。nets 给了就只出这些网。'''
    d = design_of(s)
    ox, oy = board['origin_mil']
    ad = {L['name']: L['ad_name'] for L in board.get('layer_info', [])}
    mil = lambda v, o: round(o + v / 0.0254, 4)
    keep = (lambda n: n in nets) if nets else (lambda n: True)
    tr = [{'x1': mil(a[0], ox), 'y1': mil(a[1], oy), 'x2': mil(b[0], ox), 'y2': mil(b[1], oy),
           'width': round(t['w'] / 0.0254, 4), 'layer': t['layer'], 'ad_layer': ad.get(t['layer'], t['layer']),
           'net': t['net'], 'src': t['id']}
          for t in d['tracks'] if keep(t['net']) for a, b in zip(t['pts'], t['pts'][1:])]
    vs = [{'x': mil(v['x'], ox), 'y': mil(v['y'], oy), 'size': round(v['d'] / 0.0254, 4), 'hole_size': round(v['h'] / 0.0254, 4),
           'net': v['net'], 'src': v['id']} for v in d['vias'] if keep(v['net'])]
    return {'origin_mil': [ox, oy], 'tracks': tr, 'vias': vs}


if __name__ == '__main__':
    print(json.dumps(summary(load(sys.argv[1])), ensure_ascii=False))
