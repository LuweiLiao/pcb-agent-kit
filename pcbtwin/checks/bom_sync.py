"""Pre-SMT three-way BOM / PCB parameter sync & manufacturability auditor (``pcbtwin bom-audit``).

Prevents silent turnkey SMT and procurement failures that routinely bypass schematic ERC
and PCB DRC:

1. ``PCB_PARAM_DRIFT`` / ``PCB_MISSING_MPN`` / ``PCB_MISSING_PART_CODE``:
   Schematic / external BOM updated MPN or supplier part codes while ``.PcbDoc`` internal
   component attributes remained empty or stuck on an older part number.
2. ``DNP_ACTIVE_PART_CODE`` / ``DNP_IN_FITTED_BOM``:
   Unpopulated (``DNP`` / ``Fitted=No``) components still carrying an active purchase code
   in PCB attributes or appearing as a fitted row in the single-board SMT BOM.
3. ``BOM_QTY_MISMATCH`` / ``BOM_UNKNOWN_REF`` / ``BOM_MISSING_FITTED_REF``:
   Single-board BOM quantity pre-multiplied by batch count (causing EMS platforms to multiply
   batch quantity twice), duplicate designators, or missing fitted PCB designators.
4. ``AMBIGUOUS_COMMENT_AUTOMATCH`` / ``SPLIT_COMMENT_FOR_SAME_PART``:
   Bare/generic ``Comment`` values (``104``, ``22uF``, ``24MHz``, ``Socket 10``, ``Green``)
   uploaded without a locked supplier code (causing EMS auto-matchers to substitute 4 V caps
   on 5 V rails, active oscillators for passive crystals, or wrong-orientation connectors),
   or inconsistent ``Comment`` strings splitting one supplier code across multiple EMS rows.
5. ``HIGH_CV_PACKAGE_CEILING``:
   Small-package MLCC capacitance/voltage combinations exceeding standard SMT stock limits
   (e.g. ``0402 >= 22 uF @ >10 V`` or ``0402 >= 47 uF``, ``0201 >= 4.7 uF @ >=10 V``).
6. ``SQUARE_PIN_HOLE_INTERFERENCE``:
   Through-hole square header pin cross-section diagonal (``w * sqrt(2)``, e.g. ``0.64 mm``
   square -> ``0.905 mm``) exceeding or lacking insertion clearance inside finished PTH hole.
"""
from __future__ import annotations

import collections
import csv
import json
import math
import re
from pathlib import Path
from typing import Any

from pcbtwin.checks.body_3d import is_component_dnp

_SPLIT_REFS_RE = re.compile(r"[\s,;]+")
_PART_CODE_RE = re.compile(r"^C\d{3,10}$", re.IGNORECASE)
_MECH_REF_RE = re.compile(r"^(?:H|MH|FID|MARK|TP|LOGO)\d+$", re.IGNORECASE)
_VALID_REF_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_#-]*\d+[A-Za-z0-9_#-]*$")


def _invalid_designator_reason(ref: str) -> str | None:
    """Return an error description if ``ref`` is unannotated ('?') or lacks an alphabetic prefix (e.g. '234')."""
    r = ref.strip()
    if not r:
        return "empty designator"
    if "?" in r:
        return "unannotated '?' placeholder designator"
    if r.isdigit():
        return "pure-numeric designator missing alphabetic component prefix (e.g. C/R/U/J)"
    if not r[0].isalpha():
        return "designator does not start with an alphabetic prefix"
    return None

# Generic / bare Comment patterns that EMS auto-matchers frequently mis-resolve
_BARE_CAP_CODE_RE = re.compile(r"^\d{3}(?:/\d+V)?$", re.IGNORECASE)
_BARE_CAP_UF_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:uF|µF|nF|pF)$", re.IGNORECASE)
_BARE_FREQ_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:MHz|kHz|Hz)$", re.IGNORECASE)
_BARE_CONN_RE = re.compile(
    r"^(?:Socket|Header|Conn|Connector|Pin\s*Header|JST|GH\d*(?:\.\d+)?(?:-\d+P)?)\s*[\d*xX]*P?$",
    re.IGNORECASE,
)
_BARE_COLOR_RE = re.compile(
    r"^(?:Red|Green|Blue|Yellow|Amber|Orange|White|RGB|LED)$",
    re.IGNORECASE,
)

