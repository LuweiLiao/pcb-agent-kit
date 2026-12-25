"""Synthetic regression tests for clock A/B diff pairing, short-pair breakout mask
fallback, sustained median decoupling detection, matched parallel bus detour
exemption, and strict-keepout starter-pad exit classification.
"""
from __future__ import annotations

import json
from pathlib import Path

from pcbtwin.checks.diff_pair import auto_detect_diff_pairs, check_diff_pairs
from pcbtwin.checks.fab_dfm import check_fab_dfm
from pcbtwin.checks.net_audit import scan_craft_defects, scan_detour_audit
from pcbtwin.cli import main as cli_main


def _smd_pad(pin: str, net: str, x: float, y: float, w: float = 0.5, h: float = 0.5, layer: str = "TOP") -> dict:
    return {
        "pin": pin,
        "net": net,
        "layers": [layer],
        "th": False,
        "ax": x,
        "ay": y,
        "w": w,
        "h": h,
        "arot": 0.0,
        "shape": "rect",
    }


def _base_board(comps: dict, *, keepouts: list | None = None, layers: list[str] | None = None) -> dict:
    b: dict = {
        "layers": layers or ["TOP", "L2", "L3", "BOT"],
        "outline": [[-30.0, -30.0], [30.0, -30.0], [30.0, 30.0], [-30.0, 30.0]],
        "nets": {},
        "comps": comps,
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }
    if keepouts is not None:
        b["keepouts"] = keepouts
    return b


def test_clock_ab_auto_detect_and_trapezoid_exemption() -> None:
    nets = [
        "CLKOA",
        "CLKOB",
        "CLKA",
        "CLKB",
        "CKA",
        "CKB",
        "CKOA",
        "CKOB",
        "SYS_CLKOA",
        "SYS_CLKOB",
        "CLK_OUT_A",
        "CLK_OUT_B",
        # Non-clock A/B decoys must NEVER pair
        "PORTA",
        "PORTB",
        "CH_A",
        "CH_B",
        "BACKA",
        "BACKB",
        "JACKA",
        "JACKB",
        "DATA_A",
        "DATA_B",
        "CLKAB",
    ]
    detected = set(auto_detect_diff_pairs(nets))
    assert detected == {
        ("CLKOA", "CLKOB"),
        ("CLKA", "CLKB"),
        ("CKA", "CKB"),
        ("CKOA", "CKOB"),
        ("SYS_CLKOA", "SYS_CLKOB"),
        ("CLK_OUT_A", "CLK_OUT_B"),
    }

    # Verify net_audit diff_pair_nets cascade exempts symmetric 45-deg trapezoid on CLKOB
    board = _base_board(
        {
            "U101": {
                "pkg": "IC",
                "pads": [_smd_pad("1", "CLKOA", -10.0, 0.2), _smd_pad("2", "CLKOB", -10.0, -0.2)],
            },
            "U102": {
                "pkg": "IC",
                "pads": [_smd_pad("1", "CLKOA", 10.0, 0.2), _smd_pad("2", "CLKOB", 10.0, -0.2)],
            },
        }
    )
    board["tracks"] = [
        {"id": "tp", "layer": "TOP", "net": "CLKOA", "w": 0.15, "pts": [[-10.0, 0.2], [10.0, 0.2]]},
        {
            "id": "tn",
            "layer": "TOP",
            "net": "CLKOB",
            "w": 0.15,
            "pts": [
                [-10.0, -0.2],
                [-2.0, -0.2],
                [-1.7, -0.5],
                [-0.5, -0.5],
                [-0.2, -0.2],
                [10.0, -0.2],
            ],
        },
    ]
    dp = check_diff_pairs(board, None, auto=True)
    assert dp["pair_count"] == 1
    assert dp["pairs"][0]["pair"] == "CLKOA/CLKOB"

    aud = scan_craft_defects(board, None)
    z_kinks = [f for f in aud["findings"] if f["kind"] == "Z_KINK" and f.get("net") == "CLKOB"]
    v_spikes = [f for f in aud["findings"] if f["kind"] == "V_SPIKE" and f.get("net") == "CLKOB"]
    assert not z_kinks
    assert not v_spikes


