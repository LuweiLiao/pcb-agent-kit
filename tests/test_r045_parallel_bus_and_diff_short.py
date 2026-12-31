"""Generic unit tests for parallel power bus validation and differential-pair short detection."""
from __future__ import annotations

from pcbtwin.checks.diff_pair import check_diff_pairs
from pcbtwin.checks.net_audit import _classify_parallel_power_bus, scan_detour_audit


def _pad(pin: str, net: str, x: float, y: float, w: float = 0.5, h: float = 0.5, *, layer: str = "TOP") -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "plated": True,
        "hole": 0.0,
        "ax": x,
        "ay": y,
        "arot": 0.0,
        "shape": "rect",
        "w": w,
        "h": h,
        "lx": 0.0,
        "ly": 0.0,
        "lrot": 0.0,
    }


def _board(
    comps: dict,
    tracks: list,
    vias: list | None = None,
    *,
    layers: list[str] | None = None,
) -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": layers or ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]],
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [],
        "comps": comps,
        "tracks": tracks,
        "vias": vias or [],
        "arcs": [],
        "regions": [],
    }


def test_single_layer_zero_via_star_power_net_not_exempt():
    comps = {
        "U_SRC": {
            "x": 0.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [_pad("1", "VDD_3V3", 0.0, 0.0, layer="TOP")],
        }
    }
    tracks = []
    # Single-layer star fanout with closely angled rays to distinct pads (0 vias).
    targets = [
        (16.0, 0.0),
        (16.0, 1.2),
        (16.0, 2.4),
        (16.0, -1.2),
        (15.0, 4.0),
        (15.0, -4.0),
        (-16.0, 0.0),
        (-16.0, 1.5),
    ]
    for i, (tx, ty) in enumerate(targets, start=1):
        comps[f"C{i}"] = {
            "x": tx, "y": ty, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [_pad("1", "VDD_3V3", tx, ty, layer="TOP")],
        }
        tracks.append(["TOP", "VDD_3V3", 0.0, 0.0, tx, ty, 0.25])

    res = scan_detour_audit(_board(comps, tracks), None)
    assert res["ok"] is False
    assert res["parallel_power_bus_count"] == 0
    assert res["flagged_count"] == 1
    row = res["flagged"][0]
    assert row["net"] == "VDD_3V3"
    assert "DETOUR_RATIO" in row["reasons"]


def test_distinct_endpoint_parallel_branches_with_vias_not_exempt():
    comps = {
        "U1": {
            "x": 0.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "PWR_5V", 0.0, 0.0, layer="TOP"),
                _pad("2", "PWR_5V", 0.0, 14.0, layer="BOT"),
            ],
        },
        "U2": {
            "x": 15.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "PWR_5V", 15.0, 0.0, layer="TOP"),
                _pad("2", "PWR_5V", 15.0, 1.5, layer="TOP"),
                _pad("3", "PWR_5V", 15.0, 14.0, layer="BOT"),
                _pad("4", "PWR_5V", 15.0, -14.0, layer="TOP"),
            ],
        },
        "U3": {
            "x": 0.0, "y": -14.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [_pad("1", "PWR_5V", 0.0, -14.0, layer="TOP")],
        },
    }
    # Distinct-pad branches far apart + V-shaped fanout sharing only one hub vertex.
    tracks = [
        ["TOP", "PWR_5V", 0.0, 0.0, 15.0, 0.0, 0.3],
        ["TOP", "PWR_5V", 0.0, 0.0, 15.0, 1.5, 0.3],
        ["TOP", "PWR_5V", 0.0, 0.0, 0.0, -14.0, 0.3],
        ["TOP", "PWR_5V", 0.0, -14.0, 15.0, -14.0, 0.3],
        ["BOT", "PWR_5V", 0.0, 0.0, 0.0, 14.0, 0.3],
        ["BOT", "PWR_5V", 0.0, 14.0, 15.0, 14.0, 0.3],
        ["TOP", "PWR_5V", 0.0, -14.0, 15.0, 1.5, 0.3],
        ["BOT", "PWR_5V", 15.0, 14.0, 15.0, -14.0, 0.3],
    ]
    vias = [
        [0.0, 0.0, 0.5, 0.25, "PWR_5V"],
        [15.0, -14.0, 0.5, 0.25, "PWR_5V"],
    ]
    res = scan_detour_audit(_board(comps, tracks, vias), None)
    assert res["parallel_power_bus_count"] == 0
    assert res["flagged_count"] == 1
    assert "DETOUR_RATIO" in res["flagged"][0]["reasons"]