_CAP_VAL_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>uF|µF|nF|pF)(?:[\s/_-]+(?P<volt>\d+(?:\.\d+)?)\s*V)?",
    re.IGNORECASE,
)
_VOLT_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*V\b", re.IGNORECASE)
_PKG_SIZE_RE = re.compile(r"(?:^|[^0-9])(0201|0402|0603|0805|1206)(?:[^0-9]|$)")


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s in {"-", "—", "N/A", "NA", "NONE", "NULL"}:
        return ""
    return s


def _extract_comp_field(comp: dict[str, Any], keys: tuple[str, ...]) -> str:
    for k in keys:
        v = _clean_str(comp.get(k))
        if v:
            return v
    params = comp.get("params")
    if isinstance(params, dict):
        lower_map = {str(pk).strip().lower(): pv for pk, pv in params.items()}
        for k in keys:
            v = _clean_str(lower_map.get(k.lower()))
            if v:
                return v
    return ""


def _comp_mpn(comp: dict[str, Any]) -> str:
    return _extract_comp_field(
        comp,
        ("mpn", "manufacturer_part", "manufacturer part", "mfg_part", "part_number"),
    )


def _comp_part_code(comp: dict[str, Any]) -> str:
    return _extract_comp_field(
        comp,
        ("part_code", "lcsc", "lcsc_part", "lcsc part #", "supplier_part", "supplier part"),
    )


def _comp_comment(comp: dict[str, Any]) -> str:
    return _extract_comp_field(comp, ("comment", "val", "value"))


def _is_mechanical_only(ref: str, comp: dict[str, Any]) -> bool:
    if ref == "_FREE_PADS" or bool(comp.get("mechanical", False)):
        return True
    pads = comp.get("pads", [])
    if not pads and _MECH_REF_RE.match(ref):
        return True
    if _MECH_REF_RE.match(ref) and not _comp_part_code(comp) and not _comp_mpn(comp):
        return True
    return False


def _is_ambiguous_comment(comment: str) -> str | None:
    c = comment.strip()
    if not c:
        return "empty Comment"
    if _BARE_FREQ_RE.match(c):
        return "bare frequency without passive-crystal vs active-oscillator package/type"
    if _BARE_CAP_UF_RE.match(c) or (_BARE_CAP_CODE_RE.match(c) and "/" not in c):
        return "bare capacitance without rated voltage / dielectric"
    if _BARE_CONN_RE.match(c):
        return "generic connector label without vertical/right-angle orientation MPN"
    if _BARE_COLOR_RE.match(c):
        return "bare LED color without exact luminous/package MPN"
    return None


def _parse_cap_uf_and_volt(text: str, net_hint: str = "") -> tuple[float | None, float | None]:
    m = _CAP_VAL_RE.search(text)
    if not m:
        return None, None
    val = float(m.group("val"))
    unit = m.group("unit").lower()
    if unit in ("uf", "µf"):
        cap_uf = val
    elif unit == "nf":
        cap_uf = val / 1000.0
    else:
        cap_uf = val / 1_000_000.0

    volt: float | None = float(m.group("volt")) if m.group("volt") else None
    if volt is None:
        mv = _VOLT_RE.search(text)
        if mv:
            volt = float(mv.group(1))
    if volt is None and net_hint:
        mn = re.search(r"(?:^|[_+-])(\d+)(?:V(\d+))?(?:[_+-]|$)", net_hint, re.IGNORECASE)
        if mn:
            whole = float(mn.group(1))
            frac = float(f"0.{mn.group(2)}") if mn.group(2) else 0.0
            rail_v = whole + frac
            if 1.0 <= rail_v <= 100.0:
                volt = rail_v
    return cap_uf, volt


def _check_mlcc_ceiling(pkg: str, comment: str, mpn: str = "", net_hint: str = "") -> str | None:
    mp = _PKG_SIZE_RE.search(pkg)
    if not mp:
        return None
    size = mp.group(1)
    cap_uf, volt = _parse_cap_uf_and_volt(f"{comment} {mpn}", net_hint=net_hint)
    if cap_uf is None:
        return None
    if size == "0201":
        if cap_uf >= 10.0 - 1e-6:
            return f"0201 {cap_uf:g} uF exceeds standard SMT MLCC availability"
        if cap_uf >= 4.7 - 1e-6 and volt is not None and volt >= 10.0 - 1e-6:
            return f"0201 {cap_uf:g} uF @ {volt:g} V exceeds standard 6.3 V ceiling"
    elif size == "0402":
        if cap_uf >= 47.0 - 1e-6:
            return f"0402 {cap_uf:g} uF has no standard SMT stock (upgrade to 0805)"
        if cap_uf >= 22.0 - 1e-6 and volt is not None and volt > 10.0 + 1e-6:
            return f"0402 {cap_uf:g} uF @ {volt:g} V exceeds standard 10 V ceiling (upgrade to 0805)"
    elif size == "0603":
        if cap_uf >= 47.0 - 1e-6 and volt is not None and volt > 10.0 + 1e-6:
            return f"0603 {cap_uf:g} uF @ {volt:g} V exceeds standard 10 V ceiling (upgrade to 0805/1206)"
    return None