def test_short_passive_pair_shrinks_breakout_mask_instead_of_zero_samples() -> None:
    # Wide endpoint pitch (1.524 mm) on a short 1.6 mm pair used to get 100% swallowed
    # by corridor breakout masks, returning sample_count=0 and silent ok=True.
    board = _base_board(
        {
            "R101": {"pkg": "R0603", "pads": [_smd_pad("1", "SIG_X_P", 0.0, 0.762, w=0.6, h=0.6)]},
            "R102": {"pkg": "R0603", "pads": [_smd_pad("1", "SIG_X_N", 0.0, -0.762, w=0.6, h=0.6)]},
            "U101": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "SIG_X_P", 1.35, 0.25, w=0.35, h=0.35),
                    _smd_pad("2", "SIG_X_N", 1.35, -0.25, w=0.35, h=0.35),
                ],
            },
        }
    )
    board["tracks"] = [
        {
            "id": "t1",
            "layer": "TOP",
            "net": "SIG_X_P",
            "w": 0.15,
            "pts": [[0.0, 0.762], [0.55, 0.762], [1.062, 0.25], [1.35, 0.25]],
        },
        {
            "id": "t2",
            "layer": "TOP",
            "net": "SIG_X_N",
            "w": 0.15,
            "pts": [[0.0, -0.762], [0.55, -0.762], [1.062, -0.25], [1.35, -0.25]],
        },
    ]
    res = check_diff_pairs(board, None, pairs=[("SIG_X_P", "SIG_X_N")], auto=False)
    coup = res["pairs"][0]["coupling"]
    assert coup["sample_count"] > 0
    assert coup["median_gap_mm"] is not None
    assert coup["max_gap_mm"] is not None
    assert coup["breakout_mask_mode"] == "shrunk_endpoint"
    assert coup["raw_masked_sample_count"] == 0


def test_sustained_loose_coupling_triggers_diff_decoupled(tmp_path: Path, capsys) -> None:
    # Uniformly wide pair (edge gap = 1.15 mm throughout, ratio ~1.0x < 2.5x)
    board = _base_board(
        {
            "U101": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "LINK_P", -10.0, 0.65),
                    _smd_pad("2", "LINK_N", -10.0, -0.65),
                    _smd_pad("3", "TIGHT_P", -10.0, 5.2),
                    _smd_pad("4", "TIGHT_N", -10.0, 4.8),
                ],
            },
            "U102": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "LINK_P", 10.0, 0.65),
                    _smd_pad("2", "LINK_N", 10.0, -0.65),
                    _smd_pad("3", "TIGHT_P", 10.0, 5.2),
                    _smd_pad("4", "TIGHT_N", 10.0, 4.8),
                ],
            },
        }
    )
    board["tracks"] = [
        {"id": "lp", "layer": "TOP", "net": "LINK_P", "w": 0.15, "pts": [[-10.0, 0.65], [10.0, 0.65]]},
        {"id": "ln", "layer": "TOP", "net": "LINK_N", "w": 0.15, "pts": [[-10.0, -0.65], [10.0, -0.65]]},
        {"id": "tp", "layer": "TOP", "net": "TIGHT_P", "w": 0.15, "pts": [[-10.0, 5.2], [10.0, 5.2]]},
        {"id": "tn", "layer": "TOP", "net": "TIGHT_N", "w": 0.15, "pts": [[-10.0, 4.8], [10.0, 4.8]]},
    ]
    res = check_diff_pairs(board, None, auto=True)
    assert res["ok"] is False
    assert res["summary"].get("DIFF_DECOUPLED") == 1
    f0 = res["findings"][0]
    assert f0["pair"] == "LINK_P/LINK_N"
    assert f0["metrics"]["mode"] == "sustained_median"
    assert f0["severity"] == "MEDIUM"

    # Tight pair passes and --max-median-gap 0 disables sustained median rule
    bp = tmp_path / "b.json"
    bp.write_text(json.dumps(board), encoding="utf-8")
    assert cli_main(["diff-check", str(bp), "--auto", "--max-median-gap", "0"]) == 0
    out_off = json.loads(capsys.readouterr().out)
    assert out_off["ok"] is True


