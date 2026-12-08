"""EDA-agnostic schematic geometry collision auditor and red-pen overlay renderer.

Catches the visual/typographic schematic defects that ERC/DRC misses:
  1. ``BAD_FLAG_ROT``   - Rotated (non-upright) Power / GND net flags (must be rot=0)
  2. ``V_WIRE_LABEL``   - Vertical / rotated wire net labels (must be horizontal rot=0)
  3. ``SMALL_FONT``     - Tiny library default attribute font size (e.g., 6.75pt < 9pt)
  4. ``TXT_ON_TXT``     - Overlapping visible text / attributes
  5. ``TXT_ON_COMP``    - Visible text colliding with component body or capacitor plates
  6. ``TXT_ON_WIRE``    - Wire segment crossing visible text (excluding host wire under net label)
  7. ``TXT_ON_JUNC``    - Visible text colliding with a T-junction dot (degree >= 3 wire vertex)
  8. ``TXT_ON_BORDER``  - Visible text crossing or spilling outside a module rectangle border
  9. ``COMP_ON_BORDER`` - Component body or net flag touching a module rectangle border
 10. ``FLAG_ON_NOTE``   - Power / GND flag overlapping a module title or design note
 11. ``LABEL_ON_PIN``   - Wire net label intruding onto a component pin tip / pin-number zone

Coordinate convention matches schematic raw units (10 mil grid, X right, Y up) as exported by
``pcbtwin sch-easyeda dump-js`` (or any other EDA adapter emitting the same JSON schema).
"""
from __future__ import annotations

import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

# Default A4 landscape schematic frame bounds in raw units (10 mil = 0.254 mm)
DEFAULT_A4_BOUNDS: tuple[float, float, float, float] = (0.0, 0.0, 1170.0, 825.0)


def char_width(ch: str, fs: float = 10.0) -> float:
    """Estimate schematic glyph advance width in raw units for font size ``fs``."""
    scale = (fs or 10.0) / 10.0
    code = ord(ch)
    if code > 0x2E80:
        return 10.2 * scale
    if ch in "MW\u03a9":
        return 7.4 * scale
    if ch in "il1I.,:;!'|":
        return 3.3 * scale
    if ch in "_- /()":
        return 4.5 * scale
    if ch.isupper() or ch.isdigit():
        return 5.6 * scale
    return 4.8 * scale


def text_dims(s: str, fs: float = 10.0) -> tuple[float, float]:
    """Return approximate ``(width, height)`` of string ``s`` in schematic raw units."""
    w = sum(char_width(c, fs) for c in str(s or ""))
    h = (fs or 10.0) * 0.92
    return w, h


def text_bbox(
    x: float,
    y: float,
    s: str,
    fs: float | None,
    rot: float | None,
    align: int | None,
    *,
    kind: str = "attr",
) -> tuple[float, float, float, float]:
    """Compute schematic-space bounding box ``(x0, y0, x1, y1)`` for a visible text item."""
    eff_fs = float(fs) if fs else 10.0
    w, h = text_dims(s, eff_fs)
    r = ((int(round(rot or 0)) % 360) + 360) % 360

    if kind == "wire":
        if r == 90:
            return (x - 1.0 - h, y, x - 1.0, y + w)
        if r == 270:
            return (x + 1.0, y - w, x + 1.0 + h, y)
        if r == 180:
            return (x - w, y - 1.0 - h, x, y - 1.0)
        return (x, y + 1.0, x + w, y + 1.0 + h)

    if kind == "text":
        if align == 1:
            return (x, y - h, x + w, y)
        if align == 3:
            return (x, y, x + w, y + h)
        if align == 2:
            return (x, y - h / 2.0, x + w, y + h / 2.0)
        return (x, y, x + w, y + h)

    if kind == "power_flag":
        return (x - w / 2.0, y + 3.0, x + w / 2.0, y + 3.0 + h)

    if r == 90:
        return (x - h, y, x, y + w)
    if r == 270:
        return (x, y - w, x + h, y)
    return (x, y, x + w, y + h)


