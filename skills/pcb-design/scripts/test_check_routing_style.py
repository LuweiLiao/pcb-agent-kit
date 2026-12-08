import json, subprocess, sys, tempfile, os
HERE = os.path.dirname(os.path.abspath(__file__))


def run(snap, *extra):
    with tempfile.TemporaryDirectory() as d:
        fn = os.path.join(d, 's.json'); out = os.path.join(d, 'o.json')
        json.dump(snap, open(fn, 'w'))
        subprocess.run([sys.executable, os.path.join(HERE, 'check_routing_style.py'), fn, '--json', out, *extra], capture_output=True)
        with open(out, encoding='utf-8') as fh:
            return sorted(f['kind'] for f in json.load(fh))


def T(x1, y1, x2, y2, layer='L2', w=0.381, net='5V'):
    return {'net': net, 'layer': layer, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'w': w}


def test_clean_45():
    s = {'tracks': [T(0, 0, 5, 0), T(5, 0, 6, -1), T(6, -1, 6, -5)], 'vias': [{'net': '5V', 'x': 0, 'y': 0, 'd': 0.4}], 'pads': [{'ref': 'C1', 'name': '1', 'net': '5V', 'layer': 'L2', 'x': 6, 'y': -5, 'w': 0.3, 'h': 0.3}]}
    assert run(s) == []


def test_off_centre_and_jog():
    s = {'tracks': [T(-1, 0.1, 0.1, 0.1), T(0.1, 0.1, 0.2, 0.2), T(0.2, 0.2, 5, 0.2)], 'vias': [{'net': '5V', 'x': 0, 'y': 0, 'd': 0.4}], 'pads': []}
    k = run(s)
    assert '小台阶' in k


def test_via_offcentre():
    s = {'tracks': [T(0, 0.1, 5, 0.1)], 'vias': [{'net': '5V', 'x': 0, 'y': 0, 'd': 0.4}], 'pads': []}
    assert run(s) == ['偏心接孔']


def test_right_angle_and_merge():
    s = {'tracks': [T(0, 0, 2, 0), T(2, 0, 2, 2), T(2, 2, 2, 4)], 'vias': [], 'pads': []}
    assert run(s) == ['共线可合并', '直角']
    assert run(s, '--allow-90') == ['共线可合并']


def test_layer_hop():
    s = {'tracks': [T(0, 0, 2, 0, 'L2'), T(2, 0, 8, 0, 'PWR2'), T(8, 0, 10, 0, 'L2')],
         'vias': [{'net': '5V', 'x': 2, 'y': 0, 'd': 0.4}, {'net': '5V', 'x': 8, 'y': 0, 'd': 0.4}], 'pads': []}
    assert '换层又换回' in run(s)


def test_overlap_and_tiny():
    s = {'tracks': [T(0, 0, 4, 0), T(2, 0, 6, 0), T(9, 0, 9.05, 0)], 'vias': [], 'pads': []}
    k = run(s)
    assert '重叠' in k and '碎线' in k


if __name__ == '__main__':
    for n, f in list(globals().items()):
        if n.startswith('test_'):
            f(); print('ok', n)