_RANGE_REF_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*)?(\d+)(\.\.|~|-)([A-Za-z][A-Za-z0-9_]*)?(\d+)$")


def _expand_ref_token(token: str) -> list[str]:
    """Expand BOM shorthand ranges such as ``C1..C4``, ``C_BUS1..6``, ``R1~R4``, or ``C1-C4``."""
    tok = token.strip()
    if not tok:
        return []
    m = _RANGE_REF_RE.match(tok)
    if not m:
        return [tok]
    p1, s1, sep, p2, s2 = m.group(1) or "", m.group(2), m.group(3), m.group(4) or "", m.group(5)
    if not p1:
        return [tok]
    # For hyphen '-', require explicit repeated prefix (e.g. C1-C4) so sub-part refs like U1-1 stay intact
    if sep == "-" and p2 != p1:
        return [tok]
    if p2 and p2 != p1:
        return [tok]
    n1, n2 = int(s1), int(s2)
    if n2 < n1 or (n2 - n1) > 250:
        return [tok]
    pad_w = len(s1) if (len(s1) > 1 and s1.startswith("0")) else 0
    return [f"{p1}{k:0{pad_w}d}" if pad_w else f"{p1}{k}" for k in range(n1, n2 + 1)]


def load_bom_rows(path: str | Path) -> list[dict[str, Any]]:
    """Load BOM rows from a ``.json``, ``.csv``, or UTF-8/UTF-16 ``.tsv`` file into normalized dicts."""
    p = Path(path)
    raw_bytes = p.read_bytes()
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw_bytes.decode("utf-16")
    else:
        text = raw_bytes.decode("utf-8-sig", errors="replace")
    if p.suffix.lower() == ".json":
        raw = json.loads(text)
        if isinstance(raw, dict):
            rows = raw.get("rows") or raw.get("items") or raw.get("bom") or []
        elif isinstance(raw, list):
            rows = raw
        else:
            rows = []
        return [dict(r) for r in rows if isinstance(r, dict)]

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    delim = "\t" if (p.suffix.lower() == ".tsv" or lines[0].count("\t") > lines[0].count(",")) else ","
    reader = csv.DictReader(lines, delimiter=delim)
    out: list[dict[str, Any]] = []
    for row in reader:
        norm: dict[str, Any] = {}
        for k, v in row.items():
            if k is None:
                continue
            kl = k.strip().lower()
            val = (v or "").strip()
            if kl in {"designator", "designators", "ref", "refdes", "位号"}:
                norm["designators"] = val
            elif kl in {"comment", "value", "val", "型号", "值", "参数"}:
                norm["comment"] = val
            elif kl in {"footprint", "package", "pkg", "封装"}:
                norm["footprint"] = val
            elif kl in {
                "lcsc",
                "lcsc part",
                "lcsc part #",
                "lcsc part number",
                "supplier part",
                "part_code",
                "嘉立创编号",
                "商品编号",
            }:
                norm["part_code"] = val
            elif kl in {"mpn", "manufacturer part", "mfg part", "厂商型号", "制造商型号"}:
                norm["mpn"] = val
            elif kl in {"quantity", "qty", "count", "数量", "单板数量"}:
                norm["qty"] = val
            elif kl in {"dnp", "fitted", "populate", "贴装", "是否贴装"}:
                norm["dnp_raw"] = val
            else:
                norm[k.strip()] = val
        if any(norm.values()):
            out.append(norm)
    return out