def boxes_overlap(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> bool:
    return (a[0] - pad < b[2]) and (a[2] + pad > b[0]) and (a[1] - pad < b[3]) and (a[3] + pad > b[1])


def seg_intersects_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    box: tuple[float, float, float, float],
    *,
    pad: float = 0.0,
) -> bool:
    bx0, by0, bx1, by1 = box[0] - pad, box[1] - pad, box[2] + pad, box[3] + pad
    if abs(y1 - y2) < 1e-6:
        if by0 <= y1 <= by1:
            return min(x1, x2) < bx1 and max(x1, x2) > bx0
        return False
    if abs(x1 - x2) < 1e-6:
        if bx0 <= x1 <= bx1:
            return min(y1, y2) < by1 and max(y1, y2) > by0
        return False
    return boxes_overlap((min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)), (bx0, by0, bx1, by1))


def parse_wire_segments(line: Any) -> list[tuple[float, float, float, float]]:
    """Decode EasyEDA/generic wire coordinate arrays into ``(x1, y1, x2, y2)`` segments."""
    segs: list[tuple[float, float, float, float]] = []
    if not line or not isinstance(line, list):
        return segs
    if isinstance(line[0], list):
        for sub in line:
            segs.extend(parse_wire_segments(sub))
        return segs
    if len(line) >= 4 and len(line) % 4 == 0:
        for i in range(0, len(line), 4):
            x1, y1, x2, y2 = float(line[i]), float(line[i + 1]), float(line[i + 2]), float(line[i + 3])
            if abs(x1 - x2) > 1e-6 or abs(y1 - y2) > 1e-6:
                segs.append((x1, y1, x2, y2))
    else:
        for i in range(0, len(line) - 2, 2):
            x1, y1, x2, y2 = float(line[i]), float(line[i + 1]), float(line[i + 2]), float(line[i + 3])
            if abs(x1 - x2) > 1e-6 or abs(y1 - y2) > 1e-6:
                segs.append((x1, y1, x2, y2))
    return segs


def comp_body_bbox(comp: dict[str, Any]) -> tuple[float, float, float, float]:
    """Estimate actual symbol graphic body bbox (excluding external pin stubs)."""
    explicit = comp.get("bodyBbox")
    if isinstance(explicit, (list, tuple)) and len(explicit) == 4:
        return (float(explicit[0]), float(explicit[1]), float(explicit[2]), float(explicit[3]))

    ctype = str(comp.get("type", "") or "")
    x = float(comp.get("x", 0.0))
    y = float(comp.get("y", 0.0))

    if ctype == "netflag":
        net_u = str(comp.get("net") or "").upper()
        name_u = str(comp.get("name") or "").upper()
        if "GND" in net_u or "GND" in name_u:
            return (x - 10.0, y - 18.0, x + 10.0, y)
        return (x - 8.0, y, x + 8.0, y + 12.0)

    pins = comp.get("pins") or []
    des = str(comp.get("des") or "").upper()

    if len(pins) == 2:
        p0, p1 = pins[0], pins[1]
        cx = (float(p0["x"]) + float(p1["x"])) / 2.0
        cy = (float(p0["y"]) + float(p1["y"])) / 2.0
        horiz = abs(float(p0["y"]) - float(p1["y"])) < 1e-3
        if des.startswith(("C_", "CB_", "CF_", "C")):
            # Vertical capacitor plates span +-10 raw perpendicular to axis
            return (cx - 5.0, cy - 10.0, cx + 5.0, cy + 10.0) if horiz else (cx - 10.0, cy - 5.0, cx + 10.0, cy + 5.0)
        if des.startswith(("R", "RS_", "RL_", "RG_", "RP_", "RT")):
            return (cx - 11.0, cy - 5.0, cx + 11.0, cy + 5.0) if horiz else (cx - 5.0, cy - 11.0, cx + 5.0, cy + 11.0)
        if des.startswith("LED"):
            return (cx - 8.0, cy - 8.0, cx + 8.0, cy + 8.0)
        if des.startswith("D"):
            return (cx - 8.0, cy - 6.0, cx + 8.0, cy + 6.0) if horiz else (cx - 6.0, cy - 8.0, cx + 6.0, cy + 8.0)
        if des.startswith("L"):
            return (cx - 12.0, cy - 5.0, cx + 12.0, cy + 5.0) if horiz else (cx - 5.0, cy - 12.0, cx + 5.0, cy + 12.0)
        if des.startswith("Y"):
            return (cx - 10.0, cy - 8.0, cx + 10.0, cy + 8.0) if horiz else (cx - 8.0, cy - 10.0, cx + 8.0, cy + 10.0)
        return (
            min(float(p0["x"]), float(p1["x"])),
            min(float(p0["y"]), float(p1["y"])),
            max(float(p0["x"]), float(p1["x"])),
            max(float(p0["y"]), float(p1["y"])),
        )

    if len(pins) == 1:
        return (x - 16.0, y - 10.0, x + 16.0, y + 10.0)

    if len(pins) >= 3:
        xs = [float(p["x"]) for p in pins]
        ys = [float(p["y"]) for p in pins]
        if "OP" in des:
            return (x - 20.0, y - 20.0, x + 22.0, y + 20.0)
        if len(pins) == 3:
            return (min(xs) - 6.0, min(ys) + 8.0, max(xs) + 6.0, max(ys) - 8.0)
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        if x1 - x0 > 40.0:
            x0 += 15.0
            x1 -= 15.0
        if y1 - y0 > 40.0:
            has_top = any(abs(float(p["y"]) - max(ys)) < 1.0 and min(xs) + 5.0 < float(p["x"]) < max(xs) - 5.0 for p in pins)
            has_bot = any(abs(float(p["y"]) - min(ys)) < 1.0 and min(xs) + 5.0 < float(p["x"]) < max(xs) - 5.0 for p in pins)
            if has_top:
                y1 -= 15.0
            if has_bot:
                y0 += 15.0
        return (x0, y0, x1, y1)

    return (x - 5.0, y - 5.0, x + 5.0, y + 5.0)


