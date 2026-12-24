"""Pure-Python bidirectional incremental synchronization engine for Altium Designer.

Decouples canonical primitive diffing, user-override detection/freezing, atomic
writeback planning (with GND protection and mm -> Altium absolute mil conversion),
and readback verification from live COM/MCP transport so the full pipeline is
deterministic and offline-testable while offering a clean adapter hook for live
``eda-agent`` MCP sessions.
"""
from __future__ import annotations

import collections
import json
import math
from pathlib import Path
from typing import Any, Callable, Protocol, Sequence

MIL_MM = 0.0254

_DEFAULT_AD_LAYERS: dict[str, str] = {
    "TOP": "TopLayer",
    "BOT": "BottomLayer",
}


def _q(val: float, tol_mm: float) -> int:
    step = float(tol_mm) if tol_mm > 0 else 1e-6
    return int(round(float(val) / step))


def _qa(deg: float, ang_tol_deg: float) -> int:
    step = float(ang_tol_deg) if ang_tol_deg > 0 else 0.1
    norm = float(deg) % 360.0
    q = int(round(norm / step))
    mod = int(round(360.0 / step))
    return q % mod if mod > 0 else q


def _is_gnd(net: str) -> bool:
    return str(net or "").strip().upper() == "GND"


def _unwrap_route(data: dict[str, Any] | None) -> dict[str, Any]:
    if not data:
        return {}
    if (
        isinstance(data.get("route"), dict)
        and not any(k in data for k in ("tracks", "vias", "arcs", "regions"))
    ):
        return data["route"]
    return data


def _layer_map(board: dict[str, Any]) -> dict[str, str]:
    mapping = dict(_DEFAULT_AD_LAYERS)
    for info in board.get("layer_info", []):
        name = str(info.get("name", ""))
        ad_name = str(info.get("ad_name") or name)
        if name:
            mapping[name] = ad_name
    for idx, lay in enumerate(board.get("layers", [])):
        if lay not in mapping:
            mapping[lay] = f"MidLayer{idx}"
    return mapping


# ---------------------------------------------------------------------------
# Canonical Primitive Keys
# ---------------------------------------------------------------------------


def canonical_track_key(
    layer: str,
    net: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    w: float,
    *,
    tol_mm: float = 0.005,
) -> tuple[Any, ...]:
    """Return an order-independent, quantized canonical key for a track segment."""
    p1 = (_q(x1, tol_mm), _q(y1, tol_mm))
    p2 = (_q(x2, tol_mm), _q(y2, tol_mm))
    a, b = (p1, p2) if p1 <= p2 else (p2, p1)
    return ("T", str(layer), str(net or ""), _q(w, tol_mm), a, b)


def canonical_via_key(
    net: str,
    x: float,
    y: float,
    d: float,
    h: float,
    *,
    l1: str = "TOP",
    l2: str = "BOT",
    tol_mm: float = 0.005,
) -> tuple[Any, ...]:
    """Return a quantized canonical key for a via."""
    span = tuple(sorted((str(l1 or "TOP"), str(l2 or "BOT"))))
    return (
        "V",
        str(net or ""),
        _q(x, tol_mm),
        _q(y, tol_mm),
        _q(d, tol_mm),
        _q(h, tol_mm),
        span,
    )


def canonical_arc_key(
    layer: str,
    net: str,
    cx: float,
    cy: float,
    r: float,
    sa: float,
    ea: float,
    w: float,
    *,
    tol_mm: float = 0.005,
    ang_tol_deg: float = 0.1,
) -> tuple[Any, ...]:
    """Return a quantized canonical key for a copper arc (preserving start/end angles)."""
    return (
        "A",
        str(layer),
        str(net or ""),
        _q(w, tol_mm),
        _q(cx, tol_mm),
        _q(cy, tol_mm),
        _q(r, tol_mm),
        _qa(sa, ang_tol_deg),
        _qa(ea, ang_tol_deg),
    )


