"""逐网整理事实给 agent 判断分类用：只整理，不判断。离线读文件，不碰 AD。

python netfacts.py <工程目录(含 .PcbDoc 和 .SchDoc)> <输出 netfacts.json>

每根网：名字、连到的焊盘（位号、引脚号、原理图引脚名、引脚电气类型）、
器件（型号/Comment、封装、所在页、参数里的阻值容值）、是否有电源端口同名、过孔/走线数量。
"""
import glob
import json
import os
import re
import struct
import sys
from collections import defaultdict

import olefile

from pcbtwin.core import pcbdoc  # noqa: E402

ELEC = {'0': 'input', '1': 'io', '2': 'output', '3': 'open_collector', '4': 'passive',
        '5': 'hiz', '6': 'open_emitter', '7': 'power'}


def sch_records(path):
    data = olefile.OleFileIO(path).openstream('FileHeader').read()
    recs, i = [], 0
    while i + 4 <= len(data):
        n = struct.unpack('<I', data[i:i + 4])[0] & 0xFFFFFF
        i += 4
        body = data[i:i + n]
        i += n
        kv = {}
        if body[:1] == b'|':
            for part in body.decode('utf-8', 'replace').strip('\x00').split('|'):
                if '=' in part:
                    k, v = part.split('=', 1)
                    kv[k.upper()] = v
        recs.append(kv)
    return recs[1:]                      # 第 0 条是文件头；OWNERINDEX 按去掉文件头后的序号


def read_sch(folder):
    """位号 -> {sheet, params, footprint, pins:{引脚号:(名字,电气类型)}}；以及电源端口名集合。"""
    parts, power_ports, net_labels = {}, defaultdict(set), defaultdict(set)
    for f in sorted(glob.glob(os.path.join(folder, '*.SchDoc'))):
        sheet = re.sub(r'^.*?-(?=[^-]+\.SchDoc$)|\.SchDoc$', '', os.path.basename(f))
        recs = sch_records(f)
        info = {idx: {'sheet': sheet, 'params': {}, 'pins': {}, 'lib': r.get('LIBREFERENCE', ''),
                      'desc': r.get('COMPONENTDESCRIPTION', '')}
                for idx, r in enumerate(recs) if r.get('RECORD') == '1'}
        for r in recs:
            rt = r.get('RECORD')
            if rt == '17' and r.get('TEXT'):
                power_ports[r['TEXT']].add(sheet)
            if rt == '25' and r.get('TEXT'):
                net_labels[r['TEXT']].add(sheet)
            o = r.get('OWNERINDEX', '')
            if not o.lstrip('-').isdigit() or int(o) not in info:
                continue
            c = info[int(o)]
            if rt == '34':
                c['des'] = r.get('TEXT')
            elif rt == '41':
                c['params'][r.get('NAME', '')] = r.get('TEXT', '')
            elif rt == '45' and r.get('MODELTYPE') == 'PCBLIB' and r.get('ISCURRENT') == 'T':
                c['footprint'] = r.get('MODELNAME')
            elif rt == '2':
                num = r.get('DESIGNATOR', '')
                if num:
                    c['pins'][num] = (r.get('NAME', ''), ELEC.get(r.get('ELECTRICAL', '0'), '?'))
        for idx, c in info.items():
            uid = recs[idx].get('UNIQUEID', '')
            if not uid:
                continue
            # 按原理图器件 UNIQUEID 归档（位号会在不同页重复，不能用位号对）；多部件器件同一 UID，引脚合并
            key = (sheet, uid)
            if key in parts:
                parts[key]['pins'].update(c['pins'])
                parts[key]['params'].update(c['params'])
            else:
                parts[key] = c
    by_uid = defaultdict(list)
    for (sheet, uid), c in parts.items():
        by_uid[uid].append(c)
    return by_uid, power_ports, net_labels


VAL_KEYS = ('Value', 'VALUE', 'Comment', 'Resistance', 'Capacitance', 'Inductance', 'Supplier Part', 'Manufacturer Part', 'Manufacturer', 'Datasheet')