def audit_schematic_page(
    page: dict[str, Any],
    *,
    min_font_size: float = 9.0,
) -> list[dict[str, Any]]:
    """Run all 11 zero-tolerance geometric & typography checks on one schematic page."""
    issues: list[dict[str, Any]] = []
    comps = page.get("comps") or []
    wires = page.get("wires") or []
    vis_attrs = page.get("visAttrs") or []
    texts = page.get("texts") or []
    rects = page.get("rects") or []

    comp_by_id = {c["id"]: c for c in comps}

    # 1. Wire segments + T-junctions (degree >= 3)
    all_segs: list[tuple[str, str, float, float, float, float]] = []
    pt_deg: dict[tuple[float, float], int] = defaultdict(int)
    for w in wires:
        segs = parse_wire_segments(w.get("line"))
        wnet = str(w.get("net") or "")
        for x1, y1, x2, y2 in segs:
            all_segs.append((w["id"], wnet, x1, y1, x2, y2))
            pt_deg[(round(x1, 1), round(y1, 1))] += 1
            pt_deg[(round(x2, 1), round(y2, 1))] += 1
    junctions = [pt for pt, deg in pt_deg.items() if deg >= 3]

    # 2. Component bodies, pins, and upright Power/GND netflag check
    comp_bodies: list[tuple[dict[str, Any], tuple[float, float, float, float]]] = []
    all_pins: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for c in comps:
        rot = int(round(c.get("rot") or 0)) % 360
        if c.get("type") == "netflag" and rot != 0:
            issues.append(
                {
                    "kind": "BAD_FLAG_ROT",
                    "x": float(c["x"]),
                    "y": float(c["y"]),
                    "desc": f"Power/GND flag {c.get('net') or c.get('name')} has rotation={rot} deg (must be 0)",
                }
            )
        comp_bodies.append((c, comp_body_bbox(c)))
        for p in c.get("pins") or []:
            all_pins.append((c, p))

    # 3. Visible text bounding boxes + vertical wire-label check + small-font check
    text_items: list[dict[str, Any]] = []
    for a in vis_attrs:
        parent = a.get("parent")
        pkind = a.get("parentKind")
        fs = a.get("fs")
        ax, ay = float(a["x"]), float(a["y"])
        atext = str(a.get("text") or "")
        arot = int(round(a.get("rot") or 0)) % 360

        if min_font_size > 0 and fs is not None and float(fs) < min_font_size:
            issues.append(
                {
                    "kind": "SMALL_FONT",
                    "x": ax,
                    "y": ay,
                    "desc": f"Attribute '{atext}' fontSize={fs}pt < {min_font_size}pt",
                }
            )

        if pkind == "comp" and parent in comp_by_id:
            pc = comp_by_id[parent]
            if pc.get("type") == "netflag":
                bb = text_bbox(ax, ay, atext, fs, arot, a.get("align"), kind="power_flag")
                text_items.append(
                    {
                        "id": a["id"],
                        "kind": "power_flag",
                        "parent": parent,
                        "label": f"Flag:{atext}",
                        "text": atext,
                        "bbox": bb,
                        "x": ax,
                        "y": ay,
                        "rot": arot,
                    }
                )
                continue
            lbl = f"{pc.get('des') or pc['id']}.{a.get('key', '')}({atext})"
            bb = text_bbox(ax, ay, atext, fs, arot, a.get("align"), kind="attr")
            text_items.append(
                {
                    "id": a["id"],
                    "kind": "comp_attr",
                    "parent": parent,
                    "label": lbl,
                    "text": atext,
                    "bbox": bb,
                    "x": ax,
                    "y": ay,
                    "rot": arot,
                }
            )
        elif pkind == "wire":
            bb = text_bbox(ax, ay, atext, fs, arot, a.get("align"), kind="wire")
            text_items.append(
                {
                    "id": a["id"],
                    "kind": "wire_label",
                    "parent": parent,
                    "label": f"Net:{atext}",
                    "text": atext,
                    "bbox": bb,
                    "x": ax,
                    "y": ay,
                    "rot": arot,
                }
            )
            if arot != 0:
                issues.append(
                    {
                        "kind": "V_WIRE_LABEL",
                        "x": (bb[0] + bb[2]) / 2.0,
                        "y": (bb[1] + bb[3]) / 2.0,
                        "desc": f"Wire net label '{atext}' is rotated (rot={arot} deg; must be 0)",
                    }
                )

    for t in texts:
        tx, ty = float(t["x"]), float(t["y"])
        ttext = str(t.get("text") or "")
        bb = text_bbox(tx, ty, ttext, t.get("fs") or 8.0, t.get("rot") or 0, t.get("align"), kind="text")
        text_items.append(
            {
                "id": t["id"],
                "kind": "free_text",
                "parent": None,
                "label": f"Text:{ttext[:18]}",
                "text": ttext,
                "bbox": bb,
                "x": tx,
                "y": ty,
                "rot": int(round(t.get("rot") or 0)) % 360,
            }
        )

    # 4. TEXT-vs-TEXT overlap
    n = len(text_items)
    for i in range(n):
        ti = text_items[i]
        for j in range(i + 1, n):
            tj = text_items[j]
            if boxes_overlap(ti["bbox"], tj["bbox"], pad=-0.5):
                cx = (max(ti["bbox"][0], tj["bbox"][0]) + min(ti["bbox"][2], tj["bbox"][2])) / 2.0
                cy = (max(ti["bbox"][1], tj["bbox"][1]) + min(ti["bbox"][3], tj["bbox"][3])) / 2.0
                issues.append(
                    {
                        "kind": "TXT_ON_TXT",
                        "x": cx,
                        "y": cy,
                        "desc": f"Text overlap: {ti['label']} vs {tj['label']}",
                    }
                )

    # 5. TEXT-vs-COMPONENT BODY collisions (including capacitor plates)
    for ti in text_items:
        if ti["kind"] == "free_text":
            continue
        for c, cbb in comp_bodies:
            if ti["kind"] == "power_flag" and ti["parent"] == c["id"]:
                continue
            if boxes_overlap(ti["bbox"], cbb, pad=0.0):
                cx = (max(ti["bbox"][0], cbb[0]) + min(ti["bbox"][2], cbb[2])) / 2.0
                cy = (max(ti["bbox"][1], cbb[1]) + min(ti["bbox"][3], cbb[3])) / 2.0
                cname = c.get("des") or f"Flag({c.get('net') or ''})"
                issues.append(
                    {
                        "kind": "TXT_ON_COMP",
                        "x": cx,
                        "y": cy,
                        "desc": f"Text hits component body: {ti['label']} overlaps {cname}",
                    }
                )

    # 6. TEXT-vs-WIRE crossings
    for ti in text_items:
        if ti["kind"] == "free_text":
            continue
        tb = ti["bbox"]
        check_b = (tb[0] + 0.5, tb[1] + 0.8, tb[2] - 0.5, tb[3] - 0.5)
        if check_b[0] >= check_b[2] or check_b[1] >= check_b[3]:
            continue
        hit_nets: set[str] = set()
        for wid, wnet, x1, y1, x2, y2 in all_segs:
            if seg_intersects_box(x1, y1, x2, y2, check_b, pad=0.0):
                if ti["kind"] == "wire_label" and wid == ti["parent"] and abs(y1 - y2) < 1e-3 and abs(y1 - ti["y"]) < 1.5:
                    continue
                if wnet not in hit_nets:
                    hit_nets.add(wnet)
                    issues.append(
                        {
                            "kind": "TXT_ON_WIRE",
                            "x": (tb[0] + tb[2]) / 2.0,
                            "y": (tb[1] + tb[3]) / 2.0,
                            "desc": f"Wire crosses text: {ti['label']} crossed by wire ({wnet or 'wire'})",
                        }
                    )

    # 7. TEXT-vs-JUNCTION collisions
    for ti in text_items:
        if ti["kind"] == "free_text":
            continue
        tb = ti["bbox"]
        for jx, jy in junctions:
            if (tb[0] - 2.0 <= jx <= tb[2] + 2.0) and (tb[1] - 3.5 <= jy <= tb[3] + 1.5):
                issues.append(
                    {
                        "kind": "TXT_ON_JUNC",
                        "x": jx,
                        "y": jy,
                        "desc": f"Text hits junction dot: {ti['label']} at ({jx:.0f},{jy:.0f})",
                    }
                )
                break

    # 8. TEXT-vs-BOX BORDER collisions
    for ti in text_items:
        tb = ti["bbox"]
        for r in rects:
            rx0 = float(r["x"])
            rx1 = rx0 + float(r["w"])
            ry1 = float(r["y"])
            ry0 = ry1 - float(r["h"])
            borders = [
                (rx0, ry1, rx1, ry1),
                (rx0, ry0, rx1, ry0),
                (rx0, ry0, rx0, ry1),
                (rx1, ry0, rx1, ry1),
            ]
            for bx1, by1, bx2, by2 in borders:
                if seg_intersects_box(bx1, by1, bx2, by2, tb, pad=0.0):
                    issues.append(
                        {
                            "kind": "TXT_ON_BORDER",
                            "x": (tb[0] + tb[2]) / 2.0,
                            "y": (tb[1] + tb[3]) / 2.0,
                            "desc": f"Text crosses box border: {ti['label']}",
                        }
                    )
                    break

    # 9. COMPONENT / FLAG vs BOX BORDER & FLAG vs NOTE
    for c, cbb in comp_bodies:
        cname = c.get("des") or f"Flag({c.get('net') or ''})"
        for r in rects:
            rx0 = float(r["x"])
            rx1 = rx0 + float(r["w"])
            ry1 = float(r["y"])
            ry0 = ry1 - float(r["h"])
            borders = [
                (rx0, ry1, rx1, ry1),
                (rx0, ry0, rx1, ry0),
                (rx0, ry0, rx0, ry1),
                (rx1, ry0, rx1, ry1),
            ]
            for bx1, by1, bx2, by2 in borders:
                if seg_intersects_box(bx1, by1, bx2, by2, cbb, pad=0.0):
                    issues.append(
                        {
                            "kind": "COMP_ON_BORDER",
                            "x": float(c["x"]),
                            "y": float(c["y"]),
                            "desc": f"Component/flag touches box border: {cname}",
                        }
                    )
                    break
        if c.get("type") == "netflag":
            for ti in text_items:
                if ti["kind"] == "free_text" and boxes_overlap(cbb, ti["bbox"], pad=1.0):
                    issues.append(
                        {
                            "kind": "FLAG_ON_NOTE",
                            "x": float(c["x"]),
                            "y": float(c["y"]),
                            "desc": f"Net flag overlaps title/note: {cname} vs {ti['label']}",
                        }
                    )

    # 10. WIRE LABEL vs PIN STUB / PIN NUMBER ZONE
    for ti in text_items:
        if ti["kind"] != "wire_label":
            continue
        tb = ti["bbox"]
        for c, p in all_pins:
            if c.get("type") == "netflag":
                continue
            px, py = float(p["x"]), float(p["y"])
            if (tb[0] - 2.0 <= px <= tb[2] + 2.0) and (tb[1] - 3.0 <= py <= tb[3] + 1.0):
                cx_c = float(c["x"])
                extends_in = (px < cx_c and tb[2] > px + 1.5) or (px > cx_c and tb[0] < px - 1.5)
                if extends_in:
                    issues.append(
                        {
                            "kind": "LABEL_ON_PIN",
                            "x": px,
                            "y": py,
                            "desc": f"Wire label intrudes on pin: {ti['label']} -> {c.get('des')}.Pin{p.get('num', '')}",
                        }
                    )
                    break

    # Deduplicate identical kind+desc findings on the same page
    dedup: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for it in issues:
        key = (it["kind"], it["desc"])
        if key not in seen:
            seen.add(key)
            dedup.append(it)
    return dedup