def _canonical_ring(
    pts: Sequence[Sequence[float]],
    tol_mm: float,
) -> tuple[tuple[int, int], ...]:
    raw = [(_q(p[0], tol_mm), _q(p[1], tol_mm)) for p in pts]
    if not raw:
        return ()
    # Collapse consecutive duplicates and closing duplicate
    ring: list[tuple[int, int]] = []
    for pt in raw:
        if not ring or ring[-1] != pt:
            ring.append(pt)
    if len(ring) > 1 and ring[-1] == ring[0]:
        ring.pop()
    if not ring:
        return ()

    def _rotate_min(seq: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
        n = len(seq)
        min_v = min(seq)
        cands = [
            tuple(seq[i:] + seq[:i])
            for i in range(n)
            if seq[i] == min_v
        ]
        return min(cands)

    fwd = _rotate_min(ring)
    rev = _rotate_min(list(reversed(ring)))
    return min(fwd, rev)


def canonical_region_key(
    layer: str,
    net: str,
    pts: Sequence[Sequence[float]],
    *,
    tol_mm: float = 0.005,
) -> tuple[Any, ...]:
    """Return a cyclic- and winding-invariant quantized canonical key for a copper region."""
    return ("R", str(layer), str(net or ""), _canonical_ring(pts, tol_mm))


# ---------------------------------------------------------------------------
# Unified Extraction (supports both board.json compact lists & route dicts)
# ---------------------------------------------------------------------------


def _extract_primitives(
    source: dict[str, Any] | None,
    *,
    tol_mm: float = 0.005,
    skip_nets: set[str] | None = None,
    include_nets: set[str] | None = None,
) -> dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]]:
    """Extract normalized ``(key, primitive_dict)`` lists for tracks/vias/arcs/regions."""
    data = _unwrap_route(source)
    skip = set(skip_nets or set())

    def _keep(net: str) -> bool:
        if net in skip:
            return False
        if include_nets is not None and net not in include_nets:
            return False
        return True

    out: dict[str, list[tuple[tuple[Any, ...], dict[str, Any]]]] = {
        "tracks": [],
        "vias": [],
        "arcs": [],
        "regions": [],
    }

    # Tracks (and embedded arc segments inside track["segs"] when present)
    for t in data.get("tracks", []):
        if isinstance(t, dict):
            layer = str(t["layer"])
            net = str(t.get("net") or "")
            if not _keep(net):
                continue
            w = float(t["w"])
            segs = t.get("segs")
            if segs:
                for sg in segs:
                    if not sg:
                        continue
                    if sg[0] == "L" and len(sg) >= 5:
                        x1, y1, x2, y2 = float(sg[1]), float(sg[2]), float(sg[3]), float(sg[4])
                        if math.hypot(x2 - x1, y2 - y1) < 1e-6:
                            continue
                        k = canonical_track_key(layer, net, x1, y1, x2, y2, w, tol_mm=tol_mm)
                        out["tracks"].append(
                            (k, {"kind": "track", "layer": layer, "net": net, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": w})
                        )
                    elif sg[0] == "A" and len(sg) >= 6:
                        cx, cy, r, a0, a1 = (
                            float(sg[1]),
                            float(sg[2]),
                            float(sg[3]),
                            float(sg[4]),
                            float(sg[5]),
                        )
                        # Arcify segs store radians; convert to degrees when in radian range
                        if max(abs(a0), abs(a1)) <= 2.0 * math.pi + 1e-3:
                            sa_r, ea_r = (a0, a1) if a1 > a0 else (a1, a0)
                            sa = math.degrees(sa_r) % 360.0
                            ea = math.degrees(ea_r) % 360.0
                        else:
                            sa, ea = a0 % 360.0, a1 % 360.0
                        k = canonical_arc_key(layer, net, cx, cy, r, sa, ea, w, tol_mm=tol_mm)
                        out["arcs"].append(
                            (k, {"kind": "arc", "layer": layer, "net": net, "cx": cx, "cy": cy, "r": r, "sa": sa, "ea": ea, "w": w})
                        )
            else:
                pts = t.get("pts", [])
                for p0, p1 in zip(pts, pts[1:]):
                    x1, y1 = float(p0[0]), float(p0[1])
                    x2, y2 = float(p1[0]), float(p1[1])
                    if math.hypot(x2 - x1, y2 - y1) < 1e-6:
                        continue
                    k = canonical_track_key(layer, net, x1, y1, x2, y2, w, tol_mm=tol_mm)
                    out["tracks"].append(
                        (k, {"kind": "track", "layer": layer, "net": net, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": w})
                    )
        elif len(t) >= 7:
            layer, net = str(t[0]), str(t[1] or "")
            if not _keep(net):
                continue
            x1, y1, x2, y2, w = float(t[2]), float(t[3]), float(t[4]), float(t[5]), float(t[6])
            if math.hypot(x2 - x1, y2 - y1) < 1e-6:
                continue
            k = canonical_track_key(layer, net, x1, y1, x2, y2, w, tol_mm=tol_mm)
            out["tracks"].append(
                (k, {"kind": "track", "layer": layer, "net": net, "x1": x1, "y1": y1, "x2": x2, "y2": y2, "w": w})
            )

    # Top-level arcs (sa, ea in degrees)
    for a in data.get("arcs", []):
        if isinstance(a, dict):
            layer, net = str(a["layer"]), str(a.get("net") or "")
            if not _keep(net):
                continue
            cx, cy, r = float(a["cx"]), float(a["cy"]), float(a["r"])
            sa, ea, w = float(a["sa"]) % 360.0, float(a["ea"]) % 360.0, float(a["w"])
        elif len(a) >= 8:
            layer, net = str(a[0]), str(a[1] or "")
            if not _keep(net):
                continue
            cx, cy, r = float(a[2]), float(a[3]), float(a[4])
            sa, ea, w = float(a[5]) % 360.0, float(a[6]) % 360.0, float(a[7])
        else:
            continue
        k = canonical_arc_key(layer, net, cx, cy, r, sa, ea, w, tol_mm=tol_mm)
        out["arcs"].append(
            (k, {"kind": "arc", "layer": layer, "net": net, "cx": cx, "cy": cy, "r": r, "sa": sa, "ea": ea, "w": w})
        )

    # Vias
    for v in data.get("vias", []):
        if isinstance(v, dict):
            net = str(v.get("net") or "")
            if not _keep(net):
                continue
            x, y = float(v["x"]), float(v["y"])
            d = float(v.get("d", v.get("dia", 0.30)))
            h = float(v.get("h", v.get("hole", v.get("drill", 0.15))))
            l1 = str(v.get("l1", "TOP"))
            l2 = str(v.get("l2", "BOT"))
        elif len(v) >= 5:
            net = str(v[4] or "")
            if not _keep(net):
                continue
            x, y, d, h = float(v[0]), float(v[1]), float(v[2]), float(v[3])
            l1 = str(v[5]) if len(v) > 5 else "TOP"
            l2 = str(v[6]) if len(v) > 6 else "BOT"
        else:
            continue
        k = canonical_via_key(net, x, y, d, h, l1=l1, l2=l2, tol_mm=tol_mm)
        out["vias"].append(
            (k, {"kind": "via", "net": net, "x": x, "y": y, "d": d, "h": h, "l1": l1, "l2": l2})
        )

    # Regions
    for reg in data.get("regions", []):
        if isinstance(reg, dict):
            layer, net = str(reg["layer"]), str(reg.get("net") or "")
            if not _keep(net):
                continue
            pts = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in reg.get("pts", [])]
        elif len(reg) >= 3:
            layer, net = str(reg[0]), str(reg[1] or "")
            if not _keep(net):
                continue
            pts = [[round(float(p[0]), 4), round(float(p[1]), 4)] for p in reg[2]]
        else:
            continue
        if len(pts) < 3:
            continue
        k = canonical_region_key(layer, net, pts, tol_mm=tol_mm)
        out["regions"].append(
            (k, {"kind": "region", "layer": layer, "net": net, "pts": pts})
        )

    return out


def _multiset_diff(
    src_items: list[tuple[tuple[Any, ...], dict[str, Any]]],
    dst_items: list[tuple[tuple[Any, ...], dict[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Compute multiset diff ``(added_in_dst, deleted_from_src, unchanged_count)``."""
    src_map: dict[tuple[Any, ...], list[dict[str, Any]]] = collections.defaultdict(list)
    dst_map: dict[tuple[Any, ...], list[dict[str, Any]]] = collections.defaultdict(list)
    for k, item in src_items:
        src_map[k].append(item)
    for k, item in dst_items:
        dst_map[k].append(item)

    src_c = collections.Counter({k: len(v) for k, v in src_map.items()})
    dst_c = collections.Counter({k: len(v) for k, v in dst_map.items()})

    unchanged = sum((src_c & dst_c).values())
    added: list[dict[str, Any]] = []
    deleted: list[dict[str, Any]] = []

    for k, cnt in (dst_c - src_c).items():
        added.extend(dst_map[k][:cnt])
    for k, cnt in (src_c - dst_c).items():
        deleted.extend(src_map[k][:cnt])

    return added, deleted, unchanged


def _with_mil_coords(
    item: dict[str, Any],
    origin_mil: Sequence[float],
    ad_layers: dict[str, str],
) -> dict[str, Any]:
    """Augment a mm primitive dict with Altium absolute mil coordinates and AD layer name."""
    ox, oy = float(origin_mil[0]), float(origin_mil[1])
    out = dict(item)
    kind = item["kind"]

    if "layer" in item:
        out["ad_layer"] = ad_layers.get(item["layer"], item["layer"])

    if kind == "track":
        out["x1_mil"] = round(ox + item["x1"] / MIL_MM, 4)
        out["y1_mil"] = round(oy + item["y1"] / MIL_MM, 4)
        out["x2_mil"] = round(ox + item["x2"] / MIL_MM, 4)
        out["y2_mil"] = round(oy + item["y2"] / MIL_MM, 4)
        out["w_mil"] = round(item["w"] / MIL_MM, 4)
    elif kind == "via":
        out["x_mil"] = round(ox + item["x"] / MIL_MM, 4)
        out["y_mil"] = round(oy + item["y"] / MIL_MM, 4)
        out["d_mil"] = round(item["d"] / MIL_MM, 4)
        out["h_mil"] = round(item["h"] / MIL_MM, 4)
        out["ad_l1"] = ad_layers.get(item.get("l1", "TOP"), item.get("l1", "TOP"))
        out["ad_l2"] = ad_layers.get(item.get("l2", "BOT"), item.get("l2", "BOT"))
    elif kind == "arc":
        out["cx_mil"] = round(ox + item["cx"] / MIL_MM, 4)
        out["cy_mil"] = round(oy + item["cy"] / MIL_MM, 4)
        out["r_mil"] = round(item["r"] / MIL_MM, 4)
        out["w_mil"] = round(item["w"] / MIL_MM, 4)
    elif kind == "region":
        out["pts_mil"] = [
            [round(ox + p[0] / MIL_MM, 4), round(oy + p[1] / MIL_MM, 4)]
            for p in item["pts"]
        ]

    return out


# ---------------------------------------------------------------------------
# 1. Detect User Overrides (baseline vs live AD export)
# ---------------------------------------------------------------------------


def detect_user_overrides(
    baseline_board: dict[str, Any],
    live_board: dict[str, Any],
    *,
    skip_nets: set[str] | None = None,
    tol_mm: float = 0.005,
) -> dict[str, Any]:
    """Compare baseline board vs live AD export to detect manual user edits.

    Produces a freeze manifest (``override.json`` format) containing
    ``frozen_nets``, ``user_added``, ``user_deleted``, and ``moved_comps``.
    """
    base_p = _extract_primitives(baseline_board, tol_mm=tol_mm, skip_nets=skip_nets)
    live_p = _extract_primitives(live_board, tol_mm=tol_mm, skip_nets=skip_nets)

    user_added: dict[str, list[dict[str, Any]]] = {}
    user_deleted: dict[str, list[dict[str, Any]]] = {}
    frozen: set[str] = set()
    total_added = 0
    total_deleted = 0

    for kind in ("tracks", "vias", "arcs", "regions"):
        added, deleted, _unchanged = _multiset_diff(base_p[kind], live_p[kind])
        user_added[kind] = added
        user_deleted[kind] = deleted
        total_added += len(added)
        total_deleted += len(deleted)
        for item in added:
            if item.get("net"):
                frozen.add(item["net"])
        for item in deleted:
            if item.get("net"):
                frozen.add(item["net"])

    # Detect manual component moves/rotations/flips in AD
    moved_comps: list[dict[str, Any]] = []
    base_comps = baseline_board.get("comps", {})
    live_comps = live_board.get("comps", {})
    for ref in sorted(set(base_comps.keys()) & set(live_comps.keys())):
        bc = base_comps[ref]
        lc = live_comps[ref]
        dx = abs(float(lc.get("x", 0.0)) - float(bc.get("x", 0.0)))
        dy = abs(float(lc.get("y", 0.0)) - float(bc.get("y", 0.0)))
        drot = abs((float(lc.get("rot", 0.0)) - float(bc.get("rot", 0.0))) % 360.0)
        drot = min(drot, 360.0 - drot)
        side_chg = str(lc.get("side", "TOP")).upper() != str(bc.get("side", "TOP")).upper()
        if dx > tol_mm or dy > tol_mm or drot > 0.1 or side_chg:
            moved_comps.append(
                {
                    "ref": ref,
                    "from": {"x": bc.get("x", 0.0), "y": bc.get("y", 0.0), "rot": bc.get("rot", 0.0), "side": bc.get("side", "TOP")},
                    "to": {"x": lc.get("x", 0.0), "y": lc.get("y", 0.0), "rot": lc.get("rot", 0.0), "side": lc.get("side", "TOP")},
                }
            )

    return {
        "frozen_nets": sorted(frozen),
        "user_added": user_added,
        "user_deleted": user_deleted,
        "moved_comps": moved_comps,
        "summary": {
            "frozen_net_count": len(frozen),
            "added_count": total_added,
            "deleted_count": total_deleted,
            "moved_comp_count": len(moved_comps),
        },
    }


def save_override_manifest(manifest: dict[str, Any], path: str | Path) -> Path:
    """Persist an override manifest to ``override.json`` atomically."""
    dst = Path(path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(dst)
    return dst


def load_override_manifest(path: str | Path) -> dict[str, Any]:
    """Load a previously saved ``override.json`` manifest."""
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 2. Plan Atomic Writeback (mm + Altium absolute mils, GND & override safe)
# ---------------------------------------------------------------------------


def merge_effective_route(
    live_board: dict[str, Any],
    target_route: dict[str, Any] | None,
) -> dict[str, Any]:
    """Build effective desired copper state when ``replace_nets`` or ``drop_ad`` is used.

    - Nets in ``replace_nets`` drop all baseline ``live_board`` primitives and keep
      only primitives drawn in ``target_route``.
    - Nets NOT in ``replace_nets`` (e.g. multi-drop power rails in a partial ECO)
      retain all baseline ``live_board`` primitives EXCEPT indices explicitly listed
      in ``drop_ad`` (``tracks``, ``vias``, ``arcs``, ``regions``), plus any newly
      drawn primitives in ``target_route``.
    - When neither ``replace_nets`` nor ``drop_ad`` is present, ``target_route`` is
      treated as a full-board target and returned as-is.
    """
    rt = _unwrap_route(target_route)
    replace_nets = {str(n) for n in rt.get("replace_nets", []) if n}
    drop_raw = rt.get("drop_ad") if isinstance(rt.get("drop_ad"), dict) else {}
    drop_sets = {
        k: {int(i) for i in drop_raw.get(k, [])}
        for k in ("tracks", "vias", "arcs", "regions")
    }
    has_drop = any(bool(s) for s in drop_sets.values())
    if not replace_nets and not has_drop:
        return rt

    def _net_of(kind: str, row: Any) -> str:
        if isinstance(row, dict):
            return str(row.get("net") or "")
        if kind == "vias" and len(row) >= 5:
            return str(row[4] or "")
        if len(row) >= 2:
            return str(row[1] or "")
        return ""

    merged: dict[str, Any] = {
        "tracks": [],
        "vias": [],
        "arcs": [],
        "regions": [],
    }
    for kind in ("tracks", "vias", "arcs", "regions"):
        dset = drop_sets[kind]
        for idx, row in enumerate(live_board.get(kind, [])):
            net = _net_of(kind, row)
            if net in replace_nets or idx in dset:
                continue
            merged[kind].append(row)
        merged[kind].extend(rt.get(kind, []))
    return merged


def plan_writeback(
    live_board: dict[str, Any],
    target_route: dict[str, Any],
    *,
    overrides: dict[str, Any] | None = None,
    protect_gnd: bool = True,
    authorize_gnd: bool = False,
    tol_mm: float = 0.005,
) -> dict[str, Any]:
    """Compute minimal atomic writeback diff from ``live_board`` to ``target_route``.

    - Supports both full-board replacement routes and selective partial ECOs using
      ``replace_nets`` + ``drop_ad`` (never ripping up retained multi-drop power
      copper on non-replaced nets).
    - Strictly preserves all nets listed in ``overrides["frozen_nets"]``.
    - Strictly skips ``GND`` unless ``authorize_gnd=True`` or ``protect_gnd=False``.
    - Emits every add/del primitive with both mm and Altium absolute mil coordinates
      using ``live_board["origin_mil"]``.
    """
    rt = _unwrap_route(target_route)
    origin_mil = list(live_board.get("origin_mil") or [0.0, 0.0])
    ad_layers = _layer_map(live_board)

    frozen_nets = {str(n) for n in (overrides or {}).get("frozen_nets", []) if n}
    gnd_protected = bool(protect_gnd) and not bool(authorize_gnd)

    replace_nets = {str(n) for n in rt.get("replace_nets", []) if n}
    drop_raw = rt.get("drop_ad") if isinstance(rt.get("drop_ad"), dict) else {}
    drop_sets = {
        k: {int(i) for i in drop_raw.get(k, [])}
        for k in ("tracks", "vias", "arcs", "regions")
    }
    has_drop = any(bool(s) for s in drop_sets.values())

    # Extract raw primitives to inspect which nets exist and compute exact multiset diff
    raw_live = _extract_primitives(live_board, tol_mm=tol_mm)
    raw_explicit_target = _extract_primitives(rt, tol_mm=tol_mm)
    eff_target_dict = merge_effective_route(live_board, rt)
    raw_target = (
        _extract_primitives(eff_target_dict, tol_mm=tol_mm)
        if (replace_nets or has_drop)
        else raw_explicit_target
    )

    live_nets = {
        item["net"]
        for kind in ("tracks", "vias", "arcs", "regions")
        for _k, item in raw_live[kind]
        if item.get("net")
    }
    explicit_target_nets = {
        item["net"]
        for kind in ("tracks", "vias", "arcs", "regions")
        for _k, item in raw_explicit_target[kind]
        if item.get("net")
    }
    dropped_nets: set[str] = set()
    if has_drop:
        for kind in ("tracks", "vias", "arcs", "regions"):
            rows = live_board.get(kind, [])
            for idx in drop_sets[kind]:
                if 0 <= idx < len(rows):
                    row = rows[idx]
                    net = (
                        str(row.get("net") or "")
                        if isinstance(row, dict)
                        else (str(row[4] or "") if kind == "vias" and len(row) >= 5 else (str(row[1] or "") if len(row) >= 2 else ""))
                    )
                    if net:
                        dropped_nets.add(net)

    if replace_nets or has_drop:
        scoped_nets = replace_nets | explicit_target_nets | dropped_nets
    else:
        scoped_nets = live_nets | explicit_target_nets

    skipped_frozen: set[str] = set()
    skipped_gnd = False
    active_nets: set[str] = set()

    for net in scoped_nets:
        if net in frozen_nets:
            skipped_frozen.add(net)
            continue
        if gnd_protected and _is_gnd(net):
            skipped_gnd = True
            continue
        active_nets.add(net)

    # Filter extracted lists to active_nets only
    plan: dict[str, Any] = {
        "origin_mil": [round(float(origin_mil[0]), 4), round(float(origin_mil[1]), 4)],
        "add_tracks": [],
        "del_tracks": [],
        "add_vias": [],
        "del_vias": [],
        "add_arcs": [],
        "del_arcs": [],
        "add_regions": [],
        "del_regions": [],
        "skipped_frozen_nets": sorted(skipped_frozen),
        "skipped_gnd": skipped_gnd,
    }

    total_unchanged = 0
    for kind in ("tracks", "vias", "arcs", "regions"):
        l_sub = [(k, it) for k, it in raw_live[kind] if it.get("net") in active_nets]
        t_sub = [(k, it) for k, it in raw_target[kind] if it.get("net") in active_nets]
        added, deleted, unchanged = _multiset_diff(l_sub, t_sub)
        total_unchanged += unchanged
        plan[f"add_{kind}"] = [_with_mil_coords(it, origin_mil, ad_layers) for it in added]
        plan[f"del_{kind}"] = [_with_mil_coords(it, origin_mil, ad_layers) for it in deleted]

    plan["summary"] = {
        "add": {k: len(plan[f"add_{k}"]) for k in ("tracks", "vias", "arcs", "regions")},
        "del": {k: len(plan[f"del_{k}"]) for k in ("tracks", "vias", "arcs", "regions")},
        "unchanged": total_unchanged,
    }
    return plan


# ---------------------------------------------------------------------------
# 3. Post-Writeback Readback Verification (hard diff == (0, 0) gate)
# ---------------------------------------------------------------------------


def _angle_diff_deg(a: float, b: float) -> float:
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def _primitives_close(a: dict[str, Any], b: dict[str, Any], tol_mm: float) -> bool:
    """Direct Euclidean tolerance comparison (avoids quantization bin-edge false misses)."""
    if a["kind"] != b["kind"] or a.get("net") != b.get("net"):
        return False
    kind = a["kind"]
    if kind == "track":
        if a["layer"] != b["layer"] or abs(a["w"] - b["w"]) > tol_mm:
            return False
        d_same = max(
            math.hypot(a["x1"] - b["x1"], a["y1"] - b["y1"]),
            math.hypot(a["x2"] - b["x2"], a["y2"] - b["y2"]),
        )
        d_swap = max(
            math.hypot(a["x1"] - b["x2"], a["y1"] - b["y2"]),
            math.hypot(a["x2"] - b["x1"], a["y2"] - b["y1"]),
        )
        return min(d_same, d_swap) <= tol_mm
    if kind == "via":
        span_a = tuple(sorted((a.get("l1", "TOP"), a.get("l2", "BOT"))))
        span_b = tuple(sorted((b.get("l1", "TOP"), b.get("l2", "BOT"))))
        return (
            span_a == span_b
            and math.hypot(a["x"] - b["x"], a["y"] - b["y"]) <= tol_mm
            and abs(a["d"] - b["d"]) <= tol_mm
            and abs(a["h"] - b["h"]) <= tol_mm
        )
    if kind == "arc":
        return (
            a["layer"] == b["layer"]
            and abs(a["w"] - b["w"]) <= tol_mm
            and math.hypot(a["cx"] - b["cx"], a["cy"] - b["cy"]) <= tol_mm
            and abs(a["r"] - b["r"]) <= tol_mm
            and _angle_diff_deg(a["sa"], b["sa"]) <= 0.25
            and _angle_diff_deg(a["ea"], b["ea"]) <= 0.25
        )
    if kind == "region":
        if a["layer"] != b["layer"]:
            return False
        pa = list(a["pts"])
        pb = list(b["pts"])
        if len(pa) > 1 and math.hypot(pa[0][0] - pa[-1][0], pa[0][1] - pa[-1][1]) <= tol_mm:
            pa = pa[:-1]
        if len(pb) > 1 and math.hypot(pb[0][0] - pb[-1][0], pb[0][1] - pb[-1][1]) <= tol_mm:
            pb = pb[:-1]
        if len(pa) != len(pb) or not pa:
            return False
        n = len(pa)
        for seq in (pb, list(reversed(pb))):
            for shift in range(n):
                if all(
                    math.hypot(pa[i][0] - seq[(i + shift) % n][0], pa[i][1] - seq[(i + shift) % n][1]) <= tol_mm
                    for i in range(n)
                ):
                    return True
        return False
    return False


def verify_readback(
    expected_route: dict[str, Any],
    readback_board: dict[str, Any],
    *,
    nets: set[str] | None = None,
    tol_mm: float = 0.01,
) -> dict[str, Any]:
    """Compare post-writeback readback against expected copper.

    Returns ``{"ok": bool, "missing": [...], "extra": [...], "diff": (n_missing, n_extra), "by_kind": {...}}``
    so callers can enforce ``result["diff"] == (0, 0)`` as a hard gate.
    """
    include_nets = set(nets) if nets is not None else None
    exp_p = _extract_primitives(expected_route, tol_mm=tol_mm, include_nets=include_nets)
    got_p = _extract_primitives(readback_board, tol_mm=tol_mm, include_nets=include_nets)

    missing_all: list[dict[str, Any]] = []
    extra_all: list[dict[str, Any]] = []
    by_kind: dict[str, dict[str, int]] = {}

    for kind in ("tracks", "vias", "arcs", "regions"):
        extra_raw, missing_raw, _matched = _multiset_diff(exp_p[kind], got_p[kind])

        # Second-pass Euclidean matching for any residuals straddling quantization bin edges
        rem_missing: list[dict[str, Any]] = []
        used_extra: set[int] = set()
        for m_item in missing_raw:
            matched_idx = None
            for idx_e, e_item in enumerate(extra_raw):
                if idx_e in used_extra:
                    continue
                if _primitives_close(m_item, e_item, tol_mm):
                    matched_idx = idx_e
                    break
            if matched_idx is not None:
                used_extra.add(matched_idx)
            else:
                rem_missing.append(m_item)
        rem_extra = [e for idx_e, e in enumerate(extra_raw) if idx_e not in used_extra]

        missing_all.extend(rem_missing)
        extra_all.extend(rem_extra)
        by_kind[kind] = {
            "expected": len(exp_p[kind]),
            "readback": len(got_p[kind]),
            "missing": len(rem_missing),
            "extra": len(rem_extra),
        }

    return {
        "ok": len(missing_all) == 0 and len(extra_all) == 0,
        "missing": missing_all,
        "extra": extra_all,
        "diff": (len(missing_all), len(extra_all)),
        "by_kind": by_kind,
    }


# ---------------------------------------------------------------------------
# 4. Live Altium MCP Adapter Hook (decoupled from COM)
# ---------------------------------------------------------------------------


class MCPToolCaller(Protocol):
    """Callable protocol matching an ``eda-agent`` / Altium MCP tool dispatcher."""

    def __call__(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class AltiumSyncAdapter:
    """Clean transport adapter bridging an offline writeback plan to live Altium MCP tools.

    Live mutation requires ``confirm=True`` so callers can never mutate an open
    PcbDoc accidentally during dry-run verification.
    """

    def __init__(self, call_tool: Callable[[str, dict[str, Any]], dict[str, Any]]) -> None:
        self._call = call_tool

    def apply_plan(
        self,
        plan: dict[str, Any],
        *,
        confirm: bool = False,
        backup_path: str | None = None,
    ) -> dict[str, Any]:
        """Execute a planned writeback diff via injected MCP tool calls."""
        if not confirm:
            raise RuntimeError(
                "Refusing to mutate live Altium document without confirm=True."
            )

        log: dict[str, Any] = {
            "backup": None,
            "deleted": {"tracks": 0, "arcs": 0, "vias": 0, "regions": 0},
            "added": {"tracks": 0, "arcs": 0, "vias": 0, "regions": 0},
            "responses": [],
        }

        if backup_path:
            resp = self._call("pcb_save_copy_as", {"file_path": backup_path})
            log["backup"] = resp

        # 1. Delete obsolete copper primitives
        for kind, obj_type in (
            ("tracks", "eTrackObject"),
            ("arcs", "eArcObject"),
            ("vias", "eViaObject"),
            ("regions", "eRegionObject"),
        ):
            items = plan.get(f"del_{kind}", [])
            if items:
                resp = self._call(
                    "pcb_delete_object",
                    {"object_type": obj_type, "items": items},
                )
                log["deleted"][kind] = len(items)
                log["responses"].append({"op": f"del_{kind}", "response": resp})

        # 2. Place new tracks in batch (Altium absolute mil coordinates)
        add_tracks = plan.get("add_tracks", [])
        if add_tracks:
            resp = self._call(
                "pcb_place_tracks",
                {
                    "tracks": [
                        {
                            "x1": f"{t['x1_mil']}mil",
                            "y1": f"{t['y1_mil']}mil",
                            "x2": f"{t['x2_mil']}mil",
                            "y2": f"{t['y2_mil']}mil",
                            "width": f"{t['w_mil']}mil",
                            "layer": t["ad_layer"],
                            "net": t["net"],
                        }
                        for t in add_tracks
                    ]
                },
            )
            log["added"]["tracks"] = len(add_tracks)
            log["responses"].append({"op": "add_tracks", "response": resp})

        # 3. Place new arcs
        add_arcs = plan.get("add_arcs", [])
        for arc in add_arcs:
            resp = self._call(
                "pcb_place_arc",
                {
                    "x": f"{arc['cx_mil']}mil",
                    "y": f"{arc['cy_mil']}mil",
                    "radius": f"{arc['r_mil']}mil",
                    "start_angle": arc["sa"],
                    "end_angle": arc["ea"],
                    "width": f"{arc['w_mil']}mil",
                    "layer": arc["ad_layer"],
                    "net": arc["net"],
                },
            )
            log["added"]["arcs"] += 1
            log["responses"].append({"op": "add_arc", "response": resp})

        # 4. Place new vias in batch
        add_vias = plan.get("add_vias", [])
        if add_vias:
            resp = self._call(
                "pcb_place_vias",
                {
                    "vias": [
                        {
                            "x": f"{v['x_mil']}mil",
                            "y": f"{v['y_mil']}mil",
                            "diameter": f"{v['d_mil']}mil",
                            "hole_size": f"{v['h_mil']}mil",
                            "net": v["net"],
                        }
                        for v in add_vias
                    ]
                },
            )
            log["added"]["vias"] = len(add_vias)
            log["responses"].append({"op": "add_vias", "response": resp})

        # 5. Place new solid copper regions
        add_regions = plan.get("add_regions", [])
        for reg in add_regions:
            resp = self._call(
                "pcb_place_region",
                {
                    "vertices": [
                        {"x": f"{p[0]}mil", "y": f"{p[1]}mil"}
                        for p in reg["pts_mil"]
                    ],
                    "layer": reg["ad_layer"],
                    "net": reg["net"],
                },
            )
            log["added"]["regions"] += 1
            log["responses"].append({"op": "add_region", "response": resp})

        return log
