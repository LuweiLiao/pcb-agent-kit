"""Synthetic placement-rule tests. Fixtures are not PCB evidence or quality verdicts."""
import unittest

from check_placement import InputError, run

SNAP = dict(unit="mm", components=dict(
    J1=dict(x=0, y=0, rot=0), D1=dict(x=3, y=1, rot=90), R1=dict(x=4.2, y=1, rot=90),
    R2=dict(x=5.4, y=1.3, rot=270)), pads=[
    dict(ref="J1", name="1", net="A", x=0.5, y=1), dict(ref="D1", name="1", net="A", x=3, y=1.5),
    dict(ref="D1", name="2", net="GND", x=3, y=0.5), dict(ref="R1", name="1", net="A", x=4.2, y=1.5),
    dict(ref="R1", name="2", net="B", x=4.2, y=0.5), dict(ref="R2", name="1", net="B", x=5.4, y=1.8),
    dict(ref="R2", name="1", net="B", x=9, y=9)])


def rules(*rs):
    return dict(schema_version=1, unit="mm", module="t", rules=list(rs))


class PlacementRuleTests(unittest.TestCase):
    def one(self, rule):
        return run(SNAP, rules(dict(id="r", **rule)))[0]

    def test_max_distance(self):
        self.assertTrue(self.one(dict(type="max_distance", a="D1.1", b="R1.1", max=1.3))["ok"])
        r = self.one(dict(type="max_distance", a="J1.1", b="D1.1", max=2))
        self.assertFalse(r["ok"]); self.assertGreater(r["over"], 0)

    def test_facing(self):
        self.assertTrue(self.one(dict(type="facing", a="D1.1", b="R1.1", max_gap=1.3))["ok"])
        self.assertFalse(self.one(dict(type="facing", a="J1.1", b="D1.1", max_gap=3))["ok"])

    def test_duplicate_pad_name_uses_nearest(self):
        self.assertTrue(self.one(dict(type="max_distance", a="R1.2", b="R2.1", max=2))["ok"])

    def test_row_and_rotation(self):
        self.assertTrue(self.one(dict(type="row", parts=["D1", "R1"], axis="x"))["ok"])
        self.assertFalse(self.one(dict(type="row", parts=["D1", "R1", "R2"], axis="x"))["ok"])
        self.assertFalse(self.one(dict(type="rotation", parts=["D1", "R2"], allowed=[90]))["ok"])

    def test_order(self):
        self.assertTrue(self.one(dict(type="order", parts=["J1", "D1", "R1"], axis="x"))["ok"])
        self.assertFalse(self.one(dict(type="order", parts=["J1", "D1", "R1"], axis="x", direction="-"))["ok"])

    def test_keepout(self):
        self.assertTrue(self.one(dict(type="keepout", rect=[1, 0, 2.5, 2]))["ok"])
        r = self.one(dict(type="keepout", rect=[2.8, 0, 3.2, 2]))
        self.assertFalse(r["ok"]); self.assertEqual(r["intruders"], ["D1.1", "D1.2"])
        self.assertEqual(self.one(dict(type="keepout", rect=[2.8, 0, 3.2, 2], allow_nets=["A"]))["intruders"], ["D1.2"])
        self.assertFalse(self.one(dict(type="keepout", rect=[1, 0, 2.6, 2], margin=0.5))["ok"])

    def test_clear_path(self):
        # J1.1 -> R1.1 (net A, y=1 -> 1.5) passes D1.2 (GND, 3, 0.5) and D1.1 (same net A)
        r = self.one(dict(type="clear_path", a="J1.1", b="R1.1", clearance=0.9))
        self.assertFalse(r["ok"]); self.assertEqual(r["blockers"], ["D1.2"])
        self.assertTrue(self.one(dict(type="clear_path", a="J1.1", b="R1.1", clearance=0.4))["ok"])
        # end_skip hides pads near the ends (D1.2 projects 2.41 mm along a 3.73 mm path)
        self.assertTrue(self.one(dict(type="clear_path", a="J1.1", b="R1.1", clearance=0.9, end_skip=1.4))["ok"])

    def test_short_path_is_still_checked(self):
        snap = dict(unit="mm", components=dict(A=dict(x=0, y=0, rot=0), B=dict(x=1, y=0, rot=0),
                                               X=dict(x=0.5, y=0, rot=0)), pads=[
            dict(ref="A", name="1", net="N", x=0, y=0), dict(ref="B", name="1", net="N", x=1, y=0),
            dict(ref="X", name="1", net="M", x=0.5, y=0)])
        r = run(snap, rules(dict(id="c", type="clear_path", a="A.1", b="B.1")))[0]
        self.assertFalse(r["ok"]); self.assertEqual(r["blockers"], ["X.1"])

    def test_layers_and_pad_extent(self):
        pads = [dict(ref="A", name="1", net="N", x=0, y=0, layer="top"),
                dict(ref="B", name="1", net="N", x=4, y=0, layer="top"),
                dict(ref="X", name="1", net="M", x=2, y=0, layer="bottom"),
                dict(ref="Y", name="1", net="M", x=2, y=0.9, layer="top", w=0.4, h=1.2)]
        snap = dict(unit="mm", components={k: dict(x=0, y=0, rot=0) for k in "ABXY"}, pads=pads)
        # bottom pad X is not an obstacle on top; Y's centre is 0.9 mm off but its edge 0.3 mm
        r = run(snap, rules(dict(id="c", type="clear_path", a="A.1", b="B.1", clearance=0.5)))[0]
        self.assertEqual(r["blockers"], ["Y.1"])
        r = run(snap, rules(dict(id="k", type="keepout", rect=[1, -0.2, 3, 0.2], layer="top")))[0]
        self.assertEqual(r["intruders"], [])
        r = run(snap, rules(dict(id="k", type="keepout", rect=[1, -0.2, 3, 0.4], layer="top")))[0]
        self.assertEqual(r["intruders"], ["Y.1"])
        r = run(snap, rules(dict(id="k", type="keepout", rect=[1, -0.2, 3, 0.2])))[0]
        self.assertEqual(r["intruders"], ["X.1"])

    def test_input_errors(self):
        with self.assertRaises(InputError):
            self.one(dict(type="max_distance", a="X9.1", b="R1.1", max=1))
        with self.assertRaises(InputError):
            run(SNAP, rules(dict(id="a", type="nope")))
        with self.assertRaises(InputError):
            run(SNAP, rules(dict(id="a", type="rotation", parts=["R1"], allowed=[0]),
                            dict(id="a", type="rotation", parts=["R1"], allowed=[0])))


if __name__ == "__main__":
    unittest.main()