def test_multilayer_stacked_parallel_power_bus_preserved_and_ratio_ge_one():
    comps = {
        "J1": {
            "x": -8.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "VBUS", -8.0, 1.0, layer="TOP"),
                _pad("2", "VBUS", -8.0, -1.0, layer="TOP"),
                _pad("3", "VBUS", -8.0, 1.0, layer="BOT"),
                _pad("4", "VBUS", -8.0, -1.0, layer="BOT"),
            ],
        },
        "J2": {
            "x": 8.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "VBUS", 8.0, 1.0, layer="TOP"),
                _pad("2", "VBUS", 8.0, -1.0, layer="TOP"),
                _pad("3", "VBUS", 8.0, 1.0, layer="BOT"),
                _pad("4", "VBUS", 8.0, -1.0, layer="BOT"),
            ],
        },
    }
    tracks = [
        ["TOP", "VBUS", -8.0, 1.0, 8.0, 1.0, 0.5],
        ["TOP", "VBUS", -8.0, -1.0, 8.0, -1.0, 0.5],
        ["BOT", "VBUS", -8.0, 1.0, 8.0, 1.0, 0.5],
        ["BOT", "VBUS", -8.0, -1.0, 8.0, -1.0, 0.5],
    ]
    vias = [
        [-8.0, 1.0, 0.5, 0.25, "VBUS"],
        [8.0, 1.0, 0.5, 0.25, "VBUS"],
    ]
    res = scan_detour_audit(_board(comps, tracks, vias), None)
    assert res["ok"] is True
    assert res["parallel_power_bus_count"] == 1
    info = res["parallel_power_bus_info"][0]
    assert info["parallel_branches"] == 4
    assert info["parallel_layers"] == ["BOT", "TOP"]
    assert info["effective_detour_ratio"] >= 1.0
    assert info["effective_single_length_mm"] >= info["pad_mst_mm"]
    assert info["redundant_overlap_mm"] > 0.0


def test_direct_classify_guards_single_layer_zero_via_and_enforces_mst_floor():
    same_layer_tracks = [
        {"layer": "TOP", "net": "VCC", "pts": [[0.0, 0.0], [16.0, 0.0]], "w": 0.4},
        {"layer": "TOP", "net": "VCC", "pts": [[0.0, 0.0], [0.0, 0.8], [16.0, 0.8], [16.0, 0.0]], "w": 0.4},
    ]
    assert (
        _classify_parallel_power_bus(
            "VCC", 4, same_layer_tracks, [], [], [],
            via_count=0, actual=33.6, mst=16.0, min_ratio=1.65, min_extra_mm=6.0,
        )
        is None
    )

    multi_layer_tracks = [
        {"layer": "TOP", "net": "VCC", "pts": [[0.0, 0.0], [16.0, 0.0]], "w": 0.4},
        {"layer": "BOT", "net": "VCC", "pts": [[0.0, 0.0], [16.0, 0.0]], "w": 0.4},
    ]
    info = _classify_parallel_power_bus(
        "VCC", 4, multi_layer_tracks, [], [], [],
        via_count=2, actual=32.0, mst=18.0, min_ratio=1.65, min_extra_mm=6.0,
    )
    assert info is not None
    assert info["effective_single_length_mm"] == 18.0
    assert info["effective_detour_ratio"] == 1.0