def test_matched_parallel_bus_exempts_detour_ratio_but_keeps_outlier_and_detoured_bus() -> None:
    comps: dict = {"U101": {"pkg": "IC", "pads": []}, "U102": {"pkg": "IC", "pads": []}}
    tracks: list = []
    # Matched 4-bit bus DBUS0..DBUS3: DBUS0 is longest MST (20 mm, ratio 1.10x),
    # DBUS1..DBUS3 have shorter MST (10 mm) padded up to ~22 mm (ratio ~2.20x) -> exempt!
    for i, x_dst in enumerate((10.0, 0.0, 0.0, 0.0)):
        net = f"DBUS{i}"
        y = i * 1.0
        comps["U101"]["pads"].append(_smd_pad(str(i + 1), net, -10.0, y))
        comps["U102"]["pads"].append(_smd_pad(str(i + 1), net, x_dst, y))
        if i == 0:
            tracks.append({"id": f"t{i}", "layer": "TOP", "net": net, "w": 0.15, "pts": [[-10.0, y], [10.0, y]]})
        else:
            # Smooth two-leg detour to 20.0 mm (MST = 10.0 mm, ratio = 2.00x; no U_TURN/PRETZEL)
            tracks.append(
                {
                    "id": f"t{i}",
                    "layer": "TOP",
                    "net": net,
                    "w": 0.15,
                    "pts": [[-10.0, y], [-5.0, y + 8.66025], [0.0, y]],
                }
            )
    # Genuine single-signal detour outlier (10 mm MST, 20 mm routed -> MUST stay flagged!)
    comps["U101"]["pads"].append(_smd_pad("10", "FLAG_OUT", -10.0, -5.0))
    comps["U102"]["pads"].append(_smd_pad("10", "FLAG_OUT", 0.0, -5.0))
    tracks.append(
        {
            "id": "to",
            "layer": "TOP",
            "net": "FLAG_OUT",
            "w": 0.15,
            "pts": [[-10.0, -5.0], [-10.0, -10.0], [0.0, -10.0], [0.0, -5.0]],
        }
    )
    # Unmatched 4-bit bus (wide spread > 5%) -> MUST stay flagged!
    for i, extra_y in enumerate((0.0, 0.0, 0.0, 6.0)):
        net = f"MISC{i}"
        y = -15.0 - i * 1.0
        comps["U101"]["pads"].append(_smd_pad(str(20 + i), net, -10.0, y))
        comps["U102"]["pads"].append(_smd_pad(str(20 + i), net, 0.0, y))
        tracks.append(
            {
                "id": f"tm{i}",
                "layer": "TOP",
                "net": net,
                "w": 0.15,
                "pts": [[-10.0, y], [-10.0, y - extra_y], [0.0, y - extra_y], [0.0, y]],
            }
        )
    # Entire-bus detour where even anchor net exceeds min_ratio -> MUST stay flagged!
    for i in range(4):
        net = f"WRAP{i}"
        y = 12.0 + i * 1.0
        comps["U101"]["pads"].append(_smd_pad(str(30 + i), net, -5.0, y))
        comps["U102"]["pads"].append(_smd_pad(str(30 + i), net, 5.0, y))
        tracks.append(
            {
                "id": f"tw{i}",
                "layer": "TOP",
                "net": net,
                "w": 0.15,
                "pts": [[-5.0, y], [-5.0, y + 6.0], [5.0, y + 6.0], [5.0, y]],
            }
        )

    board = _base_board(comps)
    board["tracks"] = tracks
    det = scan_detour_audit(board, None)
    flagged_names = {r["net"] for r in det["flagged"]}
    assert "FLAG_OUT" in flagged_names
    assert "MISC3" in flagged_names
    assert {"WRAP0", "WRAP1", "WRAP2", "WRAP3"} <= flagged_names
    assert not ({"DBUS0", "DBUS1", "DBUS2", "DBUS3"} & flagged_names)
    assert det["matched_parallel_bus_count"] == 1
    assert det["matched_parallel_bus_info"][0]["stem"] == "DBUS"
    assert det["matched_parallel_bus_info"][0]["anchor_net"] == "DBUS0"


