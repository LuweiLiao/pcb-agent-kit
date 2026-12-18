"""Regression unit tests for generic pcbtwin DRC, arcify, padfix/audit, and detour-audit fixes."""
from __future__ import annotations

import json
import math

from pcbtwin.checks import check_clearance, scan_craft_defects, scan_detour_audit
from pcbtwin.cli import main
from pcbtwin.core import route_check
from pcbtwin.craft import arcify_route, padfix_route


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.6,
    h: float = 0.5,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    th: bool = False,
    hole: float = 0.0,
    layers: list[str] | None = None,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": layers if layers is not None else (["TOP", "L2", "L3", "BOT"] if th else [layer]),
        "th": th,
        "hole": hole,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": shape,
        "w": w,
        "h": h,
        "lx": ax,
        "ly": ay,
        "lrot": 0.0,
    }


def _board(comps: dict | None = None, *, tracks=None, arcs=None, vias=None, regions=None) -> dict:
    comps = comps or {}
    nets: dict[str, list] = {}
    for ref, comp in comps.items():
        for idx, p in enumerate(comp.get("pads", [])):
            if p.get("net"):
                nets.setdefault(p["net"], []).append([ref, p["pin"], idx])
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "outline": [[-15.0, -15.0], [15.0, -15.0], [15.0, 15.0], [-15.0, 15.0]],
        "cutouts": [],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "layer_info": [
            {"name": "TOP", "ad_no": 1, "ad_name": "Top Layer"},
            {"name": "L2", "ad_no": 2, "ad_name": "Mid Layer 1"},
            {"name": "L3", "ad_no": 3, "ad_name": "Mid Layer 2"},
            {"name": "BOT", "ad_no": 32, "ad_name": "Bottom Layer"},
        ],
        "comps": comps,
        "nets": nets,
        "tracks": list(tracks or []),
        "arcs": list(arcs or []),
        "vias": list(vias or []),
        "regions": list(regions or []),
        "compregions": [],
    }


# ---------------------------------------------------------------------------
# P0-1: Full-layer all-net clearance-check (incl. GND & via penetration) + route_check honesty
# ---------------------------------------------------------------------------


def test_clearance_check_catches_through_via_and_gnd_via_shorts(tmp_path, capsys):
    board = _board(
        comps={
            "U1": {
                "x": -5.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "SIG_A", -5.0, 0.0, 0.5, 0.5),
                    _pad("2", "SIG_B", -5.0, 3.0, 0.5, 0.5),
                    _pad("3", "GND", -5.0, -3.0, 0.5, 0.5),
                ],
            },
            "U2": {
                "x": 5.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("1", "SIG_A", 5.0, 0.0, 0.5, 0.5),
                    _pad("2", "SIG_B", 5.0, 3.0, 0.5, 0.5),
                    _pad("3", "GND", 5.0, -3.0, 0.5, 0.5),
                ],
            },
        },
        tracks=[
            # SIG_A routed straight across TOP at y=0 and BOT at y=-2
            ["TOP", "SIG_A", -5.0, 0.0, 5.0, 0.0, 0.16],
            ["BOT", "SIG_A", -5.0, -2.0, 5.0, -2.0, 0.16],
        ],
        vias=[
            # Through-hole via on SIG_B piercing right through TOP SIG_A trace at (0, 0)
            [0.0, 0.0, 0.40, 0.20, "SIG_B"],
            # Through-hole GND via piercing right through BOT SIG_A trace at (1.5, -2.0)
            [1.5, -2.0, 0.40, 0.20, "GND"],
        ],
    )

    # 1. Default route_check.check() honestly marks drc_checked=False
    ck_plain = route_check.check(board, None)
    assert ck_plain["drc_checked"] is False
    assert ck_plain["summary"]["drc_checked"] is False
    assert "clearance-check" in ck_plain["summary"]["drc_note"]

    # 2. route_check.check(..., with_clearance=True) catches both shorts and populates err
    ck_drc = route_check.check(board, None, with_clearance=True, min_clearance_mm=0.10)
    assert ck_drc["drc_checked"] is True
    assert ck_drc["summary"]["drc_checked"] is True
    assert ck_drc["summary"]["err"] >= 2
    assert ck_drc["summary"]["by_kind"]["SHORT"] >= 2

    # 3. Direct check_clearance catches both TOP SIG_B-vs-SIG_A and BOT GND-vs-SIG_A shorts
    res = check_clearance(board, min_clearance_mm=0.10, exclude_gnd=False)
    assert res["ok"] is False
    assert res["short_count"] == 2
    assert res["global_min_clearance_with_gnd_mm"] == 0.0
    assert res["global_min_clearance_no_gnd_mm"] == 0.0
    short_layers = {(s["layer"], tuple(sorted([s["a"]["net"], s["b"]["net"]]))) for s in res["shorts"]}
    assert ("TOP", ("SIG_A", "SIG_B")) in short_layers
    assert ("BOT", ("GND", "SIG_A")) in short_layers

    # 4. exclude_gnd=True omits GND short from violations while still reporting with-GND metric
    res_nognd = check_clearance(board, min_clearance_mm=0.10, exclude_gnd=True)
    assert res_nognd["short_count"] == 1
    assert res_nognd["global_min_clearance_with_gnd_mm"] == 0.0

    # 5. CLI clearance-check & check --with-clearance return exit code 2
    bp = tmp_path / "short_board.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    assert main(["clearance-check", str(bp), "--min-clearance", "0.10"]) == 2
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["ok"] is False
    assert cli_out["short_count"] == 2

    assert main(["check", str(bp), "--with-clearance"]) == 2
    chk_out = json.loads(capsys.readouterr().out)
    assert chk_out["drc_checked"] is True
    assert chk_out["summary"]["err"] >= 2