def _normalize_bom_row(row: dict[str, Any]) -> dict[str, Any]:
    raw_refs = row.get("designators", row.get("designator", row.get("refs", row.get("ref", ""))))
    if isinstance(raw_refs, (list, tuple)):
        tokens = [str(r).strip() for r in raw_refs if str(r).strip()]
    else:
        tokens = [r for r in _SPLIT_REFS_RE.split(str(raw_refs).strip()) if r]
    refs: list[str] = []
    for tok in tokens:
        refs.extend(_expand_ref_token(tok))

    comment = _clean_str(row.get("comment", row.get("value", "")))
    footprint = _clean_str(row.get("footprint", row.get("pkg", "")))
    part_code = _clean_str(row.get("part_code", row.get("lcsc", row.get("supplier_part", ""))))
    mpn = _clean_str(row.get("mpn", row.get("manufacturer_part", "")))

    dnp = bool(row.get("dnp", False))
    if "fitted" in row and row["fitted"] is False:
        dnp = True
    dnp_raw = str(row.get("dnp_raw", "")).strip().upper()
    if dnp_raw in {"DNP", "YES", "TRUE", "1", "NO FIT", "NOT FITTED", "不贴", "不装"}:
        dnp = True
    if part_code.upper() == "DNP" or comment.upper() == "DNP":
        dnp = True
        if part_code.upper() == "DNP":
            part_code = ""

    qty_val: int | None = None
    raw_qty = row.get("qty", row.get("quantity"))
    if raw_qty is not None and str(raw_qty).strip() != "":
        try:
            qty_val = int(float(str(raw_qty).strip()))
        except ValueError:
            qty_val = None

    return {
        "refs": refs,
        "comment": comment,
        "footprint": footprint,
        "part_code": part_code,
        "mpn": mpn,
        "qty": qty_val,
        "dnp": dnp,
    }


