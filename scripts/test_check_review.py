"""Synthetic record tests. Fixtures are not PCB evidence or quality verdicts."""
import base64
import copy
import hashlib
import tempfile
import unittest
from pathlib import Path

from check_review import check_review
from record_utils import object_digest


class RoutingRecordTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a1ioAAAAASUVORK5CYII=")
        (self.root / "fixture.png").write_bytes(png)
        self.identity = dict(schema_version=1, project="synthetic-test", document="fixture", snapshot="v1")
        objects = [
            dict(id="source", kind="pad", layers=["Top"], geometry=dict(x=100, y=100, width=20, height=20)),
            dict(id="top-track", kind="track", layers=["Top"], geometry=dict(start=[100, 100], end=[200, 100], width=6)),
            dict(id="via", kind="via", layers=["Top", "Inner"], geometry=dict(x=200, y=100, diameter=24, drill=12)),
            dict(id="inner-track", kind="track", layers=["Inner"], geometry=dict(start=[200, 100], end=[300, 100], width=6)),
            dict(id="load", kind="pad", layers=["Inner"], geometry=dict(x=300, y=100, width=20, height=20)),
        ]
        self.inventory = dict(self.identity, nets=[dict(name="TEST", objects=objects)])
        evidence = {}
        for layer in ["Top", "Inner"]:
            evidence[layer] = dict(file="fixture.png", sha256=hashlib.sha256(png).hexdigest(),
                snapshot="v1", net="TEST", layer=layer, kind="native-net-highlight", inspected=True,
                finding="Synthetic fixture declaration; not an actual PCB inspection.",
                visible_objects=[o["id"] for o in objects if layer in o["layers"]])
        checks = []
        for obj in objects:
            checks.append(dict(id=obj["id"], kind=obj["kind"], object_digest=object_digest(obj),
                status="passed", finding="Synthetic fixture object declaration.", evidence=obj["layers"],
                routing=dict(connections="Synthetic source, top track, via, inner track, load chain.",
                    decision="Synthetic fixed endpoints occupy different layers.",
                    alternatives="Synthetic fixture fixes endpoints; a same-layer direct route cannot join them.")))
        rec = dict(status="passed", checks=checks,
            connectivity=dict(status="passed", snapshot="v1", report="synthetic-connectivity"),
            clearance=dict(status="passed", snapshot="v1", report="synthetic-clearance"),
            routing_analysis=dict(snapshot="v1", purpose="Synthetic source-to-load signal.",
                paths=[dict(id="source-to-load", **{"from": "source", "to": "load"},
                    object_ids=[o["id"] for o in objects],
                    connection_basis="Synthetic endpoints join through the via on Top and Inner.")]))
        self.review = dict(self.identity, scope=dict(mode="module", nets=["TEST"], deferred={}),
                           evidence=evidence, nets=dict(TEST=rec))

    def tearDown(self):
        self.directory.cleanup()

    def result(self, review=None, inventory=None):
        return check_review(inventory or self.inventory, review or self.review, self.root)

    def test_complete_declared_path_record(self):
        result = self.result()
        self.assertTrue(result["record_complete"])
        self.assertEqual(result["completed_net_records"], ["TEST"])
        self.assertEqual(result["complete_object_records"], 5)

    def test_drc_and_images_cannot_replace_path_explanation(self):
        del self.review["nets"]["TEST"]["routing_analysis"]
        result = self.result()
        self.assertFalse(result["record_complete"])
        self.assertEqual(result["completed_net_records"], [])

    def test_missing_one_path_member_fails_even_with_all_object_checks(self):
        self.review["nets"]["TEST"]["routing_analysis"]["paths"][0]["object_ids"].remove("inner-track")
        result = self.result()
        self.assertFalse(result["record_complete"])
        self.assertTrue(any("inner-track" in issue for issue in result["issues"]))

    def test_unknown_path_member_cannot_hide_omitted_object(self):
        self.review["nets"]["TEST"]["routing_analysis"]["paths"][0]["object_ids"].append("old-track")
        self.assertFalse(self.result()["record_complete"])

    def test_old_path_explanation_is_invalid(self):
        self.review["nets"]["TEST"]["routing_analysis"]["snapshot"] = "old-version"
        self.assertFalse(self.result()["record_complete"])

    def test_no_per_object_reason_for_track_arc_via_branch(self):
        for kind in ["track", "arc", "via", "branch"]:
            for field in ["decision", "alternatives"]:
                with self.subTest(kind=kind, field=field):
                    inv, review = copy.deepcopy(self.inventory), copy.deepcopy(self.review)
                    obj = inv["nets"][0]["objects"][1]
                    obj["kind"] = kind
                    item = review["nets"]["TEST"]["checks"][1]
                    item.update(kind=kind, object_digest=object_digest(obj))
                    del item["routing"][field]
                    self.assertFalse(self.result(review, inv)["record_complete"])

    def test_pad_needs_actual_connection_explanation(self):
        del self.review["nets"]["TEST"]["checks"][0]["routing"]["connections"]
        self.assertFalse(self.result()["record_complete"])

    def test_missing_one_via_layer_image_is_incomplete(self):
        self.review["nets"]["TEST"]["checks"][2]["evidence"] = ["Top"]
        self.assertFalse(self.result()["record_complete"])

    def test_deferred_is_never_completed_and_does_not_require_invented_paths(self):
        self.review["scope"]["deferred"] = {"TEST": "User explicitly deferred this fixture net."}
        self.review["nets"]["TEST"] = dict(status="deferred-by-user")
        result = self.result()
        self.assertFalse(result["record_complete"])
        self.assertEqual(result["completed_net_records"], [])
        self.assertEqual(result["deferred_nets"], ["TEST"])


if __name__ == "__main__":
    unittest.main()
