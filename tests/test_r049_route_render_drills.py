"""Regression tests for through-hole pad drill deduplication in route_render."""
from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg", force=True)
import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.collections import PolyCollection
from matplotlib.figure import Figure
from PIL import Image
from shapely.geometry import Point

from pcbtwin.checks.route_render import (
    _FIG_BG,
    _draw_board_panel,
    _layer_color_map,
    _pad_drill_key,
    _prepare_board_data,
    render_route_layers,
)


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    h = color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rect_outline(cx: float, cy: float, w: float, h: float) -> list[list[float]]:
    hw, hh = w * 0.5, h * 0.5
    return [[cx - hw, cy - hh], [cx + hw, cy - hh], [cx + hw, cy + hh], [cx - hw, cy + hh]]


def _make_th_pad_dict(
    cx: float,
    cy: float,
    pad_dia: float,
    hole_dia: float,
    *,
    pad_id: str,
    net: str = "PE",
    layers: tuple[str, ...] = ("TOP", "L2", "L3", "BOT"),
    hole_shape: str | None = None,
    slot_length: float | None = None,
    slot_width: float | None = None,
    slot_rot: float | None = None,
) -> dict:
    rec = {
        "ref": "_FREE_PADS" if pad_id.startswith("_FREE_PADS") else "J1",
        "pin": "1",
        "id": pad_id,
        "net": net,
        "layers": set(layers),
        "th": True,
        "plated": True,
        "hole": hole_dia,
        "c": (cx, cy),
        "arot": 0.0,
        "g": Point(cx, cy).buffer(pad_dia * 0.5, quad_segs=24),
    }
    if hole_shape is not None:
        rec["hole_shape"] = hole_shape
    if slot_length is not None:
        rec["slot_length"] = slot_length
    if slot_width is not None:
        rec["slot_width"] = slot_width
    if slot_rot is not None:
        rec["slot_rot"] = slot_rot
    return rec