def test_strict_keepout_downgrades_starter_pad_exits_only() -> None:
    board = _base_board(
        {
            "U101": {
                "pkg": "IC",
                "pads": [
                    _smd_pad("1", "SW_NET", 0.0, 0.0, w=0.6, h=0.6),
                    _smd_pad("2", "SW_NET", 0.9, 0.9, w=0.6, h=0.6),
                ],
            },
            "R101": {"pkg": "R0603", "pads": [_smd_pad("1", "AUX_NET", -6.0, 0.0), _smd_pad("2", "AUX_NET", 6.0, 0.0)]},
        },
        keepouts=[
            {
                "id": "ko_cop",
                "layer": "MULTI",
                "kind": "PROHIBIT",
                "prohibit_types": ["COPPER", "PLANE"],
                "poly": [[-2.0, -2.0], [2.0, -2.0], [2.0, 2.0], [-2.0, 2.0]],
            }
        ],
    )
    # 1. Clean starter-pad exits from U101.1 and U101.2 (both inside keepout) bridged by short corner arc -> info only
    route_ok = {
        "tracks": [
            {"id": "t_exit", "layer": "TOP", "net": "SW_NET", "w": 0.25, "pts": [[0.0, 0.0], [0.8, 0.0]]},
            {"id": "t_exit2", "layer": "TOP", "net": "SW_NET", "w": 0.25, "pts": [[0.9, 0.1], [0.9, 0.9]]},
        ],
        "arcs": [
            {"id": "a_br", "layer": "TOP", "net": "SW_NET", "cx": 0.8, "cy": 0.1, "r": 0.1, "sa": 270.0, "ea": 360.0, "w": 0.25}
        ],
    }
    res_ok = check_fab_dfm(board, route_ok, strict_keepout=True)
    assert res_ok["error_count"] == 0
    assert res_ok["warning_count"] == 0
    assert res_ok["info_count"] == 3
    assert res_ok["ok"] is True
    assert res_ok["counts"]["STARTER_PAD_KEEPOUT_EXIT"] == 3

    # 2. Through-route track, manual fill region, and via inside keepout MUST remain errors
    route_bad = {
        "tracks": [
            {"id": "t_thru", "layer": "TOP", "net": "AUX_NET", "w": 0.25, "pts": [[-6.0, 0.5], [6.0, 0.5]]},
            {"id": "t_l3", "layer": "L3", "net": "SW_NET", "w": 0.25, "pts": [[0.0, 0.0], [3.0, 0.0]]},
        ],
        "vias": [
            {"id": "v_in", "net": "SW_NET", "x": 0.5, "y": -0.5, "d": 0.45, "h": 0.25},
        ],
        "regions": [
            {"id": "r_in", "layer": "TOP", "net": "SW_NET", "pts": [[-1.0, -1.0], [1.0, -1.0], [1.0, 1.0], [-1.0, 1.0]]},
        ],
    }
    res_bad = check_fab_dfm(board, route_bad, strict_keepout=True)
    assert res_bad["ok"] is False
    assert res_bad["error_count"] == 4
    assert res_bad["counts"]["COPPER_IN_KEEPOUT"] == 3
    assert res_bad["counts"]["VIA_IN_KEEPOUT"] == 1
