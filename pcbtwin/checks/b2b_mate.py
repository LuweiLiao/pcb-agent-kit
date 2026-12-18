"""3D assembly world-coordinate board-to-board (B2B) & castellated pad-mating verifier.

Catches board-bricking connector footprint defects that 0/0 single-board DRC and 3D STEP
plastic housing interference checks completely miss:
- Single-axis mirrored B2B footprints (e.g., stale cached board footprint or height-variant
  pad-numbering mirror where symmetric housings mate with 0.0000 mm^3 interference while
  power and GND pins dead-short across rows);
- Inter-connector spacing or rotation drift between carrier and daughterboard;
- Pin-by-pin GND / power-rail / net mismatches in true mated 3D assembly coordinates.
"""
from __future__ import annotations

import math
import re
from typing import Any

_DEFAULT_GND_NETS = {"GND", "PGND", "AGND", "DGND", "HGND", "GNDA", "GNDPWR"}
_EMPTY_NETS = {"", "NC", "NO_NET", "<NO_NET>", "UNCONNECTED"}

_PLUG_MPN_RE = re.compile(
    r"(?:\b(?:DF40|DF12|BM2\d|FH12|WP\d+)[A-Z0-9().-]*-\d+DP\b|\bAXK6[A-Z0-9-]+\b)",
    re.IGNORECASE,
)
_RECEPTACLE_MPN_RE = re.compile(
    r"(?:\b(?:DF40|DF12|BM2\d|FH12|WP\d+)[A-Z0-9().-]*-\d+DS\b|\bAXK5[A-Z0-9-]+\b)",
    re.IGNORECASE,
)
_PLUG_WORD_RE = re.compile(r"\b(?:PLUG|HEADER)\b", re.IGNORECASE)
_RECEPTACLE_WORD_RE = re.compile(r"\b(?:RECEPTACLE|SOCKET)\b", re.IGNORECASE)


def classify_b2b_gender(comp: dict[str, Any]) -> str | None:
    """Classify a B2B connector component dictionary as ``'plug'``, ``'receptacle'``, or ``None``."""
    fields: list[str] = []
    for k in ("gender", "mpn", "part", "manufacturer_part", "val", "value", "comment", "fp", "footprint", "package", "desc", "description"):
        v = comp.get(k)
        if isinstance(v, str) and v.strip():
            fields.append(v.strip())
    params = comp.get("params") or comp.get("properties")
    if isinstance(params, dict):
        for k, v in params.items():
            if isinstance(v, str) and v.strip() and any(
                tok in k.lower() for tok in ("part", "mpn", "comment", "value", "desc", "gender")
            ):
                fields.append(v.strip())
    blob = " | ".join(fields)
    if not blob:
        return None
    has_plug_mpn = bool(_PLUG_MPN_RE.search(blob))
    has_rec_mpn = bool(_RECEPTACLE_MPN_RE.search(blob))
    if has_plug_mpn and not has_rec_mpn:
        return "plug"
    if has_rec_mpn and not has_plug_mpn:
        return "receptacle"
    has_plug_w = bool(_PLUG_WORD_RE.search(blob))
    has_rec_w = bool(_RECEPTACLE_WORD_RE.search(blob))
    if has_plug_w and not has_rec_w:
        return "plug"
    if has_rec_w and not has_plug_w:
        return "receptacle"
    return None


def _is_power_like(net: str, explicit_power: set[str]) -> bool:
    if net in explicit_power:
        return True
    up = net.upper()
    if up in _DEFAULT_GND_NETS or up in _EMPTY_NETS:
        return False
    return up.startswith(("+3V3", "+5V", "+12V", "+11V", "VDD", "VCC", "VBAT", "VBUS", "VIN"))


def _pre_mirror_point(x: float, y: float, mount: str) -> tuple[float, float]:
    if mount == "top-to-bottom":
        return (x, y)
    if mount == "face-to-face-x":
        return (-x, y)
    if mount == "face-to-face-y":
        return (x, -y)
    raise ValueError(f"Unsupported mount mode: {mount!r}")


def _pre_mirror_rot(rot_deg: float, mount: str) -> float:
    if mount == "top-to-bottom":
        return rot_deg
    if mount == "face-to-face-x":
        return (180.0 - rot_deg) % 360.0
    if mount == "face-to-face-y":
        return (-rot_deg) % 360.0
    raise ValueError(f"Unsupported mount mode: {mount!r}")


