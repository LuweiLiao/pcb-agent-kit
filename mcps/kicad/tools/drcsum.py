"""DRC json 摘要；给两个文件时列出新增的问题。  drcsum.py now.json [before.json]"""
import collections, json, re, sys
ox, oy = 141.6311, 105.0036
CU = ('clearance', 'shorting_items', 'hole_clearance', 'hole_to_hole', 'tracks_crossing', 'track_dangling', 'via_dangling')
def load(f): return json.load(open(f, encoding='utf-8'))
def keys(d): return {(v['type'], tuple((round(i['pos']['x'], 3), round(i['pos']['y'], 3)) for i in v['items'])): v for v in d['violations'] if v['type'] in CU}
def summ(d, name):
    un = collections.Counter(re.search(r'\[(.*?)\]', u['items'][0]['description']).group(1) for u in d['unconnected_items'])
    print(f"{name}: 非GND未连接 {sum(c for k, c in un.items() if k != 'GND')}  GND {un['GND']}  铜错误 {dict(collections.Counter(v['type'] for v in d['violations'] if v['type'] in CU))}")
    print("   ", sorted((k, c) for k, c in un.items() if k != 'GND'))
now = load(sys.argv[1]); summ(now, '现在')
if len(sys.argv) > 2:
    old = load(sys.argv[2]); summ(old, '之前')
    new = [v for k, v in keys(now).items() if k not in keys(old)]
    print('新增铜错误', len(new))
    for v in new:
        p = v['items'][0]['pos']
        print('  ', v['type'], (round(p['x'] - ox, 2), round(-(p['y'] - oy), 2)), ' | '.join(i['description'][:60] for i in v['items']))
