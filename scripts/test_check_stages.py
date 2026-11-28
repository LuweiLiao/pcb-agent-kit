"""Synthetic stage-record and netlist-diff tests. Fixtures are not PCB evidence."""
import copy
import json
import unittest
from pathlib import Path

from check_stages import InputError, run
from diff_netlist import diff

TEMPLATE = Path(__file__).resolve().parent.parent / "templates" / "project-stages.json"
OK = dict(result="pass", value="ok", evidence="rec.md")


def done(stage, at="2026-11-01", by="user"):
    stage["status"] = "done"
    stage["outputs"] = [dict(path="out.md", revision="r1")]
    for c in stage["exit_checks"]:
        c.update(OK)
    stage["confirmed"] = dict(by=by, at=at, revision="r1")
    return stage


def module(name, at="2026-11-02"):
    return dict(name=name, status="done", exit_checks=[dict(item="rules", **OK)],
                confirmed=dict(by="user", at=at, revision="r1"))


class StageTests(unittest.TestCase):
    def setUp(self):
        with open(TEMPLATE, encoding="utf-8") as f:
            self.rec = json.load(f)
        self.st = self.rec["stages"]

    def test_template_is_consistent(self):
        res = run(self.rec)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["current_stage"], 1)

    def test_progress_and_current_stage(self):
        for s in self.st[:5]:
            done(s)
        self.st[3]["confirmed"]["by"] = "agent"  # self gate may be agent-checked
        res = run(self.rec)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["current_stage"], 6)

    def test_gate_needs_user(self):
        done(self.st[0], by="agent")
        self.assertTrue(any("not the agent" in e for e in run(self.rec)["errors"]))

    def test_open_check_and_order(self):
        done(self.st[1])
        self.st[1]["exit_checks"][0]["result"] = None
        errs = run(self.rec)["errors"]
        self.assertTrue(any("not checked" in e for e in errs))
        self.assertTrue(any("earlier stage 1" in e for e in errs))

    def test_accepted_needs_note(self):
        done(self.st[0])
        self.st[0]["exit_checks"][0]["result"] = "accepted"
        self.assertTrue(any("without a note" in e for e in run(self.rec)["errors"]))
        self.st[0]["exit_checks"][0]["note"] = "user accepted"
        self.assertEqual(run(self.rec)["errors"], [])

    def test_change_reopens_stage(self):
        for s in self.st[:5]:
            done(s)
        self.rec["changes"] = [dict(at="2026-11-03", kind="schematic", reopens=3, note="swap U1")]
        res = run(self.rec)
        self.assertEqual(res["current_stage"], 3)
        self.assertTrue(any("stage 4" in e for e in res["errors"]))

    def test_scoped_change_hits_only_its_module(self):
        for s in self.st[:5]:
            done(s)
        self.st[5]["status"] = "in_progress"
        self.st[5]["items"] = [module("ETH"), module("USB")]
        self.rec["changes"] = [dict(at="2026-11-03", kind="footprint", reopens=4, affects=["ETH"])]
        res = run(self.rec)
        self.assertTrue(any("ETH" in e for e in res["errors"]))
        self.assertFalse(any("USB" in e for e in res["errors"]))
        self.assertTrue(any("stage 5" in w for w in res["warnings"]))
        self.st[3]["confirmed"]["at"] = "2026-11-04"
        self.st[5]["items"][0]["confirmed"]["at"] = "2026-11-04"
        self.assertEqual(run(self.rec)["errors"], [])

    def test_same_day_change_is_stale_without_revisions(self):
        done(self.st[0], at="2026-11-05")
        self.rec["changes"] = [dict(at="2026-11-05", kind="requirement", reopens=1)]
        self.assertTrue(any("before change" in e for e in run(self.rec)["errors"]))

    def test_revision_order_decides(self):
        done(self.st[0], at="2026-11-05")
        self.rec["revisions"] = ["r1", "r2"]
        self.rec["changes"] = [dict(at="2026-11-05", kind="requirement", reopens=1, revision="r2")]
        self.st[0]["confirmed"]["revision"] = "r2"   # confirmed on the changed design
        self.assertEqual(run(self.rec)["errors"], [])
        self.st[0]["confirmed"]["revision"] = "r1"   # confirmed before it
        self.assertTrue(any("before change" in e for e in run(self.rec)["errors"]))
        self.st[0]["confirmed"]["revision"] = "r9"
        self.assertTrue(any("not in revisions" in e for e in run(self.rec)["errors"]))

    def test_bad_input(self):
        bad = copy.deepcopy(self.rec)
        bad["changes"] = [dict(at="yesterday", reopens=3)]
        with self.assertRaises(InputError):
            run(bad)


class NetlistTests(unittest.TestCase):
    BASE = {"U1.1": "VCC", "C1.1": "VCC", "C1.2": "GND", "U1.2": "GND", "R1.1": "NetR1_1", "U1.3": "NetR1_1"}

    def test_identical(self):
        r = diff(self.BASE, dict(self.BASE))
        self.assertFalse(any(r[k] for k in ("renamed", "added", "removed", "changed")))

    def test_rename_is_not_pin_change(self):
        new = dict(self.BASE, **{"R1.1": "LED_EN", "U1.3": "LED_EN"})
        r = diff(self.BASE, new)
        self.assertEqual(r["renamed"], [dict(**{"from": "NetR1_1", "to": "LED_EN"})])
        self.assertEqual(r["changed"], [])

    def test_rename_with_added_pin(self):
        new = dict(self.BASE, **{"U1.1": "3V3", "C1.1": "3V3", "C2.1": "3V3"})
        r = diff(self.BASE, new)
        self.assertEqual(r["renamed"], [dict(**{"from": "VCC", "to": "3V3"})])
        self.assertEqual(r["changed"], [])
        self.assertEqual([x["pin"] for x in r["added"]], ["C2.1"])

    def test_two_nets_into_one_new_name_is_a_merge(self):
        new = dict(self.BASE, **{"U1.1": "P", "C1.1": "P", "R1.1": "P", "U1.3": "P"})
        r = diff(self.BASE, new)
        self.assertEqual(r["renamed"], [])
        self.assertEqual(len(r["changed"]), 4)

    def test_merge_add_remove(self):
        new = dict(self.BASE, **{"U1.3": "VCC", "C2.1": "VCC"})
        del new["R1.1"]
        r = diff(self.BASE, new)
        self.assertEqual([x["pin"] for x in r["changed"]], ["U1.3"])
        self.assertEqual([x["pin"] for x in r["added"]], ["C2.1"])
        self.assertEqual([x["pin"] for x in r["removed"]], ["R1.1"])


if __name__ == "__main__":
    unittest.main()