def test_stacked_short_pair_does_not_excuse_large_remaining_detour():
    comps = {
        "J1": {
            "x": 0.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "PWR_12V", 0.0, 0.0, layer="TOP"),
                _pad("2", "PWR_12V", 0.0, 0.0, layer="BOT"),
            ],
        },
        "J2": {
            "x": 6.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [_pad("1", "PWR_12V", 6.0, 0.0, layer="TOP")],
        },
        "U1": {
            "x": 16.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [_pad("1", "PWR_12V", 16.0, 0.0, layer="TOP")],
        },
    }
    tracks = [
        ["TOP", "PWR_12V", 0.0, 0.0, 6.0, 0.0, 0.4],
        ["BOT", "PWR_12V", 0.0, 0.0, 6.0, 0.0, 0.4],
        # Long single-wire detour from (6, 0) to (16, 0)
        ["TOP", "PWR_12V", 6.0, 0.0, 6.0, 12.0, 0.4],
        ["TOP", "PWR_12V", 6.0, 12.0, 16.0, 12.0, 0.4],
        ["TOP", "PWR_12V", 16.0, 12.0, 16.0, 0.0, 0.4],
    ]
    vias = [[0.0, 0.0, 0.5, 0.25, "PWR_12V"], [6.0, 0.0, 0.5, 0.25, "PWR_12V"]]
    res = scan_detour_audit(_board(comps, tracks, vias), None)
    assert res["parallel_power_bus_count"] == 0
    assert res["flagged_count"] == 1
    assert "DETOUR_RATIO" in res["flagged"][0]["reasons"]


def _diff_board(tracks: list, *, pair_p: str = "PAIR_P", pair_n: str = "PAIR_N", pad_sep: float = 0.5) -> dict:
    hp = 0.5 * pad_sep
    comps = {
        "U1": {
            "x": -6.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", pair_p, -6.0, -hp, 0.3, 0.3, layer="TOP"),
                _pad("2", pair_n, -6.0, hp, 0.3, 0.3, layer="TOP"),
            ],
        },
        "U2": {
            "x": 6.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", pair_p, 6.0, -hp, 0.3, 0.3, layer="TOP"),
                _pad("2", pair_n, 6.0, hp, 0.3, 0.3, layer="TOP"),
            ],
        },
    }
    return _board(comps, tracks)


def test_diff_pair_same_layer_x_crossing_emits_high_diff_short():
    tracks = [
        ["TOP", "PAIR_P", -6.0, -0.5, 6.0, 0.5, 0.2],
        ["TOP", "PAIR_N", -6.0, 0.5, 6.0, -0.5, 0.2],
    ]
    res = check_diff_pairs(_diff_board(tracks, pad_sep=1.0), pairs=[("PAIR_P", "PAIR_N")])
    assert res["ok"] is False
    assert res["high_count"] >= 1
    shorts = [f for f in res["findings"] if f["kind"] == "DIFF_SHORT"]
    assert len(shorts) == 1
    assert shorts[0]["severity"] == "HIGH"
    assert shorts[0]["layer"] == "TOP"
    assert shorts[0]["metrics"]["min_gap_mm"] == -0.2
    assert shorts[0]["metrics"]["min_center_mm"] == 0.0
    assert res["pairs"][0]["short_detected"] is True
    assert res["pairs"][0]["coupling"]["coupling_valid"] is False


def test_diff_pair_copper_overlap_without_centerline_crossing_emits_high_diff_short():
    tracks = [
        ["TOP", "PAIR_P", -6.0, -0.075, 6.0, -0.075, 0.2],
        ["TOP", "PAIR_N", -6.0, 0.075, 6.0, 0.075, 0.2],
    ]
    res = check_diff_pairs(_diff_board(tracks, pad_sep=0.15), pairs=[("PAIR_P", "PAIR_N")])
    assert res["ok"] is False
    shorts = [f for f in res["findings"] if f["kind"] == "DIFF_SHORT"]
    assert len(shorts) == 1
    assert shorts[0]["severity"] == "HIGH"
    assert shorts[0]["metrics"]["min_gap_mm"] == -0.05
    assert shorts[0]["metrics"]["min_center_mm"] == 0.15


