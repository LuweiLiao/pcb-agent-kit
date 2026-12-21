"""Synthetic geometry and CLI regressions for R007 A14-A17 fixes.

Zero board-specific identifiers, chip names, coordinates, or local paths.
"""
from __future__ import annotations

import json
import math
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from pcbtwin.checks.diff_pair import check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects
from pcbtwin.craft.padfix import _pad_acute_notches, padfix_route


def _smd_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float,
    h: float,
    *,
    layer: str = "TOP",
    shape: str = "rect",
    rot: float = 0.0,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "ax": ax,
        "ay": ay,
        "w": w,
        "h": h,
        "layer": layer,
        "shape": shape,
        "rot": rot,
        "th": False,
        "hole": 0.0,
    }


def _th_pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 1.2,
    h: float = 1.2,
    hole: float = 0.7,
) -> dict:
    return {
        "pin": pin,
        "net": net,
        "ax": ax,
        "ay": ay,
        "w": w,
        "h": h,
        "layer": "MULTI",
        "shape": "circle",
        "rot": 0.0,
        "th": True,
        "hole": hole,
    }


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pcbtwin", *args],
        capture_output=True,
        text=True,
        check=False,
    )


# ---------------------------------------------------------------------------
# A14: Independent through-via drill & annular-ring DFM gates
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "dia,drill,expected_types",
    [
        (0.40, 0.20, []),
        (0.30, 0.15, []),
        (0.26, 0.13, ["MIN_ANNULAR_RING", "MIN_VIA_DRILL"]),
        (0.28, 0.16, ["MIN_ANNULAR_RING"]),
        (0.40, 0.13, ["MIN_VIA_DRILL"]),
    ],
)
def test_a14_via_drill_and_annular_ring_thresholds(
    dia: float,
    drill: float,
    expected_types: list[str],
) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "vias": [{"id": "v1", "net": "SIG_A", "x": 2.5, "y": -1.25, "d": dia, "h": drill}],
    }
    report = check_fab_dfm(board)
    got_types = sorted(v["type"] for v in report["violations"])
    assert got_types == expected_types
    assert report["ok"] == (not expected_types)
    for v in report["violations"]:
        assert v["severity"] == "error"
        assert v["net"] == "SIG_A"
        assert v["x"] == 2.5
        assert v["y"] == -1.25
        assert v["dia_mm"] == round(dia, 4)
        assert v["drill_mm"] == round(drill, 4)
        assert v["annular_ring_mm"] == round((dia - drill) / 2.0, 4)


def test_a14_custom_thresholds_blind_via_skip_and_cli(tmp_path: Path) -> None:
    board = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "vias": [
            {"id": "v_blind", "net": "SIG_B", "x": 0.0, "y": 0.0, "d": 0.20, "h": 0.10, "l1": "TOP", "l2": "L2"},
            {"id": "v_th", "net": "SIG_C", "x": 5.0, "y": 0.0, "d": 0.36, "h": 0.18, "l1": "TOP", "l2": "BOT"},
        ],
    }
    # Default 0.15 / 0.075 passes v_th (ring=0.090) and ignores blind microvia
    rep_def = check_fab_dfm(board)
    assert rep_def["ok"] is True
    assert rep_def["checked_through_vias"] == 1

    # Stricter 0.20 / 0.10 flags both on v_th
    rep_strict = check_fab_dfm(board, min_via_drill=0.20, min_annular_ring=0.10)
    assert sorted(v["type"] for v in rep_strict["violations"]) == [
        "MIN_ANNULAR_RING",
        "MIN_VIA_DRILL",
    ]

    # Passing 0.0 disables each gate independently
    rep_off = check_fab_dfm(board, min_via_drill=0.0, min_annular_ring=0.0)
    assert rep_off["ok"] is True

    bp = tmp_path / "board_a14.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    proc = _run_cli(["fab-check", str(bp), "--min-via-drill", "0.20", "--min-annular-ring", "0.10"])
    assert proc.returncode == 2
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["counts"] == {"MIN_ANNULAR_RING": 1, "MIN_VIA_DRILL": 1}
    assert payload["min_via_drill_measured_mm"] == 0.18
    assert payload["min_annular_ring_measured_mm"] == 0.09


