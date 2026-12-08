"""Rectangular SMD pad perpendicular-exit fixer (padfix).

Ensures tracks exiting elongated rectangular SMD pads leave perpendicular to the
pad edge rather than slicing across pad corners, verifying every candidate fix
against opposite-net copper clearance via Shapely before applying it.
"""

from __future__ import annotations

import copy
import math
from typing import Any

from shapely.geometry import LineString, Point
from shapely.strtree import STRtree

from ._geom import (
    board_outline,
    extract_copper_objects,
    extract_pads,
    track_geom,
)


def _roundish(poly: Any) -> bool:
    """Return True when a pad polygon is circular or near-circular."""
    x0, y0, x1, y1 = poly.bounds
    w, h = x1 - x0, y1 - y0
    if w <= 1e-9 or h <= 1e-9:
        return True
    return (
        abs(w - h) < 0.02
        and poly.area > 0.7 * math.pi * (w / 2.0) ** 2
        and poly.area < 0.9 * w * h
    )


def _pad_axes(pad: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    """Return unit vectors (u_w, u_h) aligned with pad local width and height."""
    rad = math.radians(float(pad.get("arot", 0.0)))
    ca, sa = math.cos(rad), math.sin(rad)
    return (ca, sa), (-sa, ca)


def _is_aligned(
    vec: tuple[float, float],
    ax_u: tuple[float, float],
    ax_v: tuple[float, float],
    tol_deg: float = 3.0,
) -> bool:
    """Return True when ``vec`` is within ``tol_deg`` of either pad local axis."""
    pu = abs(vec[0] * ax_u[0] + vec[1] * ax_u[1])
    pv = abs(vec[0] * ax_v[0] + vec[1] * ax_v[1])
    hi = max(pu, pv)
    if hi < 1e-9:
        return True
    return min(pu, pv) < math.tan(math.radians(tol_deg)) * hi


def _clean_polyline(pts: list[tuple[float, float]]) -> list[list[float]]:
    """Round polyline coordinates and drop zero-length / redundant collinear steps."""
    out: list[list[float]] = []
    for x, y in pts:
        p = [round(float(x), 4), round(float(y), 4)]
        if out and math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) < 1e-5:
            continue
        out.append(p)
    return out


def _ray_pad_exit_dist(
    origin: tuple[float, float],
    direction: tuple[float, float],
    pad_poly: Any,
) -> float | None:
    """Measure distance from ``origin`` along unit ``direction`` to pad boundary."""
    x0, y0, x1, y1 = pad_poly.bounds
    span = math.hypot(x1 - x0, y1 - y0) + 1.0
    far = (origin[0] + direction[0] * span, origin[1] + direction[1] * span)
    inter = LineString([origin, far]).intersection(pad_poly.boundary)
    if inter.is_empty:
        return None
    pts = [inter] if inter.geom_type == "Point" else list(getattr(inter, "geoms", []))
    pt_only = [p for p in pts if p.geom_type == "Point"]
    if not pt_only:
        return None
    o = Point(origin)
    return min(o.distance(p) for p in pt_only)


def _has_acute_turn(pts: list[list[float]]) -> bool:
    """Return True if any interior turn exceeds 95 degrees (acute fold-back)."""
    for a, b, c in zip(pts, pts[1:], pts[2:]):
        ux, uy = b[0] - a[0], b[1] - a[1]
        vx, vy = c[0] - b[0], c[1] - b[1]
        lu, lv = math.hypot(ux, uy), math.hypot(vx, vy)
        if lu < 1e-6 or lv < 1e-6:
            continue
        cos_a = max(-1.0, min(1.0, (ux * vx + uy * vy) / (lu * lv)))
        if math.degrees(math.acos(cos_a)) > 95.0:
            return True
    return False