def test_clearance_check_spacing_violation_and_clean_pass(tmp_path, capsys):
    # Two parallel tracks on L3 (w=0.20 each, center distance 0.27 => copper gap = 0.07 mm)
    # Plus an arc and a solid copper region cleanly spaced away.
    board = _board(
        tracks=[
            ["L3", "NET_1", -4.0, 0.0, 4.0, 0.0, 0.20],
            ["L3", "NET_2", -4.0, 0.27, 4.0, 0.27, 0.20],
        ],
        arcs=[
            ["TOP", "NET_3", 0.0, 5.0, 1.0, 0.0, 90.0, 0.20],
        ],
        regions=[
            ["TOP", "GND", [[-6.0, -6.0], [-4.0, -6.0], [-4.0, -4.0], [-6.0, -4.0]]],
        ],
    )

    res_fail = check_clearance(board, min_clearance_mm=0.10)
    assert res_fail["ok"] is False
    assert res_fail["short_count"] == 0
    assert res_fail["clearance_violation_count"] == 1
    assert res_fail["violations"][0]["layer"] == "L3"
    assert math.isclose(res_fail["violations"][0]["distance_mm"], 0.07, abs_tol=1e-3)
    assert math.isclose(res_fail["global_min_clearance_no_gnd_mm"], 0.07, abs_tol=1e-3)

    # Relaxing threshold to 0.06 mm makes it pass cleanly
    bp = tmp_path / "gap_board.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    assert main(["clearance-check", str(bp), "--min-clearance", "0.06"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["violation_count"] == 0


# ---------------------------------------------------------------------------
# P0-2: arcify short Z-jog clamping & 10nm/100nm rounding vertex dedup
# ---------------------------------------------------------------------------


