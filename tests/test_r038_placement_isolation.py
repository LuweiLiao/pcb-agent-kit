"""Generic cross-board tests for fine-pitch opposite-side choke, TH backside fillet clearance, and galvanic isolation moat."""
from __future__ import annotations

import copy
import math

from pcbtwin.checks.placement_audit import audit_placement


def _rect_outline(cx: float, cy: float, w: float, h: float) -> list[list[float]]:
    hw, hh = w * 0.5, h * 0.5
    return [[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]


def _make_comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "GENERIC",
    comment: str = "",
    mpn: str = "",
    side: str = "TOP",
    rot: float = 0.0,
) -> dict:
    mir = side.upper() == "BOT"
    vrot = (-rot if mir else rot) % 360.0
    rad = math.radians(rot)
    cos_a, sin_a = math.cos(rad), math.sin(rad)

    def _xform(lx: float, ly: float) -> tuple[float, float]:
        sx = -lx if mir else lx
        return (cx + sx * cos_a - ly * sin_a, cy + sx * sin_a + ly * cos_a)

    out_pads = []
    for i, p in enumerate(pads):
        lx = float(p.get("lx", 0.0))
        ly = float(p.get("ly", 0.0))
        ax, ay = _xform(lx, ly)
        th = bool(p.get("th", False))
        layers = p.get("layers") or (["TOP", "BOT"] if th else [side.upper()])
        out_pads.append(
            {
                "pin": str(p.get("pin", i + 1)),
                "net": str(p.get("net", "")),
                "layers": list(layers),
                "th": th,
                "plated": bool(p.get("plated", True)),
                "hole": float(p.get("hole", 0.0)),
                "ax": ax,
                "ay": ay,
                "arot": vrot,
                "shape": str(p.get("shape", "rect")),
                "w": float(p.get("w", 0.6)),
                "h": float(p.get("h", 0.6)),
                "lx": lx,
                "ly": ly,
                "lrot": 0.0,
            }
        )

    loc_corners = _rect_outline(0.0, 0.0, w, h)
    aout = [list(_xform(px, py)) for px, py in loc_corners]
    return {
        "pkg": pkg,
        "comment": comment,
        "mpn": mpn,
        "dnp": False,
        "side": side.upper(),
        "x": cx,
        "y": cy,
        "rot": rot,
        "mirror": mir,
        "vrot": vrot,
        "pads": out_pads,
        "outline": loc_corners,
        "aoutline": aout,
    }


def _base_board(w: float = 70.0, h: float = 40.0) -> dict:
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "stackup": {"total_thickness_mm": 1.6},
        "outline": _rect_outline(0.0, 0.0, w, h),
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [],
        "comps": {},
        "nets": {},
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def _qfn32_pads() -> list[dict]:
    pads = []
    idx = 1
    for k in range(8):
        off = -1.4 + k * 0.4
        pads.append({"pin": str(idx), "net": f"SIG_S{k}", "lx": off, "ly": -2.7, "w": 0.22, "h": 0.6})
        idx += 1
        pads.append({"pin": str(idx), "net": f"SIG_N{k}", "lx": off, "ly": 2.7, "w": 0.22, "h": 0.6})
        idx += 1
        pads.append({"pin": str(idx), "net": f"SIG_W{k}", "lx": -2.7, "ly": off, "w": 0.6, "h": 0.22})
        idx += 1
        pads.append({"pin": str(idx), "net": f"SIG_E{k}", "lx": 2.7, "ly": off, "w": 0.6, "h": 0.22})
        idx += 1
    pads.append({"pin": "33", "net": "GND", "lx": 0.0, "ly": 0.0, "w": 3.8, "h": 3.8})
    return pads


