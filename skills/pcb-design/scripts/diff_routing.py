#!/usr/bin/env python3
"""Compare two routing snapshots (before / after a hand edit or a rework step) net by net.
Reads snapshots, never writes or connects to EDA.

Use it to learn from a user's hand edit (references/reference-learning.md "从用户手改中学习")
or to check what a step really changed. It lists facts; the "why" comes from looking at the
before/after images of each net.

Usage: python diff_routing.py before.json after.json [--nets N1,N2] [--short 0.05]
                              [--png DIR] [--json out.json]

Snapshots use the check_routing_style.py format (unit mm), optionally with
  "comps": [{"ref": "C1", "x": 0, "y": 0, "rot": 0, "side": "top"}, ...]

Output per changed net: removed / added tracks and vias. Then:
  moved parts          components whose position, rotation or side changed
  short new segments   new tracks shorter than --short (default 0.05 mm): usually snapping
                       leftovers of manual routing; list them, ask, do not copy as a style
  one-layer vias       new vias touched by tracks on only one copper layer and by no pad on
                       another layer: nothing uses the layer change
--png DIR draws one before/after image per changed net (needs matplotlib).
"""
import argparse, json, math, os, sys, collections

R = 3  # mm rounding for set comparison


def load(fn):
    s = json.load(open(fn, encoding='utf-8'))
    if s.get('unit', 'mm') != 'mm':
        raise SystemExit('snapshot unit must be mm')
    return s


def tkey(t):
    a = (round(t['x1'], R), round(t['y1'], R)); b = (round(t['x2'], R), round(t['y2'], R))
    return (t.get('net', ''), t['layer'], min(a, b), max(a, b), round(t.get('w', 0), R))


def vkey(v):
    return (v.get('net', ''), round(v['x'], R), round(v['y'], R))


def seglen(k):
    (x1, y1), (x2, y2) = k[2], k[3]
    return math.hypot(x2 - x1, y2 - y1)


def pd(px, py, a, b, c, d):
    vx, vy = c - a, d - b; l = vx * vx + vy * vy or 1e-12
    u = max(0, min(1, ((px - a) * vx + (py - b) * vy) / l))
    return math.hypot(a + u * vx - px, b + u * vy - py)


def diff(A, B, nets=None, short=0.05):
    ta = {tkey(t) for t in A.get('tracks', [])}; tb = {tkey(t) for t in B.get('tracks', [])}
    va = {vkey(v) for v in A.get('vias', [])}; vb = {vkey(v) for v in B.get('vias', [])}
    by = collections.defaultdict(lambda: {'tracks-': [], 'tracks+': [], 'vias-': [], 'vias+': []})
    for k in ta - tb: by[k[0]]['tracks-'].append(k)
    for k in tb - ta: by[k[0]]['tracks+'].append(k)
    for k in va - vb: by[k[0]]['vias-'].append(k)
    for k in vb - va: by[k[0]]['vias+'].append(k)
    if nets:
        by = {n: d for n, d in by.items() if n in nets}
    ca = {c['ref']: c for c in A.get('comps', [])}; cb = {c['ref']: c for c in B.get('comps', [])}
    moved = []
    for r in sorted(set(ca) & set(cb)):
        p, q = ca[r], cb[r]
        if (round(p['x'], R), round(p['y'], R), p.get('rot'), p.get('side')) != (round(q['x'], R), round(q['y'], R), q.get('rot'), q.get('side')):
            moved.append({'ref': r, 'before': [p['x'], p['y'], p.get('rot'), p.get('side')], 'after': [q['x'], q['y'], q.get('rot'), q.get('side')]})
    shorts = [k for n in by for k in by[n]['tracks+'] if seglen(k) < short]
    one = []
    for k in (k for n in by for k in by[n]['vias+']):
        net, x, y = k
        layers = set()
        for t in B.get('tracks', []):
            if t.get('net') == net and pd(x, y, t['x1'], t['y1'], t['x2'], t['y2']) < 0.05 + t.get('w', 0) / 2:
                layers.add(t['layer'])
        pads = [p for p in B.get('pads', []) if p.get('net') == net and abs(p['x'] - x) <= p.get('w', 0) / 2 + 0.01 and abs(p['y'] - y) <= p.get('h', 0) / 2 + 0.01]
        if len(layers | {p.get('layer') for p in pads if p.get('layer') != 'all'}) <= 1 and not any(p.get('layer') == 'all' for p in pads):
            one.append({'net': net, 'x': x, 'y': y, 'layers': sorted(layers), 'pads': [p['ref'] + '.' + p['name'] for p in pads]})
    return by, moved, shorts, one