def test_arcify_short_z_jog_zero_acute_zero_tiny_and_roundtrip_clean():
    # Generic reproduction of tight Z-jogs (dx=0.127, dy=0.20 and dx=0.153, dy=0.30)
    for dx, dy in ((0.127, 0.20), (0.153, 0.30), (0.08, 0.14)):
        board = _board(
            comps={
                "P1": {
                    "x": -3.0,
                    "y": 0.0,
                    "rot": 0.0,
                    "mirror": False,
                    "side": "TOP",
                    "pads": [_pad("1", "SIG_Z", -3.0, 0.0, 0.4, 0.4, shape="circle")],
                },
                "P2": {
                    "x": 3.0,
                    "y": dy,
                    "rot": 0.0,
                    "mirror": False,
                    "side": "TOP",
                    "pads": [_pad("1", "SIG_Z", 3.0, dy, 0.4, 0.4, shape="circle")],
                },
            }
        )
        route = {
            "tracks": [
                {
                    "id": "t1",
                    "net": "SIG_Z",
                    "layer": "TOP",
                    "w": 0.15,
                    "pts": [
                        [-3.0, 0.0],
                        [0.0, 0.0],
                        [dx, dy],
                        [3.0, dy],
                    ],
                }
            ],
            "arcs": [],
            "vias": [],
            "regions": [],
            "next_id": 2,
        }
        arced, stats = arcify_route(
            board,
            route,
            max_radius_mm=0.30,
            min_radius_mm=0.15,
            min_clearance_mm=0.10,
        )
        assert stats["remaining_conflicts"] == 0
        # Connectivity preserved
        ck = route_check.check(board, arced)
        assert ck["summary"]["open_connections"] == 0

        # Direct audit on arced scenario: 0 ACUTE_JUNCTION, 0 TINY_SEG, 0 DEGENERATE_SEG
        aud = scan_craft_defects(board, arced)
        assert aud["summary"].get("ACUTE_JUNCTION", 0) == 0, f"dx={dx}, dy={dy}: {aud['findings']}"
        assert aud["summary"].get("TINY_SEG", 0) == 0, f"dx={dx}, dy={dy}: {aud['findings']}"
        assert aud["summary"].get("DEGENERATE_SEG", 0) == 0, f"dx={dx}, dy={dy}: {aud['findings']}"

        # Also check 4-decimal export into standalone board.json stays 100% clean
        exported_tracks = []
        for t in arced["tracks"]:
            for p0, p1 in zip(t["pts"], t["pts"][1:]):
                exported_tracks.append(
                    [t["layer"], t["net"], round(p0[0], 4), round(p0[1], 4), round(p1[0], 4), round(p1[1], 4), t["w"]]
                )
        exported_arcs = [
            [a["layer"], a["net"], round(a["cx"], 4), round(a["cy"], 4), round(a["r"], 4), a["sa"], a["ea"], a["w"]]
            for a in arced["arcs"]
        ]
        b_exp = _board(comps=board["comps"], tracks=exported_tracks, arcs=exported_arcs)
        aud_exp = scan_craft_defects(b_exp, None)
        assert aud_exp["summary"].get("ACUTE_JUNCTION", 0) == 0
        assert aud_exp["summary"].get("TINY_SEG", 0) == 0
        assert aud_exp["summary"].get("DEGENERATE_SEG", 0) == 0


def test_audit_catches_100nm_degenerate_rounding_stub_in_board_json():
    board = _board(
        tracks=[
            ["TOP", "SIG_STUB", -2.0, -5.0, -2.0001, -5.0, 0.15],
            ["TOP", "SIG_STUB", -2.0, -5.0, -1.0, -5.0, 0.15],
        ]
    )
    res = scan_craft_defects(board, None)
    assert res["summary"].get("DEGENERATE_SEG", 0) == 1
    assert res["total"] >= 1


# ---------------------------------------------------------------------------
# P1-1: padfix orthogonal_inside_pad vs net_audit consistency
# ---------------------------------------------------------------------------


