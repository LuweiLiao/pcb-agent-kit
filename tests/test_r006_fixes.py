"""Geometry-only fixtures. Lengths in mm, no board-specific identifiers."""
import math
from copy import deepcopy
from random import Random

import pytest

from pcbtwin.checks import check_diff_pairs, scan_craft_defects
from pcbtwin.craft import padfix_route


def line(points, layer="TOP", net="signal"):
    return dict(layer=layer, net=net, w=0.15, pts=points)


def via(x=0, y=0, net="signal", **opts):
    return dict(net=net, x=x, y=y, d=0.4, h=0.2, **opts)


def pad(**opts):
    return {"contact": {"pads": [dict(net="signal", pin="contact", ax=0, ay=0,
                                       w=0.8, h=0.4, **opts)]}}


def audit(**data):
    return scan_craft_defects({"layers": ["TOP", "BOT"], **data}, None)


@pytest.mark.parametrize("points,expected", [
    ([(0, 0), (1, 0), (1, .01), (2, .01)], {"Z_KINK": 1, "BAD_CORNER": 2, "TINY_SEG": 1}),
    ([(0, 0), (.4, 0), (.4, .18), (-1, .18)], {"FALSE_90_CAP": 1, "BAD_CORNER": 2, "END_HOOK": 1}),
    ([(0, 0), (1, 1), (2, 0)], {"V_SPIKE": 1}),
    ([(0, 0), (1, 0), (.4, .2)], {"ACUTE_JUNCTION": 1}),
    ([(0, 0), (1, 0), (1, 1), (0, 1), (0, 0)], {"BAD_CORNER": 4}),
])
def test_chain_equivalence(points, expected):
    flat = [("TOP", "signal", *a, *b, .15) for a, b in zip(points, points[1:])]
    backwards = [(layer, net, x2, y2, x1, y1, w)
                 for layer, net, x1, y1, x2, y2, w in reversed(flat)]
    shuffle = list(flat)
    Random(7).shuffle(shuffle)
    results = []
    for tracks in ([line(points)], flat, backwards, shuffle):
        rep = audit(tracks=tracks)
        assert rep["summary"] == expected
        results.append(sorted((f["kind"], f["severity"], f["x"], f["y"]) for f in rep["findings"]))
    assert all(x == results[0] for x in results)


@pytest.mark.parametrize("stop", ["via", "pad", "arc", "branch", "interior"])
def test_turn_pairs_stop_at_boundaries(stop):
    tracks = [line([(-1, 0), (0, 0), (0, .3), (1, .3)])]
    other = {}
    if stop == "via":
        other["vias"] = [via()]
    elif stop == "pad":
        other["comps"] = pad()
    elif stop == "arc":
        other["arcs"] = [["TOP", "signal", 0, 1, 1, 270, 360, .15]]
    elif stop == "branch":
        tracks.append(line([(0, 0), (1, 0)]))
    else:
        tracks.append(line([(0, .15), (1, .15)]))
    assert "Z_KINK" not in audit(tracks=tracks, **other)["summary"]


@pytest.mark.parametrize("reverse", [False, True])
def test_padfix_rejects_short_new_remainder(reverse):
    board = dict(comps=pad(), outline=[[-2, -2], [2, -2], [2, 2], [-2, 2]])
    points = [[0, 0], [.48, .8]]
    route = dict(tracks=[dict(line(points[::-1] if reverse else points), id="trace")])
    original = deepcopy(route)
    fixed, _ = padfix_route(board, route)
    new = fixed["tracks"][0]["pts"]
    assert route == original
    assert new[0] == original["tracks"][0]["pts"][0] and new[-1] == original["tracks"][0]["pts"][-1]
    assert all(math.dist(a, b) >= .08 - 1e-10 for a, b in zip(new, new[1:]))


@pytest.mark.parametrize("length,kind", [
    (.001, "DEGENERATE_SEG"), (.0011, "TINY_SEG"), (.0102, "TINY_SEG"),
    (.015, "TINY_SEG"), (.0799, "TINY_SEG"), (.08, None)
])
def test_short_interval(length, kind):
    rep = audit(tracks=[line([(0, 0), (length, 0)])])
    assert rep["summary"] == ({kind: 1} if kind else {})