# ---------------------------------------------------------------------------
# A15: Explicit --include-gnd and empty --skip-nets handling in audit CLI
# ---------------------------------------------------------------------------


def test_a15_audit_cli_include_gnd_and_empty_skip_nets(tmp_path: Path) -> None:
    board = {
        "layers": ["TOP", "L2", "BOT"],
        "comps": {
            "C_DEC": {
                "pkg": "C0805",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "VCC", -1.0, 0.0, 1.4, 1.35),
                    _smd_pad("2", "GND", 1.0, 0.0, 1.4, 1.35),
                ],
            },
            "U_REF": {
                "pkg": "QFN-8",
                "x": 10.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("9", "GND", 10.0, 0.0, 2.0, 2.0),
                ],
            },
        },
        "vias": [
            # Non-POFV GND via centered on C0805 pad
            {"id": "v_gnd", "net": "GND", "x": 1.0, "y": 0.0, "d": 0.40, "h": 0.20},
        ],
        "tracks": [
            # Oblique GND trace exiting flat top edge of U_REF.9 to form a concave notch
            {"id": "t_gnd", "net": "GND", "layer": "TOP", "w": 0.25, "pts": [[10.0, 0.3], [11.8, 2.1]]},
        ],
    }
    bp = tmp_path / "board_a15.json"
    bp.write_text(json.dumps(board), encoding="utf-8")

    # Default omits GND
    p_def = _run_cli(["audit", str(bp)])
    assert p_def.returncode == 0
    out_def = json.loads(p_def.stdout.strip().splitlines()[-1])
    assert out_def["gnd_included"] is False
    assert out_def["skip_nets"] == ["GND"]
    assert out_def["total"] == 0

    # All three explicit GND-inclusive invocations must catch both GND defects
    for flags in (["--include-gnd"], ["--skip-nets"], ["--skip-nets", ""]):
        proc = _run_cli(["audit", str(bp), *flags])
        assert proc.returncode == 0
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["gnd_included"] is True
        assert out["skip_nets"] == []
        assert out["summary"].get("VIA_IN_PAD_NON_POFV") == 1
        assert out["summary"].get("PAD_ACUTE_NOTCH") == 1

    # --include-gnd with explicit skip list strips GND while preserving OTHER
    p_mix = _run_cli(["audit", str(bp), "--include-gnd", "--skip-nets", "GND", "OTHER"])
    assert p_mix.returncode == 0
    out_mix = json.loads(p_mix.stdout.strip().splitlines()[-1])
    assert out_mix["gnd_included"] is True
    assert out_mix["skip_nets"] == ["OTHER"]
    assert out_mix["summary"].get("VIA_IN_PAD_NON_POFV") == 1


# ---------------------------------------------------------------------------
# A16: Geometric connector & discrete-pad breakout corridor masking
# ---------------------------------------------------------------------------