def draw(A, B, net, out):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Rectangle
    pts = [(t[k1], t[k2]) for S in (A, B) for t in S.get('tracks', []) if t.get('net') == net for k1, k2 in (('x1', 'y1'), ('x2', 'y2'))]
    pts += [(v['x'], v['y']) for S in (A, B) for v in S.get('vias', []) if v.get('net') == net]
    if not pts:
        return
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs) - 1, max(xs) + 1, min(ys) - 1, max(ys) + 1
    layers = sorted({t['layer'] for S in (A, B) for t in S.get('tracks', [])})
    cmap = plt.get_cmap('tab10'); col = {l: cmap(i % 10) for i, l in enumerate(layers)}
    fig, axs = plt.subplots(1, 2, figsize=(16, 8 * (y1 - y0) / max(x1 - x0, 1e-6) + 1))
    for ax, S, tag in zip(axs, (A, B), ('before', 'after')):
        for p in S.get('pads', []):
            if x0 < p['x'] < x1 and y0 < p['y'] < y1:
                w, h = p.get('w', 0.3), p.get('h', 0.3)
                if round(p.get('rot', 0)) % 180 == 90: w, h = h, w
                ax.add_patch(Rectangle((p['x'] - w / 2, p['y'] - h / 2), w, h, fc='#ffe080' if p.get('net') == net else '#eee', ec='#999', lw=.3))
        for t in S.get('tracks', []):
            own = t.get('net') == net
            ax.plot([t['x1'], t['x2']], [t['y1'], t['y2']], color=col[t['layer']] if own else '#ccc', lw=3 if own else 1, alpha=.9 if own else .5, solid_capstyle='round', zorder=3 if own else 1)
        for v in S.get('vias', []):
            if x0 < v['x'] < x1 and y0 < v['y'] < y1:
                ax.add_patch(Circle((v['x'], v['y']), v.get('d', 0.4) / 2, fc='#ffd000' if v.get('net') == net else '#ddd', ec='k', lw=.4, zorder=4))
        ax.set_xlim(x0, x1); ax.set_ylim(y0, y1); ax.set_aspect('equal'); ax.set_title(f'{net} {tag}'); ax.grid(alpha=.3)
    axs[1].legend(handles=[plt.Line2D([0], [0], color=col[l], lw=3, label=l) for l in layers], fontsize=7)
    plt.tight_layout(); plt.savefig(out, dpi=90); plt.close(fig)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('before'); ap.add_argument('after')
    ap.add_argument('--nets'); ap.add_argument('--short', type=float, default=0.05)
    ap.add_argument('--png'); ap.add_argument('--json')
    a = ap.parse_args()
    A, B = load(a.before), load(a.after)
    nets = set(a.nets.split(',')) if a.nets else None
    by, moved, shorts, one = diff(A, B, nets, a.short)
    for n in sorted(by):
        d = by[n]
        print(f"== {n}  tracks -{len(d['tracks-'])} +{len(d['tracks+'])}  vias -{len(d['vias-'])} +{len(d['vias+'])}")
        for k in ('tracks-', 'tracks+', 'vias-', 'vias+'):
            for x in sorted(d[k]): print('  ', k, x[1:])
    print(f'moved parts {len(moved)}')
    for m in moved: print('  ', m['ref'], m['before'], '->', m['after'])
    print(f'short new segments (<{a.short} mm) {len(shorts)}')
    for k in shorts: print('  ', k[0], k[1], k[2], k[3], round(seglen(k), 4))
    print(f'one-layer vias {len(one)}')
    for o in one: print('  ', o)
    if a.png:
        os.makedirs(a.png, exist_ok=True)
        for n in by:
            draw(A, B, n, os.path.join(a.png, 'diff-' + ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in n) + '.png'))
    if a.json:
        json.dump({'nets': {n: {k: [list(map(str, x)) for x in v] for k, v in d.items()} for n, d in by.items()},
                   'moved': moved, 'short': [[k[0], k[1], k[2], k[3], seglen(k)] for k in shorts], 'one_layer_vias': one},
                  open(a.json, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)


if __name__ == '__main__':
    sys.exit(main())