def audit_bom_sync(
    board: dict[str, Any],
    bom_rows: list[dict[str, Any]] | None = None,
    *,
    min_hole_clearance_mm: float = 0.08,
    check_comment_automatch: bool = True,
    check_package_ceiling: bool = True,
) -> dict[str, Any]:
    """Audit three-way BOM / PCB material parameter sync and pre-SMT manufacturability."""
    comps: dict[str, dict[str, Any]] = board.get("comps", {})
    violations: list[dict[str, Any]] = []

    def _add(rule: str, severity: str, ref: str, detail: str, **extra: Any) -> None:
        item: dict[str, Any] = {
            "rule": rule,
            "severity": severity,
            "ref": ref,
            "detail": detail,
        }
        item.update(extra)
        violations.append(item)

    fitted_pcb_refs: set[str] = set()
    dnp_pcb_refs: set[str] = set()
    mech_pcb_refs: set[str] = set()

    # 1. Inspect PCB component attributes, DNP hygiene, MLCC ceiling, and square-pin PTH holes
    comments_by_part_code: dict[str, set[str]] = collections.defaultdict(set)
    for ref, comp in sorted(comps.items()):
        if _is_mechanical_only(ref, comp):
            mech_pcb_refs.add(ref)
            continue

        bad_ref_reason = _invalid_designator_reason(ref)
        if bad_ref_reason:
            _add(
                "INVALID_DESIGNATOR_FORMAT",
                "error",
                ref,
                f"PCB component designator {ref!r} has {bad_ref_reason}",
            )

        is_dnp = is_component_dnp(comp, ref=ref)
        part_code = _comp_part_code(comp)
        if part_code.upper() == "DNP":
            part_code = ""
        mpn = _comp_mpn(comp)
        comment = _comp_comment(comp)
        pkg = _clean_str(comp.get("pkg", ""))

        if is_dnp:
            dnp_pcb_refs.add(ref)
            if part_code and _PART_CODE_RE.match(part_code):
                _add(
                    "DNP_ACTIVE_PART_CODE",
                    "error",
                    ref,
                    f"DNP component {ref} still carries active supplier code {part_code!r} in PCB parameters",
                    part_code=part_code,
                )
            continue

        fitted_pcb_refs.add(ref)
        if part_code:
            if comment:
                comments_by_part_code[part_code.upper()].add(comment)

        # Standalone PCB Comment auto-match risk when no explicit BOM or missing part_code
        if check_comment_automatch and not part_code and bom_rows is None:
            reason = _is_ambiguous_comment(comment)
            if reason:
                _add(
                    "AMBIGUOUS_COMMENT_AUTOMATCH",
                    "warning",
                    ref,
                    f"Fitted component {ref} has {reason} ({comment!r}) and no locked supplier code",
                    comment=comment,
                    pkg=pkg,
                )

        # MLCC package CV ceiling check
        if check_package_ceiling and ref.upper().startswith("C"):
            power_nets = [
                str(pad.get("net") or "")
                for pad in comp.get("pads", [])
                if str(pad.get("net") or "").upper() not in {"", "GND", "PGND", "AGND", "DGND"}
            ]
            net_hint = power_nets[0] if power_nets else ""
            ceil_msg = _check_mlcc_ceiling(pkg, comment, mpn=mpn, net_hint=net_hint)
            if ceil_msg:
                _add(
                    "HIGH_CV_PACKAGE_CEILING",
                    "error",
                    ref,
                    ceil_msg,
                    pkg=pkg,
                    comment=comment,
                    mpn=mpn,
                )

        # Through-hole square pin diagonal vs finished hole check
        sq_w_raw = comp.get("pin_square_mm", comp.get("square_pin_mm"))
        if sq_w_raw is None and str(comp.get("pin_shape", "")).lower() == "square":
            sq_w_raw = comp.get("pin_width_mm")
        if sq_w_raw is not None:
            sq_w = float(sq_w_raw)
            diag = sq_w * math.sqrt(2.0)
            for pad in comp.get("pads", []):
                hole = float(pad.get("hole", 0.0))
                if hole <= 1e-6:
                    continue
                margin = hole - diag
                if margin < min_hole_clearance_mm - 1e-6:
                    sev = "error" if margin <= 1e-6 else "warning"
                    pin_id = f"{ref}.{pad.get('pin', '?')}"
                    _add(
                        "SQUARE_PIN_HOLE_INTERFERENCE",
                        sev,
                        ref,
                        f"Square pin {sq_w:.2f} mm diagonal ({diag:.3f} mm) vs finished hole {hole:.3f} mm on {pin_id} leaves {margin:+.3f} mm (< {min_hole_clearance_mm:.2f} mm)",
                        pin=str(pad.get("pin", "?")),
                        pin_square_mm=round(sq_w, 4),
                        pin_diagonal_mm=round(diag, 4),
                        hole_mm=round(hole, 4),
                        clearance_mm=round(margin, 4),
                    )

    # 2. Cross-check against external BOM rows when supplied
    bom_seen_refs: dict[str, int] = {}
    if bom_rows is not None:
        for row_idx, raw_row in enumerate(bom_rows, 1):
            row = _normalize_bom_row(raw_row)
            refs = row["refs"]
            if not refs:
                continue

            if not row["dnp"] and row["qty"] is not None and row["qty"] != len(refs):
                _add(
                    "BOM_QTY_MISMATCH",
                    "error",
                    refs[0],
                    f"BOM row #{row_idx} lists {len(refs)} designator(s) ({','.join(refs[:5])}) but Quantity={row['qty']} (must be single-board unit quantity)",
                    row_index=row_idx,
                    expected_qty=len(refs),
                    actual_qty=row["qty"],
                )

            if row["part_code"] and row["comment"] and not row["dnp"]:
                comments_by_part_code[row["part_code"].upper()].add(row["comment"])

            if check_comment_automatch and not row["dnp"] and not row["part_code"]:
                reason = _is_ambiguous_comment(row["comment"])
                if reason:
                    _add(
                        "AMBIGUOUS_COMMENT_AUTOMATCH",
                        "warning",
                        refs[0],
                        f"BOM row #{row_idx} ({','.join(refs[:4])}) has {reason} ({row['comment']!r}) without a supplier part code",
                        row_index=row_idx,
                        comment=row["comment"],
                    )

            for ref in refs:
                bad_bom_ref = _invalid_designator_reason(ref)
                if bad_bom_ref and not any(
                    v["rule"] == "INVALID_DESIGNATOR_FORMAT" and v["ref"] == ref for v in violations
                ):
                    _add(
                        "INVALID_DESIGNATOR_FORMAT",
                        "error",
                        ref,
                        f"BOM row #{row_idx} designator {ref!r} has {bad_bom_ref}",
                        row_index=row_idx,
                    )
                if ref in bom_seen_refs:
                    _add(
                        "BOM_DUPLICATE_REF",
                        "error",
                        ref,
                        f"Designator {ref} appears in both BOM row #{bom_seen_refs[ref]} and row #{row_idx}",
                    )
                bom_seen_refs[ref] = row_idx

                if ref not in comps:
                    _add(
                        "BOM_UNKNOWN_REF",
                        "error",
                        ref,
                        f"BOM row #{row_idx} references {ref}, which does not exist in PCB components",
                    )
                    continue

                comp = comps[ref]
                pcb_dnp = ref in dnp_pcb_refs
                pcb_code = _comp_part_code(comp)
                if pcb_code.upper() == "DNP":
                    pcb_code = ""
                pcb_mpn = _comp_mpn(comp)

                if row["dnp"]:
                    if pcb_code and _PART_CODE_RE.match(pcb_code):
                        _add(
                            "DNP_ACTIVE_PART_CODE",
                            "error",
                            ref,
                            f"BOM marks {ref} as DNP, but PCB still holds supplier code {pcb_code!r}",
                            pcb_part_code=pcb_code,
                        )
                    continue

                if pcb_dnp:
                    _add(
                        "DNP_IN_FITTED_BOM",
                        "error",
                        ref,
                        f"PCB marks {ref} as DNP / Not Fitted, but BOM row #{row_idx} includes it as a fitted part ({row['part_code'] or row['mpn']})",
                    )
                    continue

                if row["part_code"]:
                    if not pcb_code:
                        _add(
                            "PCB_MISSING_PART_CODE",
                            "error",
                            ref,
                            f"PCB component {ref} is missing supplier code {row['part_code']!r} from BOM",
                            bom_part_code=row["part_code"],
                        )
                    elif pcb_code.upper() != row["part_code"].upper():
                        _add(
                            "PCB_PARAM_DRIFT",
                            "error",
                            ref,
                            f"PCB supplier code {pcb_code!r} on {ref} disagrees with BOM {row['part_code']!r}",
                            pcb_part_code=pcb_code,
                            bom_part_code=row["part_code"],
                        )

                if row["mpn"]:
                    if not pcb_mpn:
                        _add(
                            "PCB_MISSING_MPN",
                            "error",
                            ref,
                            f"PCB component {ref} is missing MPN {row['mpn']!r} from BOM",
                            bom_mpn=row["mpn"],
                        )
                    elif pcb_mpn.upper() != row["mpn"].upper():
                        _add(
                            "PCB_PARAM_DRIFT",
                            "error",
                            ref,
                            f"PCB MPN {pcb_mpn!r} on {ref} disagrees with BOM {row['mpn']!r}",
                            pcb_mpn=pcb_mpn,
                            bom_mpn=row["mpn"],
                        )

                if check_package_ceiling and ref.upper().startswith("C"):
                    ceil_msg = _check_mlcc_ceiling(
                        row["footprint"] or _clean_str(comp.get("pkg", "")),
                        row["comment"] or _comp_comment(comp),
                        mpn=row["mpn"] or pcb_mpn,
                    )
                    if ceil_msg and not any(
                        v["rule"] == "HIGH_CV_PACKAGE_CEILING" and v["ref"] == ref for v in violations
                    ):
                        _add(
                            "HIGH_CV_PACKAGE_CEILING",
                            "error",
                            ref,
                            ceil_msg,
                            pkg=row["footprint"] or _clean_str(comp.get("pkg", "")),
                            comment=row["comment"],
                        )

        for ref in sorted(fitted_pcb_refs - set(bom_seen_refs)):
            _add(
                "BOM_MISSING_FITTED_REF",
                "error",
                ref,
                f"Fitted PCB component {ref} is missing from the single-board BOM",
            )

    if check_comment_automatch:
        for code, cset in sorted(comments_by_part_code.items()):
            if len(cset) > 1:
                _add(
                    "SPLIT_COMMENT_FOR_SAME_PART",
                    "warning",
                    code,
                    f"Supplier part {code} appears under {len(cset)} distinct Comment strings ({sorted(cset)}), which splits EMS auto-matching into separate rows",
                    part_code=code,
                    comments=sorted(cset),
                )

    counts = collections.Counter(v["rule"] for v in violations)
    error_count = sum(1 for v in violations if v["severity"] == "error")
    warning_count = sum(1 for v in violations if v["severity"] == "warning")

    return {
        "ok": error_count == 0,
        "fitted_count": len(fitted_pcb_refs),
        "dnp_count": len(dnp_pcb_refs),
        "mechanical_count": len(mech_pcb_refs),
        "error_count": error_count,
        "warning_count": warning_count,
        "counts": dict(counts),
        "violations": violations,
    }