def test_fine_pitch_ic_opposite_side_choke_vs_spacious():
    b = _base_board()
    b["comps"]["U_CORE"] = _make_comp(0.0, 0.0, 6.2, 6.2, _qfn32_pads(), pkg="QFN-32_L6.0-W6.0-P0.40")
    # Crowd 16 bottom-side 0603 passives directly beneath and around U_CORE
    xs = [-3.0, -1.0, 1.0, 3.0]
    ys = [-3.0, -1.0, 1.0, 3.0]
    cnt = 0
    for ix, x in enumerate(xs):
        for iy, y in enumerate(ys):
            net_a = f"SIG_S{cnt % 8}" if cnt % 2 == 0 else f"SIG_W{cnt % 8}"
            b["comps"][f"CB{cnt}"] = _make_comp(
                x, y, 2.2, 1.6,
                [{"pin": "1", "net": net_a, "lx": -0.7}, {"pin": "2", "net": "GND", "lx": 0.7}],
                pkg="C0603",
                side="BOT",
            )
            cnt += 1
    # Place opposite-side anchors across the IC to create >50 deterministic local ratsnest crossings
    for k in range(8):
        b["comps"][f"TN{k}"] = _make_comp(-18.0 + k * 5.0, 14.0, 1.2, 1.0, [{"pin": "1", "net": f"SIG_S{k}"}], pkg="R0402")
        b["comps"][f"TS{k}"] = _make_comp(-18.0 + k * 5.0, -14.0, 1.2, 1.0, [{"pin": "1", "net": f"SIG_N{k}"}], pkg="R0402")
        b["comps"][f"TE{k}"] = _make_comp(24.0, -10.0 + k * 2.8, 1.2, 1.0, [{"pin": "1", "net": f"SIG_W{k}"}], pkg="R0402")
        b["comps"][f"TW{k}"] = _make_comp(-24.0, -10.0 + k * 2.8, 1.2, 1.0, [{"pin": "1", "net": f"SIG_E{k}"}], pkg="R0402")

    rep_bad = audit_placement(b)
    choke = rep_bad["engineering"]["fine_pitch_bot_choke"]
    assert choke["passed"] is False
    assert choke["choke_count"] == 1
    v = choke["violations"][0]
    assert v["ref"] == "U_CORE"
    assert v["ic_bot_overlap_count"] >= 12
    assert v["ic_body_bot_overlap_count"] >= 10
    assert v["halo_coverage_ratio"] >= 0.45
    assert v["local_ratsnest_crossings"] >= 50
    assert any(f["severity"] == "high" and f["category"] == "FINE_PITCH_IC_BOT_CHOKE" for f in rep_bad["findings"])

    # Spread passives outward into open corridors -> passes cleanly
    b_ok = copy.deepcopy(b)
    for idx in range(16):
        side_x = -14.0 if idx < 8 else 14.0
        row_y = -10.5 + (idx % 8) * 3.0
        net_a = f"SIG_S{idx % 8}" if idx % 2 == 0 else f"SIG_W{idx % 8}"
        b_ok["comps"][f"CB{idx}"] = _make_comp(
            side_x, row_y, 2.2, 1.6,
            [{"pin": "1", "net": net_a, "lx": -0.7}, {"pin": "2", "net": "GND", "lx": 0.7}],
            pkg="C0603",
            side="BOT",
        )
    rep_ok = audit_placement(b_ok)
    assert rep_ok["engineering"]["fine_pitch_bot_choke"]["passed"] is True
    assert rep_ok["engineering"]["fine_pitch_bot_choke"]["choke_count"] == 0


def test_th_backside_pad_solder_fillet_clearance():
    b = _base_board()
    b["comps"]["X_TH"] = _make_comp(
        0.0, 0.0, 10.0, 4.5,
        [
            {"pin": "1", "net": "CLK_A", "lx": -2.5, "w": 1.6, "h": 1.6, "shape": "circle", "th": True, "hole": 0.8},
            {"pin": "2", "net": "CLK_B", "lx": 2.5, "w": 1.6, "h": 1.6, "shape": "circle", "th": True, "hole": 0.8},
        ],
        pkg="OSC-TH_P5.00",
    )
    # Opposite-side SMD pad overlapping TH copper fillet (+0.05 mm gap < 0.15 mm HIGH)
    b["comps"]["R_HIT"] = _make_comp(
        -2.5, 1.25, 1.6, 0.8,
        [{"pin": "1", "net": "SIG_X", "lx": 0.0, "ly": 0.0, "w": 0.8, "h": 0.8}],
        pkg="R0603",
        side="BOT",
    )
    # Opposite-side SMD pad at 0.20 mm gap (in [0.15, 0.25) -> MEDIUM)
    b["comps"]["R_MED"] = _make_comp(
        2.5, 1.40, 1.6, 0.8,
        [{"pin": "1", "net": "SIG_Y", "lx": 0.0, "ly": 0.0, "w": 0.8, "h": 0.8}],
        pkg="R0603",
        side="BOT",
    )
    # Opposite-side SMD pad at 0.50 mm gap -> OK
    b["comps"]["R_OK"] = _make_comp(
        2.5, -1.70, 1.6, 0.8,
        [{"pin": "1", "net": "SIG_Z", "lx": 0.0, "ly": 0.0, "w": 0.8, "h": 0.8}],
        pkg="R0603",
        side="BOT",
    )

    rep = audit_placement(b)
    thc = rep["engineering"]["th_backside_clearance"]
    assert thc["passed"] is False
    assert thc["high_count"] == 1
    assert thc["medium_count"] == 1
    assert {v["smd_ref"] for v in thc["violations"] if v["severity"] == "high"} == {"R_HIT"}
    assert {v["smd_ref"] for v in thc["violations"] if v["severity"] == "medium"} == {"R_MED"}
    assert any(f["severity"] == "high" and f["category"] == "TH_BACKSIDE_PAD_OVERLAP" for f in rep["findings"])


