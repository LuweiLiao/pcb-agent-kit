"""Unit tests for differential-pair power/backlight rail guards and return-via proximity."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.cli import main as cli_main


def _make_multilayer_diff_board(
    *,
    layers: list[str] | None = None,
    gnd_vias: list[tuple[float, float, str]] | None = None,
    net_p: str = "SIG_P",
    net_n: str = "SIG_N",
    include_bottom_continuation: bool = True,
) -> dict:
    if layers is None:
        layers = ["TOP", "L2", "L3", "BOT"]
    comps = {
        "U1": {
            "x": 0.0,
            "y": 0.0,
            "rot": 0,
            "side": "TOP",
            "pkg": "QFN-16",
            "pads": [
                {"pin": "1", "net": net_p, "x": -0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
                {"pin": "2", "net": net_n, "x": 0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
            ],
        },
        "U2": {
            "x": 0.0,
            "y": 10.0,
            "rot": 0,
            "side": "TOP",
            "pkg": "QFN-16",
            "pads": [
                {"pin": "1", "net": net_p, "x": -0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
                {"pin": "2", "net": net_n, "x": 0.2, "y": 0.0, "w": 0.3, "h": 0.3, "shape": "rect", "th": False},
            ],
        },
    }
    tracks = [
        ["TOP", net_p, -0.2, 0.0, -0.2, 4.0, 0.15],
        ["TOP", net_n, 0.2, 0.0, 0.2, 4.0, 0.15],
    ]
    if include_bottom_continuation:
        tracks.extend(
            [
                ["BOT", net_p, -0.2, 4.0, -0.2, 10.0, 0.15],
                ["BOT", net_n, 0.2, 4.0, 0.2, 10.0, 0.15],
            ]
        )
    vias = [
        [-0.2, 4.0, 0.45, 0.20, net_p, "TOP", "BOT"],
        [0.2, 4.0, 0.45, 0.20, net_n, "TOP", "BOT"],
    ]
    for gx, gy, gnet in gnd_vias or []:
        vias.append([gx, gy, 0.50, 0.25, gnet, "TOP", "BOT"])
    return {
        "layers": layers,
        "outline": [[-10, -5], [10, -5], [10, 15], [-10, 15]],
        "comps": comps,
        "tracks": tracks,
        "arcs": [],
        "vias": vias,
        "regions": [],
    }


@pytest.mark.parametrize(
    ("net_p", "net_n"),
    [
        ("VLED_P+", "VLED_P-"),
        ("VLED+", "VLED-"),
        ("BL_VLED+", "BL_VLED-"),
        ("VIN-_B", "VIN+_B"),
        ("VOUT+_1", "VOUT-_1"),
    ],
)
def test_power_and_backlight_rails_excluded_from_auto_detect(net_p: str, net_n: str) -> None:
    assert auto_detect_diff_pairs({net_p, net_n}) == []
    board = _make_multilayer_diff_board(net_p=net_p, net_n=net_n, layers=["TOP", "BOT"])
    auto_rep = check_diff_pairs(board, None, auto=True)
    assert auto_rep["pair_count"] == 0
    explicit_rep = check_diff_pairs(board, None, pairs=[(net_p, net_n)])
    assert explicit_rep["pair_count"] == 1
    assert explicit_rep["pairs"][0]["pair"] == f"{net_p}/{net_n}"


def test_real_differential_signal_pairs_preserved() -> None:
    nets = {
        "HDMI_TX0P",
        "HDMI_TX0N",
        "MIPI_CLKP",
        "MIPI_CLKN",
        "USB_DP",
        "USB_DN",
        "LVDS_D0+",
        "LVDS_D0-",
        "CANH",
        "CANL",
        "MDI0_TP",
        "MDI0_TN",
        "PCIE_TX0P",
        "PCIE_TX0N",
        "RS485_A",
        "RS485_B",
        "DP",
        "DN",
        "TX+",
        "TX-",
        "RX+",
        "RX-",
        "VLED_P+",
        "VLED_P-",
        "BL_VLED+",
        "BL_VLED-",
        "VIN-_B",
        "VIN+_B",
        "VOUT+_1",
        "VOUT-_1",
    }
    detected = {tuple(sorted(p)) for p in auto_detect_diff_pairs(nets)}
    expected = {
        tuple(sorted(p))
        for p in [
            ("HDMI_TX0P", "HDMI_TX0N"),
            ("MIPI_CLKP", "MIPI_CLKN"),
            ("USB_DP", "USB_DN"),
            ("LVDS_D0+", "LVDS_D0-"),
            ("CANH", "CANL"),
            ("MDI0_TP", "MDI0_TN"),
            ("PCIE_TX0P", "PCIE_TX0N"),
            ("RS485_A", "RS485_B"),
            ("DP", "DN"),
            ("TX+", "TX-"),
            ("RX+", "RX-"),
        ]
    }
    assert detected == expected


def test_return_via_within_threshold_passes_zero_findings() -> None:
    board = _make_multilayer_diff_board(
        gnd_vias=[(-1.0, 4.0, "AGND"), (1.0, 4.0, "DGND"), (5.0, 5.0, "VCC_3V3")]
    )
    rep = check_diff_pairs(board, None, auto=True)
    assert rep["thresholds"]["return_via_max_mm"] == 1.50
    hits = [f for f in rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert hits == []
    pair = rep["pairs"][0]
    assert pair["return_via_missing_count"] == 0
    assert pair["return_via_max_dist_mm"] == pytest.approx(0.8, abs=1e-3)


def test_return_via_medium_and_high_severities_and_power_via_ignored() -> None:
    # Distance from (-0.2, 4.0) to (2.0, 4.0) is 2.20 mm -> MEDIUM;
    # power rail via at (-0.2, 4.1) MUST be ignored.
    med_board = _make_multilayer_diff_board(
        gnd_vias=[(2.0, 4.0, "GND_SIG"), (-0.2, 4.1, "VDD_3V3")]
    )
    med_rep = check_diff_pairs(med_board, None, auto=True)
    med_hits = [f for f in med_rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert len(med_hits) == 2
    by_net = {f["metrics"]["net"]: f for f in med_hits}
    assert by_net["SIG_P"]["severity"] == "MEDIUM"
    assert by_net["SIG_P"]["metrics"]["nearest_gnd_via_mm"] == pytest.approx(2.2, abs=1e-3)
    assert by_net["SIG_P"]["metrics"]["nearest_gnd_net"] == "GND_SIG"
    assert by_net["SIG_P"]["metrics"]["threshold_mm"] == 1.50
    assert "SIG_P" in by_net["SIG_P"]["detail"]
    assert "nearest_gnd_via_mm" in by_net["SIG_P"]["detail"]
    assert "threshold_mm" in by_net["SIG_P"]["detail"]
    assert by_net["SIG_N"]["severity"] == "MEDIUM"
    assert by_net["SIG_N"]["metrics"]["nearest_gnd_via_mm"] == pytest.approx(1.8, abs=1e-3)
    assert med_rep["pairs"][0]["return_via_missing_count"] == 2
    assert med_rep["pairs"][0]["return_via_max_dist_mm"] == pytest.approx(2.2, abs=1e-3)

    # Distance from (-0.2, 4.0) to (3.5, 4.0) is 3.70 mm -> HIGH;
    # distance from (0.2, 4.0) to (3.5, 4.0) is 3.30 mm -> HIGH.
    high_board = _make_multilayer_diff_board(gnd_vias=[(3.5, 4.0, "AVSS")])
    high_rep = check_diff_pairs(high_board, None, auto=True)
    high_hits = [f for f in high_rep["findings"] if f["kind"] == "DIFF_RETURN_VIA_MISSING"]
    assert len(high_hits) == 2
    assert all(f["severity"] == "HIGH" for f in high_hits)
    assert all(f["metrics"]["nearest_gnd_net"] == "AVSS" for f in high_hits)


def test_return_via_activation_guards_and_cli_disable(tmp_path: Path) -> None:
    # 1. Disabled via return_via_max_mm=0
    board_4l_far = _make_multilayer_diff_board(gnd_vias=[(5.0, 4.0, "GND")])
    dis_rep = check_diff_pairs(board_4l_far, None, auto=True, return_via_max_mm=0.0)
    assert dis_rep["thresholds"]["return_via_max_mm"] == 0.0
    assert not any(f["kind"] == "DIFF_RETURN_VIA_MISSING" for f in dis_rep["findings"])

    # 2. 2-layer board skips
    board_2l = _make_multilayer_diff_board(layers=["TOP", "BOT"], gnd_vias=[(5.0, 4.0, "GND")])
    rep_2l = check_diff_pairs(board_2l, None, auto=True)
    assert not any(f["kind"] == "DIFF_RETURN_VIA_MISSING" for f in rep_2l["findings"])

    # 3. 4-layer board with zero ground-domain vias skips (even with power vias)
    board_no_gnd = _make_multilayer_diff_board(gnd_vias=[(5.0, 4.0, "VDD_CORE"), (6.0, 4.0, "GND_EN")])
    rep_no_gnd = check_diff_pairs(board_no_gnd, None, auto=True)
    assert not any(f["kind"] == "DIFF_RETURN_VIA_MISSING" for f in rep_no_gnd["findings"])

    # 4. Non-transition dead-end stub via (copper on TOP only) is ignored
    board_stub = _make_multilayer_diff_board(
        gnd_vias=[(5.0, 4.0, "GND")],
        include_bottom_continuation=False,
    )
    rep_stub = check_diff_pairs(board_stub, None, auto=True)
    assert not any(f["kind"] == "DIFF_RETURN_VIA_MISSING" for f in rep_stub["findings"])
    assert rep_stub["pairs"][0]["return_via_missing_count"] == 0
    assert rep_stub["pairs"][0]["return_via_max_dist_mm"] is None

    # 5. CLI --return-via-max-mm flag propagates and 0 disables
    bpath = tmp_path / "board4l.json"
    out_on = tmp_path / "out_on.json"
    out_off = tmp_path / "out_off.json"
    bpath.write_text(json.dumps(board_4l_far), encoding="utf-8")
    rc_on = cli_main(["diff-check", str(bpath), "--auto", "--return-via-max-mm", "1.5", "-o", str(out_on)])
    assert rc_on == 2
    on_data = json.loads(out_on.read_text(encoding="utf-8"))
    assert on_data["summary"].get("DIFF_RETURN_VIA_MISSING") == 2
    rc_off = cli_main(["diff-check", str(bpath), "--auto", "--return-via-max-mm", "0", "-o", str(out_off)])
    assert rc_off == 0
    off_data = json.loads(out_off.read_text(encoding="utf-8"))
    assert off_data["thresholds"]["return_via_max_mm"] == 0.0
    assert off_data["summary"].get("DIFF_RETURN_VIA_MISSING", 0) == 0