def audit_schematic_geometry(
    pages: list[dict[str, Any]],
    *,
    min_font_size: float = 9.0,
) -> dict[str, Any]:
    """Audit all pages in a schematic geometry dump and aggregate findings."""
    kind_counts: Counter[str] = Counter()
    page_reports: list[dict[str, Any]] = []
    total = 0

    for idx, page in enumerate(pages, 1):
        issues = audit_schematic_page(page, min_font_size=min_font_size)
        total += len(issues)
        for it in issues:
            kind_counts[it["kind"]] += 1
        page_reports.append(
            {
                "schematic": page.get("schematic", ""),
                "pageIndex": page.get("pageIndex", idx),
                "pageName": page.get("pageName", f"Page{idx}"),
                "issue_count": len(issues),
                "issues": issues,
            }
        )

    return {
        "ok": total == 0,
        "total": total,
        "pages_checked": len(pages),
        "summary": dict(sorted(kind_counts.items())),
        "pages": page_reports,
    }


def cluster_issues(
    issues: list[dict[str, Any]],
    *,
    radius: float = 28.0,
) -> list[dict[str, Any]]:
    """Group nearby raw findings into readable numbered red-pen callout circles."""
    clusters: list[dict[str, Any]] = []
    for it in issues:
        ix, iy = float(it["x"]), float(it["y"])
        placed = False
        for cl in clusters:
            if math.hypot(ix - cl["cx"], iy - cl["cy"]) <= radius:
                cl["items"].append(it)
                n = len(cl["items"])
                cl["cx"] = sum(float(m["x"]) for m in cl["items"]) / n
                cl["cy"] = sum(float(m["y"]) for m in cl["items"]) / n
                placed = True
                break
        if not placed:
            clusters.append({"cx": ix, "cy": iy, "items": [it]})
    return clusters