def test_padfix_orthogonal_inside_pad_passes_audit_while_outside_defects_fail():
    board = _board(
        comps={
            "R1": {
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_PAD", 0.0, 0.0, w=0.60, h=0.45)],
            },
            "R2": {
                "x": 0.05,
                "y": 2.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "SIG_PAD", 0.05, 2.0, w=0.60, h=0.45)],
            },
        }
    )
    # Oblique first leg ending strictly inside R1.1 (at (0.05, 0.05)), followed by vertical exit
    route = {
        "tracks": [
            {
                "id": "t1",
                "net": "SIG_PAD",
                "layer": "TOP",
                "w": 0.15,
                "pts": [[0.0, 0.0], [0.05, 0.05], [0.05, 2.0]],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
        "next_id": 2,
    }
    fixed, stats = padfix_route(board, route)
    assert stats["fixed"] == 1
    assert any(d["mode"] == "orthogonal_inside_pad" for d in stats["details"])

    # padfix -> audit must have 0 BAD_CORNER and 0 TINY_SEG
    aud_clean = scan_craft_defects(board, fixed)
    assert aud_clean["summary"].get("BAD_CORNER", 0) == 0
    assert aud_clean["summary"].get("TINY_SEG", 0) == 0

    # Real 90-deg bend and tiny micro-segment OUTSIDE any SMD pad MUST still be caught
    bad_route = {
        "tracks": [
            {
                "id": "t_bad",
                "net": "SIG_PAD",
                "layer": "TOP",
                "w": 0.15,
                "pts": [[0.0, 0.0], [0.0, 1.0], [0.05, 1.0], [0.05, 2.0]],
            }
        ],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    aud_bad = scan_craft_defects(board, bad_route)
    assert aud_bad["summary"].get("BAD_CORNER", 0) >= 1
    assert aud_bad["summary"].get("TINY_SEG", 0) >= 1


# ---------------------------------------------------------------------------
# P1-2: Single-file CLI `pcbtwin audit <board.json>` & parallel power bus detour-audit
# ---------------------------------------------------------------------------


def test_cli_audit_single_board_json_without_scenario(tmp_path, capsys):
    board = _board(
        tracks=[
            # Real 90-degree corner outside any pad
            ["TOP", "SIG_S", 0.0, 0.0, 2.0, 0.0, 0.15],
            ["TOP", "SIG_S", 2.0, 0.0, 2.0, 2.0, 0.15],
            # Degenerate 100nm stub
            ["TOP", "SIG_D", 4.0, 4.0, 4.0001, 4.0, 0.15],
        ]
    )
    bp = tmp_path / "standalone.board.json"
    bp.write_text(json.dumps(board), encoding="utf-8")

    assert main(["audit", str(bp)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["total"] >= 1
    assert out["summary"].get("DEGENERATE_SEG", 0) == 1


def test_detour_audit_classifies_parallel_power_bus_but_flags_single_wire_power_detour():
    # 1. Multi-pin high-current parallel power bus (4 parallel rails across TOP & BOT, 0 U-turns)
    board_pbus = _board(
        comps={
            "J1": {
                "x": -6.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("A1", "VBUS", -6.0, 1.0, 0.5, 0.5, layer="TOP"),
                    _pad("A2", "VBUS", -6.0, -1.0, 0.5, 0.5, layer="TOP"),
                    _pad("B1", "VBUS", -6.0, 1.0, 0.5, 0.5, layer="BOT"),
                    _pad("B2", "VBUS", -6.0, -1.0, 0.5, 0.5, layer="BOT"),
                ],
            },
            "J2": {
                "x": 6.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [
                    _pad("A1", "VBUS", 6.0, 1.0, 0.5, 0.5, layer="TOP"),
                    _pad("A2", "VBUS", 6.0, -1.0, 0.5, 0.5, layer="TOP"),
                    _pad("B1", "VBUS", 6.0, 1.0, 0.5, 0.5, layer="BOT"),
                    _pad("B2", "VBUS", 6.0, -1.0, 0.5, 0.5, layer="BOT"),
                ],
            },
        },
        tracks=[
            ["TOP", "VBUS", -6.0, 1.0, 6.0, 1.0, 0.35],
            ["TOP", "VBUS", -6.0, -1.0, 6.0, -1.0, 0.35],
            ["BOT", "VBUS", -6.0, 1.0, 6.0, 1.0, 0.35],
            ["BOT", "VBUS", -6.0, -1.0, 6.0, -1.0, 0.35],
        ],
    )
    res_pbus = scan_detour_audit(board_pbus, None)
    assert res_pbus["ok"] is True
    assert res_pbus["flagged_count"] == 0
    assert res_pbus["parallel_power_bus_count"] == 1
    assert res_pbus["parallel_power_bus_info"][0]["net"] == "VBUS"
    assert res_pbus["parallel_power_bus_info"][0]["parallel_branches"] == 4

    # 2. Single-wire meandering power rail (even hopping TOP -> BOT) MUST STILL FAIL
    board_bad_pwr = _board(
        comps={
            "U1": {
                "x": -4.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "VDD5V", -4.0, 0.0, 0.5, 0.5, layer="TOP")],
            },
            "U2": {
                "x": 4.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "side": "TOP",
                "pads": [_pad("1", "VDD5V", 4.0, 0.0, 0.5, 0.5, layer="TOP")],
            },
        },
        tracks=[
            # Big single-wire triangular detour hopping TOP -> BOT via (0, 10)
            ["TOP", "VDD5V", -4.0, 0.0, 0.0, 10.0, 0.30],
            ["BOT", "VDD5V", 0.0, 10.0, 4.0, 0.0, 0.30],
        ],
        vias=[[0.0, 10.0, 0.45, 0.25, "VDD5V"]],
    )
    res_bad_pwr = scan_detour_audit(board_bad_pwr, None)
    assert res_bad_pwr["ok"] is False
    assert res_bad_pwr["flagged_count"] == 1
    assert res_bad_pwr["flagged"][0]["net"] == "VDD5V"
    assert "DETOUR_RATIO" in res_bad_pwr["flagged"][0]["reasons"]
    assert res_bad_pwr["parallel_power_bus_count"] == 0
