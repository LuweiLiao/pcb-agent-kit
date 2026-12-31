"""Generic unit tests for TF/MicroSD socket classification, default-head fastener overlaps, and side-by-side heatmaps."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageChops

from pcbtwin.checks.placement_audit import (
    audit_placement,
    classify_component_zone,
    render_placement_comparison,
)


def _pad(
    pin: str,
    net: str,
    ax: float,
    ay: float,
    w: float = 0.8,
    h: float = 0.8,
    *,
    layer: str = "TOP",
    th: bool = False,
    plated: bool = True,
    hole: float = 0.0,
) -> dict:
    layers = ["TOP", "BOT"] if th else [layer]
    return {
        "pin": pin,
        "net": net,
        "layers": layers,
        "th": th,
        "plated": plated,
        "hole": hole,
        "ax": ax,
        "ay": ay,
        "arot": 0.0,
        "shape": "circle" if th else "rect",
        "w": w,
        "h": h,
        "lx": 0.0,
        "ly": 0.0,
        "lrot": 0.0,
    }


def _comp(
    cx: float,
    cy: float,
    w: float,
    h: float,
    pads: list[dict],
    *,
    pkg: str = "QFN-16",
    comment: str = "",
    mpn: str = "",
    side: str = "TOP",
    **extra: object,
) -> dict:
    placed = []
    for i, spec in enumerate(pads):
        lx = float(spec.get("lx", 0.0))
        ly = float(spec.get("ly", 0.0))
        placed.append(
            _pad(
                str(spec.get("pin", i + 1)),
                str(spec.get("net", "")),
                cx + lx,
                cy + ly,
                float(spec.get("w", 0.6)),
                float(spec.get("h", 0.6)),
                layer=side,
                th=bool(spec.get("th", False)),
                plated=bool(spec.get("plated", True)),
                hole=float(spec.get("hole", 0.0)),
            )
        )
    out = {
        "pkg": pkg,
        "comment": comment,
        "mpn": mpn,
        "side": side,
        "x": cx,
        "y": cy,
        "rot": 0.0,
        "mirror": side == "BOT",
        "vrot": 0.0,
        "aoutline": [
            [cx - w / 2.0, cy - h / 2.0],
            [cx + w / 2.0, cy - h / 2.0],
            [cx + w / 2.0, cy + h / 2.0],
            [cx - w / 2.0, cy + h / 2.0],
        ],
        "pads": placed,
    }
    out.update(extra)
    return out


def _board(
    comps: dict,
    *,
    w: float = 60.0,
    h: float = 50.0,
    npth_holes: list | None = None,
) -> dict:
    hw, hh = w / 2.0, h / 2.0
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-hw, -hh], [hw, -hh], [hw, hh], [-hw, hh]],
        "cutouts": [],
        "keepouts": [],
        "npth_holes": list(npth_holes or []),
        "comps": comps,
        "tracks": [],
        "vias": [],
        "arcs": [],
        "regions": [],
    }


# ---------------------------------------------------------------------------
# 1. Generic TF / MicroSD card socket classification (A-R048-1)
# ---------------------------------------------------------------------------


def test_tf_microsd_socket_classification_positive_and_negative() -> None:
    pads_13 = [{"pin": str(i + 1), "net": f"SD_S{i}"} for i in range(13)]
    positives = [
        ("CARD10", "TF-SMD_PUSH_GEN"),
        ("CARD11", "TF-PUSH_12P"),
        ("CARD12", "TF_CARD_HINGE"),
        ("U90", "TF-SMD_GENERIC_13P"),
        ("U91", "TF-SLOT_9P"),
        ("CON5", "MICRO-SD_PUSH"),
        ("J20", "MicroSD_Holder"),
        ("X5", "TF_CONN_10P"),
        ("P10", "TF-12P_SMD"),
    ]
    for ref, pkg in positives:
        comp = _comp(0.0, 0.0, 14.0, 14.0, pads_13, pkg=pkg)
        assert classify_component_zone(ref, comp) == "CONNECTOR", (ref, pkg)

    # Non-TF/non-MicroSD parts must NOT be promoted to CONNECTOR.
    negatives = [
        ("U80", "QFN-32_5X5", "MCU_CORE"),
        ("U81", "SOIC-8", "STF_DRIVER"),
        ("U82", "TSSOP-16", "SDIO_MUX_IC"),
        ("U83", "QFN-16", "TF_CTRL_NO_SEP"),
        ("U84", "DFN-8", "MTFSMD_IC"),
        ("Q10", "SOT-23", "MOSFET"),
        ("R10", "R0603", "10K"),
        ("U85", "TFT_MODULE_2.4", "2.4TFT"),
    ]
    for ref, pkg, comment in negatives:
        n_pads = 2 if ref.startswith("R") else (3 if ref.startswith("Q") else 12)
        pads = [{"pin": str(i + 1), "net": f"SIG{i}"} for i in range(n_pads)]
        comp = _comp(0.0, 0.0, 5.0, 5.0, pads, pkg=pkg, comment=comment)
        assert classify_component_zone(ref, comp) != "CONNECTOR", (ref, pkg, comment)

    # Confirm audit_placement places a U*-numbered TF socket into CONNECTOR and includes it in edge checks.
    b = _board(
        {
            "U50": _comp(-22.5, 0.0, 14.0, 14.0, pads_13, pkg="TF-SMD_PUSH_GEN"),
        }
    )
    rep = audit_placement(b)
    assert rep["zones"]["U50"] == "CONNECTOR"
    assert rep["engineering"]["edge_connectors_total"] == 1


# ---------------------------------------------------------------------------
# 2. Fastener envelope default-head mutual overlap suppression (A-R048-2)
# ---------------------------------------------------------------------------


def test_fastener_envelope_skips_unannotated_default_mutual_overlaps() -> None:
    b = _board(
        {
            # Unannotated _FREE_PADS spaced closely (< default sum of radii)
            "_FREE_PADS": _comp(
                0.0,
                0.0,
                1.0,
                1.0,
                [
                    {"pin": "1", "net": "", "lx": -20.0, "ly": 16.0, "th": True, "hole": 2.8},
                    {"pin": "2", "net": "", "lx": -18.0, "ly": 16.0, "th": True, "hole": 2.8},
                ],
                pkg="",
            ),
            # Unannotated 2 mm TH testpoints spaced 3.5 mm apart
            "TP10": _comp(10.0, 10.0, 3.2, 3.2, [{"pin": "1", "net": "S1", "th": True, "hole": 2.0}], pkg="TESTPOINT-TH"),
            "TP11": _comp(13.5, 10.0, 3.2, 3.2, [{"pin": "1", "net": "S2", "th": True, "hole": 2.0}], pkg="TESTPOINT-TH"),
            # Unannotated connector locating pins
            "J99": _comp(0.0, -18.0, 16.0, 10.0, [{"pin": "1", "net": "GND"}], pkg="CONN_RJ"),
        },
        npth_holes=[
            # Closely spaced unannotated alignment NPTH holes (no fastener_spec)
            {"ref": "npth_a", "x": 20.0, "y": -14.0, "r": 1.5, "dia": 3.0, "kind": "npth_hole"},
            {"ref": "npth_b", "x": 20.5, "y": -18.2, "r": 1.05, "dia": 2.1, "kind": "npth_hole"},
            # Same-component unannotated locating holes
            {"ref": "J99", "x": -2.0, "y": -16.0, "r": 1.6, "dia": 3.2, "kind": "npth_hole"},
            {"ref": "J99", "x": 2.0, "y": -16.0, "r": 1.6, "dia": 3.2, "kind": "npth_hole"},
        ],
    )
    rep = audit_placement(b)
    fe = rep["mechanical"]["fastener_envelope"]
    assert fe["head_overlaps"] == []
    assert all(f["min_fastener_gap_mm"] is None for f in fe["fasteners"])
    assert not any(
        f["category"] == "FASTENER_ENVELOPE" and "overlap" in f["title"].lower()
        for f in rep["findings"]
    )


def test_fastener_envelope_preserves_real_component_edge_and_spec_checks() -> None:
    b = _board(
        {
            # Unannotated _FREE_PADS near a connector AND protruding board edge
            "_FREE_PADS": _comp(
                0.0,
                0.0,
                1.0,
                1.0,
                [
                    {"pin": "1", "net": "", "lx": -28.0, "ly": -23.0, "th": True, "hole": 2.0},
                ],
                pkg="",
            ),
            # Connector right next to (-28, -23) default head (r=2.25) -> gap < 0.5 mm
            "J_NEAR": _comp(-24.0, -21.0, 3.0, 3.0, [{"pin": "1", "net": "S1"}], pkg="CONN_2P"),
            # Active component overlapping the screw-head keepout
            "R_HIT": _comp(-27.0, -21.5, 2.0, 1.2, [{"pin": "1", "net": "S1", "lx": -0.6}, {"pin": "2", "net": "GND", "lx": 0.6}], pkg="R0603"),
            # Two explicit-spec fasteners overlapping each other
            "MH10": _comp(15.0, 10.0, 3.0, 3.0, [{"pin": "1", "net": "", "th": True, "plated": False, "hole": 3.0}], pkg="HOLE_M3", head_dia_mm=6.0),
            "MH11": _comp(19.0, 10.0, 3.0, 3.0, [{"pin": "1", "net": "", "th": True, "plated": False, "hole": 3.0}], pkg="HOLE_M3", head_dia_mm=6.0),
            # One parsed metric fastener overlapping one unannotated hole
            "MH12": _comp(15.0, -10.0, 3.0, 3.0, [{"pin": "1", "net": "", "th": True, "plated": False, "hole": 3.0}], pkg="HOLE_M4"),
        },
        npth_holes=[
            {"ref": "npth_near", "x": 19.0, "y": -10.0, "r": 1.15, "dia": 2.3, "kind": "npth_hole"},
        ],
    )
    rep = audit_placement(b)
    fe = rep["mechanical"]["fastener_envelope"]
    # Explicit-spec overlap + parsed-vs-default overlap both remain detected
    pairs = {tuple(sorted((o["ref_a"], o["ref_b"]))) for o in fe["head_overlaps"]}
    assert ("MH10", "MH11") in pairs
    assert ("MH12", "npth_near") in pairs
    # Unannotated fastener edge protrusion remains detected
    assert any(p["ref"] == "_FREE_PADS" for p in fe["head_protrusions"])
    # Unannotated fastener connector clearance remains detected
    assert any(c["fastener_ref"] == "_FREE_PADS" and c["connector_ref"] == "J_NEAR" for c in fe["connector_clearances"])
    # Screw-head body intrusion remains detected
    assert any(m["hole_ref"] == "_FREE_PADS" and m["ref"] == "R_HIT" for m in rep["mechanical"]["mounting_hole_intrusions"])


# ---------------------------------------------------------------------------
# 3. True side-by-side congestion heatmap (A-R048-3)
# ---------------------------------------------------------------------------


def _make_pair_boards() -> tuple[dict, dict]:
    def _build(offsets: dict[str, tuple[float, float]]) -> dict:
        comps = {}
        for idx, (ref, (cx, cy)) in enumerate(offsets.items()):
            comps[ref] = _comp(
                cx,
                cy,
                4.0,
                4.0,
                [
                    {"pin": "1", "net": "N1", "lx": -1.2},
                    {"pin": "2", "net": "N2", "lx": 1.2},
                    {"pin": "3", "net": "CLK", "ly": -1.2},
                    {"pin": "4", "net": "ANA", "ly": 1.2},
                ],
                pkg="QFN-16",
            )
        return _board(comps, w=50.0, h=40.0)

    ref_b = _build({"U1": (-8.0, 0.0), "U2": (-2.0, 0.0), "U3": (4.0, 0.0), "U4": (10.0, 0.0)})
    cand_b = _build({"U1": (-20.0, -14.0), "U2": (20.0, 14.0), "U3": (-20.0, 14.0), "U4": (20.0, -14.0)})
    return ref_b, cand_b


def test_heatmap_renders_true_side_by_side_and_single_fallback(tmp_path: Path) -> None:
    ref_b, cand_b = _make_pair_boards()

    cmp_png = tmp_path / "cmp.png"
    hm_sbs = tmp_path / "hm_sbs.png"
    res_sbs = render_placement_comparison(
        cand_b,
        cmp_png,
        ref_board=ref_b,
        heatmap_path=hm_sbs,
        px_per_mm=12.0,
    )
    assert res_sbs["side_by_side"] is True
    assert res_sbs["heatmap"]["side_by_side"] is True
    assert hm_sbs.exists() and hm_sbs.stat().st_size > 1000

    single_png = tmp_path / "single.png"
    hm_single = tmp_path / "hm_single.png"
    res_single = render_placement_comparison(
        cand_b,
        single_png,
        ref_board=None,
        heatmap_path=hm_single,
        px_per_mm=12.0,
    )
    assert res_single["side_by_side"] is False
    assert res_single["heatmap"]["side_by_side"] is False
    assert hm_single.exists() and hm_single.stat().st_size > 1000

    with Image.open(hm_sbs) as im_sbs, Image.open(hm_single) as im_single:
        assert im_sbs.width >= 2 * 560 + 4
        assert im_sbs.width > im_single.width * 1.5
        # Verify left (Ref) and right (Candidate) heatmap bodies are visibly distinct.
        half = (im_sbs.width - 4) // 2
        body_top = 40
        left_body = im_sbs.crop((0, body_top, half, im_sbs.height))
        right_body = im_sbs.crop((half + 4, body_top, half + 4 + half, im_sbs.height))
        diff_bbox = ImageChops.difference(left_body, right_body).getbbox()
        assert diff_bbox is not None, "Side-by-side heatmap halves should differ for distinct placements"

    # CLI smoke check for `place-render --ref ... --heatmap ...`
    cand_p = tmp_path / "cand.json"
    ref_p = tmp_path / "ref.json"
    cli_cmp = tmp_path / "cli_cmp.png"
    cli_hm = tmp_path / "cli_hm.png"
    cand_p.write_text(json.dumps(cand_b), encoding="utf-8")
    ref_p.write_text(json.dumps(ref_b), encoding="utf-8")
    repo_root = Path(__file__).resolve().parent.parent
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pcbtwin",
            "place-render",
            str(cand_p),
            "--ref",
            str(ref_p),
            "--out",
            str(cli_cmp),
            "--heatmap",
            str(cli_hm),
            "--px-per-mm",
            "10",
        ],
        cwd=repo_root,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
    with Image.open(cli_hm) as im_cli:
        assert im_cli.width >= 2 * 560 + 4
