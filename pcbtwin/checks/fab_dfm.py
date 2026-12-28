"""Raw-geometry pre-fabrication DFM & unloaded signal trace loop checker (``pcbtwin fab-check``).

Catches four classes of manufacturing and signal-integrity defects that routinely escape
legacy or permissive board DRC setups (e.g., ``HoleToHole = 0.10 mm``, ``MinimumSolderMaskSliver = 0``,
``BoardOutlineClearance = 0``, or open-endpoint-only antenna checks):

1. ``DRILL_TO_DRILL``: Via / through-hole drill-edge to drill-edge spacing below fab limit (default ``0.20 mm``).
2. ``MASK_OVERLAP`` / ``MASK_SLIVER``: Cross-net adjacent outer-layer pad solder-mask openings touching/overlapping
   (``<= 0 mm`` bridge) or narrower than minimum solder-mask web (default ``0.075 mm``) under effective expansion.
3. ``PAD_EDGE_CLEARANCE``: Fixed pad copper closer than ``min_pad_edge_mm`` (default ``0.20 mm``) to the outer
   board outline or internal mechanical cutouts / NPTH locating holes.
4. ``REDUNDANT_TRACE_LOOP``: Closed signal trace cycle on a single copper layer (especially unloaded inner-layer
   loops attached through only one via, which have no degree-1 open stub and therefore bypass antenna checks).
"""
from __future__ import annotations

import collections
import heapq
import math
import re
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union
from shapely.prepared import prep
from shapely.strtree import STRtree

from pcbtwin.checks._geom import (
    POWER_OR_GND_NET_RE,
    apply_drop_ad,
    arc_polyline,
    board_layers,
    effective_pad_geoms,
    is_power_or_gnd_net,
    iter_merged_primitives,
    outline_overlap_metrics,
    region_polygon,
    unwrap_route,
)
from pcbtwin.checks.cutout import _track_copper_geom

_DEFAULT_POWER_GND_RE = POWER_OR_GND_NET_RE


def _poly_from_spec(spec: Any) -> Polygon | None:
    pts_raw = spec.get("pts", []) if isinstance(spec, dict) else spec
    if not isinstance(pts_raw, (list, tuple)) or len(pts_raw) < 3:
        return None
    pts = [(float(p[0]), float(p[1])) for p in pts_raw]
    poly = Polygon(pts)
    if not poly.is_valid:
        poly = poly.buffer(0)
    if poly.is_empty or poly.area <= 1e-6:
        return None
    return poly


def _board_thickness_mm(board: dict[str, Any]) -> float | None:
    """Resolve finished board thickness (mm) from ``board['stackup']`` or ``board['stackup_layers']``."""
    from pcbtwin.checks.stackup import _to_mm

    def _sum_layers(rows: Any) -> float | None:
        if not isinstance(rows, list) or not rows:
            return None
        total = 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            tc = _to_mm(row.get("copper_mm", row.get("cop_mm", row.get("copper", 0))))
            td = _to_mm(row.get("dielectric_mm", row.get("diel_mm", row.get("dielectric", 0))))
            total += max(tc, 0.0) + max(td, 0.0)
        return total if total > 1e-6 else None

    st = board.get("stackup")
    if isinstance(st, dict):
        raw_total = st.get("total_thickness_mm")
        if raw_total is not None:
            th = _to_mm(raw_total)
            if th > 1e-6:
                return th
        layer_sum = _sum_layers(st.get("layers"))
        if layer_sum is not None:
            return layer_sum

    return _sum_layers(board.get("stackup_layers"))


def _is_power_or_gnd(net: str, extra_power_nets: set[str]) -> bool:
    if not net:
        return True
    if net in extra_power_nets:
        return True
    return is_power_or_gnd_net(net)


def _extract_elementary_segments(
    tracks: list[dict[str, Any]],
    arcs: list[dict[str, Any]],
) -> dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float]]]]:
    """Group elementary 2-point centerline segments by ``(net, layer)``."""
    by_nl: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float]]]] = (
        collections.defaultdict(list)
    )
    for tr in tracks:
        net = str(tr.get("net") or "")
        layer = str(tr.get("layer") or "")
        if not net or not layer:
            continue
        segs_spec = tr.get("segs")
        added = False
        if segs_spec:
            for sg in segs_spec:
                if not sg:
                    continue
                if sg[0] == "L" and len(sg) >= 5:
                    p0 = (float(sg[1]), float(sg[2]))
                    p1 = (float(sg[3]), float(sg[4]))
                    if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-5:
                        by_nl[(net, layer)].append((p0, p1))
                        added = True
                elif sg[0] == "A" and len(sg) >= 6:
                    cx, cy, r, a0, a1 = (
                        float(sg[1]),
                        float(sg[2]),
                        float(sg[3]),
                        float(sg[4]),
                        float(sg[5]),
                    )
                    if max(abs(a0), abs(a1)) <= 2.0 * math.pi + 1e-3:
                        sa_r, ea_r = (a0, a1) if a1 > a0 else (a1, a0)
                        sa_deg, ea_deg = math.degrees(sa_r), math.degrees(ea_r)
                    else:
                        sa_deg, ea_deg = a0, a1
                    pts = arc_polyline(cx, cy, r, sa_deg, ea_deg)
                    for i in range(len(pts) - 1):
                        if math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) > 1e-5:
                            by_nl[(net, layer)].append((pts[i], pts[i + 1]))
                            added = True
        if not added:
            pts = tr.get("pts", [])
            for i in range(len(pts) - 1):
                p0 = (float(pts[i][0]), float(pts[i][1]))
                p1 = (float(pts[i + 1][0]), float(pts[i + 1][1]))
                if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > 1e-5:
                    by_nl[(net, layer)].append((p0, p1))

    for ar in arcs:
        net = str(ar.get("net") or "")
        layer = str(ar.get("layer") or "")
        if not net or not layer:
            continue
        pts = arc_polyline(
            float(ar["cx"]),
            float(ar["cy"]),
            float(ar["r"]),
            float(ar["sa"]),
            float(ar["ea"]),
        )
        for i in range(len(pts) - 1):
            if math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1]) > 1e-5:
                by_nl[(net, layer)].append((pts[i], pts[i + 1]))

    return by_nl


