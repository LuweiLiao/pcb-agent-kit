"""Polyline corner arcification with concentric bundle grouping and DRC shrinking.

Converts track corners into native circular arcs while maintaining pad/via
straight-exit margins, enforcing concentric radii ``r_k = r_0 + offset_k`` across
parallel bus turns, and iteratively shrinking or dissolving arcs on Shapely
clearance conflicts.
"""

from __future__ import annotations

import collections
import copy
import math
from typing import Any

from shapely.geometry import LineString, Point, Polygon
from shapely.strtree import STRtree

from ._geom import (
    alloc_id,
    board_outline,
    extract_copper_objects,
    extract_pads,
    normalize_route_primitives,
    track_geom,
)

_T_KEEP = 0.08
_D_MERGE = 1.0
_BUNDLE_GAP = 1.5
_MERGE_EPS = 1e-3
_MAX_TANGENT_FRAC = 0.90
_MIN_BRIDGE_MM = 0.085


def _unit(
    a: tuple[float, float], b: tuple[float, float]
) -> tuple[tuple[float, float], float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if length <= 1e-12:
        return (0.0, 0.0), 0.0
    return (dx / length, dy / length), length


def _turn(u: tuple[float, float], w: tuple[float, float]) -> float:
    return math.atan2(u[0] * w[1] - u[1] * w[0], u[0] * w[0] + u[1] * w[1])


def _arc_ccw_deg(a0_rad: float, a1_rad: float) -> tuple[float, float]:
    """Convert signed arc sweep (radians) to CCW ``(sa_deg, ea_deg)`` in [0, 360)."""
    if a1_rad >= a0_rad:
        sa = math.degrees(a0_rad) % 360.0
        ea = math.degrees(a1_rad) % 360.0
    else:
        sa = math.degrees(a1_rad) % 360.0
        ea = math.degrees(a0_rad) % 360.0
    return round(sa, 4), round(ea, 4)


def _arc_pt(cx: float, cy: float, r: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    return (round(cx + r * math.cos(rad), 5), round(cy + r * math.sin(rad), 5))


def arcify_route(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    placements: dict[str, dict[str, Any]] | None = None,
    min_clearance_mm: float = 0.10,
    max_radius_mm: float = 3.0,
    min_radius_mm: float = 0.15,
    pad_margin_mm: float = 0.12,
    via_margin_mm: float = 0.12,
    skip_nets: set[str] | list[str] | tuple[str, ...] | None = None,
    lock_diff_pairs: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Convert polyline corners into native circular arcs with DRC protection.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary (``tracks``, ``vias``, ``arcs``, ``regions``). Not mutated.
    placements:
        Optional component placement overrides.
    min_clearance_mm:
        Minimum copper clearance to opposite-net objects enforced during arc
        conflict resolution.
    max_radius_mm:
        Upper bound on arc radius in mm.
    min_radius_mm:
        Lower bound on arc radius in mm; corners that cannot fit at least
        ``min_radius_mm`` are left sharp (dissolved).
    pad_margin_mm:
        Straight exit distance outside same-net pads where arcs may not begin.
    via_margin_mm:
        Straight exit distance outside same-net via rims where arcs may not begin.
    skip_nets:
        Optional collection of net names left untouched (still checked as DRC obstacles).
    lock_diff_pairs:
        When ``True``, auto-detect differential pairs via
        ``pcbtwin.checks.diff_pair.auto_detect_diff_pairs`` and lock their tracks
        untouched to preserve matched skew and coupling.

    Returns
    -------
    tuple[dict, dict]
        ``(new_route, stats)`` with straight track pieces in ``new_route["tracks"]``
        and native circular arcs in ``new_route["arcs"]``.
    """
    new_route = normalize_route_primitives(route)
    raw_tracks = new_route.get("tracks", []) or []
    existing_arcs = list(new_route.get("arcs", []) or [])

    used_ids: set[str] = set()
    for key in ("tracks", "arcs", "vias", "regions"):
        for item in new_route.get(key, []) or []:
            if "id" in item:
                used_ids.add(str(item["id"]))

    tracks: list[dict[str, Any]] = []
    raw_track_by_id: dict[str, dict[str, Any]] = {}
    for t in raw_tracks:
        t_copy = dict(t)
        if not t_copy.get("id"):
            t_copy["id"] = alloc_id(new_route, "t", used_ids)
        raw_track_by_id[t_copy["id"]] = copy.deepcopy(t_copy)
        tracks.append(t_copy)
    byid = {t["id"]: t for t in tracks}

    frozen_nets: set[str] = {str(n).strip() for n in (skip_nets or ()) if str(n).strip()}
    locked_pairs: list[tuple[str, str]] = []
    if lock_diff_pairs:
        from pcbtwin.checks.diff_pair import auto_detect_diff_pairs

        all_net_names: set[str] = set(str(n) for n in (board.get("nets") or {}) if n)
        active_nets: set[str] = set()
        replace_set = set(new_route.get("replace_nets", []) or [])
        for c in (board.get("comps") or {}).values():
            for p in c.get("pads") or []:
                pn = str(p.get("net") or "")
                if pn:
                    all_net_names.add(pn)
        for t in tracks:
            tn = str(t.get("net") or "")
            if tn:
                all_net_names.add(tn)
                active_nets.add(tn)
        for a in existing_arcs:
            an = str(a.get("net") or "")
            if an:
                all_net_names.add(an)
                active_nets.add(an)
        for v in new_route.get("vias", []) or []:
            vn = str(v.get("net") or "")
            if vn:
                all_net_names.add(vn)
                active_nets.add(vn)
        for bt in board.get("tracks", []) or []:
            bn = str(bt.get("net") or "") if isinstance(bt, dict) else str(bt[1] or "")
            if bn:
                all_net_names.add(bn)
                if bn not in replace_set:
                    active_nets.add(bn)
        for ba in board.get("arcs", []) or []:
            bn = str(ba.get("net") or "") if isinstance(ba, dict) else str(ba[1] or "")
            if bn:
                all_net_names.add(bn)
                if bn not in replace_set:
                    active_nets.add(bn)
        locked_pairs = auto_detect_diff_pairs(
            all_net_names,
            active_nets=active_nets,
            comps=board.get("comps"),
        )
        for np_name, nn_name in locked_pairs:
            frozen_nets.add(np_name)
            frozen_nets.add(nn_name)

    frozen_track_ids: set[str] = {
        t["id"] for t in tracks if str(t.get("net") or "") in frozen_nets
    }
    diff_net_set: set[str] = {n for pair in locked_pairs for n in pair}
    locked_diff_corners = 0
    skipped_net_corners = 0
    for t in tracks:
        tid = t["id"]
        if tid not in frozen_track_ids:
            continue
        p_raw = [(float(p[0]), float(p[1])) for p in t.get("pts", [])]
        n_turn = 0
        for i in range(1, len(p_raw) - 1):
            u, _ = _unit(p_raw[i - 1], p_raw[i])
            w, _ = _unit(p_raw[i], p_raw[i + 1])
            if abs(_turn(u, w)) >= 1e-3:
                n_turn += 1
        if str(t.get("net") or "") in diff_net_set:
            locked_diff_corners += n_turn
        else:
            skipped_net_corners += n_turn

    pads = extract_pads(board, placements)
    pads_by_nl: dict[tuple[str, str], list[Any]] = collections.defaultdict(list)
    for p in pads:
        if p["net"]:
            for lay in p["layers"]:
                pads_by_nl[(p["net"], lay)].append(p["g"])

    vias_by_net: dict[str, list[tuple[float, float, float]]] = collections.defaultdict(list)
    skip_nets = set(new_route.get("replace_nets", []) or [])
    drop_vias = {int(i) for i in ((new_route.get("drop_ad") or {}).get("vias") or [])}
    for vi, v in enumerate(board.get("vias", []) or []):
        if vi in drop_vias:
            continue
        if isinstance(v, dict):
            net = str(v.get("net") or "")
            if net and net not in skip_nets:
                vias_by_net[net].append(
                    (float(v["x"]), float(v["y"]), float(v.get("d", 0.30)) / 2.0)
                )
        else:
            net = str(v[4] or "") if len(v) > 4 else ""
            if net and net not in skip_nets:
                vias_by_net[net].append((float(v[0]), float(v[1]), float(v[2]) / 2.0))
    for v in new_route.get("vias", []) or []:
        net = str(v.get("net") or "")
        if net:
            vias_by_net[net].append(
                (float(v["x"]), float(v["y"]), float(v.get("d", 0.30)) / 2.0)
            )

    def _stitch_contiguous_two_point_tracks(
        in_tracks: list[dict[str, Any]],
        frozen_ids: set[str],
        existing_arc_list: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        """Stitch degree-2 contiguous 2-point segments sharing (net, layer, width).

        Strictly excludes vertices touching any pad, via, existing arc endpoint,
        multi-point track endpoint, or interior T-junction so topology is unchanged.
        """
        stitch_eps = _MERGE_EPS
        cell = stitch_eps

        def _snap_points_by_nl() -> tuple[
            dict[str, list[tuple[float, float]]],
            dict[tuple[str, str], dict[tuple[int, int], list[int]]],
            dict[tuple[str, str], list[tuple[float, float]]],
            dict[tuple[str, str], list[list[int]]],
        ]:
            # Map each (net, layer) endpoint cluster to a canonical vertex index
            v_pts: dict[tuple[str, str], list[tuple[float, float]]] = collections.defaultdict(list)
            v_buckets: dict[tuple[str, str], dict[tuple[int, int], list[int]]] = collections.defaultdict(
                lambda: collections.defaultdict(list)
            )
            return {}, v_buckets, v_pts, collections.defaultdict(list)

        _, v_buckets, v_pts, v_inc = _snap_points_by_nl()

        def _node_id(nl: tuple[str, str], x: float, y: float) -> int:
            bkt = v_buckets[nl]
            pts_list = v_pts[nl]
            bx, by = int(math.floor(x / cell)), int(math.floor(y / cell))
            best = -1
            best_d = stitch_eps
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for idx in bkt.get((bx + dx, by + dy), ()):
                        nx, ny = pts_list[idx]
                        d = math.hypot(x - nx, y - ny)
                        if d <= best_d:
                            best_d = d
                            best = idx
            if best >= 0:
                return best
            idx = len(pts_list)
            pts_list.append((x, y))
            bkt[(bx, by)].append(idx)
            v_inc[nl].append([])
            return idx

        blocked_verts: dict[tuple[str, str], set[int]] = collections.defaultdict(set)
        track_ends: dict[int, tuple[tuple[str, str], int, int]] = {}
        segs_by_nl: dict[tuple[str, str], list[tuple[tuple[float, float], tuple[float, float], int]]] = (
            collections.defaultdict(list)
        )

        # Register all track endpoints (including frozen and multi-point tracks)
        # so vertex degrees reflect the true board topology.
        for ti, t in enumerate(in_tracks):
            pts = t.get("pts") or []
            if len(pts) < 2:
                continue
            nl = (str(t.get("net") or ""), str(t.get("layer") or ""))
            p0 = (float(pts[0][0]), float(pts[0][1]))
            p1 = (float(pts[-1][0]), float(pts[-1][1]))
            n0 = _node_id(nl, p0[0], p0[1])
            n1 = _node_id(nl, p1[0], p1[1])
            v_inc[nl][n0].append(ti)
            v_inc[nl][n1].append(ti)
            track_ends[ti] = (nl, n0, n1)
            is_two_pt = (
                len(pts) == 2
                and not t.get("segs")
                and t["id"] not in frozen_ids
                and math.hypot(p1[0] - p0[0], p1[1] - p0[1]) > stitch_eps
            )
            if not is_two_pt:
                blocked_verts[nl].add(n0)
                blocked_verts[nl].add(n1)
            for k in range(len(pts) - 1):
                pa = (float(pts[k][0]), float(pts[k][1]))
                pb = (float(pts[k + 1][0]), float(pts[k + 1][1]))
                if math.hypot(pb[0] - pa[0], pb[1] - pa[1]) > stitch_eps:
                    segs_by_nl[nl].append((pa, pb, ti))

        # Block vertices touching existing arc endpoints.
        for a in existing_arc_list:
            nl = (str(a.get("net") or ""), str(a.get("layer") or ""))
            if nl not in v_pts:
                continue
            cx = float(a.get("cx", 0.0))
            cy = float(a.get("cy", 0.0))
            r = float(a.get("r", 0.0))
            for deg in (float(a.get("sa", 0.0)), float(a.get("ea", 0.0))):
                ax, ay = _arc_pt(cx, cy, r, deg)
                bkt = v_buckets[nl]
                pts_list = v_pts[nl]
                bx, by = int(math.floor(ax / cell)), int(math.floor(ay / cell))
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for idx in bkt.get((bx + dx, by + dy), ()):
                            nx, ny = pts_list[idx]
                            if math.hypot(ax - nx, ay - ny) <= stitch_eps:
                                blocked_verts[nl].add(idx)

        # Block vertices touching pads, vias, or interior T-junctions.
        for nl, pts_list in v_pts.items():
            net_s, lay_s = nl
            pad_geoms = pads_by_nl.get(nl, [])
            via_list = vias_by_net.get(net_s, [])
            nl_segs = segs_by_nl.get(nl, [])
            seg_tree = STRtree([LineString([a, b]) for a, b, _ in nl_segs]) if nl_segs else None
            for idx, (vx, vy) in enumerate(pts_list):
                inc = v_inc[nl][idx]
                if len(inc) != 2 or inc[0] == inc[1]:
                    blocked_verts[nl].add(idx)
                    continue
                if idx in blocked_verts[nl]:
                    continue
                if any(math.hypot(x - vx, y - vy) < stitch_eps for x, y, _ in via_list):
                    blocked_verts[nl].add(idx)
                    continue
                pv = Point(vx, vy)
                if any(g.buffer(stitch_eps).contains(pv) for g in pad_geoms):
                    blocked_verts[nl].add(idx)
                    continue
                if seg_tree is not None:
                    for sj in seg_tree.query(pv.buffer(stitch_eps)):
                        pa, pb, owner_ti = nl_segs[int(sj)]
                        if owner_ti in inc:
                            continue
                        if LineString([pa, pb]).distance(pv) <= stitch_eps:
                            blocked_verts[nl].add(idx)
                            break

        # Verify stitchable edges share matching width and do not form zero-chord retraces.
        def _can_stitch_at(nl: tuple[str, str], vid: int) -> tuple[int, int] | None:
            if vid in blocked_verts[nl]:
                return None
            inc = v_inc[nl][vid]
            if len(inc) != 2:
                return None
            ti_a, ti_b = inc
            if ti_a == ti_b:
                return None
            ta, tb = in_tracks[ti_a], in_tracks[ti_b]
            if abs(float(ta.get("w", 0.0)) - float(tb.get("w", 0.0))) > 1e-4:
                return None
            _, a0, a1 = track_ends[ti_a]
            _, b0, b1 = track_ends[ti_b]
            other_a = a1 if a0 == vid else a0
            other_b = b1 if b0 == vid else b0
            if other_a == other_b:
                return None
            pa_o = v_pts[nl][other_a]
            pb_o = v_pts[nl][other_b]
            if math.hypot(pa_o[0] - pb_o[0], pa_o[1] - pb_o[1]) <= stitch_eps:
                return None
            return ti_a, ti_b

        stitchable: dict[tuple[str, str], dict[int, tuple[int, int]]] = collections.defaultdict(dict)
        adj_tracks: dict[int, list[tuple[int, int]]] = collections.defaultdict(list)
        for nl, pts_list in v_pts.items():
            for vid in range(len(pts_list)):
                pair = _can_stitch_at(nl, vid)
                if pair is not None:
                    ti_a, ti_b = pair
                    stitchable[nl][vid] = pair
                    adj_tracks[ti_a].append((vid, ti_b))
                    adj_tracks[ti_b].append((vid, ti_a))

        if not adj_tracks:
            return in_tracks, 0

        visited: set[int] = set()
        stitched_tracks: list[dict[str, Any]] = []
        stitched_segs = 0

        def _track_pts_oriented(ti: int, start_vid: int) -> tuple[list[list[float]], int]:
            t = in_tracks[ti]
            nl, n0, n1 = track_ends[ti]
            p0 = [float(t["pts"][0][0]), float(t["pts"][0][1])]
            p1 = [float(t["pts"][-1][0]), float(t["pts"][-1][1])]
            if start_vid == n0:
                return [p0, p1], n1
            return [p1, p0], n0

        for ti in range(len(in_tracks)):
            if ti in visited:
                continue
            if ti not in adj_tracks:
                visited.add(ti)
                stitched_tracks.append(in_tracks[ti])
                continue
            # Walk back to one end of the open chain (or stop cleanly if pure cycle).
            nl, n0, n1 = track_ends[ti]
            cur_ti = ti
            entry_vid = n0
            seen_walk = {ti}
            while entry_vid in stitchable[nl]:
                ta, tb = stitchable[nl][entry_vid]
                nxt = tb if ta == cur_ti else ta
                if nxt in seen_walk or nxt in visited:
                    break
                seen_walk.add(nxt)
                _, x0, x1 = track_ends[nxt]
                entry_vid = x1 if x0 == entry_vid else x0
                cur_ti = nxt

            # Trace forward from (cur_ti, entry_vid) emitting the merged polyline.
            chain_ids: list[int] = []
            pts_first, cur_vid = _track_pts_oriented(cur_ti, entry_vid)
            merged_poly: list[list[float]] = list(pts_first)
            visited.add(cur_ti)
            chain_ids.append(cur_ti)
            while cur_vid in stitchable[nl]:
                ta, tb = stitchable[nl][cur_vid]
                nxt = tb if ta == cur_ti else ta
                if nxt in visited:
                    break
                seg_pts, nxt_vid = _track_pts_oriented(nxt, cur_vid)
                # Snap shared vertex cleanly to exact original coordinate from previous end
                merged_poly.append(seg_pts[1])
                visited.add(nxt)
                chain_ids.append(nxt)
                cur_ti = nxt
                cur_vid = nxt_vid

            if len(chain_ids) == 1:
                stitched_tracks.append(in_tracks[chain_ids[0]])
            else:
                base_t = dict(in_tracks[chain_ids[0]])
                base_t.pop("segs", None)
                base_t["pts"] = merged_poly
                stitched_tracks.append(base_t)
                stitched_segs += len(chain_ids) - 1

        return stitched_tracks, stitched_segs

    tracks, stitched_segments_count = _stitch_contiguous_two_point_tracks(
        tracks, frozen_track_ids, existing_arcs
    )
    if stitched_segments_count > 0:
        byid = {t["id"]: t for t in tracks}
        frozen_track_ids = {
            t["id"] for t in tracks if str(t.get("net") or "") in frozen_nets
        }

    ends: dict[tuple[str, str], list[tuple[float, float]]] = collections.defaultdict(list)
    for t in tracks:
        pts = t.get("pts", [])
        if len(pts) >= 2:
            ends[(str(t["layer"]), str(t["net"]))].extend(
                [(float(pts[0][0]), float(pts[0][1])), (float(pts[-1][0]), float(pts[-1][1]))]
            )

    end_straight = min(pad_margin_mm, via_margin_mm)
    outline = board_outline(board)
    orig_in_outline = {
        t["id"]: (not outline.is_empty and outline.contains(track_geom(t)))
        for t in tracks
    }

    def in_pad(t: dict[str, Any], pt: tuple[float, float], grow: float = 0.0) -> bool:
        p_geom = Point(pt)
        return any(
            g.buffer(grow).contains(p_geom)
            for g in pads_by_nl.get((str(t["net"]), str(t["layer"])), [])
        )

    def at_via(t: dict[str, Any], pt: tuple[float, float]) -> bool:
        return any(
            math.hypot(x - pt[0], y - pt[1]) < 1e-3
            for x, y, _ in vias_by_net.get(str(t["net"]), [])
        )

    def tpts(
        t: dict[str, Any], P: list[tuple[float, float]]
    ) -> list[tuple[int, tuple[float, float]]]:
        pts0 = t["pts"]
        own = {
            (float(pts0[0][0]), float(pts0[0][1])),
            (float(pts0[-1][0]), float(pts0[-1][1])),
        }
        res: list[tuple[int, tuple[float, float]]] = []
        for q in ends.get((str(t["layer"]), str(t["net"])), []):
            if any(math.dist(q, o) < 1e-5 for o in own):
                continue
            pq = Point(q)
            for i, (a, b) in enumerate(zip(P, P[1:])):
                if LineString([a, b]).distance(pq) < 1e-3:
                    res.append((i, q))
        return res

    unmerge: dict[str, set[int]] = collections.defaultdict(set)

    def merged_pts(
        t: dict[str, Any],
    ) -> tuple[list[tuple[float, float]], list[float], list[tuple[str, int]]]:
        P = [(float(p[0]), float(p[1])) for p in t.get("pts", [])]
        n = len(P)
        if n < 2:
            return P, [], []
        tp = tpts(t, P)
        out: list[tuple[float, float]] = [P[0]]
        cap: list[float] = []
        src: list[tuple[str, int]] = []
        i = 1
        while i < n - 1:
            if i + 1 < n - 1 and i not in unmerge[t["id"]]:
                u, _ = _unit(P[i - 1], P[i])
                m, dl = _unit(P[i], P[i + 1])
                w, _ = _unit(P[i + 1], P[i + 2])
                a1, a2 = _turn(u, m), _turn(m, w)
                r_cap = (dl / 2.0) / math.tan(math.radians(22.5)) if dl > 1e-9 else 0.0
                ok = (
                    abs(abs(math.degrees(a1)) - 45.0) < 1.0
                    and abs(abs(math.degrees(a2)) - 45.0) < 1.0
                    and a1 * a2 > 0
                    and dl <= _D_MERGE
                    and r_cap >= min_radius_mm
                )
                ok = (
                    ok
                    and not any(k == i for k, _ in tp)
                    and not in_pad(t, P[i])
                    and not in_pad(t, P[i + 1])
                    and not at_via(t, P[i])
                    and not at_via(t, P[i + 1])
                )
                if ok:
                    denom = u[0] * w[1] - u[1] * w[0]
                    if abs(denom) > 1e-9:
                        q_val = (
                            (P[i + 1][0] - P[i][0]) * w[1]
                            - (P[i + 1][1] - P[i][1]) * w[0]
                        ) / denom
                        V = (P[i][0] + u[0] * q_val, P[i][1] + u[1] * q_val)
                        out.append(V)
                        cap.append(min(max_radius_mm, r_cap))
                        src.append(("M", i))
                        i += 2
                        continue
            out.append(P[i])
            cap.append(max_radius_mm)
            src.append(("C", i))
            i += 1
        out.append(P[-1])
        return out, cap, src

    def protected(
        t: dict[str, Any], P: list[tuple[float, float]], j: int
    ) -> list[tuple[float, float]]:
        a, b = P[j], P[j + 1]
        seg = LineString([a, b])
        length = seg.length
        iv: list[tuple[float, float]] = []
        if length < 1e-9:
            return iv
        for g in pads_by_nl.get((str(t["net"]), str(t["layer"])), []):
            gg = g.buffer(pad_margin_mm)
            if not seg.intersects(gg):
                continue
            inter = seg.intersection(gg)
            pieces = list(getattr(inter, "geoms", [inter]))
            for piece in pieces:
                if piece.is_empty:
                    continue
                cs = (
                    list(piece.coords)
                    if piece.geom_type != "Point"
                    else [piece.coords[0]]
                )
                ss = [seg.project(Point(c)) for c in cs]
                iv.append((min(ss), max(ss)))
        for vx, vy, vr in vias_by_net.get(str(t["net"]), []):
            vp = Point(vx, vy)
            if seg.distance(vp) < 1e-3:
                sp = seg.project(vp)
                iv.append((sp - vr - via_margin_mm, sp + vr + via_margin_mm))
        return iv

    pp: dict[str, list[tuple[float, float]]] = {}
    caps: dict[str, list[float]] = {}
    srci: dict[str, list[tuple[str, int]]] = {}
    rmax: dict[str, list[tuple[float, float]]] = {}
    rleg: dict[str, list[float]] = {}
    r_rad: dict[str, list[tuple[float, float]]] = {}
    init_sharp_reason: dict[tuple[str, int], str] = {}
    post_relax_sharp_reason: dict[tuple[str, int], str] = {}
    conflict_obstacles: collections.Counter[str] = collections.Counter()
    segi: dict[str, list[tuple[float, bool]]] = {}
    tns: dict[str, list[float]] = {}
    geo: dict[str, tuple[list[list[float]], list[list[Any]], list[Polygon]]] = {}

    def plan_track(
        t: dict[str, Any],
        P: list[tuple[float, float]],
        cap: list[float],
    ) -> tuple[list[tuple[float, float]], list[float]]:
        n = len(P)
        if n < 3:
            segi[t["id"]] = [(math.dist(P[0], P[1]), False)] if n == 2 else []
            tns[t["id"]] = [0.0] * n
            return [], []
        tp = tpts(t, P)
        th = [0.0] * n
        for i in range(1, n - 1):
            u, _ = _unit(P[i - 1], P[i])
            w, _ = _unit(P[i], P[i + 1])
            th[i] = abs(_turn(u, w))
        tn = [math.tan(x / 2.0) if x > 1e-3 else 0.0 for x in th]
        ai, ao = [0.0] * n, [0.0] * n
        aif, aof = [0.0] * n, [0.0] * n
        seginfo: list[tuple[float, bool]] = []
        for j in range(n - 1):
            length = math.dist(P[j], P[j + 1])
            a_int, b_int = 0 < j, j + 1 < n - 1
            ta = tn[j] if a_int else 0.0
            tb = tn[j + 1] if b_int else 0.0
            if a_int and b_int and ta + tb > 0:
                budget = min(length * _MAX_TANGENT_FRAC, max(0.0, length - _MIN_BRIDGE_MM))
                la = budget * ta / (ta + tb)
                lb = budget * tb / (ta + tb)
            elif a_int:
                la, lb = length - end_straight, 0.0
            elif b_int:
                la, lb = 0.0, length - end_straight
            else:
                la = lb = 0.0
            laf = (length if b_int else length - end_straight) if a_int else 0.0
            lbf = (length if a_int else length - end_straight) if b_int else 0.0

            for s0, s1 in protected(t, P, j):
                if s0 <= 1e-6:
                    if a_int:
                        la = 0.0
                        laf = 0.0
                if s1 >= length - 1e-6:
                    if b_int:
                        lb = 0.0
                        lbf = 0.0
                if s0 > 1e-6:
                    la = min(la, s0)
                    laf = min(laf, s0)
                if s1 < length - 1e-6:
                    lb = min(lb, length - s1)
                    lbf = min(lbf, length - s1)

            for k, q in tp:
                if k != j:
                    continue
                la = min(la, math.dist(P[j], q) - _T_KEEP)
                lb = min(lb, math.dist(P[j + 1], q) - _T_KEEP)
                laf = min(laf, math.dist(P[j], q) - _T_KEEP)
                lbf = min(lbf, math.dist(P[j + 1], q) - _T_KEEP)

            ao[j] = max(0.0, la)
            ai[j + 1] = max(0.0, lb)
            aof[j] = max(0.0, laf)
            aif[j + 1] = max(0.0, lbf)
            seginfo.append((length, a_int and b_int))

        segi[t["id"]] = seginfo
        tns[t["id"]] = tn
        out_r: list[tuple[float, float]] = []
        leg_r: list[float] = []
        for i in range(1, n - 1):
            if tn[i] == 0.0:
                out_r.append((0.0, 0.0))
                leg_r.append(0.0)
                continue
            r_cand = min(ai[i] / tn[i], ao[i] / tn[i], max_radius_mm, cap[i - 1])
            r_use = r_cand if r_cand >= min_radius_mm else 0.0
            if r_use == 0.0 and th[i] >= 1e-3:
                # Classify why the initial corner budget could not fit min_radius_mm.
                l_prev = math.dist(P[i - 1], P[i])
                l_next = math.dist(P[i], P[i + 1])
                raw_lim = min(l_prev, l_next) * _MAX_TANGENT_FRAC / tn[i]
                if cap[i - 1] < min_radius_mm:
                    reason = "merge_cap"
                elif raw_lim < min_radius_mm:
                    reason = "too_short"
                elif any(k in (i - 1, i) for k, _ in tp):
                    reason = "tjunc_keep"
                else:
                    reason = "pad_via_margin"
                init_sharp_reason[(t["id"], i)] = reason
            else:
                init_sharp_reason.pop((t["id"], i), None)
            out_r.append((th[i], r_use))
            leg_r.append(min(aif[i] / tn[i], aof[i] / tn[i], max_radius_mm, cap[i - 1]))
        return out_r, leg_r

    def build_geom(
        t: dict[str, Any],
        P: list[tuple[float, float]],
        radii: list[tuple[float, float]],
        src_info: list[tuple[str, int]],
    ) -> tuple[list[list[float]], list[list[Any]], list[Polygon]]:
        n = len(P)
        if n == 0:
            return [], [], []
        orig_pts = [(float(p[0]), float(p[1])) for p in t.get("pts", [])]
        pts: list[tuple[float, float]] = [P[0]]
        segs: list[list[Any]] = []
        spandrels: list[Polygon] = []
        cur = P[0]
        for i in range(1, n - 1):
            thi, r = radii[i - 1]
            if r < min_radius_mm - 1e-9 or thi < 1e-3:
                if math.dist(cur, P[i]) > 1e-6:
                    segs.append(["L", cur[0], cur[1], P[i][0], P[i][1]])
                    pts.append(P[i])
                    cur = P[i]
                continue
            u, _ = _unit(P[i - 1], P[i])
            w, _ = _unit(P[i], P[i + 1])
            t_dist = r * math.tan(thi / 2.0)
            A = (P[i][0] - u[0] * t_dist, P[i][1] - u[1] * t_dist)
            B = (P[i][0] + w[0] * t_dist, P[i][1] + w[1] * t_dist)
            left = (u[0] * w[1] - u[1] * w[0]) > 0.0
            nrm = (-u[1], u[0]) if left else (u[1], -u[0])
            C = (A[0] + nrm[0] * r, A[1] + nrm[1] * r)
            a0 = math.atan2(A[1] - C[1], A[0] - C[0])
            sweep = thi if left else -thi
            fwd_a = (A[0] - cur[0]) * u[0] + (A[1] - cur[1]) * u[1]
            if fwd_a > 1e-4:
                segs.append(["L", cur[0], cur[1], A[0], A[1]])
                pts.append(A)
            steps = max(2, int(math.ceil(abs(math.degrees(thi)) / 6.0)))
            arc_curve = [A]
            for m in range(1, steps + 1):
                ang = a0 + sweep * m / steps
                pt_m = (C[0] + r * math.cos(ang), C[1] + r * math.sin(ang))
                pts.append(pt_m)
                arc_curve.append(pt_m)
            arc_curve[-1] = B
            pts[-1] = B
            kind, si = src_info[i - 1]
            if kind == "M" and si + 1 < len(orig_pts):
                sp_ring = arc_curve + [orig_pts[si + 1], orig_pts[si]]
            else:
                sp_ring = arc_curve + [P[i]]
            sp_poly = Polygon(sp_ring).buffer(0)
            if not sp_poly.is_empty and sp_poly.area > 1e-7:
                spandrels.append(sp_poly)
            segs.append(["A", C[0], C[1], r, a0, a0 + sweep])
            cur = B
        if n >= 2:
            u_end, _ = _unit(P[-2], P[-1])
            fwd_end = (P[-1][0] - cur[0]) * u_end[0] + (P[-1][1] - cur[1]) * u_end[1]
            if fwd_end > 1e-4:
                segs.append(["L", cur[0], cur[1], P[-1][0], P[-1][1]])
                pts.append(P[-1])
        return [[round(x, 5), round(y, 5)] for x, y in pts], segs, spandrels

    def setup(t: dict[str, Any]) -> None:
        tid = t["id"]
        for k in [key for key in init_sharp_reason if key[0] == tid]:
            init_sharp_reason.pop(k, None)
        for k in [key for key in post_relax_sharp_reason if key[0] == tid]:
            post_relax_sharp_reason.pop(k, None)
        if tid in frozen_track_ids:
            P_raw = [(float(p[0]), float(p[1])) for p in t.get("pts", [])]
            pp[tid] = P_raw
            caps[tid] = [0.0] * max(0, len(P_raw) - 2)
            srci[tid] = [("C", i) for i in range(1, len(P_raw) - 1)]
            zeros = [(0.0, 0.0)] * max(0, len(P_raw) - 2)
            rmax[tid] = list(zeros)
            rleg[tid] = [0.0] * max(0, len(P_raw) - 2)
            r_rad[tid] = list(zeros)
            segi[tid] = [
                (math.dist(P_raw[j], P_raw[j + 1]), False) for j in range(max(0, len(P_raw) - 1))
            ]
            tns[tid] = [0.0] * len(P_raw)
            return
        P, cap, src = merged_pts(t)
        pp[tid], caps[tid], srci[tid] = P, cap, src
        use, leg = plan_track(t, P, cap)
        rmax[tid] = use
        rleg[tid] = leg
        r_rad[tid] = list(use)

    for t in tracks:
        setup(t)

    group_of: dict[tuple[str, int], int] = {}
    groups: dict[int, dict[str, Any]] = {}

    def corner_info(
        t: dict[str, Any], i: int
    ) -> tuple[tuple[float, float], tuple[float, float], float, tuple[float, float]]:
        P = pp[t["id"]]
        u, _ = _unit(P[i - 1], P[i])
        w, _ = _unit(P[i], P[i + 1])
        th = abs(_turn(u, w))
        return u, w, th, P[i]

    def make_groups() -> None:
        group_of.clear()
        groups.clear()
        buck: dict[tuple[Any, ...], list[tuple[str, int, float, tuple[float, float]]]] = (
            collections.defaultdict(list)
        )
        for t in tracks:
            tid = t["id"]
            for i in range(1, len(pp[tid]) - 1):
                th, rm = rmax[tid][i - 1]
                if th < math.radians(30.0) or rm < min_radius_mm - 1e-9:
                    continue
                u, w, th_c, V = corner_info(t, i)
                key = (
                    str(t["layer"]),
                    round(u[0], 3),
                    round(u[1], 3),
                    round(w[0], 3),
                    round(w[1], 3),
                )
                buck[key].append((tid, i, th_c, V))

        gid = 0
        for key, lst in buck.items():
            if len(lst) < 2:
                continue
            u = (key[1], key[2])
            w = (key[3], key[4])
            left = (u[0] * w[1] - u[1] * w[0]) > 0.0
            nin = (-u[1], u[0]) if left else (u[1], -u[0])
            nout = (-w[1], w[0]) if left else (w[1], -w[0])
            rec = [
                (
                    tid,
                    i,
                    th_c,
                    V,
                    V[0] * nin[0] + V[1] * nin[1],
                    V[0] * nout[0] + V[1] * nout[1],
                )
                for tid, i, th_c, V in lst
            ]
            rec.sort(key=lambda r_item: -r_item[4])
            used: set[int] = set()

            def flush(ch: list[int]) -> None:
                nonlocal gid

                def r0_of(
                    sub: list[int],
                ) -> tuple[float, list[tuple[str, int, float]] | None]:
                    if len({rec[c][0] for c in sub}) < len(sub):
                        return -1.0, None
                    inner = rec[sub[0]]
                    mem2 = [
                        (
                            rec[c][0],
                            rec[c][1],
                            ((inner[4] - rec[c][4]) + (inner[5] - rec[c][5])) / 2.0,
                        )
                        for c in sub
                    ]
                    r_candidates = [
                        rmax[mem2[0][0]][mem2[0][1] - 1][1],
                        *[
                            min(rleg[tid][i - 1], max_radius_mm) - dl
                            for tid, i, dl in mem2
                        ],
                    ]
                    return min(r_candidates), mem2

                idx_s = 0
                while idx_s < len(ch) - 1:
                    best = None
                    for idx_e in range(idx_s + 1, len(ch)):
                        r0_val, mem2 = r0_of(ch[idx_s : idx_e + 1])
                        if mem2 is not None and r0_val >= min_radius_mm - 1e-9:
                            best = (idx_e, r0_val, mem2)
                        else:
                            break
                    if best is None:
                        idx_s += 1
                        continue
                    idx_e, r0_val, mem2 = best
                    groups[gid] = {"members": mem2, "r0": r0_val}
                    for tid, k, dl in mem2:
                        group_of[(tid, k)] = gid
                        r_rad[tid][k - 1] = (r_rad[tid][k - 1][0], r0_val + dl)
                    gid += 1
                    idx_s = idx_e + 1

            for a_idx in range(len(rec)):
                if a_idx in used:
                    continue
                chain = [a_idx]
                used.add(a_idx)
                while True:
                    last = rec[chain[-1]]
                    best_next = None
                    for c_idx in range(len(rec)):
                        if c_idx in used:
                            continue
                        cand = rec[c_idx]
                        din = last[4] - cand[4]
                        dout = last[5] - cand[5]
                        if (
                            0.05 <= din <= _BUNDLE_GAP
                            and 0.05 <= dout <= _BUNDLE_GAP
                            and abs(din - dout) <= 0.08
                            and math.dist(last[3], cand[3]) <= 2.5 * _BUNDLE_GAP
                        ):
                            score = din + dout
                            if best_next is None or score < best_next[0]:
                                best_next = (score, c_idx)
                    if best_next is None:
                        break
                    chain.append(best_next[1])
                    used.add(best_next[1])
                flush(chain)

    make_groups()

    def dissolve(gk: int) -> None:
        g = groups.pop(gk, None)
        if g:
            for a_tid, b_idx, _ in g["members"]:
                group_of.pop((a_tid, b_idx), None)

    def set_r(tid: str, i: int, r_val: float) -> None:
        key = (tid, i)
        if key in group_of:
            gk = group_of[key]
            g = groups[gk]
            dl = next(d for a_tid, b_idx, d in g["members"] if (a_tid, b_idx) == key)
            r0_new = r_val - dl
            if r0_new >= min_radius_mm - 1e-9:
                g["r0"] = min(g["r0"], r0_new)
                for a_tid, b_idx, d in g["members"]:
                    r_rad[a_tid][b_idx - 1] = (
                        r_rad[a_tid][b_idx - 1][0],
                        min(r_rad[a_tid][b_idx - 1][1], g["r0"] + d),
                    )
                return
            dissolve(gk)
        r_clamped = r_val if r_val >= min_radius_mm - 1e-9 else 0.0
        r_rad[tid][i - 1] = (r_rad[tid][i - 1][0], r_clamped)

    def relax_tangents(target_tracks: list[dict[str, Any]] | None = None) -> None:
        """Relax corner tangent budgets so consecutive arcs never overshoot or leave micro stubs."""
        scan = tracks if target_tracks is None else target_tracks
        for _ in range(80):
            changed = False
            for t in scan:
                tid = t["id"]
                rad_list = r_rad.get(tid, [])
                tn_list = tns.get(tid, [])
                for j, (length, both) in enumerate(segi.get(tid, [])):
                    ra = rad_list[j - 1][1] if j >= 1 and (j - 1) < len(rad_list) else 0.0
                    rb = rad_list[j][1] if j < len(rad_list) else 0.0
                    ta = tn_list[j] if j < len(tn_list) else 0.0
                    tb = tn_list[j + 1] if (j + 1) < len(tn_list) else 0.0
                    t_sum = ra * ta + rb * tb
                    if t_sum <= 1e-9:
                        continue
                    if both:
                        max_t = min(length * _MAX_TANGENT_FRAC, max(0.0, length - _MIN_BRIDGE_MM))
                        if t_sum <= max_t + 1e-7:
                            continue
                        if max_t <= 1e-7:
                            if ta > 0 and ra > 0:
                                set_r(tid, j, 0.0)
                            if tb > 0 and rb > 0:
                                set_r(tid, j + 1, 0.0)
                        else:
                            scale = (max_t / t_sum) * 0.999
                            if ta > 0 and ra > 0:
                                set_r(tid, j, ra * scale)
                            if tb > 0 and rb > 0:
                                set_r(tid, j + 1, rb * scale)
                        changed = True
                    else:
                        rem = length - t_sum
                        if t_sum > length - 1e-6 or (0.015 < rem < _MIN_BRIDGE_MM and length > _MIN_BRIDGE_MM):
                            max_t = max(0.0, length - _MIN_BRIDGE_MM)
                            scale = (max_t / t_sum) * 0.999 if max_t > 1e-7 else 0.0
                            if j >= 1 and ta > 0 and ra > 0:
                                set_r(tid, j, ra * scale)
                            if j < len(rad_list) and tb > 0 and rb > 0:
                                set_r(tid, j + 1, rb * scale)
                            changed = True
            if not changed:
                break

    def _unmerge_zero_radius_chamfers(track_list: list[dict[str, Any]]) -> bool:
        """Restore original chamfer vertices whenever a merged corner ends up at r_use == 0."""
        any_changed = False
        for t_item in track_list:
            tid_item = t_item["id"]
            if tid_item in frozen_track_ids:
                continue
            while True:
                to_unmerge = []
                for i_c in range(1, len(pp[tid_item]) - 1):
                    kind_c, si_c = srci[tid_item][i_c - 1]
                    if (
                        kind_c == "M"
                        and r_rad[tid_item][i_c - 1][1] < min_radius_mm - 1e-9
                        and si_c not in unmerge[tid_item]
                    ):
                        to_unmerge.append(si_c)
                if not to_unmerge:
                    break
                any_changed = True
                for si_c in to_unmerge:
                    unmerge[tid_item].add(si_c)
                for gk in {group_of[k] for k in list(group_of) if k[0] == tid_item}:
                    dissolve(gk)
                setup(t_item)
                relax_tangents([t_item])
                for i_c in range(1, len(pp[tid_item]) - 1):
                    th_c, r_c = r_rad[tid_item][i_c - 1]
                    if th_c >= 1e-3 and r_c < min_radius_mm - 1e-9:
                        if (tid_item, i_c) not in init_sharp_reason:
                            post_relax_sharp_reason[(tid_item, i_c)] = "tangent_relaxed"
        return any_changed

    # Relax adjacent corner tangent budgets so consecutive arcs never overlap on a leg.
    relax_tangents()
    for t in tracks:
        tid = t["id"]
        if tid in frozen_track_ids:
            continue
        for i in range(1, len(pp[tid]) - 1):
            th_i, r_i = r_rad[tid][i - 1]
            if th_i >= 1e-3 and r_i < min_radius_mm - 1e-9:
                if (tid, i) not in init_sharp_reason:
                    post_relax_sharp_reason[(tid, i)] = "tangent_relaxed"
    _unmerge_zero_radius_chamfers(tracks)

    for t in tracks:
        tid = t["id"]
        geo[tid] = build_geom(t, pp[tid], r_rad[tid], srci[tid])

    # Clearance conflict resolution against static copper and peer tracks.
    static_objs = extract_copper_objects(
        board,
        new_route,
        placements=placements,
        pads=pads,
        include_route_tracks=False,
    )
    st_tree = STRtree([o[2] for o in static_objs]) if static_objs else None

    def cur_tgeom(t: dict[str, Any]) -> Any:
        pts = geo[t["id"]][0]
        if len(pts) < 2:
            return Point(pts[0]).buffer(float(t["w"]) / 2.0, quad_segs=8) if pts else Point().buffer(0)
        return LineString(pts).buffer(float(t["w"]) / 2.0, quad_segs=8)

    def violations() -> dict[str, list[tuple[str, Any]]]:
        tg = {t["id"]: cur_tgeom(t) for t in tracks}
        ids = list(tg)
        tree = STRtree([tg[i] for i in ids]) if ids else None
        bad: dict[str, list[tuple[str, Any]]] = collections.defaultdict(list)
        for t in tracks:
            tid = t["id"]
            if not r_rad[tid] or all(r < min_radius_mm - 1e-9 for _, r in r_rad[tid]):
                continue
            g = tg[tid]
            t_net = str(t.get("net") or "")
            t_lay = str(t["layer"])

            if orig_in_outline[tid] and not outline.is_empty and not outline.contains(g):
                bad[tid].append(("__outline__", outline.boundary))

            if st_tree is not None:
                seen_static: set[int] = set()
                for j in st_tree.query(g.buffer(min_clearance_mm + 0.05)):
                    ji = int(j)
                    ls, onet, og, _, ident, _ = static_objs[ji]
                    if t_lay not in ls:
                        continue
                    if onet and onet == t_net:
                        continue
                    if g.distance(og) < min_clearance_mm - 1e-4:
                        bad[tid].append((ident, og))
                        seen_static.add(ji)
                # Prevent arcs from topologically jumping over foreign static obstacles.
                for sp in geo[tid][2]:
                    for j in st_tree.query(sp):
                        ji = int(j)
                        if ji in seen_static:
                            continue
                        ls, onet, og, _, ident, _ = static_objs[ji]
                        if t_lay not in ls:
                            continue
                        if onet and onet == t_net:
                            continue
                        if sp.intersects(og):
                            bad[tid].append((ident, og))
                            seen_static.add(ji)

            if tree is not None:
                for j in tree.query(g.buffer(min_clearance_mm + 0.03)):
                    o = byid[ids[int(j)]]
                    oid = o["id"]
                    if oid == tid or str(o["layer"]) != t_lay:
                        continue
                    onet = str(o.get("net") or "")
                    if onet and onet == t_net:
                        continue
                    if g.distance(tg[oid]) < min_clearance_mm - 1e-4:
                        bad[tid].append((oid, tg[oid]))
        return bad

    def nearest_corner(t: dict[str, Any], obstacle: Any) -> int | None:
        tid = t["id"]
        P = pp[tid]
        hit = cur_tgeom(t).intersection(obstacle.buffer(min_clearance_mm + 0.03))
        ref_g = hit if not hit.is_empty else obstacle
        best_d = 1e9
        best_i: int | None = None
        for i in range(1, len(P) - 1):
            if r_rad[tid][i - 1][1] < min_radius_mm - 1e-9:
                continue
            d = Point(P[i]).distance(ref_g)
            if d < best_d:
                best_d, best_i = d, i
        return best_i

    def shrink(t: dict[str, Any], i: int, factor: float) -> None:
        tid = t["id"]
        key = (tid, i)
        r_cur = r_rad[tid][i - 1][1]
        if key in group_of:
            gk = group_of[key]
            g = groups[gk]
            dl = next(d for a_tid, b_idx, d in g["members"] if (a_tid, b_idx) == key)
            r0_new = r_cur * factor - dl
            if r0_new >= min_radius_mm - 1e-9:
                g["r0"] = r0_new
                for a_tid, b_idx, d in g["members"]:
                    r_rad[a_tid][b_idx - 1] = (r_rad[a_tid][b_idx - 1][0], r0_new + d)
                    geo[a_tid] = build_geom(byid[a_tid], pp[a_tid], r_rad[a_tid], srci[a_tid])
                return
            dissolve(gk)

        kind, si = srci[tid][i - 1]
        if kind == "M" and (r_cur * factor < caps[tid][i - 1] * 0.98 or r_cur * factor < min_radius_mm):
            unmerge[tid].add(si)
            for gk in {group_of[k] for k in list(group_of) if k[0] == tid}:
                dissolve(gk)
            setup(t)
            relax_tangents([t])
            geo[tid] = build_geom(t, pp[tid], r_rad[tid], srci[tid])
            return

        r_next = r_cur * factor
        r_rad[tid][i - 1] = (
            r_rad[tid][i - 1][0],
            r_next if r_next >= min_radius_mm - 1e-9 else 0.0,
        )
        geo[tid] = build_geom(t, pp[tid], r_rad[tid], srci[tid])

    rounds_run = 0
    for it in range(60):
        bad = violations()
        if not bad:
            break
        rounds_run = it + 1
        done: set[str] = set()
        for tid, lst in bad.items():
            if tid in done:
                continue
            t = byid[tid]
            if it >= 20:
                merged_on_t = [si for kind, si in srci[tid] if kind == "M"]
                if merged_on_t:
                    for si in merged_on_t:
                        unmerge[tid].add(si)
                    for gk in {group_of[k] for k in list(group_of) if k[0] == tid}:
                        dissolve(gk)
                    setup(t)
                    relax_tangents([t])
                    geo[tid] = build_geom(t, pp[tid], r_rad[tid], srci[tid])
                    done.add(tid)
                    continue
            factor = 0.5 if it >= 15 else 0.8
            for ident, og in lst:
                conflict_obstacles[str(ident)] += 1
                ci = nearest_corner(t, og)
                if ci is not None:
                    shrink(t, ci, factor)
                    done.add(tid)
                if ident in byid and ident not in done:
                    o = byid[ident]
                    cj = nearest_corner(o, cur_tgeom(t))
                    if cj is not None:
                        shrink(o, cj, factor)
                        done.add(ident)
            if it >= 35 and tid not in done:
                for k in range(1, len(pp[tid]) - 1):
                    r_rad[tid][k - 1] = (r_rad[tid][k - 1][0], 0.0)
                _unmerge_zero_radius_chamfers([t])
                geo[tid] = build_geom(t, pp[tid], r_rad[tid], srci[tid])
                done.add(tid)

    rem_bad = violations()

    # Emit split straight tracks and native circular arcs without duplicate copper.
    out_tracks: list[dict[str, Any]] = []
    new_arcs: list[dict[str, Any]] = []
    nc = na = 0
    sharp_reasons: collections.Counter[str] = collections.Counter()

    for t in tracks:
        tid = t["id"]
        if tid in frozen_track_ids:
            out_tracks.append(raw_track_by_id[tid])
            continue
        P = pp[tid]
        for i in range(1, len(P) - 1):
            th_i, r_i = r_rad[tid][i - 1]
            if th_i >= 1e-3:
                nc += 1
                if r_i >= min_radius_mm - 1e-9:
                    na += 1
                else:
                    reason = (
                        init_sharp_reason.get((tid, i))
                        or post_relax_sharp_reason.get((tid, i))
                        or "conflict_shrunk"
                    )
                    sharp_reasons[reason] += 1

        _, segs, _ = geo[tid]
        has_arc = any(sg[0] == "A" for sg in segs)
        if not has_arc:
            t_out = dict(t)
            t_out.pop("segs", None)
            out_tracks.append(t_out)
            continue

        # Convert alternating straight runs and arcs into native tracks + arcs.
        line_run: list[list[float]] = []
        used_orig_id = False

        def _clean_run(pts_in: list[list[float]]) -> list[list[float]]:
            if len(pts_in) < 2:
                return []
            cleaned: list[list[float]] = [pts_in[0]]
            for pt in pts_in[1:]:
                if math.hypot(pt[0] - cleaned[-1][0], pt[1] - cleaned[-1][1]) > _MERGE_EPS:
                    cleaned.append(pt)
            # Preserve exact snapped final endpoint if it was within _MERGE_EPS of previous point
            if len(cleaned) >= 2:
                last_orig = pts_in[-1]
                if math.hypot(last_orig[0] - cleaned[-1][0], last_orig[1] - cleaned[-1][1]) > 0.0:
                    if math.hypot(last_orig[0] - cleaned[-2][0], last_orig[1] - cleaned[-2][1]) > _MERGE_EPS:
                        cleaned[-1] = last_orig
            return cleaned if len(cleaned) >= 2 else []

        def flush_run() -> None:
            nonlocal line_run, used_orig_id
            cleaned = _clean_run(line_run)
            if len(cleaned) >= 2:
                t_piece = dict(t)
                t_piece.pop("segs", None)
                if not used_orig_id:
                    t_piece["id"] = tid
                    used_orig_id = True
                else:
                    t_piece["id"] = alloc_id(new_route, "t", used_ids)
                t_piece["pts"] = cleaned
                out_tracks.append(t_piece)
            line_run = []

        for sg in segs:
            if sg[0] == "L":
                p0 = [round(float(sg[1]), 5), round(float(sg[2]), 5)]
                p1 = [round(float(sg[3]), 5), round(float(sg[4]), 5)]
                if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) <= _MERGE_EPS:
                    continue
                if not line_run:
                    line_run = [p0, p1]
                else:
                    if math.hypot(line_run[-1][0] - p0[0], line_run[-1][1] - p0[1]) > _MERGE_EPS:
                        line_run.append(p0)
                    if math.hypot(line_run[-1][0] - p1[0], line_run[-1][1] - p1[1]) > _MERGE_EPS:
                        line_run.append(p1)
            else:
                _, cx, cy, r_val, a0_rad, a1_rad = sg
                cx_r = round(float(cx), 5)
                cy_r = round(float(cy), 5)
                r_r = round(float(r_val), 5)
                sa_deg, ea_deg = _arc_ccw_deg(float(a0_rad), float(a1_rad))

                # Snap adjacent line run endpoints to exact rounded arc endpoints.
                if a1_rad >= a0_rad:
                    p_enter = _arc_pt(cx_r, cy_r, r_r, sa_deg)
                    p_exit = _arc_pt(cx_r, cy_r, r_r, ea_deg)
                else:
                    p_enter = _arc_pt(cx_r, cy_r, r_r, ea_deg)
                    p_exit = _arc_pt(cx_r, cy_r, r_r, sa_deg)

                if line_run:
                    if len(line_run) == 1 and math.hypot(line_run[0][0] - p_enter[0], line_run[0][1] - p_enter[1]) <= _MERGE_EPS:
                        line_run = []
                    else:
                        line_run[-1] = [p_enter[0], p_enter[1]]
                flush_run()

                new_arcs.append(
                    {
                        "id": alloc_id(new_route, "a", used_ids),
                        "net": str(t["net"]),
                        "layer": str(t["layer"]),
                        "cx": cx_r,
                        "cy": cy_r,
                        "r": r_r,
                        "sa": sa_deg,
                        "ea": ea_deg,
                        "w": float(t["w"]),
                    }
                )
                line_run = [[p_exit[0], p_exit[1]]]

        if len(line_run) >= 2:
            flush_run()

    new_route["tracks"] = out_tracks
    new_route["arcs"] = existing_arcs + new_arcs

    skipped_reasons: dict[str, int] = {}
    if locked_diff_corners:
        skipped_reasons["locked_diff"] = locked_diff_corners
    if skipped_net_corners:
        skipped_reasons["skip_nets"] = skipped_net_corners

    stats = {
        "corners_total": nc,
        "arcs_created": len(new_arcs),
        "sharp_kept": nc - na,
        "sharp_reasons": dict(sorted(sharp_reasons.items())),
        "skipped_reasons": skipped_reasons,
        "top_conflict_obstacles": [
            {"id": oid, "hits": cnt} for oid, cnt in conflict_obstacles.most_common(5)
        ],
        "concentric_bundles": len(groups),
        "concentric_corners": sum(len(g["members"]) for g in groups.values()),
        "unmerged_corners": sum(len(v) for v in unmerge.values()),
        "shrink_rounds": rounds_run,
        "remaining_conflicts": sum(len(v) for v in rem_bad.values()),
        "skipped_nets": sorted(frozen_nets),
        "skipped_tracks": len(frozen_track_ids),
        "stitched_segments": stitched_segments_count,
        "locked_diff_pairs": [f"{p}:{n}" for p, n in locked_pairs],
        "locked_diff_corners": locked_diff_corners,
        "skipped_net_corners": skipped_net_corners,
    }
    return new_route, stats