def test_galvanic_isolation_moat_topology_driven():
    b = _base_board(w=80.0, h=40.0)
    # Main logic domain IC ties several nets together into the primary partition
    b["comps"]["U_SYS"] = _make_comp(
        10.0, 0.0, 8.0, 8.0,
        [
            {"pin": "1", "net": "DIFF_P", "lx": -3.0, "ly": 1.0},
            {"pin": "2", "net": "DIFF_N", "lx": -3.0, "ly": -1.0},
            {"pin": "3", "net": "LOGIC_REF", "lx": 0.0, "ly": -3.0},
            {"pin": "4", "net": "IO_1", "lx": 3.0, "ly": 0.0},
            {"pin": "5", "net": "IO_2", "lx": 3.0, "ly": 1.0},
            {"pin": "6", "net": "IO_3", "lx": 3.0, "ly": -1.0},
            {"pin": "7", "net": "IO_4", "lx": 0.0, "ly": 3.0},
            {"pin": "8", "net": "IO_5", "lx": 1.0, "ly": 3.0},
        ],
        pkg="QFN-32",
    )
    # Isolation transformer with non-standard net names (zero hardcoded net names)
    b["comps"]["T_ISO"] = _make_comp(
        -10.0, 0.0, 5.0, 4.0,
        [
            {"pin": "1", "net": "DIFF_P", "lx": 2.0, "ly": 1.2},
            {"pin": "2", "net": "DIFF_N", "lx": 2.0, "ly": 0.0},
            {"pin": "3", "net": "PRI_CT", "lx": 2.0, "ly": -1.2},
            {"pin": "4", "net": "SEC_A", "lx": -2.0, "ly": 1.2},
            {"pin": "5", "net": "SEC_B", "lx": -2.0, "ly": 0.0},
            {"pin": "6", "net": "SEC_CT", "lx": -2.0, "ly": -1.2},
        ],
        pkg="XFMR-SMD_6P-L5.0-W4.0",
    )
    # Primary center-tap cap on BOT connects PRI_CT to LOGIC_REF (primary partition)
    b["comps"]["C_CT"] = _make_comp(
        -10.0, 0.0, 1.6, 0.8,
        [{"pin": "1", "net": "PRI_CT", "lx": -0.6}, {"pin": "2", "net": "LOGIC_REF", "lx": 0.6}],
        pkg="C0603",
        side="BOT",
    )
    # Secondary termination resistor on BOT placed TOO CLOSE (gap ~0.6 mm < 1.50 mm) to C_CT
    b["comps"]["R_TERM"] = _make_comp(
        -10.0, 1.4, 1.6, 0.8,
        [{"pin": "1", "net": "SEC_CT", "lx": -0.6}, {"pin": "2", "net": "ISO_BUS", "lx": 0.6}],
        pkg="R0603",
        comment="75R",
        side="BOT",
    )
    # Secondary line choke connects SEC_A/SEC_B to cable port J_LINE (distinct secondary branch)
    b["comps"]["L_CMC"] = _make_comp(
        -18.0, 0.0, 2.0, 1.2,
        [
            {"pin": "1", "net": "SEC_A", "lx": 0.7, "ly": 0.3},
            {"pin": "2", "net": "SEC_B", "lx": 0.7, "ly": -0.3},
            {"pin": "3", "net": "CABLE_A", "lx": -0.7, "ly": 0.3},
            {"pin": "4", "net": "CABLE_B", "lx": -0.7, "ly": -0.3},
        ],
        pkg="FILTER-SMD_4P",
    )
    b["comps"]["J_LINE"] = _make_comp(
        -28.0, 0.0, 10.0, 10.0,
        [
            {"pin": "1", "net": "CABLE_A", "lx": 2.0, "ly": 1.0, "th": True, "hole": 0.9},
            {"pin": "2", "net": "CABLE_B", "lx": 2.0, "ly": -1.0, "th": True, "hole": 0.9},
            {"pin": "3", "net": "CHASSIS_RTN", "lx": -2.0, "ly": 0.0, "th": True, "hole": 1.6},
            {"pin": "4", "net": "IO_1", "lx": 2.0, "ly": -3.0, "th": True, "hole": 0.9},
        ],
        pkg="RJ45-TH_ISO",
    )
    # Intentional HV bridge cap (excluded) & bleeder resistor (excluded)
    b["comps"]["C_HV"] = _make_comp(
        -22.0, 10.0, 3.2, 1.6,
        [{"pin": "1", "net": "ISO_BUS", "lx": -1.2}, {"pin": "2", "net": "CHASSIS_RTN", "lx": 1.2}],
        pkg="C1206",
        comment="1nF/2kV",
        side="BOT",
    )
    b["comps"]["R_BLEED"] = _make_comp(
        -8.0, 12.0, 5.0, 2.5,
        [{"pin": "1", "net": "GND", "lx": -2.0}, {"pin": "2", "net": "CHASSIS_RTN", "lx": 2.0}],
        pkg="R2010",
        comment="1k",
        side="BOT",
    )

    rep_bad = audit_placement(b)
    moat_bad = rep_bad["engineering"]["galvanic_isolation_moat"]
    assert moat_bad["passed"] is False
    assert moat_bad["high_count"] >= 1
    assert "T_ISO" in moat_bad["barriers_detected"]
    assert {"C_HV", "R_BLEED"} <= set(moat_bad["bridges_excluded"])
    assert any(
        f["severity"] == "high" and f["category"] == "GALVANIC_ISOLATION_MOAT_TIGHT"
        for f in rep_bad["findings"]
    )
    assert moat_bad["min_moat_clearance_mm"] < 1.50

    # Fix by placing R_TERM on TOP side well separated from primary side & L_CMC (>= 2.0 mm moat)
    b_ok = copy.deepcopy(b)
    b_ok["comps"]["C_CT"] = _make_comp(
        -8.0, 5.0, 1.6, 0.8,
        [{"pin": "1", "net": "PRI_CT", "lx": -0.6}, {"pin": "2", "net": "LOGIC_REF", "lx": 0.6}],
        pkg="C0603",
        side="BOT",
    )
    b_ok["comps"]["R_TERM"] = _make_comp(
        -18.0, 5.0, 1.6, 0.8,
        [{"pin": "1", "net": "SEC_CT", "lx": -0.6}, {"pin": "2", "net": "ISO_BUS", "lx": 0.6}],
        pkg="R0603",
        comment="75R",
        side="TOP",
    )
    rep_ok = audit_placement(b_ok)
    moat_ok = rep_ok["engineering"]["galvanic_isolation_moat"]
    assert moat_ok["passed"] is True
    assert moat_ok["high_count"] == 0
    assert moat_ok["medium_count"] == 0
    assert rep_ok["score_100"] > rep_bad["score_100"] + 8.0


def test_tvs_array_t_ref_not_misclassified_as_isolation_barrier():
    b = _base_board()
    b["comps"]["T1"] = _make_comp(
        0.0, 0.0, 2.5, 1.0,
        [{"pin": str(i + 1), "net": f"N{i}", "lx": -0.8 + i * 0.4} for i in range(6)],
        pkg="DFN2510-10",
        comment="ESD_ARRAY",
    )
    rep = audit_placement(b)
    assert rep["engineering"]["galvanic_isolation_moat"]["barriers_detected"] == []
    assert rep["engineering"]["galvanic_isolation_moat"]["passed"] is True