def _split_segments_at_t_junctions(
    segs: list[tuple[tuple[float, float], tuple[float, float]]],
    tol: float = 0.015,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Split segments whenever another segment endpoint lands on a segment interior."""
    endpoints: list[tuple[float, float]] = []
    for a, b in segs:
        endpoints.append(a)
        endpoints.append(b)

    out: list[tuple[tuple[float, float], tuple[float, float]]] = []
    for a, b in segs:
        ax, ay = a
        bx, by = b
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-10:
            continue
        ts = [0.0, 1.0]
        for px, py in endpoints:
            t = ((px - ax) * dx + (py - ay) * dy) / l2
            if 0.01 < t < 0.99:
                cx, cy = ax + t * dx, ay + t * dy
                if math.hypot(px - cx, py - cy) <= tol:
                    ts.append(t)
        ts.sort()
        prev = ts[0]
        for cur in ts[1:]:
            if (cur - prev) * math.sqrt(l2) > 1e-4:
                p0 = (ax + prev * dx, ay + prev * dy)
                p1 = (ax + cur * dx, ay + cur * dy)
                out.append((p0, p1))
                prev = cur
    return out


def _detect_trace_loops(
    by_nl: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float]]]],
    *,
    pads: list[dict[str, Any]],
    vias: list[dict[str, Any]],
    all_layers: list[str],
    skip_nets: set[str],
    power_nets: set[str],
    include_power_loops: bool,
    snap_tol_mm: float = 0.015,
) -> list[dict[str, Any]]:
    """Detect single-layer closed signal trace cycles (including unloaded loops)."""
    layer_idx = {name: i for i, name in enumerate(all_layers)}

    # Index large (>= 3.0 mm^2) power/thermal pads by net so compact multi-via
    # thermal stitching rings seated directly inside/under a large pad footprint
    # are not misreported as signal trace loops (explicit include_power_loops disables this).
    large_pads_by_net: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for p in pads:
        pnet = p["net"]
        if pnet and p["g"].area >= 3.0:
            large_pads_by_net[pnet].append(p)

    # Index pad/via anchors by (net, layer) -> list of (x, y, radius, label)
    anchors_by_nl: dict[tuple[str, str], list[tuple[float, float, float, str]]] = (
        collections.defaultdict(list)
    )
    for p in pads:
        net = p["net"]
        if not net:
            continue
        rad = max(float(p["w"]), float(p["h"])) * 0.5 + 0.05
        cx, cy = p["c"]
        for lyr in p["layers"]:
            anchors_by_nl[(net, lyr)].append((cx, cy, rad, f"pad:{p['id']}"))

    for v in vias:
        net = str(v.get("net") or "")
        if not net:
            continue
        rad = float(v.get("d", 0.30)) * 0.5 + 0.05
        l1 = str(v.get("l1", "TOP"))
        l2 = str(v.get("l2", "BOT"))
        if l1 in layer_idx and l2 in layer_idx:
            lo, hi = sorted((layer_idx[l1], layer_idx[l2]))
            span = all_layers[lo : hi + 1]
        else:
            span = all_layers
        for lyr in span:
            anchors_by_nl[(net, lyr)].append((float(v["x"]), float(v["y"]), rad, f"via:{v['id']}"))

    violations: list[dict[str, Any]] = []
    for (net, layer), raw_segs in sorted(by_nl.items()):
        if net in skip_nets:
            continue
        if not include_power_loops and _is_power_or_gnd(net, power_nets):
            continue
        if len(raw_segs) < 3:
            continue

        segs = _split_segments_at_t_junctions(raw_segs, tol=snap_tol_mm)
        nodes: list[tuple[float, float]] = []

        def _node_id(pt: tuple[float, float]) -> int:
            px, py = pt
            for idx, (nx, ny) in enumerate(nodes):
                if math.hypot(px - nx, py - ny) <= snap_tol_mm:
                    return idx
            nodes.append((px, py))
            return len(nodes) - 1

        edge_len: dict[tuple[int, int], float] = {}
        adj: dict[int, set[int]] = collections.defaultdict(set)
        for p0, p1 in segs:
            u = _node_id(p0)
            v = _node_id(p1)
            if u == v:
                continue
            key = (u, v) if u < v else (v, u)
            seg_d = math.hypot(nodes[u][0] - nodes[v][0], nodes[u][1] - nodes[v][1])
            if key not in edge_len:
                edge_len[key] = seg_d
                adj[u].add(v)
                adj[v].add(u)

        if len(edge_len) < 3:
            continue

        # Connected components on (net, layer)
        seen: set[int] = set()
        anchors = anchors_by_nl.get((net, layer), [])
        for start in sorted(adj):
            if start in seen:
                continue
            comp_nodes: set[int] = set()
            dq = collections.deque([start])
            seen.add(start)
            while dq:
                cur = dq.popleft()
                comp_nodes.add(cur)
                for nb in adj[cur]:
                    if nb not in seen:
                        seen.add(nb)
                        dq.append(nb)

            comp_edges = {
                (u, v) if u < v else (v, u)
                for u in comp_nodes
                for v in adj[u]
                if v in comp_nodes
            }
            cycles = len(comp_edges) - len(comp_nodes) + 1
            if cycles <= 0:
                continue

            # Peel degree-1 stems to isolate the 2-core closed loop subgraph
            deg = {u: len(adj[u] & comp_nodes) for u in comp_nodes}
            peel_q = collections.deque([u for u, d in deg.items() if d <= 1])
            removed: set[int] = set(peel_q)
            while peel_q:
                u = peel_q.popleft()
                for nb in adj[u]:
                    if nb in comp_nodes and nb not in removed:
                        deg[nb] -= 1
                        if deg[nb] <= 1:
                            removed.add(nb)
                            peel_q.append(nb)

            core_nodes = comp_nodes - removed
            core_edges = [
                e for e in comp_edges if e[0] in core_nodes and e[1] in core_nodes
            ]
            if len(core_edges) < 3:
                continue

            perim_mm = sum(edge_len[e] for e in core_edges)
            cx = sum(nodes[u][0] for u in core_nodes) / len(core_nodes)
            cy = sum(nodes[u][1] for u in core_nodes) / len(core_nodes)

            # Count distinct pads/vias attached anywhere on this layer's connected trace component
            comp_pts = [nodes[u] for u in comp_nodes]
            attached_labels: set[str] = set()
            for ax, ay, arad, lbl in anchors:
                if any(math.hypot(px - ax, py - ay) <= arad for px, py in comp_pts):
                    attached_labels.add(lbl)

            anchor_count = len(attached_labels)
            attached_vias = {lbl for lbl in attached_labels if lbl.startswith("via:")}
            if not include_power_loops and len(attached_vias) >= 2 and net in large_pads_by_net:
                core_geom = unary_union([LineString([nodes[u], nodes[v]]) for u, v in core_edges])
                if any(
                    lp["g"].buffer(0.50).covers(core_geom)
                    and perim_mm <= 4.0 * max(float(lp["w"]), float(lp["h"])) + 2.0
                    for lp in large_pads_by_net[net]
                ):
                    continue

            unloaded = anchor_count <= 1
            violations.append(
                {
                    "type": "REDUNDANT_TRACE_LOOP",
                    "severity": "error" if unloaded else "warning",
                    "net": net,
                    "layer": layer,
                    "cycles": int(cycles),
                    "loop_perimeter_mm": round(perim_mm, 4),
                    "anchor_count": anchor_count,
                    "anchors": sorted(attached_labels),
                    "unloaded": unloaded,
                    "x": round(cx, 4),
                    "y": round(cy, 4),
                }
            )
    return violations


def check_fab_dfm(
    board: dict[str, Any],
    route: dict[str, Any] | None = None,
    *,
    placements: dict[str, Any] | None = None,
    min_hole_gap_mm: float = 0.20,
    min_mask_web_mm: float = 0.075,
    default_mask_exp_mm: float = 0.0508,
    min_pad_edge_mm: float = 0.20,
    min_trace_width_mm: float = 0.125,
    min_via_drill: float = 0.15,
    min_annular_ring: float = 0.075,
    max_drill_aspect_ratio: float = 8.0,
    skip_castellated: bool = False,
    include_power_loops: bool = False,
    strict_keepout: bool = False,
    skip_nets: set[str] | None = None,
    power_nets: set[str] | None = None,
) -> dict[str, Any]:
    """Run raw-geometry pre-fabrication DFM and redundant signal loop checks.

    Parameters
    ----------
    board:
        Parsed ``board.json`` dictionary.
    route:
        Optional ``scenario.json`` or ``route.json`` dictionary.
    placements:
        Optional component placement override map (auto-extracted when ``route``
        is a wrapped scenario dictionary).
    min_hole_gap_mm:
        Minimum drill-edge to drill-edge distance in mm (default ``0.20``).
    min_mask_web_mm:
        Minimum solder-mask bridge width between different-net outer pads in mm
        (default ``0.075``). Bridges ``<= 0`` are flagged as ``MASK_OVERLAP`` errors.
    default_mask_exp_mm:
        Default per-side solder-mask expansion in mm when a pad does not define
        ``mask_exp`` (default ``0.0508`` mm = ``2 mil``; pass ``0.1016`` for ``4 mil``).
    min_pad_edge_mm:
        Minimum fixed-pad copper distance to ``board["outline"]`` and internal
        ``board["cutouts"]`` in mm (default ``0.20``).
    min_trace_width_mm:
        Minimum allowed track/arc centerline width in mm (default ``0.125``;
        flags sub-5mil traces such as ``0.120 mm`` while passing ``0.127 mm``).
        Pass ``0.0`` to disable trace-width gating.
    min_via_drill:
        Minimum allowed through-via finished drill diameter in mm (default ``0.15``).
        Pass ``0.0`` to disable via-drill gating.
    min_annular_ring:
        Minimum allowed through-via annular ring ``(dia - drill) / 2`` in mm
        (default ``0.075``). Pass ``0.0`` to disable annular-ring gating.
    max_drill_aspect_ratio:
        Maximum allowed through-via drill aspect ratio ``board_thickness_mm / drill``
        (default ``8.0``). Skipped gracefully when board stackup thickness is unavailable
        or ``<= 0``. Pass ``0.0`` to disable aspect-ratio gating.
    skip_castellated:
        When ``True``, skips ``PAD_EDGE_CLEARANCE`` against the outer board outline
        for pads intentionally straddling or outside ``board["outline"]``.
    include_power_loops:
        When ``True``, also reports single-layer trace loops on power/ground nets.
    strict_keepout:
        When ``True``, ``PROHIBIT`` keepouts listing ``"COPPER"`` check all copper
        primitives (``tracks``, ``arcs``, ``vias``, ``regions``) rather than the
        default EasyEDA pour-only (``regions``) semantics.
    skip_nets:
        Optional set of net names to skip across net-based checks.
    power_nets:
        Optional extra net names treated as power/ground for loop filtering.
    """
    if placements is None and isinstance(route, dict) and isinstance(route.get("placements"), dict):
        placements = route["placements"]

    board_eff, rt_eff = apply_drop_ad(board, unwrap_route(route) if route else None)
    skip = set(skip_nets or set())
    pwr = set(power_nets or set())
    layers = board_layers(board_eff)

    pads = effective_pad_geoms(board_eff, placements=placements)
    tracks, vias, arcs, _regions = iter_merged_primitives(board_eff, rt_eff)

    # Map raw pad metadata (e.g. mask_exp, dnp) by unique (ref, pad_index) so
    # duplicate pin names in free/synthetic pad groups never collide.
    raw_pad_meta: dict[tuple[str, int], dict[str, Any]] = {}
    for ref, comp in board_eff.get("comps", {}).items():
        for idx, rp in enumerate(comp.get("pads", [])):
            raw_pad_meta[(str(ref), idx)] = rp
    pad_meta_by_obj: dict[int, dict[str, Any]] = {}
    ref_pad_cursor: dict[str, int] = collections.defaultdict(int)
    for p in pads:
        p_ref = str(p.get("ref") or "")
        p_idx = ref_pad_cursor[p_ref]
        ref_pad_cursor[p_ref] = p_idx + 1
        pad_meta_by_obj[id(p)] = raw_pad_meta.get((p_ref, p_idx), {})

    violations: list[dict[str, Any]] = []

    # 1. DRILL_TO_DRILL check across vias, TH pads (capsule for slotted), and optional board["holes"]
    def _build_drill_entry(
        *,
        did: str,
        kind: str,
        net: str,
        x: float,
        y: float,
        hole_mm: float,
        ref: str = "",
        hole_shape: str = "",
        slot_length: float = 0.0,
        slot_width: float = 0.0,
        slot_rot: float = 0.0,
    ) -> dict[str, Any]:
        is_slot = hole_shape == "slot" and slot_length > slot_width > 1e-6 and (slot_length - slot_width) > 1e-3
        if is_slot:
            half_seg = (slot_length - slot_width) * 0.5
            rad = math.radians(slot_rot)
            dx, dy = half_seg * math.cos(rad), half_seg * math.sin(rad)
            geom = LineString([(x - dx, y - dy), (x + dx, y + dy)]).buffer(
                slot_width * 0.5, quad_segs=16
            )
            eff_r = slot_length * 0.5
        else:
            eff_r = hole_mm * 0.5
            geom = Point(x, y).buffer(eff_r, quad_segs=16)
        entry: dict[str, Any] = {
            "id": did,
            "kind": kind,
            "net": net,
            "x": x,
            "y": y,
            "r": eff_r,
            "hole_mm": hole_mm,
            "is_slot": is_slot,
            "geom": geom,
        }
        if ref:
            entry["ref"] = ref
        if is_slot:
            entry["hole_shape"] = "slot"
            entry["slot_length"] = slot_length
            entry["slot_width"] = slot_width
            entry["slot_rot"] = slot_rot
        return entry

    drills: list[dict[str, Any]] = []
    for v in vias:
        net = str(v.get("net") or "")
        if net in skip:
            continue
        hole_d = float(v.get("h", 0.0))
        if hole_d > 1e-6:
            drills.append(
                _build_drill_entry(
                    did=f"via:{v['id']}",
                    kind="via",
                    net=net,
                    x=float(v["x"]),
                    y=float(v["y"]),
                    hole_mm=hole_d,
                )
            )
    for p in pads:
        if p["net"] in skip:
            continue
        if p["th"] and float(p["hole"]) > 1e-6:
            hole_d = float(p["hole"])
            drills.append(
                _build_drill_entry(
                    did=f"pad:{p['id']}",
                    kind="th_pad",
                    ref=p["ref"],
                    net=p["net"],
                    x=float(p["c"][0]),
                    y=float(p["c"][1]),
                    hole_mm=hole_d,
                    hole_shape=str(p.get("hole_shape") or ""),
                    slot_length=float(p.get("slot_length", 0.0) or 0.0),
                    slot_width=float(p.get("slot_width", 0.0) or 0.0),
                    slot_rot=float(p.get("slot_rot", p.get("arot", 0.0)) or 0.0),
                )
            )
    for idx, mh in enumerate(board_eff.get("holes", [])):
        if isinstance(mh, dict):
            hd = float(mh.get("h", mh.get("hole", mh.get("d", 0.0))))
            if hd > 1e-6:
                drills.append(
                    _build_drill_entry(
                        did=str(mh.get("id", f"hole:{idx}")),
                        kind="mech_hole",
                        net=str(mh.get("net") or ""),
                        x=float(mh["x"]),
                        y=float(mh["y"]),
                        hole_mm=hd,
                        hole_shape=str(mh.get("hole_shape") or ""),
                        slot_length=float(mh.get("slot_length", 0.0) or 0.0),
                        slot_width=float(mh.get("slot_width", 0.0) or 0.0),
                        slot_rot=float(mh.get("slot_rot", 0.0) or 0.0),
                    )
                )

    if len(drills) >= 2 and min_hole_gap_mm > 0.0:
        query_geoms = [
            d["geom"].buffer(min_hole_gap_mm * 0.5 + 0.01, quad_segs=8)
            for d in drills
        ]
        dtree = STRtree(query_geoms)
        for i, da in enumerate(drills):
            for j in [int(k) for k in dtree.query(query_geoms[i])]:
                if j <= i:
                    continue
                db = drills[j]
                cdist = math.hypot(da["x"] - db["x"], da["y"] - db["y"])
                if da["is_slot"] or db["is_slot"]:
                    edge_gap = float(da["geom"].distance(db["geom"]))
                else:
                    edge_gap = cdist - da["r"] - db["r"]
                if edge_gap < min_hole_gap_mm - 1e-6:
                    same_comp = (
                        da["kind"] == "th_pad"
                        and db["kind"] == "th_pad"
                        and bool(da.get("ref"))
                        and da.get("ref") == db.get("ref")
                    )
                    item = {
                        "type": "DRILL_TO_DRILL",
                        "severity": "warning" if same_comp else "error",
                        "a": da["id"],
                        "b": db["id"],
                        "net_a": da["net"],
                        "net_b": db["net"],
                        "center_dist_mm": round(cdist, 4),
                        "edge_gap_mm": round(edge_gap, 4),
                        "required_mm": round(min_hole_gap_mm, 4),
                        "x": round((da["x"] + db["x"]) * 0.5, 4),
                        "y": round((da["y"] + db["y"]) * 0.5, 4),
                    }
                    if da["is_slot"]:
                        item["hole_shape_a"] = "slot"
                    if db["is_slot"]:
                        item["hole_shape_b"] = "slot"
                    if same_comp:
                        item["same_component"] = True
                    violations.append(item)

    # 1b. Independent through-via drill, annular-ring, and aspect-ratio DFM gates
    board_thickness_mm = _board_thickness_mm(board_eff)
    min_via_drill_measured: float | None = None
    min_annular_ring_measured: float | None = None
    max_drill_aspect_ratio_measured: float | None = None
    checked_through_vias = 0
    for v in vias:
        net = str(v.get("net") or "")
        if net in skip:
            continue
        l1 = str(v.get("l1") or (layers[0] if layers else "TOP"))
        l2 = str(v.get("l2") or (layers[-1] if layers else "BOT"))
        if len(layers) >= 2 and l1 in layers and l2 in layers:
            i1, i2 = layers.index(l1), layers.index(l2)
            is_through = min(i1, i2) == 0 and max(i1, i2) == len(layers) - 1
        else:
            is_through = True
        if not is_through:
            continue
        dia = float(v.get("d", v.get("size", v.get("dia", 0.0))))
        drill = float(v.get("h", v.get("drill", 0.0)))
        if drill <= 1e-6:
            continue
        checked_through_vias += 1
        annular_ring = (dia - drill) / 2.0
        if min_via_drill_measured is None or drill < min_via_drill_measured:
            min_via_drill_measured = drill
        if dia > 1e-6 and (min_annular_ring_measured is None or annular_ring < min_annular_ring_measured):
            min_annular_ring_measured = annular_ring
        if board_thickness_mm is not None and board_thickness_mm > 1e-6:
            aspect_ratio = board_thickness_mm / drill
            if max_drill_aspect_ratio_measured is None or aspect_ratio > max_drill_aspect_ratio_measured:
                max_drill_aspect_ratio_measured = aspect_ratio
            if max_drill_aspect_ratio > 0.0 and aspect_ratio > max_drill_aspect_ratio + 1e-6:
                violations.append(
                    {
                        "type": "DRILL_ASPECT_RATIO",
                        "severity": "error",
                        "id": f"via:{v['id']}",
                        "net": net,
                        "dia_mm": round(dia, 4),
                        "drill_mm": round(drill, 4),
                        "board_thickness_mm": round(board_thickness_mm, 4),
                        "aspect_ratio": round(aspect_ratio, 3),
                        "max_aspect_ratio": round(max_drill_aspect_ratio, 3),
                        "x": round(float(v["x"]), 4),
                        "y": round(float(v["y"]), 4),
                    }
                )
        if min_via_drill > 0.0 and drill < min_via_drill - 1e-6:
            violations.append(
                {
                    "type": "MIN_VIA_DRILL",
                    "severity": "error",
                    "id": f"via:{v['id']}",
                    "net": net,
                    "dia_mm": round(dia, 4),
                    "drill_mm": round(drill, 4),
                    "annular_ring_mm": round(annular_ring, 4),
                    "required_mm": round(min_via_drill, 4),
                    "x": round(float(v["x"]), 4),
                    "y": round(float(v["y"]), 4),
                }
            )
        if min_annular_ring > 0.0 and dia > 1e-6 and annular_ring < min_annular_ring - 1e-6:
            violations.append(
                {
                    "type": "MIN_ANNULAR_RING",
                    "severity": "error",
                    "id": f"via:{v['id']}",
                    "net": net,
                    "dia_mm": round(dia, 4),
                    "drill_mm": round(drill, 4),
                    "annular_ring_mm": round(annular_ring, 4),
                    "required_mm": round(min_annular_ring, 4),
                    "x": round(float(v["x"]), 4),
                    "y": round(float(v["y"]), 4),
                }
            )

    # 2. Cross-net outer-layer pad solder-mask bridge (MASK_OVERLAP / MASK_SLIVER)
    for side_layer in ("TOP", "BOT"):
        side_pads: list[tuple[dict[str, Any], float]] = []
        for p in pads:
            net = p["net"]
            if not net or net in skip or side_layer not in p["layers"]:
                continue
            rp = pad_meta_by_obj.get(id(p), {})
            exp = float(rp["mask_exp"]) if "mask_exp" in rp else float(default_mask_exp_mm)
            # Skip explicitly fully-tented pads whose mask opening collapses to zero
            if min(float(p["w"]), float(p["h"])) + 2.0 * exp <= 1e-4:
                continue
            side_pads.append((p, exp))

        if len(side_pads) >= 2:
            search_polys = [
                p["g"].buffer(max(exp, 0.0) + max(min_mask_web_mm, 0.0) * 0.5 + 0.01, quad_segs=6)
                for p, exp in side_pads
            ]
            ptree = STRtree(search_polys)
            for i, (pa, exp_a) in enumerate(side_pads):
                for j in [int(k) for k in ptree.query(search_polys[i])]:
                    if j <= i:
                        continue
                    pb, exp_b = side_pads[j]
                    if pa["net"] == pb["net"]:
                        continue
                    cu_gap = float(pa["g"].distance(pb["g"]))
                    mask_web = cu_gap - (exp_a + exp_b)
                    if mask_web <= 1e-6:
                        violations.append(
                            {
                                "type": "MASK_OVERLAP",
                                "severity": "error",
                                "layer": side_layer,
                                "pad_a": pa["id"],
                                "pad_b": pb["id"],
                                "net_a": pa["net"],
                                "net_b": pb["net"],
                                "copper_gap_mm": round(cu_gap, 4),
                                "mask_web_mm": round(mask_web, 4),
                                "required_mm": round(min_mask_web_mm, 4),
                                "x": round((pa["c"][0] + pb["c"][0]) * 0.5, 4),
                                "y": round((pa["c"][1] + pb["c"][1]) * 0.5, 4),
                            }
                        )
                    elif min_mask_web_mm > 0.0 and mask_web < min_mask_web_mm - 1e-6:
                        violations.append(
                            {
                                "type": "MASK_SLIVER",
                                "severity": "warning",
                                "layer": side_layer,
                                "pad_a": pa["id"],
                                "pad_b": pb["id"],
                                "net_a": pa["net"],
                                "net_b": pb["net"],
                                "copper_gap_mm": round(cu_gap, 4),
                                "mask_web_mm": round(mask_web, 4),
                                "required_mm": round(min_mask_web_mm, 4),
                                "x": round((pa["c"][0] + pb["c"][0]) * 0.5, 4),
                                "y": round((pa["c"][1] + pb["c"][1]) * 0.5, 4),
                            }
                        )

    # 3. Fixed-pad copper clearance to outer board outline & internal cutouts / NPTH locating holes
    # Defensively filter any cutout that geometrically duplicates the outer board outline.
    outline_poly = _poly_from_spec(board_eff.get("outline")) if board_eff.get("outline") else None
    cutout_polys: list[tuple[int, Polygon]] = []
    for idx, spec in enumerate(board_eff.get("cutouts", [])):
        cp = _poly_from_spec(spec)
        if cp is None:
            continue
        if outline_poly is not None:
            is_dup, iou, sym_diff = outline_overlap_metrics(outline_poly, cp)
            if is_dup:
                violations.append(
                    {
                        "type": "DUPLICATE_OUTLINE_CUTOUT",
                        "severity": "warning",
                        "target": f"cutout[{idx}]",
                        "iou": round(iou, 6),
                        "sym_diff_mm2": round(sym_diff, 6),
                        "x": round(float(cp.centroid.x), 4),
                        "y": round(float(cp.centroid.y), 4),
                    }
                )
                continue
        cutout_polys.append((idx, cp))

    if min_pad_edge_mm > 0.0 and (outline_poly is not None or cutout_polys):
        outline_bnd = outline_poly.boundary if outline_poly is not None else None
        for p in pads:
            if p["net"] in skip:
                continue
            pg = p["g"]
            if outline_poly is not None and outline_bnd is not None:
                straddles = pg.intersects(outline_bnd) or not outline_poly.contains(Point(p["c"]))
                if not (skip_castellated and straddles):
                    dist_out = 0.0 if straddles else float(pg.distance(outline_bnd))
                    if dist_out < min_pad_edge_mm - 1e-6:
                        violations.append(
                            {
                                "type": "PAD_EDGE_CLEARANCE",
                                "severity": "error" if dist_out <= 1e-6 else "warning",
                                "target": "outline",
                                "pad": p["id"],
                                "net": p["net"],
                                "clearance_mm": round(dist_out, 4),
                                "required_mm": round(min_pad_edge_mm, 4),
                                "x": round(float(p["c"][0]), 4),
                                "y": round(float(p["c"][1]), 4),
                            }
                        )
            for c_idx, cp in cutout_polys:
                dist_cut = 0.0 if pg.intersects(cp) else float(pg.distance(cp))
                if dist_cut < min_pad_edge_mm - 1e-6:
                    violations.append(
                        {
                            "type": "PAD_EDGE_CLEARANCE",
                            "severity": "error" if dist_cut <= 1e-6 else "warning",
                            "target": f"cutout[{c_idx}]",
                            "pad": p["id"],
                            "net": p["net"],
                            "clearance_mm": round(dist_cut, 4),
                            "required_mm": round(min_pad_edge_mm, 4),
                            "x": round(float(p["c"][0]), 4),
                            "y": round(float(p["c"][1]), 4),
                        }
                    )

    # 3a. Copper protrusion checks for tracks, arcs, and vias against non-rectangular board outline
    outline_checked = outline_poly is not None
    if outline_poly is not None:
        outline_prep = prep(outline_poly)
        ox0, oy0, ox1, oy1 = outline_poly.bounds

        def _check_outline_protrusion(
            prim_kind: str,
            prim_id: str,
            net: str,
            layer_label: str,
            geom: Any,
        ) -> None:
            gb = geom.bounds
            if (
                gb[0] >= ox0
                and gb[1] >= oy0
                and gb[2] <= ox1
                and gb[3] <= oy1
                and outline_prep.covers(geom)
            ):
                return
            outside = geom.difference(outline_poly)
            if not outside.is_empty and float(outside.area) > 1e-6:
                oc = outside.centroid
                violations.append(
                    {
                        "type": "OUTLINE_PROTRUSION",
                        "severity": "error",
                        "kind": prim_kind,
                        "id": prim_id,
                        "net": net,
                        "layer": layer_label,
                        "protruding_area_mm2": round(float(outside.area), 6),
                        "x": round(float(oc.x), 4),
                        "y": round(float(oc.y), 4),
                    }
                )

        for tr in tracks:
            net = str(tr.get("net") or "")
            if net in skip:
                continue
            tg = _track_copper_geom(tr)
            if tg is not None and not tg.is_empty:
                _check_outline_protrusion(
                    "track", str(tr.get("id") or ""), net, str(tr.get("layer") or ""), tg
                )
        for ar in arcs:
            net = str(ar.get("net") or "")
            if net in skip:
                continue
            apts = arc_polyline(
                float(ar["cx"]), float(ar["cy"]), float(ar["r"]), float(ar["sa"]), float(ar["ea"])
            )
            if len(apts) >= 2:
                ag = LineString(apts).buffer(max(float(ar.get("w", 0.0)), 0.0) * 0.5, quad_segs=8)
                if not ag.is_empty:
                    _check_outline_protrusion(
                        "arc", str(ar.get("id") or ""), net, str(ar.get("layer") or ""), ag
                    )
        for v in vias:
            net = str(v.get("net") or "")
            if net in skip:
                continue
            vg = Point(float(v["x"]), float(v["y"])).buffer(
                max(float(v.get("d", 0.30)), 1e-4) * 0.5, quad_segs=12
            )
            span_label = f"{v.get('l1', 'TOP')}-{v.get('l2', 'BOT')}"
            _check_outline_protrusion("via", str(v.get("id") or ""), net, span_label, vg)

    # 3b. Minimum trace width check across all tracks and arcs
    min_w_measured: float | None = None
    sub_5mil_count = 0
    for tr in tracks:
        net = str(tr.get("net") or "")
        if net in skip:
            continue
        w_val = float(tr.get("w", 0.0))
        if w_val <= 1e-9:
            continue
        if min_w_measured is None or w_val < min_w_measured:
            min_w_measured = w_val
        if w_val < 0.127 - 1e-6:
            sub_5mil_count += 1
        if min_trace_width_mm > 0.0 and w_val < min_trace_width_mm - 1e-6:
            pts = tr.get("pts", [])
            mx, my = (
                ((pts[0][0] + pts[-1][0]) * 0.5, (pts[0][1] + pts[-1][1]) * 0.5)
                if pts
                else (0.0, 0.0)
            )
            violations.append(
                {
                    "type": "MIN_TRACE_WIDTH",
                    "severity": "error",
                    "kind": "track",
                    "id": str(tr.get("id") or ""),
                    "net": net,
                    "layer": str(tr.get("layer") or ""),
                    "measured_mm": round(w_val, 4),
                    "required_mm": round(min_trace_width_mm, 4),
                    "x": round(float(mx), 4),
                    "y": round(float(my), 4),
                }
            )
    for ar in arcs:
        net = str(ar.get("net") or "")
        if net in skip:
            continue
        w_val = float(ar.get("w", 0.0))
        if w_val <= 1e-9:
            continue
        if min_w_measured is None or w_val < min_w_measured:
            min_w_measured = w_val
        if w_val < 0.127 - 1e-6:
            sub_5mil_count += 1
        if min_trace_width_mm > 0.0 and w_val < min_trace_width_mm - 1e-6:
            mid_ang = math.radians((float(ar["sa"]) + float(ar["ea"])) * 0.5)
            ax = float(ar["cx"]) + float(ar["r"]) * math.cos(mid_ang)
            ay = float(ar["cy"]) + float(ar["r"]) * math.sin(mid_ang)
            violations.append(
                {
                    "type": "MIN_TRACE_WIDTH",
                    "severity": "error",
                    "kind": "arc",
                    "id": str(ar.get("id") or ""),
                    "net": net,
                    "layer": str(ar.get("layer") or ""),
                    "measured_mm": round(w_val, 4),
                    "required_mm": round(min_trace_width_mm, 4),
                    "x": round(ax, 4),
                    "y": round(ay, 4),
                }
            )

    # 3c. Optional PROHIBIT keepout intrusion checks when board["keepouts"] is populated
    raw_keepouts = board_eff.get("keepouts") or []
    if raw_keepouts:
        layer_idx = {name: i for i, name in enumerate(layers)}
        track_geoms_ko: list[tuple[dict[str, Any], Any]] = []
        arc_geoms_ko: list[tuple[dict[str, Any], Any]] = []
        via_geoms_ko: list[tuple[dict[str, Any], set[str], Any]] = []
        reg_geoms_ko: list[tuple[dict[str, Any], Any]] = []
        for tr in tracks:
            net = str(tr.get("net") or "")
            if net in skip:
                continue
            pts = tr.get("pts", [])
            if len(pts) >= 2:
                track_geoms_ko.append(
                    (tr, LineString([(float(p[0]), float(p[1])) for p in pts]).buffer(max(float(tr.get("w", 0.0)), 0.0) * 0.5, quad_segs=8))
                )
        for ar in arcs:
            net = str(ar.get("net") or "")
            if net in skip:
                continue
            apts = arc_polyline(float(ar["cx"]), float(ar["cy"]), float(ar["r"]), float(ar["sa"]), float(ar["ea"]))
            if len(apts) >= 2:
                arc_geoms_ko.append(
                    (ar, LineString(apts).buffer(max(float(ar.get("w", 0.0)), 0.0) * 0.5, quad_segs=8))
                )
        for v in vias:
            net = str(v.get("net") or "")
            if net in skip:
                continue
            l1 = str(v.get("l1", "TOP"))
            l2 = str(v.get("l2", "BOT"))
            if l1 in layer_idx and l2 in layer_idx:
                lo, hi = sorted((layer_idx[l1], layer_idx[l2]))
                vspan = set(layers[lo : hi + 1])
            else:
                vspan = set(layers)
            via_geoms_ko.append(
                (v, vspan, Point(float(v["x"]), float(v["y"])).buffer(max(float(v.get("d", 0.30)), 0.0) * 0.5, quad_segs=12))
            )
        for reg in _regions:
            net = str(reg.get("net") or "")
            if net in skip:
                continue
            rpoly = region_polygon(reg)
            if not rpoly.is_empty:
                reg_geoms_ko.append((reg, rpoly))

        for ko_idx, ko in enumerate(raw_keepouts):
            if not isinstance(ko, dict):
                continue
            ko_poly = _poly_from_spec(ko.get("poly") or ko.get("pts"))
            if ko_poly is None:
                continue
            ko_id = str(ko.get("id") or f"ko_{ko_idx}")
            ko_layer = str(ko.get("layer") or "MULTI").upper()
            target_layers = set(layers) if ko_layer in ("MULTI", "ALL", "*") else {ko_layer}
            p_types = {str(x).upper() for x in (ko.get("prohibit_types") or []) if str(x).strip()}
            if p_types:
                copper_promoted_strict = bool(
                    strict_keepout
                    and ("COPPER" in p_types)
                    and not (p_types & {"TRACK", "TRACE"})
                )
                if strict_keepout and ("COPPER" in p_types):
                    forbid_track = True
                    forbid_via = True
                    forbid_pour = True
                else:
                    forbid_track = bool(p_types & {"TRACK", "TRACE"})
                    forbid_via = bool(p_types & {"VIA", "TRACK", "TRACE"})
                    forbid_pour = bool(p_types & {"FILL", "COPPER", "PLANE"})
            else:
                copper_promoted_strict = False
                forbid_track = True
                forbid_via = True
                forbid_pour = True
            ko_bounds = ko_poly.bounds

            in_ko_pads_by_ln: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
            if copper_promoted_strict and forbid_track:
                for pd in pads:
                    p_net = str(pd.get("net") or "")
                    if not p_net or p_net in skip:
                        continue
                    pb = pd["g"].bounds
                    if pb[2] < ko_bounds[0] or ko_bounds[2] < pb[0] or pb[3] < ko_bounds[1] or ko_bounds[3] < pb[1]:
                        continue
                    if not ko_poly.intersects(pd["g"]):
                        continue
                    for p_lay in pd.get("layers") or ():
                        if p_lay in target_layers:
                            in_ko_pads_by_ln[(p_lay, p_net)].append(pd)

            def _hit_area(geom: Any) -> float:
                gb = geom.bounds
                if gb[2] < ko_bounds[0] or ko_bounds[2] < gb[0] or gb[3] < ko_bounds[1] or ko_bounds[3] < gb[1]:
                    return 0.0
                if not ko_poly.intersects(geom):
                    return 0.0
                return float(ko_poly.intersection(geom).area)

            def _starter_pad_exit_match(
                ls_prim: LineString,
                ep_pair: tuple[Any, Any],
                cand_pads: list[dict[str, Any]],
                in_len_val: float,
                base_budget_mm: float = 2.0,
            ) -> tuple[list[str], float, float | None]:
                """Check whether copper touching an in-keepout starter pad fits its exit budget.

                Retains the 2.0 mm floor for short pad-local exits and bridges.
                When ``in_len_val`` exceeds ``base_budget_mm``, allows a geometry-aware
                minimal exit up to ``max(base_budget_mm, 2.0 * d_pad_to_boundary)`` only
                when the starter pad center lies strictly inside the keepout, the opposite
                endpoint lies outside the keepout, and the primitive does not re-enter.
                """
                ep_pts = [Point(float(ep_pair[0][0]), float(ep_pair[0][1])), Point(float(ep_pair[1][0]), float(ep_pair[1][1]))]
                if in_len_val <= base_budget_mm + 1e-6:
                    matched_short: list[str] = []
                    for ep in ep_pts:
                        for pd in cand_pads:
                            if pd["g"].buffer(0.05).contains(ep):
                                label = f"{pd.get('ref', '')}.{pd.get('pin', '')}"
                                if label not in matched_short:
                                    matched_short.append(label)
                    return matched_short, base_budget_mm, None

                inter_geom = ko_poly.intersection(ls_prim)
                if getattr(inter_geom, "geom_type", "") == "LineString":
                    linear_parts = 1 if float(inter_geom.length) > 1e-3 else 0
                elif hasattr(inter_geom, "geoms"):
                    linear_parts = sum(1 for g in inter_geom.geoms if float(g.length) > 1e-3)
                else:
                    linear_parts = 0
                if linear_parts > 1:
                    return [], base_budget_mm, None

                matched_deep: list[str] = []
                best_d: float | None = None
                for idx_ep, ep in enumerate(ep_pts):
                    other_ep = ep_pts[1 - idx_ep]
                    if ko_poly.contains(other_ep):
                        continue
                    for pd in cand_pads:
                        if not pd["g"].buffer(0.05).contains(ep):
                            continue
                        pc = Point(float(pd["c"][0]), float(pd["c"][1]))
                        if not ko_poly.contains(pc):
                            continue
                        d_bnd = float(ko_poly.boundary.distance(pc))
                        budget_mm = max(base_budget_mm, d_bnd * 2.0)
                        if in_len_val <= budget_mm + 1e-6:
                            label = f"{pd.get('ref', '')}.{pd.get('pin', '')}"
                            if label not in matched_deep:
                                matched_deep.append(label)
                            if best_d is None or d_bnd > best_d:
                                best_d = d_bnd
                if matched_deep and best_d is not None:
                    return matched_deep, max(base_budget_mm, best_d * 2.0), best_d
                return [], base_budget_mm, None

            if forbid_track:
                chain_budget_mm = 2.5
                ko_items_by_ln: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
                direct_exit_pts: dict[tuple[str, str], list[tuple[float, float]]] = collections.defaultdict(list)
                track_entries: list[dict[str, Any]] = []
                arc_entries: list[dict[str, Any]] = []

                def _linear_parts(ls_prim: LineString) -> int:
                    inter_geom = ko_poly.intersection(ls_prim)
                    if getattr(inter_geom, "geom_type", "") == "LineString":
                        return 1 if float(inter_geom.length) > 1e-3 else 0
                    if hasattr(inter_geom, "geoms"):
                        return sum(1 for g in inter_geom.geoms if float(g.length) > 1e-3)
                    return 0

                for tr, tg in track_geoms_ko:
                    tlay = str(tr.get("layer") or "")
                    if tlay not in target_layers:
                        continue
                    area = _hit_area(tg)
                    if area <= 1e-4:
                        continue
                    tnet = str(tr.get("net") or "")
                    ip = ko_poly.intersection(tg).representative_point()
                    pts_t = tr.get("pts") or []
                    entry: dict[str, Any] = {
                        "kind": "track",
                        "id": str(tr.get("id") or ""),
                        "layer": tlay,
                        "net": tnet,
                        "area": area,
                        "ip": ip,
                        "ls": None,
                        "eps": None,
                        "ep_in": None,
                        "prim_len": 0.0,
                        "in_len": 0.0,
                        "linear_parts": None,
                        "matched_pads": [],
                        "exit_budget": 2.0,
                        "pad_bnd_mm": None,
                        "chain_used_mm": None,
                        "chain_hop": 0,
                        "is_bridge_arc": False,
                    }
                    if copper_promoted_strict and len(pts_t) >= 2:
                        ep0 = (float(pts_t[0][0]), float(pts_t[0][1]))
                        ep1 = (float(pts_t[-1][0]), float(pts_t[-1][1]))
                        ls_t = LineString([(float(p[0]), float(p[1])) for p in pts_t])
                        in_len = float(ko_poly.intersection(ls_t).length)
                        entry["ls"] = ls_t
                        entry["eps"] = (ep0, ep1)
                        entry["ep_in"] = (bool(ko_poly.contains(Point(ep0))), bool(ko_poly.contains(Point(ep1))))
                        entry["prim_len"] = float(ls_t.length)
                        entry["in_len"] = in_len
                        cand_pads = in_ko_pads_by_ln.get((tlay, tnet), ())
                        if cand_pads:
                            m_pads, e_budget, p_bnd = _starter_pad_exit_match(ls_t, (ep0, ep1), cand_pads, in_len)
                            if m_pads:
                                entry["matched_pads"] = m_pads
                                entry["exit_budget"] = e_budget
                                entry["pad_bnd_mm"] = p_bnd
                                entry["chain_used_mm"] = in_len
                                entry["chain_hop"] = 1
                                direct_exit_pts[(tlay, tnet)].append(ep0)
                                direct_exit_pts[(tlay, tnet)].append(ep1)
                            ko_items_by_ln[(tlay, tnet)].append(entry)
                    track_entries.append(entry)

                for ar, ag in arc_geoms_ko:
                    alay = str(ar.get("layer") or "")
                    if alay not in target_layers:
                        continue
                    area = _hit_area(ag)
                    if area <= 1e-4:
                        continue
                    anet = str(ar.get("net") or "")
                    ip = ko_poly.intersection(ag).representative_point()
                    entry = {
                        "kind": "arc",
                        "id": str(ar.get("id") or ""),
                        "layer": alay,
                        "net": anet,
                        "area": area,
                        "ip": ip,
                        "ls": None,
                        "eps": None,
                        "ep_in": None,
                        "prim_len": 0.0,
                        "in_len": 0.0,
                        "linear_parts": None,
                        "matched_pads": [],
                        "exit_budget": 2.0,
                        "pad_bnd_mm": None,
                        "chain_used_mm": None,
                        "chain_hop": 0,
                        "is_bridge_arc": False,
                    }
                    if copper_promoted_strict:
                        apts = arc_polyline(
                            float(ar["cx"]),
                            float(ar["cy"]),
                            float(ar["r"]),
                            float(ar["sa"]),
                            float(ar["ea"]),
                        )
                        if len(apts) >= 2:
                            ep0 = (float(apts[0][0]), float(apts[0][1]))
                            ep1 = (float(apts[-1][0]), float(apts[-1][1]))
                            ls_a = LineString(apts)
                            in_len_a = float(ko_poly.intersection(ls_a).length)
                            entry["ls"] = ls_a
                            entry["eps"] = (ep0, ep1)
                            entry["ep_in"] = (bool(ko_poly.contains(Point(ep0))), bool(ko_poly.contains(Point(ep1))))
                            entry["prim_len"] = float(ls_a.length)
                            entry["in_len"] = in_len_a
                            cand_pads = in_ko_pads_by_ln.get((alay, anet), ())
                            if cand_pads:
                                m_pads_a, e_budget_a, p_bnd_a = _starter_pad_exit_match(
                                    ls_a, (ep0, ep1), cand_pads, in_len_a
                                )
                                if m_pads_a:
                                    entry["matched_pads"] = m_pads_a
                                    entry["exit_budget"] = e_budget_a
                                    entry["pad_bnd_mm"] = p_bnd_a
                                    entry["chain_used_mm"] = in_len_a
                                    entry["chain_hop"] = 1
                                ko_items_by_ln[(alay, anet)].append(entry)
                    arc_entries.append(entry)

                # Bounded multi-hop exit-chain Dijkstra (same net, same layer, cumulative <= 2.5 mm).
                # Propagates only from endpoints strictly inside the keepout to block exit-then-reenter chains.
                if copper_promoted_strict:
                    cell_sz = 0.1
                    for ln_key, items_ln in ko_items_by_ln.items():
                        unmatched = [it for it in items_ln if not it["matched_pads"] and it["eps"] is not None]
                        if not unmatched:
                            continue
                        buckets: dict[tuple[int, int], list[tuple[dict[str, Any], int, tuple[float, float]]]] = (
                            collections.defaultdict(list)
                        )
                        for it in unmatched:
                            for ep_slot, ep_xy in enumerate(it["eps"]):
                                bx = int(math.floor(ep_xy[0] / cell_sz))
                                by = int(math.floor(ep_xy[1] / cell_sz))
                                buckets[(bx, by)].append((it, ep_slot, ep_xy))
                        heap: list[tuple[float, int, tuple[str, ...], float, float]] = []
                        best_cost: dict[int, float] = {}
                        for it in items_ln:
                            if not it["matched_pads"] or it["eps"] is None:
                                continue
                            used0 = float(it["in_len"])
                            if used0 > chain_budget_mm + 1e-6:
                                continue
                            origin_t = tuple(sorted(it["matched_pads"]))
                            for ep_xy, is_in in zip(it["eps"], it["ep_in"]):
                                if is_in:
                                    heapq.heappush(heap, (used0, 1, origin_t, ep_xy[0], ep_xy[1]))
                        while heap:
                            used_mm, hop_cnt, origin_t, qx, qy = heapq.heappop(heap)
                            bx0 = int(math.floor(qx / cell_sz))
                            by0 = int(math.floor(qy / cell_sz))
                            for dx in (-1, 0, 1):
                                for dy in (-1, 0, 1):
                                    for cand, c_slot, c_xy in buckets.get((bx0 + dx, by0 + dy), ()):
                                        if math.hypot(c_xy[0] - qx, c_xy[1] - qy) > 0.05:
                                            continue
                                        new_used = used_mm + float(cand["in_len"])
                                        if new_used > chain_budget_mm + 1e-6:
                                            continue
                                        cid = id(cand)
                                        if cid in best_cost and best_cost[cid] <= new_used + 1e-9:
                                            continue
                                        if cand["linear_parts"] is None:
                                            cand["linear_parts"] = _linear_parts(cand["ls"])
                                        if cand["linear_parts"] > 1:
                                            continue
                                        best_cost[cid] = new_used
                                        cand["matched_pads"] = list(origin_t)
                                        cand["exit_budget"] = chain_budget_mm
                                        cand["chain_used_mm"] = new_used
                                        cand["chain_hop"] = hop_cnt + 1
                                        other_slot = 1 - c_slot
                                        if cand["ep_in"][other_slot]:
                                            ox, oy = cand["eps"][other_slot]
                                            heapq.heappush(heap, (new_used, hop_cnt + 1, origin_t, ox, oy))

                    # Preserve legacy two-ended bridge-arc fallback for deep-pad exit pairs.
                    for entry in arc_entries:
                        if entry["matched_pads"] or entry["eps"] is None:
                            continue
                        if entry["prim_len"] <= 1.0 and entry["in_len"] <= 1.0:
                            adj_pts = direct_exit_pts.get((entry["layer"], entry["net"]), ())
                            if adj_pts and all(
                                any(math.hypot(ep_xy[0] - qx, ep_xy[1] - qy) <= 0.05 for qx, qy in adj_pts)
                                for ep_xy in entry["eps"]
                            ):
                                entry["is_bridge_arc"] = True

                for entry in track_entries:
                    if entry["matched_pads"]:
                        rec_tr: dict[str, Any] = {
                            "type": "STARTER_PAD_KEEPOUT_EXIT",
                            "severity": "info",
                            "kind": "track",
                            "id": entry["id"],
                            "keepout_id": ko_id,
                            "layer": entry["layer"],
                            "net": entry["net"],
                            "starter_pads": sorted(entry["matched_pads"]),
                            "in_keepout_length_mm": round(entry["in_len"], 4),
                            "exit_budget_mm": round(entry["exit_budget"], 4),
                            "overlap_area_mm2": round(entry["area"], 4),
                            "x": round(float(entry["ip"].x), 4),
                            "y": round(float(entry["ip"].y), 4),
                        }
                        if entry["pad_bnd_mm"] is not None:
                            rec_tr["pad_to_boundary_mm"] = round(entry["pad_bnd_mm"], 4)
                        if entry["chain_hop"] >= 2 and entry["chain_used_mm"] is not None:
                            rec_tr["chain_used_mm"] = round(entry["chain_used_mm"], 4)
                            rec_tr["chain_hop"] = entry["chain_hop"]
                            rec_tr["exits_ko"] = bool(entry["ep_in"] and not all(entry["ep_in"]))
                        violations.append(rec_tr)
                    else:
                        violations.append(
                            {
                                "type": "COPPER_IN_KEEPOUT",
                                "severity": "error",
                                "kind": "track",
                                "id": entry["id"],
                                "keepout_id": ko_id,
                                "layer": entry["layer"],
                                "net": entry["net"],
                                "overlap_area_mm2": round(entry["area"], 4),
                                "x": round(float(entry["ip"].x), 4),
                                "y": round(float(entry["ip"].y), 4),
                            }
                        )

                for entry in arc_entries:
                    if entry["matched_pads"] or entry["is_bridge_arc"]:
                        rec_info: dict[str, Any] = {
                            "type": "STARTER_PAD_KEEPOUT_EXIT",
                            "severity": "info",
                            "kind": "arc",
                            "id": entry["id"],
                            "keepout_id": ko_id,
                            "layer": entry["layer"],
                            "net": entry["net"],
                            "in_keepout_length_mm": round(entry["in_len"], 4),
                            "overlap_area_mm2": round(entry["area"], 4),
                            "x": round(float(entry["ip"].x), 4),
                            "y": round(float(entry["ip"].y), 4),
                        }
                        if entry["matched_pads"]:
                            rec_info["starter_pads"] = sorted(entry["matched_pads"])
                            rec_info["exit_budget_mm"] = round(entry["exit_budget"], 4)
                            if entry["pad_bnd_mm"] is not None:
                                rec_info["pad_to_boundary_mm"] = round(entry["pad_bnd_mm"], 4)
                            if entry["chain_hop"] >= 2 and entry["chain_used_mm"] is not None:
                                rec_info["chain_used_mm"] = round(entry["chain_used_mm"], 4)
                                rec_info["chain_hop"] = entry["chain_hop"]
                                rec_info["exits_ko"] = bool(entry["ep_in"] and not all(entry["ep_in"]))
                        else:
                            rec_info["connects_starter_exits"] = True
                        violations.append(rec_info)
                    else:
                        violations.append(
                            {
                                "type": "COPPER_IN_KEEPOUT",
                                "severity": "error",
                                "kind": "arc",
                                "id": entry["id"],
                                "keepout_id": ko_id,
                                "layer": entry["layer"],
                                "net": entry["net"],
                                "overlap_area_mm2": round(entry["area"], 4),
                                "x": round(float(entry["ip"].x), 4),
                                "y": round(float(entry["ip"].y), 4),
                            }
                        )
            if forbid_via:
                for v, vspan, vg in via_geoms_ko:
                    if not (vspan & target_layers):
                        continue
                    area = _hit_area(vg)
                    if area > 1e-4:
                        violations.append(
                            {
                                "type": "VIA_IN_KEEPOUT",
                                "severity": "error",
                                "id": str(v.get("id") or ""),
                                "keepout_id": ko_id,
                                "layer": ko_layer,
                                "net": str(v.get("net") or ""),
                                "overlap_area_mm2": round(area, 4),
                                "x": round(float(v["x"]), 4),
                                "y": round(float(v["y"]), 4),
                            }
                        )
            if forbid_pour:
                for reg, rg in reg_geoms_ko:
                    rlay = str(reg.get("layer") or "")
                    if rlay not in target_layers:
                        continue
                    area = _hit_area(rg)
                    if area > 1e-4:
                        ip = ko_poly.intersection(rg).representative_point()
                        violations.append(
                            {
                                "type": "COPPER_IN_KEEPOUT",
                                "severity": "error",
                                "kind": "region",
                                "id": str(reg.get("id") or ""),
                                "keepout_id": ko_id,
                                "layer": rlay,
                                "net": str(reg.get("net") or ""),
                                "overlap_area_mm2": round(area, 4),
                                "x": round(float(ip.x), 4),
                                "y": round(float(ip.y), 4),
                            }
                        )

    # 4. Single-layer closed signal trace loops (REDUNDANT_TRACE_LOOP)
    by_nl = _extract_elementary_segments(tracks, arcs)
    loop_violations = _detect_trace_loops(
        by_nl,
        pads=pads,
        vias=vias,
        all_layers=layers,
        skip_nets=skip,
        power_nets=pwr,
        include_power_loops=include_power_loops,
    )
    violations.extend(loop_violations)

    counts: dict[str, int] = collections.Counter(v["type"] for v in violations)
    error_count = sum(1 for v in violations if v.get("severity") == "error")
    warning_count = sum(1 for v in violations if v.get("severity") == "warning")
    info_count = sum(1 for v in violations if v.get("severity") == "info")

    keepout_policy = {
        "strict_keepout": bool(strict_keepout),
        "copper_prohibit_scope": "all_primitives" if strict_keepout else "regions_only",
    }

    return {
        "ok": error_count == 0 and warning_count == 0,
        "error_count": error_count,
        "warning_count": warning_count,
        "info_count": info_count,
        "outline_checked": outline_checked,
        "keepout_policy": keepout_policy,
        "checked_drills": len(drills),
        "checked_through_vias": checked_through_vias,
        "checked_pads": len(pads),
        "checked_keepouts": len(raw_keepouts),
        "min_trace_width_mm": round(min_trace_width_mm, 4),
        "min_trace_width_measured_mm": round(min_w_measured, 4) if min_w_measured is not None else None,
        "sub_5mil_count": sub_5mil_count,
        "min_via_drill_mm": round(min_via_drill, 4),
        "min_via_drill_measured_mm": round(min_via_drill_measured, 4) if min_via_drill_measured is not None else None,
        "min_annular_ring_mm": round(min_annular_ring, 4),
        "min_annular_ring_measured_mm": round(min_annular_ring_measured, 4) if min_annular_ring_measured is not None else None,
        "board_thickness_mm": round(board_thickness_mm, 4) if board_thickness_mm is not None else None,
        "max_drill_aspect_ratio": round(max_drill_aspect_ratio, 3),
        "max_drill_aspect_ratio_measured": round(max_drill_aspect_ratio_measured, 3) if max_drill_aspect_ratio_measured is not None else None,
        "counts": dict(sorted(counts.items())),
        "violations": violations,
    }