def _make_dual_row_conn_board(
    *,
    mid_bulge: bool = False,
    off_axis_trombone: bool = False,
) -> dict:
    # Rear-row pair (pins 2/3 at x=20.0, pitch 2.0 mm) exiting straight left past
    # front-row sibling pins (x=18.5), then converging at 45 deg to coupled trunk.
    tracks = [
        ["TOP", "PAIR_P", 0.0, 0.20, 16.4, 0.20, 0.24],
        ["TOP", "PAIR_P", 16.4, 0.20, 17.2, 1.00, 0.24],
        ["TOP", "PAIR_P", 17.2, 1.00, 20.0, 1.00, 0.24],
        ["TOP", "PAIR_N", 0.0, -0.20, 16.4, -0.20, 0.24],
        ["TOP", "PAIR_N", 16.4, -0.20, 17.2, -1.00, 0.24],
        ["TOP", "PAIR_N", 17.2, -1.00, 20.0, -1.00, 0.24],
    ]
    if mid_bulge:
        tracks[0] = ["TOP", "PAIR_P", 0.0, 0.20, 6.0, 0.20, 0.24]
        tracks.extend(
            [
                ["TOP", "PAIR_P", 6.0, 0.20, 7.6, 1.80, 0.24],
                ["TOP", "PAIR_P", 7.6, 1.80, 10.0, 1.80, 0.24],
                ["TOP", "PAIR_P", 10.0, 1.80, 11.6, 0.20, 0.24],
                ["TOP", "PAIR_P", 11.6, 0.20, 16.4, 0.20, 0.24],
            ]
        )
    if off_axis_trombone:
        # Swings past pin 3 (y > +1.10, outside pin-pair along span) near connector
        tracks[1] = ["TOP", "PAIR_P", 16.4, 0.20, 16.4, 2.20, 0.24]
        tracks[2] = ["TOP", "PAIR_P", 16.4, 2.20, 18.8, 2.20, 0.24]
        tracks.append(["TOP", "PAIR_P", 18.8, 2.20, 20.0, 1.00, 0.24])
    return {
        "layers": ["TOP", "BOT"],
        "comps": {
            "IC1": {
                "pkg": "QFN-16",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "PAIR_P", 0.0, 0.20, 0.20, 0.60),
                    _smd_pad("2", "PAIR_N", 0.0, -0.20, 0.20, 0.60),
                ],
            },
            "CON1": {
                "pkg": "HDR-DUAL-ROW",
                "x": 20.0,
                "y": 0.0,
                "pads": [
                    _th_pad("3", "PAIR_P", 20.0, 1.00, 1.2, 1.2),
                    _th_pad("2", "PAIR_N", 20.0, -1.00, 1.2, 1.2),
                    _th_pad("7", "GND", 18.5, 0.00, 1.2, 1.2),
                ],
            },
        },
        "tracks": tracks,
    }


def test_a16_dual_row_connector_and_discrete_cap_breakouts() -> None:
    # Clean rear-row 2.0 mm TH breakout past front row -> 0 DIFF_DECOUPLED
    clean = check_diff_pairs(_make_dual_row_conn_board(), None, pairs=[("PAIR_P", "PAIR_N")], auto=False)
    assert not any(f["kind"] == "DIFF_DECOUPLED" for f in clean["findings"])

    # Mid-trunk decoupling bulge -> still caught HIGH
    bulge = check_diff_pairs(
        _make_dual_row_conn_board(mid_bulge=True), None, pairs=[("PAIR_P", "PAIR_N")], auto=False
    )
    dec_b = [f for f in bulge["findings"] if f["kind"] == "DIFF_DECOUPLED"]
    assert len(dec_b) == 1 and dec_b[0]["severity"] == "HIGH"

    # Off-axis trombone past connector pin span -> still caught HIGH
    tromb = check_diff_pairs(
        _make_dual_row_conn_board(off_axis_trombone=True),
        None,
        pairs=[("PAIR_P", "PAIR_N")],
        auto=False,
    )
    dec_t = [f for f in tromb["findings"] if f["kind"] == "DIFF_DECOUPLED"]
    assert len(dec_t) == 1 and dec_t[0]["severity"] == "HIGH"

    # Adjacent cross-component 0805 caps (2.16 mm spacing) with clean 45-deg fan-in
    cap_board = {
        "layers": ["TOP", "BOT"],
        "comps": {
            "C1": {"pkg": "C0805", "x": 15.0, "y": 1.08, "pads": [_smd_pad("2", "LN_P", 15.0, 1.08, 1.4, 1.35)]},
            "C2": {"pkg": "C0805", "x": 15.0, "y": -1.08, "pads": [_smd_pad("2", "LN_N", 15.0, -1.08, 1.4, 1.35)]},
            "IC2": {
                "pkg": "QFN-16",
                "x": 0.0,
                "y": 0.0,
                "pads": [
                    _smd_pad("1", "LN_P", 0.0, 0.20, 0.20, 0.60),
                    _smd_pad("2", "LN_N", 0.0, -0.20, 0.20, 0.60),
                ],
            },
        },
        "tracks": [
            ["TOP", "LN_P", 0.0, 0.20, 12.6, 0.20, 0.24],
            ["TOP", "LN_P", 12.6, 0.20, 13.48, 1.08, 0.24],
            ["TOP", "LN_P", 13.48, 1.08, 15.0, 1.08, 0.24],
            ["TOP", "LN_N", 0.0, -0.20, 12.6, -0.20, 0.24],
            ["TOP", "LN_N", 12.6, -0.20, 13.48, -1.08, 0.24],
            ["TOP", "LN_N", 13.48, -1.08, 15.0, -1.08, 0.24],
        ],
    }
    cap_clean = check_diff_pairs(cap_board, None, pairs=[("LN_P", "LN_N")], auto=False)
    assert not any(f["kind"] == "DIFF_DECOUPLED" for f in cap_clean["findings"])