def _select_comp_pads(
    board: dict[str, Any],
    ref: str,
    *,
    include_mounting: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    comps = board.get("comps", {})
    if ref not in comps:
        raise KeyError(f"Connector {ref!r} not found in board components")
    comp = comps[ref]
    raw_pads = list(comp.get("pads", []))
    if not include_mounting:
        num_pads = [
            p
            for p in raw_pads
            if str(p.get("pin", "")).isdigit() and int(str(p.get("pin"))) > 0
        ]
        if len(num_pads) >= 2:
            return comp, num_pads
    return comp, raw_pads


def _centroid(pads: list[dict[str, Any]]) -> tuple[float, float]:
    if not pads:
        raise ValueError("Connector has zero pads to match")
    n = float(len(pads))
    return (
        sum(float(p["ax"]) for p in pads) / n,
        sum(float(p["ay"]) for p in pads) / n,
    )


def _detect_dual_row_axes(
    pads: list[dict[str, Any]],
    cx: float,
    cy: float,
) -> tuple[tuple[float, float], tuple[float, float]] | None:
    """Return (pitch_unit, row_unit) if pads form a 2-row dual-inline connector, else None."""
    if len(pads) < 6 or (len(pads) % 2) != 0:
        return None
    # Principal orthogonal axes via 2x2 covariance matrix
    sxx = syy = sxy = 0.0
    for p in pads:
        dx = float(p["ax"]) - cx
        dy = float(p["ay"]) - cy
        sxx += dx * dx
        syy += dy * dy
        sxy += dx * dy
    trace = sxx + syy
    det = sxx * syy - sxy * sxy
    disc = max(0.0, trace * trace / 4.0 - det)
    lam1 = trace / 2.0 + math.sqrt(disc)
    if abs(sxy) > 1e-9:
        ux, uy = lam1 - syy, sxy
    elif sxx >= syy:
        ux, uy = 1.0, 0.0
    else:
        ux, uy = 0.0, 1.0
    norm = math.hypot(ux, uy)
    e1 = (ux / norm, uy / norm)
    e2 = (-e1[1], e1[0])

    # Test both (pitch=e1, row=e2) for long headers and (pitch=e2, row=e1) for short wide headers:
    # the true row-separation axis has two tight symmetric clusters (+r0 and -r0), while the
    # true pitch axis has N/2 >= 3 distinct pin positions.
    half_n = len(pads) // 2
    for pitch_ax, row_ax in ((e1, e2), (e2, e1)):
        row_vals = [(float(p["ax"]) - cx) * row_ax[0] + (float(p["ay"]) - cy) * row_ax[1] for p in pads]
        pos = [v for v in row_vals if v > 0.0]
        neg = [v for v in row_vals if v < 0.0]
        if len(pos) != half_n or len(neg) != half_n:
            continue
        pos_mean = sum(pos) / half_n
        neg_mean = sum(neg) / half_n
        row_span = pos_mean - neg_mean
        if row_span < 0.3:
            continue
        if max(abs(v - pos_mean) for v in pos) > 0.08 * row_span:
            continue
        if max(abs(v - neg_mean) for v in neg) > 0.08 * row_span:
            continue
        pitch_vals = [
            round((float(p["ax"]) - cx) * pitch_ax[0] + (float(p["ay"]) - cy) * pitch_ax[1], 2)
            for p in pads
        ]
        if len(set(pitch_vals)) >= 3:
            return pitch_ax, row_ax
    return None


def check_b2b_mate(
    base_board: dict[str, Any],
    mate_board: dict[str, Any],
    pairs: list[tuple[str, str]],
    *,
    mount: str = "top-to-bottom",
    angle_deg: float | None = None,
    gnd_nets: set[str] | None = None,
    power_nets: set[str] | None = None,
    require_identical_nets: bool = False,
    pitch_tol_mm: float = 0.15,
    centroid_tol_mm: float = 0.25,
    include_mounting: bool = False,
    check_gender: bool = True,
) -> dict[str, Any]:
    """Verify physical 3D world-coordinate pin-by-pin mating across two board twins.

    Parameters
    ----------
    base_board, mate_board:
        Parsed ``board.json`` dictionaries (from Altium or EasyEDA Pro).
    pairs:
        List of ``(base_connector_ref, mate_connector_ref)`` tuples.
    mount:
        ``"top-to-bottom"`` when both boards face ``+Z`` up (e.g. daughterboard mounted
        component-side-up with bottom plug mating into carrier top receptacle -> pure 2D
        rigid rotation+translation ``det = +1``); ``"face-to-face-x"`` or ``"face-to-face-y"``
        when the mate board is flipped upside-down onto the base board (``det = -1``).
    """
    if not pairs:
        raise ValueError("At least one connector pair (base_ref:mate_ref) is required")

    gnds = _DEFAULT_GND_NETS if gnd_nets is None else set(gnd_nets)
    pwrs = set(power_nets or set())

    pair_data = []
    for b_ref, m_ref in pairs:
        b_comp, b_pads = _select_comp_pads(base_board, b_ref, include_mounting=include_mounting)
        m_comp, m_pads = _select_comp_pads(mate_board, m_ref, include_mounting=include_mounting)
        b_ctr = _centroid(b_pads)
        m_pre_pads = []
        for p in m_pads:
            px, py = _pre_mirror_point(float(p["ax"]), float(p["ay"]), mount)
            m_pre_pads.append({**p, "_px": px, "_py": py})
        m_ctr = (
            sum(p["_px"] for p in m_pre_pads) / float(len(m_pre_pads)),
            sum(p["_py"] for p in m_pre_pads) / float(len(m_pre_pads)),
        )
        pair_data.append((b_ref, m_ref, b_comp, b_pads, b_ctr, m_comp, m_pre_pads, m_ctr))

    anchor_b = pair_data[0][4]
    anchor_m = pair_data[0][7]
    if angle_deg is not None:
        ang = math.radians(float(angle_deg))
    elif len(pair_data) >= 2:
        dx_b = pair_data[1][4][0] - anchor_b[0]
        dy_b = pair_data[1][4][1] - anchor_b[1]
        dx_m = pair_data[1][7][0] - anchor_m[0]
        dy_m = pair_data[1][7][1] - anchor_m[1]
        ang = math.atan2(dy_b, dx_b) - math.atan2(dy_m, dx_m)
    else:
        b_rot = float(pair_data[0][2].get("rot", 0.0))
        m_rot = _pre_mirror_rot(float(pair_data[0][5].get("rot", 0.0)), mount)
        ang = math.radians(b_rot - m_rot)

    ca, sa = math.cos(ang), math.sin(ang)

    def _to_base_frame(px: float, py: float) -> tuple[float, float]:
        rx = ca * (px - anchor_m[0]) - sa * (py - anchor_m[1]) + anchor_b[0]
        ry = sa * (px - anchor_m[0]) + ca * (py - anchor_m[1]) + anchor_b[1]
        return rx, ry

    violations: list[dict[str, Any]] = []
    pair_reports: list[dict[str, Any]] = []
    total_pins = 0
    max_pitch_err = 0.0
    max_centroid_err = 0.0

    for b_ref, m_ref, _bc, b_pads, b_ctr, _mc, m_pre_pads, m_ctr in pair_data:
        b_gender = classify_b2b_gender(_bc)
        m_gender = classify_b2b_gender(_mc)
        if check_gender and b_gender is not None and m_gender is not None and b_gender == m_gender:
            violations.append(
                {
                    "kind": "SAME_GENDER_B2B_PAIR",
                    "pair": f"{b_ref}<->{m_ref}",
                    "base_gender": b_gender,
                    "mate_gender": m_gender,
                    "detail": (
                        f"Both mated B2B connectors resolve to the same gender ({b_gender!r} on {b_ref} "
                        f"and {m_gender!r} on {m_ref}); physical mating requires one plug/header and one receptacle/socket."
                    ),
                }
            )
        tx_ctr, ty_ctr = _to_base_frame(*m_ctr)
        c_err = math.hypot(tx_ctr - b_ctr[0], ty_ctr - b_ctr[1])
        max_centroid_err = max(max_centroid_err, c_err)
        if c_err > centroid_tol_mm:
            violations.append(
                {
                    "kind": "CONNECTOR_CENTROID_DRIFT",
                    "pair": f"{b_ref}<->{m_ref}",
                    "error_mm": round(c_err, 4),
                    "detail": f"Transformed {m_ref} centroid ({tx_ctr:.3f}, {ty_ctr:.3f}) drifts {c_err:.3f} mm from {b_ref} ({b_ctr[0]:.3f}, {b_ctr[1]:.3f})",
                }
            )

        m_tr = []
        for p in m_pre_pads:
            tx, ty = _to_base_frame(p["_px"], p["_py"])
            m_tr.append({**p, "tx": tx, "ty": ty})

        axes = _detect_dual_row_axes(b_pads, b_ctr[0], b_ctr[1])
        pin_links: list[dict[str, Any]] = []
        used_m: set[int] = set()

        sorted_b = sorted(
            b_pads,
            key=lambda z: (0, int(str(z["pin"]))) if str(z.get("pin", "")).isdigit() else (1, str(z.get("pin", ""))),
        )
        for bp in sorted_b:
            bx, by = float(bp["ax"]), float(bp["ay"])
            best_idx = -1
            best_err = float("inf")
            if axes is not None:
                (ux, uy), (vx, vy) = axes
                b_maj = (bx - b_ctr[0]) * ux + (by - b_ctr[1]) * uy
                b_side = 1 if ((bx - b_ctr[0]) * vx + (by - b_ctr[1]) * vy) >= 0.0 else -1
                for idx, mp in enumerate(m_tr):
                    if idx in used_m:
                        continue
                    m_side = 1 if ((mp["tx"] - b_ctr[0]) * vx + (mp["ty"] - b_ctr[1]) * vy) >= 0.0 else -1
                    if m_side != b_side:
                        continue
                    m_maj = (mp["tx"] - b_ctr[0]) * ux + (mp["ty"] - b_ctr[1]) * uy
                    err = abs(b_maj - m_maj)
                    if err < best_err:
                        best_err = err
                        best_idx = idx
            else:
                for idx, mp in enumerate(m_tr):
                    if idx in used_m:
                        continue
                    err = math.hypot(bx - mp["tx"], by - mp["ty"])
                    if err < best_err:
                        best_err = err
                        best_idx = idx

            b_pin = str(bp.get("pin", ""))
            b_net = str(bp.get("net", "")).strip()
            total_pins += 1

            if best_idx < 0 or best_err > pitch_tol_mm:
                violations.append(
                    {
                        "kind": "UNMATCHED_PAD",
                        "pair": f"{b_ref}<->{m_ref}",
                        "base_pin": f"{b_ref}.{b_pin}",
                        "base_net": b_net,
                        "error_mm": round(best_err, 4) if math.isfinite(best_err) else None,
                        "detail": f"No mated pad within {pitch_tol_mm} mm for {b_ref}.{b_pin} ({b_net})",
                    }
                )
                continue

            used_m.add(best_idx)
            mp = m_tr[best_idx]
            m_pin = str(mp.get("pin", ""))
            m_net = str(mp.get("net", "")).strip()
            max_pitch_err = max(max_pitch_err, best_err)

            link = {
                "base_pin": b_pin,
                "base_net": b_net,
                "mate_pin": m_pin,
                "mate_net": m_net,
                "pitch_err_mm": round(best_err, 4),
            }
            pin_links.append(link)

            if b_net.upper() in _EMPTY_NETS or m_net.upper() in _EMPTY_NETS:
                continue

            b_is_gnd = b_net in gnds
            m_is_gnd = m_net in gnds
            b_is_pwr = _is_power_like(b_net, pwrs)
            m_is_pwr = _is_power_like(m_net, pwrs)

            if b_is_gnd != m_is_gnd:
                violations.append(
                    {
                        "kind": "GND_SHORT_MISMATCH",
                        "pair": f"{b_ref}<->{m_ref}",
                        "base_pin": f"{b_ref}.{b_pin}",
                        "base_net": b_net,
                        "mate_pin": f"{m_ref}.{m_pin}",
                        "mate_net": m_net,
                        "detail": f"{b_ref}.{b_pin} ({b_net}) mates directly onto {m_ref}.{m_pin} ({m_net})",
                    }
                )
            elif (b_is_pwr and m_is_pwr and b_net != m_net) or (
                require_identical_nets and b_net != m_net
            ):
                violations.append(
                    {
                        "kind": "NET_MISMATCH",
                        "pair": f"{b_ref}<->{m_ref}",
                        "base_pin": f"{b_ref}.{b_pin}",
                        "base_net": b_net,
                        "mate_pin": f"{m_ref}.{m_pin}",
                        "mate_net": m_net,
                        "detail": f"{b_ref}.{b_pin} ({b_net}) mates onto mismatched net {m_ref}.{m_pin} ({m_net})",
                    }
                )

        pair_reports.append(
            {
                "base_ref": b_ref,
                "mate_ref": m_ref,
                "base_gender": b_gender,
                "mate_gender": m_gender,
                "base_pad_count": len(b_pads),
                "mate_pad_count": len(m_tr),
                "matched_pins": len(pin_links),
                "centroid_err_mm": round(c_err, 4),
                "links": pin_links,
            }
        )

    return {
        "ok": len(violations) == 0,
        "mount": mount,
        "rotation_deg": round(math.degrees(ang), 4),
        "total_pins_checked": total_pins,
        "max_pitch_err_mm": round(max_pitch_err, 4),
        "max_centroid_err_mm": round(max_centroid_err, 4),
        "violation_count": len(violations),
        "violations": violations,
        "pairs": pair_reports,
    }