def main(folder, out):
    pcb_path = glob.glob(os.path.join(folder, '*.PcbDoc'))
    assert len(pcb_path) == 1, pcb_path
    pcb = pcbdoc.read(pcb_path[0])
    by_uid, power_ports, net_labels = read_sch(folder)
    comps = {c['ref']: c for c in pcb['components']}
    # PCB 器件 -> 原理图器件：SOURCEUNIQUEID 最后一段 = 原理图 UNIQUEID
    ole = olefile.OleFileIO(pcb_path[0])
    crec = pcbdoc.text_records(ole.openstream('Components6/Data').read())
    ole.close()
    parts, unmatched = {}, []
    for c in crec:
        ref = c.get('SOURCEDESIGNATOR', '')
        uid = c.get('SOURCEUNIQUEID', '').strip('\\').split('\\')[-1]
        cands = by_uid.get(uid, [])
        if len(cands) == 1:
            parts[ref] = dict(cands[0])
        else:
            unmatched.append((ref, uid, len(cands)))
            parts[ref] = {'sheet': '', 'params': {}, 'pins': {}, 'lib': '', 'desc': ''}
        parts[ref]['lib'] = c.get('SOURCELIBREFERENCE') or parts[ref]['lib']
        parts[ref]['desc'] = c.get('SOURCEDESCRIPTION') or parts[ref]['desc']
        parts[ref]['hier'] = c.get('SOURCEHIERARCHICALPATH', '')
    if unmatched:
        print('unmatched PCB components (no unique schematic part):', unmatched[:20])

    nets = defaultdict(lambda: {'pins': [], 'tracks': 0, 'vias': 0, 'track_len_mm': 0.0})
    seen = set()
    for p in pcb['pads']:
        if not p['net'] or not p['ref']:
            continue
        key = (p['net'], p['ref'], p['name'])
        if key in seen:                       # 同一引脚多个焊盘（通孔/多层）只记一次
            continue
        seen.add(key)
        sp = parts.get(p['ref'], {})
        pname = sp.get('pins', {}).get(p['name'], ('', ''))[0]   # 电气类型库里基本全是 passive，不可信，不输出
        nets[p['net']]['pins'].append({'ref': p['ref'], 'pin': p['name'], 'name': pname})
    for t in pcb['tracks']:
        if t['net']:
            n = nets[t['net']]
            n['tracks'] += 1
            n['track_len_mm'] += ((t['x2'] - t['x1']) ** 2 + (t['y2'] - t['y1']) ** 2) ** 0.5
    for v in pcb['vias']:
        if v['net']:
            nets[v['net']]['vias'] += 1

    used = set()
    for name, n in nets.items():
        n['track_len_mm'] = round(n['track_len_mm'], 1)
        n['power_port'] = sorted(power_ports.get(name, []))
        n['net_label_sheets'] = sorted(net_labels.get(name, []))
        n['refs'] = sorted({p['ref'] for p in n['pins']})
        used.update(n['refs'])

    devices = {}
    for ref in sorted(used):
        c, sp = comps.get(ref, {}), parts.get(ref, {})
        pp = sp.get('params', {})
        part = pp.get('Manufacturer Part') or pp.get('Comment') or c.get('comment', '')
        devices[ref] = {
            'part': part if part != '*' else '', 'footprint': c.get('fp') or sp.get('footprint', ''),
            'lib': sp.get('lib') or c.get('lib', ''), 'desc': sp.get('desc', ''), 'sheet': sp.get('sheet', ''),
            'side': c.get('side', ''), 'hier': sp.get('hier', ''),
            'params': {k: v for k, v in sp.get('params', {}).items() if k in VAL_KEYS and v and v != '*'},
            'npins': len(sp.get('pins', {})),
        }
    res = {'source': {'pcb': pcb_path[0], 'sch': sorted(glob.glob(os.path.join(folder, '*.SchDoc')))},
           'nets': dict(sorted(nets.items())), 'devices': devices,
           'power_ports': sorted(power_ports)}
    json.dump(res, open(out, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    miss = sum(1 for n in nets.values() for p in n['pins'] if not p['name'])
    tot = sum(len(n['pins']) for n in nets.values())
    print(f"nets {len(nets)}  devices {len(devices)}  pins {tot}  pins-without-sch-name {miss}  power_ports {len(power_ports)}")


if __name__ == '__main__':
    main(sys.argv[1], sys.argv[2])