# ---------------------------------------------------------------------------
# A17: Opposite / intermediate pad acute-notch guard in padfix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("existing_far_edge_notch", [False, True])
def test_a17_padfix_never_creates_acute_notch_on_neighbor_pad(
    existing_far_edge_notch: bool,
) -> None:
    # Rectangular pad B sits close to pad A along the horizontal axis.
    # Strategy 1b with large margin (k=0.470) shifts the 45-deg segment right into pad B's
    # left edge, carving a ~45 deg concave notch. padfix must reject any shift that adds a
    # new < 85 deg notch even when pad B's far edge already contains an oblique entry.
    if existing_far_edge_notch:
        pts = [[6.3, 0.8], [5.45, 0.0], [4.5, 0.0], [3.22, 0.0], [2.70, 0.52]]
    else:
        pts = [[6.5, 0.0], [5.45, 0.0], [4.5, 0.0], [3.22, 0.0], [2.70, 0.52]]

    board = {
        "layers": ["TOP", "BOT"],
        "outline": [[-2, -4], [10, -4], [10, 4], [-2, 4]],
        "comps": {
            "PA": {
                "pkg": "C0603",
                "x": 2.70,
                "y": 0.52,
                "pads": [_smd_pad("1", "CLK_SIG", 2.70, 0.52, 0.79, 0.54, rot=90.0)],
            },
            "PB": {
                "pkg": "XTAL",
                "x": 4.50,
                "y": 0.0,
                "pads": [_smd_pad("1", "CLK_SIG", 4.50, 0.0, 1.80, 1.00, rot=0.0)],
            },
        },
    }
    route = {"tracks": [{"id": "t_clk", "net": "CLK_SIG", "layer": "TOP", "w": 0.18, "pts": pts}]}
    orig_route = deepcopy(route)

    before_audit = scan_craft_defects(board, route)
    fixed, _stats = padfix_route(board, route, min_clearance_mm=0.10)
    after_audit = scan_craft_defects(board, fixed)

    assert route == orig_route
    assert after_audit["summary"].get("TINY_SEG", 0) == 0

    # Verify zero newly introduced < 85 deg concave notches on pad B
    from pcbtwin.craft._geom import extract_pads

    pad_b = [p for p in extract_pads(board) if p["ref"] == "PB"][0]
    before_n = _pad_acute_notches(pts, 0.18, pad_b, min_notch_deg=85.0)
    after_n = _pad_acute_notches(fixed["tracks"][0]["pts"], 0.18, pad_b, min_notch_deg=85.0)
    for nx, ny, nang in after_n:
        assert any(
            math.hypot(nx - ox, ny - oy) <= 0.15 and nang >= oang - 2.0
            for ox, oy, oang in before_n
        ), f"padfix introduced new acute notch on PB at ({nx:.3f},{ny:.3f}) angle={nang:.1f}"

    assert after_audit["summary"].get("PAD_ACUTE_NOTCH", 0) <= before_audit["summary"].get(
        "PAD_ACUTE_NOTCH", 0
    )