def padfix_route(
    board: dict[str, Any],
    route: dict[str, Any],
    *,
    placements: dict[str, dict[str, Any]] | None = None,
    min_clearance_mm: float = 0.10,
    min_aspect: float = 1.15,
    stub_margin_mm: float = 0.05,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Straighten diagonal track exits from rectangular SMD pads.

    Parameters
    ----------
    board:
        Digital twin ``board.json`` dictionary.
    route:
        Route dictionary (``tracks``, ``vias``, ``arcs``, ``regions``). Not mutated.
    placements:
        Optional component placement overrides.
    min_clearance_mm:
        Minimum Shapely copper clearance to opposite-net objects required to
        accept a candidate fix.
    min_aspect:
        Minimum ``max(w, h) / min(w, h)`` pad aspect ratio to treat as an
        elongated rectangular SMD pad.
    stub_margin_mm:
        Minimum straight exit distance past the pad boundary before turning.

    Returns
    -------
    tuple[dict, dict]
        ``(new_route, stats)`` where ``new_route`` is a deep copy with verified
        pad-exit fixes applied.
    """
    new_route = copy.deepcopy(route)
    tracks = new_route.setdefault("tracks", [])
    pads = extract_pads(board, placements)

    static_objs = extract_copper_objects(
        board,
        new_route,
        placements=placements,
        pads=pads,
        include_route_tracks=False,
    )
    static_tree = STRtree([o[2] for o in static_objs]) if static_objs else None
    outline = board_outline(board)

    track_geoms: dict[str, Any] = {}
    for idx, t in enumerate(tracks):
        tid = str(t.get("id", f"t_{idx}"))
        track_geoms[tid] = track_geom(t)

    def _rebuild_ends() -> dict[tuple[str, str], list[tuple[float, float]]]:
        m: dict[tuple[str, str], list[tuple[float, float]]] = {}
        for tr in tracks:
            pts = tr.get("pts", [])
            if len(pts) >= 2:
                key = (str(tr["net"]), str(tr["layer"]))
                m.setdefault(key, []).extend(
                    [(float(pts[0][0]), float(pts[0][1])), (float(pts[-1][0]), float(pts[-1][1]))]
                )
        return m

    ends = _rebuild_ends()

    def _is_clear(
        track: dict[str, Any],
        tid: str,
        cand_pts: list[list[float]],
        orig_in_outline: bool,
    ) -> tuple[bool, str]:
        if len(cand_pts) < 2:
            return False, "degenerate"
        cand_g = LineString([(p[0], p[1]) for p in cand_pts]).buffer(
            float(track["w"]) / 2.0, quad_segs=12
        )
        if orig_in_outline and not outline.is_empty and not outline.contains(cand_g):
            return False, "outside_outline"

        t_net = str(track.get("net") or "")
        t_lay = str(track["layer"])

        if static_tree is not None:
            for j in static_tree.query(cand_g.buffer(min_clearance_mm + 0.05)):
                ls, onet, og, kind, ident, _ = static_objs[int(j)]
                if t_lay not in ls:
                    continue
                if onet and onet == t_net:
                    continue
                if cand_g.distance(og) < min_clearance_mm - 1e-4:
                    return False, f"clearance:{kind}:{ident}"

        for idx_o, other in enumerate(tracks):
            oid = str(other.get("id", f"t_{idx_o}"))
            if oid == tid or str(other["layer"]) != t_lay:
                continue
            onet = str(other.get("net") or "")
            if onet and onet == t_net:
                continue
            og = track_geoms[oid]
            if cand_g.distance(og) < min_clearance_mm - 1e-4:
                return False, f"clearance:track:{oid}"

        return True, "ok"

    margins = sorted(
        {
            round(m, 5)
            for m in (0.20, 0.10, stub_margin_mm)
            if m >= stub_margin_mm - 1e-9
        },
        reverse=True,
    )
    if not margins:
        margins = [max(0.01, float(stub_margin_mm))]

    fixed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for idx, t in enumerate(tracks):
        tid = str(t.get("id", f"t_{idx}"))
        t_net = str(t.get("net") or "")
        t_lay = str(t["layer"])
        if not t_net:
            continue

        for side in (0, 1):
            raw_pts = t.get("pts", [])
            if len(raw_pts) < 2:
                continue
            P = [(float(p[0]), float(p[1])) for p in raw_pts]
            if side:
                P = P[::-1]

            E, F = P[0], P[1]
            d = (F[0] - E[0], F[1] - E[1])
            if math.hypot(*d) < 1e-6:
                continue

            pad = None
            pt_e = Point(E)
            for p in pads:
                if (
                    p["net"] == t_net
                    and t_lay in p["layers"]
                    and not p["th"]
                    and p["hole"] <= 1e-6
                    and p["g"].buffer(1e-3).contains(pt_e)
                ):
                    pad = p
                    break
            if pad is None:
                continue
            if pad["shape"].lower() == "circle" or _roundish(pad["g"]):
                continue
            aspect = max(pad["w"], pad["h"]) / max(min(pad["w"], pad["h"]), 1e-9)
            if aspect < min_aspect - 1e-9:
                continue

            ax_u, ax_v = _pad_axes(pad)
            if _is_aligned(d, ax_u, ax_v):
                continue

            seg_ef = LineString([E, F])
            has_t = any(
                seg_ef.distance(Point(q)) < 1e-3
                and math.dist(q, E) > 1e-3
                and math.dist(q, F) > 1e-3
                for q in ends.get((t_net, t_lay), [])
            )
            pad_tag = f"{pad['ref']}.{pad['pin']}"
            if has_t:
                skipped.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "reason": "t_junction_on_exit",
                    }
                )
                continue

            orig_in_outline = not outline.is_empty and outline.contains(track_geoms[tid])
            accepted_q: list[list[float]] | None = None
            accepted_mode = ""
            skip_reason = "no_valid_candidate"

            # Strategy 1: Preserve downstream orthogonal segment (exact battle-tested shift).
            if len(P) >= 3:
                G = P[2]
                e = (G[0] - F[0], G[1] - F[1])
                le = math.hypot(*e)
                if le > 1e-6 and _is_aligned(e, ax_u, ax_v):
                    a = (e[0] / le, e[1] / le)

                    # Case 1a: F lies strictly inside the pad -> project E orthogonally.
                    if pad["g"].buffer(-0.02).contains(Point(F)):
                        proj = (E[0] - F[0]) * a[0] + (E[1] - F[1]) * a[1]
                        Fp = (F[0] + a[0] * proj, F[1] + a[1] * proj)
                        cand = [E, Fp] + P[2:]
                        if side:
                            cand = cand[::-1]
                        cand_clean = _clean_polyline(cand)
                        ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                        if ok:
                            accepted_q = cand_clean
                            accepted_mode = "orthogonal_inside_pad"
                        else:
                            skip_reason = why

                    # Case 1b: F is outside the pad with a forward turn -> shift diagonal outward.
                    if accepted_q is None and (a[0] * d[0] + a[1] * d[1]) > 0:
                        ex = _ray_pad_exit_dist(E, a, pad["g"])
                        if ex is not None:
                            for mg in margins:
                                k = ex + mg
                                if math.dist(F, G) < k + 0.02:
                                    skip_reason = "next_segment_too_short"
                                    continue
                                E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                                F2 = (F[0] + a[0] * k, F[1] + a[1] * k)
                                cand = [E, E2, F2] + P[2:]
                                if side:
                                    cand = cand[::-1]
                                cand_clean = _clean_polyline(cand)
                                ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                                if ok:
                                    accepted_q = cand_clean
                                    accepted_mode = f"shifted_exit_k={k:.3f}"
                                    break
                                skip_reason = why
                    elif accepted_q is None:
                        skip_reason = "obtuse_turn_at_f"

            # Strategy 2: Direct diagonal exit (2-point track or non-orthogonal next seg).
            if accepted_q is None and not pad["g"].buffer(-0.02).contains(Point(F)):
                # Prefer exiting along pad's long axis first (avoids adjacent pins), then short axis.
                ordered_axes = (ax_u, ax_v) if pad["w"] >= pad["h"] else (ax_v, ax_u)
                for raw_a, raw_b in (
                    (ordered_axes[0], ordered_axes[1]),
                    (ordered_axes[1], ordered_axes[0]),
                ):
                    dot_a = d[0] * raw_a[0] + d[1] * raw_a[1]
                    dot_b = d[0] * raw_b[0] + d[1] * raw_b[1]
                    if abs(dot_a) < 1e-6 or abs(dot_b) < 1e-6:
                        continue
                    a = raw_a if dot_a > 0 else (-raw_a[0], -raw_a[1])
                    b = raw_b if dot_b > 0 else (-raw_b[0], -raw_b[1])
                    proj_a = abs(dot_a)
                    proj_b = abs(dot_b)
                    ex = _ray_pad_exit_dist(E, a, pad["g"])
                    if ex is None:
                        continue
                    for mg in margins:
                        k = ex + mg
                        if k >= proj_a - 0.02:
                            skip_reason = "segment_too_short_for_stub"
                            continue
                        ra = proj_a - k
                        rb = proj_b
                        if abs(ra - rb) < 1e-4:
                            E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                            prefix = [E, E2, F]
                        elif ra > rb:
                            k_ext = proj_a - rb
                            E2 = (E[0] + a[0] * k_ext, E[1] + a[1] * k_ext)
                            prefix = [E, E2, F]
                        else:
                            E2 = (E[0] + a[0] * k, E[1] + a[1] * k)
                            M = (
                                E2[0] + a[0] * ra + b[0] * ra,
                                E2[1] + a[1] * ra + b[1] * ra,
                            )
                            prefix = [E, E2, M, F]
                        cand = prefix + P[2:]
                        if side:
                            cand = cand[::-1]
                        cand_clean = _clean_polyline(cand)
                        if _has_acute_turn(cand_clean):
                            skip_reason = "acute_turn"
                            continue
                        ok, why = _is_clear(t, tid, cand_clean, orig_in_outline)
                        if ok:
                            accepted_q = cand_clean
                            accepted_mode = f"dogleg_exit_k={k:.3f}"
                            break
                        skip_reason = why
                    if accepted_q is not None:
                        break

            if accepted_q is not None:
                t["pts"] = accepted_q
                t.pop("segs", None)
                track_geoms[tid] = track_geom(t)
                ends = _rebuild_ends()
                fixed.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "mode": accepted_mode,
                    }
                )
            else:
                skipped.append(
                    {
                        "track_id": tid,
                        "net": t_net,
                        "layer": t_lay,
                        "pad": pad_tag,
                        "reason": skip_reason,
                    }
                )

    stats = {
        "fixed": len(fixed),
        "skipped": len(skipped),
        "total_tracks": len(tracks),
        "details": fixed,
        "skipped_details": skipped,
    }
    return new_route, stats
