"""板对板连接：把对板上的网名和远端器件挂到本板经连接器出去的网上（只整理事实）。

python b2b.py <本板 netfacts.json> <对板 netfacts.json> <映射 json>...
映射 json：{"core":本板连接器位号, "base":对板连接器位号, "map":{本板引脚号: 对板引脚号}}
（由焊盘几何配出来：两边按各自器件坐标系对齐，GND 引脚全部一致才算对）
结果写回本板 netfacts.json 每根网的 "far" 字段。
"""
import json
import sys


def main(own_p, other_p, maps):
    own = json.load(open(own_p, encoding='utf-8'))
    oth = json.load(open(other_p, encoding='utf-8'))
    opin = {}
    for n, v in oth['nets'].items():
        for p in v['pins']:
            opin[(p['ref'], p['pin'])] = n
    for v in own['nets'].values():
        v.pop('far', None)
    hit = 0
    for mp in maps:
        m = json.load(open(mp, encoding='utf-8'))
        for name, v in own['nets'].items():
            if name == 'GND':
                continue
            for p in v['pins']:
                if p['ref'] != m['core'] or p['pin'] not in m['map']:
                    continue
                opn = m['map'][p['pin']]
                on = opin.get((m['base'], opn))
                far = {'via': f"{m['core']}.{p['pin']}<->{m['base']}.{opn}", 'net': on}
                if on and on in oth['nets'] and len(oth['nets'][on]['pins']) <= 40:
                    pins = []
                    for q in oth['nets'][on]['pins']:
                        if q['ref'] == m['base']:
                            continue
                        dv = oth['devices'].get(q['ref'], {})
                        pins.append({'ref': q['ref'], 'pin': q['pin'], 'name': q['name'],
                                     'part': dv.get('part') or dv.get('lib', ''), 'sheet': dv.get('sheet', '')})
                    far['pins'] = pins
                v.setdefault('far', []).append(far)
                hit += 1
    json.dump(own, open(own_p, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print('far links', hit)


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2], sys.argv[3:])