def render_redpen_overlay(
    page: dict[str, Any],
    issues: list[dict[str, Any]],
    png_in: str | Path,
    png_out: str | Path,
    *,
    sheet_bounds: tuple[float, float, float, float] | None = None,
    cluster_radius: float = 28.0,
) -> dict[str, Any]:
    """Draw numbered red callout circles onto an exported schematic PNG for visual review."""
    from PIL import Image, ImageDraw, ImageFont

    src = Path(png_in)
    dst = Path(png_out)
    dst.parent.mkdir(parents=True, exist_ok=True)

    img = Image.open(src).convert("RGBA")
    w_px, h_px = img.size

    bounds = sheet_bounds
    if bounds is None:
        raw_b = page.get("sheetBounds")
        if isinstance(raw_b, (list, tuple)) and len(raw_b) == 4:
            bounds = (float(raw_b[0]), float(raw_b[1]), float(raw_b[2]), float(raw_b[3]))
        else:
            bounds = DEFAULT_A4_BOUNDS

    x0, y0, x1, y1 = bounds
    span_x = max(x1 - x0, 1.0)
    span_y = max(y1 - y0, 1.0)

    def to_px(sx: float, sy: float) -> tuple[float, float]:
        px = (sx - x0) / span_x * w_px
        py = (1.0 - (sy - y0) / span_y) * h_px
        return px, py

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = ImageFont.load_default()
    clusters = cluster_issues(issues, radius=cluster_radius)
    r_px = max(18, int(min(w_px, h_px) * 0.022))

    for num, cl in enumerate(clusters, 1):
        px, py = to_px(cl["cx"], cl["cy"])
        px = max(r_px + 4, min(w_px - r_px - 4, px))
        py = max(r_px + 4, min(h_px - r_px - 4, py))
        draw.ellipse(
            (px - r_px, py - r_px, px + r_px, py + r_px),
            outline=(225, 25, 25, 235),
            fill=(225, 25, 25, 28),
            width=max(3, r_px // 6),
        )
        badge_r = max(10, r_px // 2)
        bx, by = min(w_px - badge_r - 2, px + r_px * 0.72), max(badge_r + 2, py - r_px * 0.72)
        draw.ellipse(
            (bx - badge_r, by - badge_r, bx + badge_r, by + badge_r),
            fill=(220, 20, 20, 245),
        )
        label = str(num)
        draw.text((bx - 3 * len(label), by - 5), label, fill=(255, 255, 255, 255), font=font)

    out_img = Image.alpha_composite(img, overlay).convert("RGB")
    out_img.save(dst)
    return {
        "output": str(dst.resolve()),
        "raw_issues": len(issues),
        "circles": len(clusters),
    }
