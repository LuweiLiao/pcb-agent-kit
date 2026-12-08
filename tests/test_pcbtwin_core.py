"""Core unit tests for pcbtwin.core (route_store, route_check, pcbdoc binary framing)."""
from __future__ import annotations

import struct

from pcbtwin.core import pcbdoc, route_check, route_store


def _make_board():
    return {
        "units": "mm",
        "origin_mil": [1000.0, 1000.0],
        "layers": ["TOP", "L2", "L3", "BOT"],
        "outline": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
        "cutouts": [],
        "comps": {
            "U1": {
                "pkg": "QFN",
                "side": "TOP",
                "x": 0.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG1",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                        "ax": -2.0,
                        "ay": 0.0,
                        "arot": 0.0,
                        "shape": "rect",
                        "w": 0.6,
                        "h": 0.4,
                        "lx": -2.0,
                        "ly": 0.0,
                        "lrot": 0.0,
                    },
                    {
                        "pin": "2",
                        "net": "GND",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                        "ax": -2.0,
                        "ay": 2.0,
                        "arot": 0.0,
                        "shape": "rect",
                        "w": 0.6,
                        "h": 0.4,
                        "lx": -2.0,
                        "ly": 2.0,
                        "lrot": 0.0,
                    },
                ],
            },
            "R1": {
                "pkg": "0402",
                "side": "TOP",
                "x": 5.0,
                "y": 0.0,
                "rot": 0.0,
                "mirror": False,
                "vrot": 0.0,
                "pads": [
                    {
                        "pin": "1",
                        "net": "SIG1",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                        "ax": 4.5,
                        "ay": 0.0,
                        "arot": 0.0,
                        "shape": "rect",
                        "w": 0.5,
                        "h": 0.5,
                        "lx": -0.5,
                        "ly": 0.0,
                        "lrot": 0.0,
                    },
                    {
                        "pin": "2",
                        "net": "GND",
                        "layers": ["TOP"],
                        "th": False,
                        "hole": 0.0,
                        "ax": 5.5,
                        "ay": 0.0,
                        "arot": 0.0,
                        "shape": "rect",
                        "w": 0.5,
                        "h": 0.5,
                        "lx": 0.5,
                        "ly": 0.0,
                        "lrot": 0.0,
                    },
                ],
            },
        },
        "nets": {
            "SIG1": [["U1", "1", 0], ["R1", "1", 0]],
            "GND": [["U1", "2", 1], ["R1", "2", 1]],
        },
        "tracks": [],
        "arcs": [],
        "vias": [],
        "regions": [],
    }


def test_route_check_connects_track_and_arc():
    board = _make_board()
    # Unrouted -> SIG1 open
    ck0 = route_check.check(board, {"tracks": [], "vias": []})
    assert ck0["net_map"]["SIG1"] == "none"
    assert len(ck0["rats"]) == 1

    # Connected via a track + native arc + track
    design = {
        "tracks": [
            {"id": 1, "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[-2.0, 0.0], [1.0, 0.0]]},
            {"id": 2, "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[2.0, 1.0], [4.5, 0.0]]},
        ],
        "arcs": [
            {"id": 3, "net": "SIG1", "layer": "TOP", "cx": 1.0, "cy": 1.0, "r": 1.0, "sa": 270.0, "ea": 360.0, "w": 0.15}
        ],
        "vias": [],
    }
    ck1 = route_check.check(board, design)
    assert ck1["net_map"]["SIG1"] == "done"
    assert len(ck1["rats"]) == 0


def test_route_check_honors_placement_overrides():
    board = _make_board()
    # Move R1 from (5,0) to (8,0); its pad 1 moves from (4.5,0) to (7.5,0)
    placements = {"R1": {"x": 8.0, "y": 0.0, "rot": 0.0, "mirror": False}}
    design_old = {
        "tracks": [{"id": 1, "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[-2.0, 0.0], [4.5, 0.0]]}],
        "vias": [],
    }
    ck_stale = route_check.check(board, design_old, placements=placements)
    assert ck_stale["net_map"]["SIG1"] == "none"

    design_new = {
        "tracks": [{"id": 1, "net": "SIG1", "layer": "TOP", "w": 0.15, "pts": [[-2.0, 0.0], [7.5, 0.0]]}],
        "vias": [],
    }
    ck_ok = route_check.check(board, design_new, placements=placements)
    assert ck_ok["net_map"]["SIG1"] == "done"


def test_pcbdoc_arc_binary_parser():
    # Synthesize one binary Arcs6 record matching Altium AARC6 layout
    u_inv = 10000.0 / 0.0254
    cx, cy, rad, w = 10.0, 20.0, 2.5, 0.2
    payload = bytearray()
    payload.append(1)  # layer=TOP
    payload.extend(b"\x00\x00")  # flags1, flags2
    payload.extend(struct.pack("<HHH", 0, 0xFFFF, 0xFFFF))  # net=0, poly=none, comp=none
    payload.extend(b"\x00\x00\x00\x00")  # reserved
    payload.extend(struct.pack("<iii", int(round(cx * u_inv)), int(round(cy * u_inv)), int(round(rad * u_inv))))
    payload.extend(struct.pack("<dd", 0.0, 90.0))
    payload.extend(struct.pack("<i", int(round(w * u_inv))))
    raw = bytes([1]) + struct.pack("<I", len(payload)) + bytes(payload)
    arcs = pcbdoc._arcs(raw)
    assert len(arcs) == 1
    assert arcs[0]["layer"] == 1
    assert abs(arcs[0]["cx"] - cx) < 1e-3
    assert abs(arcs[0]["cy"] - cy) < 1e-3
    assert abs(arcs[0]["r"] - rad) < 1e-3
    assert abs(arcs[0]["w"] - w) < 1e-3
    assert arcs[0]["sa"] == 0.0 and arcs[0]["ea"] == 90.0


def test_route_store_add_and_delete():
    board = _make_board()
    scen = {"route": route_store.empty_design()}
    t = route_store.add_track(board, scen, "SIG1", "TOP", [[-2.01, 0.01], [4.51, -0.01]], w=0.15)
    assert t["id"] == "t1"
    # Endpoints within SNAP=0.05 mm snap cleanly to pad centers
    pts = scen["route"]["tracks"][0]["pts"]
    assert pts[0] == [-2.0, 0.0]
    assert pts[1] == [4.5, 0.0]
    removed = route_store.delete(scen, [t["id"]])
    assert removed == 1
    assert scen["route"]["tracks"] == []