def test_dead_end_via_isolated_and_single_layer():
    rep = audit(tracks=[line([(-1, 0), (1, 0)])], vias=[via(), via(3, 0)])
    dead = [f for f in rep["findings"] if f["kind"] == "DEAD_END_VIA"]
    assert [(f["x"], f["connected_layers"], f["severity"]) for f in dead] == [
        (0, ["TOP"], "MEDIUM"), (3, [], "HIGH")]


def test_dead_end_via_region_hole_span_and_other_net():
    contour = [(-2, -2), (2, -2), (2, 2), (-2, 2)]
    void = [[(-1, -1), (1, -1), (1, 1), (-1, 1)]]
    board = dict(layers=["TOP", "inner", "BOT"], comps=pad(),
                 tracks=[line([(-2, 0), (2, 0)], "inner", "other")],
                 vias=[via(l2="inner")], regions=[["inner", "signal", contour, void],
                                                 ["BOT", "signal", contour]])
    assert audit(**board)["summary"]["DEAD_END_VIA"] == 1
    board["regions"][0].pop()
    assert "DEAD_END_VIA" not in audit(**board)["summary"]


def test_dead_end_via_contact_by_arc_and_pad():
    rep = audit(comps=pad(), vias=[via()], arcs=[["BOT", "signal", -1, 0, 1, 0, 90, .15]])
    assert rep["via_contacts"][0]["connected_layers"] == ["TOP", "BOT"]
    assert "DEAD_END_VIA" not in rep["summary"]


def test_thermal_and_test_exemptions_only():
    rep = audit(comps=pad(exposed_pad=True), tracks=[line([(-1, 0), (1, 0)])],
                vias=[via(), via(2, testpoint=True), via(4, net="GND")])
    assert "DEAD_END_VIA" not in rep["summary"]
    assert all(item["exemption"] for item in rep["via_contacts"])


@pytest.mark.parametrize("reverse", [False, True])
def test_retraces_measure_excess_not_pair_combinations(reverse):
    pts = [(0, 0), (2, 0)]
    tracks = [line(pts), line(pts[::-1] if reverse else pts),
              line([(1, 0), (3, 0)]), line(pts, "BOT"), line(pts, net="other")]
    original = deepcopy(tracks)
    report = audit(tracks=tracks)
    assert tracks == original
    assert report["summary"]["DUPLICATE_SEGMENT"] == 2
    assert report["duplicate_overlap_mm"] == 3
    assert sorted(f["overlap_mm"] for f in report["findings"] if f["kind"] == "DUPLICATE_SEGMENT") == [1, 2]


def test_shell_projection_checks_annulus_and_unrelated_vias_once():
    shell = dict(pkg="USB-C", aoutline=[[-1, -1], [1, -1], [1, 1], [-1, 1]])
    b = dict(comps={"port": shell}, vias=[via(net="GND"), via(0, .5), via(1.1, net="other"), via(1.3)])
    hits = check_diff_pairs(b)["findings"]
    assert [(f["kind"], f["net"], f["x"]) for f in hits] == [
        ("TYPEC_VIA_IN_SHELL", "signal", 0), ("TYPEC_VIA_IN_SHELL", "other", 1.1)]
    assert not check_diff_pairs(b, placements={"port": {"x": 4}})["findings"]
    shell["aoutline"] = []
    assert not check_diff_pairs(b)["findings"]


def test_same_line_out_and_back_is_one_retrace_not_a_two_corner_loop():
    report = audit(tracks=[line([(0, 0), (1, 0), (0, 0)])])
    assert report["summary"] == {"DUPLICATE_SEGMENT": 1}
    assert report["duplicate_overlap_mm"] == 1


def test_pad_only_contacts_are_reported_even_without_routed_copper():
    rep = audit(comps=pad(), vias=[via()])
    assert rep["dead_end_via_count"] == 1
    issue, = rep["unrouted_pad_findings"]
    assert issue["kind"] == "DEAD_END_VIA" and issue["connected_layers"] == ["TOP"]


def test_disconnected_native_segments_do_not_gain_a_fictitious_bridge():
    trace = dict(net="signal", layer="TOP", w=.15,
                 segs=[["L", -3, 0, -2, 0], ["L", 2, 0, 3, 0]])
    curve = dict(net="signal", layer="BOT", w=.15, segs=[["A", -1, 0, 1, 0, 90]])
    rep = audit(tracks=[trace, curve], vias=[via()])
    assert rep["via_contacts"][0]["connected_layers"] == ["BOT"]
    assert rep["summary"] == {"DEAD_END_VIA": 1}