def test_diff_pair_zero_gap_touching_edges_emits_high_diff_short():
    tracks = [
        ["TOP", "PAIR_P", -6.0, -0.1, 6.0, -0.1, 0.2],
        ["TOP", "PAIR_N", -6.0, 0.1, 6.0, 0.1, 0.2],
    ]
    res = check_diff_pairs(_diff_board(tracks, pad_sep=0.2), pairs=[("PAIR_P", "PAIR_N")])
    shorts = [f for f in res["findings"] if f["kind"] == "DIFF_SHORT"]
    assert len(shorts) == 1
    assert shorts[0]["severity"] == "HIGH"
    assert shorts[0]["metrics"]["min_gap_mm"] == 0.0


def test_diff_pair_crossing_inside_breakout_corridor_still_caught():
    # Wide-pitch endpoints mask out the crossing in _sample_coupling_gaps,
    # but exact segment intersection must still emit HIGH DIFF_SHORT.
    comps = {
        "J1": {
            "x": -2.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "DP", -2.0, -1.2, 0.6, 0.6, layer="TOP"),
                _pad("2", "DN", -2.0, 1.2, 0.6, 0.6, layer="TOP"),
            ],
        },
        "J2": {
            "x": 2.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "DP", 2.0, 1.2, 0.6, 0.6, layer="TOP"),
                _pad("2", "DN", 2.0, -1.2, 0.6, 0.6, layer="TOP"),
            ],
        },
    }
    tracks = [
        ["TOP", "DP", -2.0, -1.2, 2.0, 1.2, 0.2],
        ["TOP", "DN", -2.0, 1.2, 2.0, -1.2, 0.2],
    ]
    res = check_diff_pairs(_board(comps, tracks), pairs=[("DP", "DN")])
    shorts = [f for f in res["findings"] if f["kind"] == "DIFF_SHORT"]
    assert len(shorts) == 1
    assert shorts[0]["severity"] == "HIGH"
    assert shorts[0]["metrics"]["min_gap_mm"] == -0.2


def test_diff_pair_clean_tightly_coupled_has_zero_diff_short():
    tracks = [
        ["TOP", "PAIR_P", -6.0, -0.175, 6.0, -0.175, 0.2],
        ["TOP", "PAIR_N", -6.0, 0.175, 6.0, 0.175, 0.2],
    ]
    res = check_diff_pairs(_diff_board(tracks, pad_sep=0.35), pairs=[("PAIR_P", "PAIR_N")])
    assert res["ok"] is True
    assert res["high_count"] == 0
    assert "DIFF_SHORT" not in res["summary"]
    assert not res["pairs"][0].get("short_detected")


def test_diff_pair_opposite_layer_crossing_not_short():
    comps = {
        "U1": {
            "x": -6.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "DP", -6.0, -0.5, 0.3, 0.3, layer="TOP"),
                _pad("2", "DN", -6.0, 0.5, 0.3, 0.3, layer="BOT"),
            ],
        },
        "U2": {
            "x": 6.0, "y": 0.0, "rot": 0.0, "mirror": False, "side": "TOP",
            "pads": [
                _pad("1", "DP", 6.0, 0.5, 0.3, 0.3, layer="TOP"),
                _pad("2", "DN", 6.0, -0.5, 0.3, 0.3, layer="BOT"),
            ],
        },
    }
    tracks = [
        ["TOP", "DP", -6.0, -0.5, 6.0, 0.5, 0.2],
        ["BOT", "DN", -6.0, 0.5, 6.0, -0.5, 0.2],
    ]
    res = check_diff_pairs(_board(comps, tracks), pairs=[("DP", "DN")])
    assert "DIFF_SHORT" not in res["summary"]
