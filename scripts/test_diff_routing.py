import json, os, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))


def T(x1, y1, x2, y2, layer='L2', w=0.381, net='5V'):
    return {'net': net, 'layer': layer, 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'w': w}


def run(a, b):
    with tempfile.TemporaryDirectory() as d:
        fa, fb, fo = (os.path.join(d, n) for n in ('a.json', 'b.json', 'o.json'))
        json.dump(a, open(fa, 'w')); json.dump(b, open(fb, 'w'))
        subprocess.run([sys.executable, os.path.join(HERE, 'diff_routing.py'), fa, fb, '--json', fo], capture_output=True, check=True)
        return json.load(open(fo, encoding='utf-8'))


def test_moved_via_into_pad():
    pad = {'ref': 'C1', 'name': '2', 'net': '5V', 'layer': 'bottom', 'x': 1, 'y': 0, 'w': 0.3, 'h': 0.3}
    a = {'unit': 'mm', 'tracks': [T(0, 0, 5, 0), T(1, 0, 1, 0.5, 'bottom', 0.254)], 'vias': [{'net': '5V', 'x': 1, 'y': 0.5, 'd': 0.4}], 'pads': [pad],
         'comps': [{'ref': 'C1', 'x': 1, 'y': 0.2, 'rot': 0, 'side': 'bottom'}]}
    b = {'unit': 'mm', 'tracks': [T(0, 0, 5, 0)], 'vias': [{'net': '5V', 'x': 1, 'y': 0, 'd': 0.4}], 'pads': [pad],
         'comps': [{'ref': 'C1', 'x': 1, 'y': 0.2, 'rot': 90, 'side': 'bottom'}]}
    o = run(a, b)
    assert len(o['nets']['5V']['tracks-']) == 1 and len(o['nets']['5V']['vias+']) == 1
    assert o['moved'][0]['ref'] == 'C1'
    assert o['one_layer_vias'] == []


def test_short_and_one_layer_via():
    a = {'unit': 'mm', 'tracks': [], 'vias': [], 'pads': []}
    b = {'unit': 'mm', 'tracks': [T(0, 0, 3, 0), T(3, 0, 3.002, 0.002)], 'vias': [{'net': '5V', 'x': 3, 'y': 0, 'd': 0.4}], 'pads': []}
    o = run(a, b)
    assert len(o['short']) == 1
    assert len(o['one_layer_vias']) == 1