def _synthetic_shared_id_board() -> dict:
    """Synthetic 4-layer board with 4 shared-ID mounting TH pads + 2 empty-ID TH pads."""
    free_pads = [
        {"pin": "1", "net": "PE", "th": True, "plated": True, "hole": 3.2, "ax": -20.0, "ay": 14.0, "shape": "circle", "w": 6.0, "h": 6.0},
        {"pin": "1", "net": "PE", "th": True, "plated": True, "hole": 3.2, "ax": 20.0, "ay": 14.0, "shape": "circle", "w": 6.0, "h": 6.0},
        {"pin": "1", "net": "PE", "th": True, "plated": True, "hole": 3.2, "ax": 20.0, "ay": -14.0, "shape": "circle", "w": 6.0, "h": 6.0},
        {"pin": "1", "net": "PE", "th": True, "plated": True, "hole": 3.2, "ax": -20.0, "ay": -14.0, "shape": "circle", "w": 6.0, "h": 6.0},
    ]
    empty_id_pads = [
        {"pin": "", "net": "GND", "th": True, "plated": True, "hole": 2.4, "ax": -7.0, "ay": 0.0, "shape": "circle", "w": 4.8, "h": 4.8},
        {"pin": "", "net": "GND", "th": True, "plated": True, "hole": 2.4, "ax": 7.0, "ay": 0.0, "shape": "circle", "w": 4.8, "h": 4.8},
    ]
    return {
        "units": "mm",
        "origin_mil": [0.0, 0.0],
        "title": "Shared TH Pad ID Synthetic Board",
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": _rect_outline(0.0, 0.0, 56.0, 42.0),
        "cutouts": [],
        "keepouts": [],
        "npth_holes": [],
        "comps": {
            "_FREE_PADS": {
                "pkg": "",
                "comment": "",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": free_pads,
                "outline": [],
                "aoutline": [],
            },
            "": {
                "pkg": "SHIELD",
                "comment": "",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": empty_id_pads,
                "outline": [],
                "aoutline": [],
            },
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def _find_th_drill_collection(ax) -> PolyCollection:
    """Return the PolyCollection containing TH pad drill polygons (zorder=20.0)."""
    matches = [
        coll for coll in ax.collections
        if isinstance(coll, PolyCollection) and abs(coll.get_zorder() - 20.0) < 1e-6
    ]
    assert len(matches) == 1, f"expected 1 TH drill collection, got {len(matches)}"
    return matches[0]


def test_shared_and_empty_pad_ids_render_all_six_drills(tmp_path: Path) -> None:
    board = _synthetic_shared_id_board()
    data = _prepare_board_data(board)
    assert len(data["pads"]) == 6
    # Verify fixture genuinely reproduces shared and empty pad IDs (4x '_FREE_PADS.1', 2x '.')
    id_counts: dict[str, int] = {}
    for p in data["pads"]:
        pid = str(p.get("id") or "")
        id_counts[pid] = id_counts.get(pid, 0) + 1
    assert id_counts["_FREE_PADS.1"] == 4
    assert len([p for p in data["pads"] if p["id"] in ("", ".")]) == 2

    # Inject explicit empty pad["id"] == "" too so the empty-string case is covered directly
    data["pads"][4]["id"] = ""
    data["pads"][5]["id"] = ""

    centers_and_radii = [
        (-20.0, 14.0, 1.6, 3.0),
        (20.0, 14.0, 1.6, 3.0),
        (20.0, -14.0, 1.6, 3.0),
        (-20.0, -14.0, 1.6, 3.0),
        (-7.0, 0.0, 1.2, 2.4),
        (7.0, 0.0, 1.2, 2.4),
    ]
    fig_bg = _hex_to_rgb(_FIG_BG)
    colors = _layer_color_map(data["layers"])

    for target in ("TOP", "BOT", "composite"):
        fig = Figure(figsize=(6.0, 4.5), dpi=120, facecolor=_FIG_BG)
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_axes([0.1, 0.1, 0.8, 0.8])
        _draw_board_panel(
            ax,
            data,
            target,
            colors,
            (-30.0, 30.0),
            (-23.0, 23.0),
            10.0,
            f"test-{target}",
        )
        drill_coll = _find_th_drill_collection(ax)
        assert len(drill_coll.get_paths()) == 6, f"{target}: expected 6 TH drills, got {len(drill_coll.get_paths())}"

        canvas.draw()
        buf = np.asarray(canvas.buffer_rgba())
        h_px, w_px = buf.shape[:2]
        for cx, cy, r_hole, r_pad in centers_and_radii:
            px_f, py_f = ax.transData.transform((cx, cy))
            px, py = int(round(px_f)), int(round(h_px - 1 - py_f))
            assert 0 <= px < w_px and 0 <= py < h_px
            rgb = tuple(int(v) for v in buf[py, px, :3])
            assert rgb == fig_bg, f"{target}: expected dark drill {fig_bg} at ({cx},{cy}), got {rgb}"

            # Check annular copper rim outside the drill is NOT dark figure background
            rim_x = cx + (r_hole + r_pad) * 0.5
            rx_f, ry_f = ax.transData.transform((rim_x, cy))
            rx, ry = int(round(rx_f)), int(round(h_px - 1 - ry_f))
            rim_rgb = tuple(int(v) for v in buf[ry, rx, :3])
            assert rim_rgb != fig_bg, f"{target}: expected copper rim at ({rim_x},{cy}), got background {rim_rgb}"

    # End-to-end render_route_layers check with both single-layer and composite PNGs
    res = render_route_layers(board, out_dir=tmp_path, layers=["TOP", "BOT", "ALL"], dpi=100)
    assert res["ok"] is True
    assert len(res["outputs"]) == 3
    for out in res["outputs"]:
        p = Path(out["path"])
        assert p.exists() and p.stat().st_size > 1000
        with Image.open(p) as im:
            arr = np.asarray(im.convert("RGB"))
            # Verify dark drill background and alpha-blended amber TH rim pixels exist
            assert int(np.sum(np.all(arr == fig_bg, axis=2))) > 1000
            if out["layer"] == "composite":
                amber = (arr[:, :, 0] > 170) & (arr[:, :, 1] > 120) & (arr[:, :, 2] < 80)
                assert int(np.sum(amber)) > 50


def test_duplicate_coords_slots_and_cross_layer_dedup() -> None:
    data = {
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline_ring": _rect_outline(0.0, 0.0, 40.0, 30.0),
        "cutout_rings": [],
        "npth_polys": [],
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
        "pads": [
            # Exact duplicate round hole (same coords + hole, different pad IDs) -> dedup to 1
            _make_th_pad_dict(-10.0, 0.0, 4.0, 2.0, pad_id="_FREE_PADS.1"),
            _make_th_pad_dict(-10.0, 0.0, 4.0, 2.0, pad_id="_FREE_PADS.2"),
            # Same center, different hole diameter -> 2 distinct drill keys
            _make_th_pad_dict(0.0, 5.0, 5.0, 2.0, pad_id="P_DUP"),
            _make_th_pad_dict(0.0, 5.0, 5.0, 3.0, pad_id="P_DUP"),
            # Two distinct slot TH pads sharing identical pad ID -> keep both
            _make_th_pad_dict(10.0, -5.0, 4.0, 1.0, pad_id="J1.S", hole_shape="slot", slot_length=3.0, slot_width=1.0, slot_rot=0.0),
            _make_th_pad_dict(10.0, 5.0, 4.0, 1.0, pad_id="J1.S", hole_shape="slot", slot_length=3.0, slot_width=1.0, slot_rot=0.0),
            # Duplicate slot rotated 180 deg at exact same center -> dedup to 1
            _make_th_pad_dict(10.0, 5.0, 4.0, 1.0, pad_id="J1.S_DUP", hole_shape="slot", slot_length=3.0, slot_width=1.0, slot_rot=180.0),
            # Edge cases: non-drilled TH pad and missing center coordinate -> skipped cleanly
            _make_th_pad_dict(-15.0, -8.0, 2.0, 0.0, pad_id="NODRILL"),
            {"ref": "X", "pin": "1", "id": "BAD_C", "net": "", "layers": {"TOP", "BOT"}, "th": True, "hole": 1.0, "c": None, "g": Point(0, 0).buffer(1.0)},
        ],
    }

    assert _pad_drill_key(data["pads"][0]) == _pad_drill_key(data["pads"][1])
    assert _pad_drill_key(data["pads"][2]) != _pad_drill_key(data["pads"][3])
    assert _pad_drill_key(data["pads"][4]) != _pad_drill_key(data["pads"][5])
    assert _pad_drill_key(data["pads"][5]) == _pad_drill_key(data["pads"][6])
    assert _pad_drill_key(data["pads"][7]) is None
    assert _pad_drill_key(data["pads"][8]) is None

    fig = Figure(figsize=(6.0, 4.5), dpi=100, facecolor=_FIG_BG)
    ax = fig.add_axes([0.1, 0.1, 0.8, 0.8])
    _draw_board_panel(
        ax,
        data,
        "composite",
        _layer_color_map(data["layers"]),
        (-22.0, 22.0),
        (-17.0, 17.0),
        10.0,
        "dedup-test",
    )
    drill_coll = _find_th_drill_collection(ax)
    # Expected unique drills: 1 (-10,0) + 2 ((0,5) d=2 & d=3) + 2 (slots at (10,-5) & (10,5)) = 5
    assert len(drill_coll.get_paths()) == 5
