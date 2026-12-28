"""Offline PCB stackup symmetry, thickness, default-dielectric & impedance auditor (``pcbtwin stackup-audit``).

Reads Altium ``.PcbDoc`` binary OLE ``Board6/Data`` (``V9_STACK_LAYER*`` & ``V9_STACKCUSTOMDATA``),
EasyEDA Pro / ``board.json`` metadata, or generic JSON stackup specs completely offline without
launching or focusing any EDA GUI.

Catches silent stackup defects that routinely escape DRC and break both mechanical enclosures
and high-speed impedance:
1. ``THICKNESS_OUT_OF_SPEC``: total board thickness deviating from target (e.g. ``2.321 mm`` vs ``1.60 mm``).
2. ``ASYMMETRIC_DIELECTRIC`` / ``ASYMMETRIC_COPPER``: non-symmetric layer pairs causing bow/twist
   and unmanufacturable press-out (commonly left behind by 6 -> 10 -> 8 layer expansion).
3. ``DEFAULT_DIELECTRIC_OUTLIER``: untouched EDA default ``12.6 mil (0.32004 mm)`` FR-4 dielectric
   layers left inside a high-layer stackup.
4. ``IMPEDANCE_MISMATCH``: single-ended or differential trace width/spacing incompatible with the
   actual adjacent reference dielectric thickness and Dk in the stackup.
"""
from __future__ import annotations

import base64
import json
import math
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any


def _to_mm(raw: Any) -> float:
    if raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip().lower()
    if not s:
        return 0.0
    if s.endswith("mil"):
        return float(s[:-3]) * 0.0254
    if s.endswith("mm"):
        return float(s[:-2])
    if s.endswith("um") or s.endswith("µm"):
        return float(s[:-2]) * 0.001
    if s.endswith("in"):
        return float(s[:-2]) * 25.4
    if s.endswith("oz"):
        return float(s[:-2]) * 0.035
    try:
        return float(s)
    except ValueError:
        return 0.0


def _read_ole_len_blocks(data: bytes) -> list[bytes]:
    blocks: list[bytes] = []
    pos = 0
    n = len(data)
    while pos + 4 <= n:
        length = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        if length == 0 or pos + length > n:
            break
        blocks.append(data[pos : pos + length].rstrip(b"\x00"))
        pos += length
    return blocks


def _parse_kv(raw: bytes) -> dict[str, str]:
    txt = raw.decode("latin1", errors="replace")
    kv: dict[str, str] = {}
    for item in txt.split("|"):
        if "=" in item:
            k, v = item.split("=", 1)
            kv[k] = v
    return kv


def parse_altium_stackup(pcbdoc_path: str | Path) -> dict[str, Any]:
    """Parse Altium Designer ``.PcbDoc`` V9 layer stack completely offline."""
    import olefile

    p = Path(pcbdoc_path)
    with olefile.OleFileIO(str(p)) as ole:
        data = ole.openstream("Board6/Data").read()

    kv: dict[str, str] = {}
    for blk in _read_ole_len_blocks(data):
        kv.update(_parse_kv(blk))

    raw_layers: dict[int, dict[str, str]] = {}
    for k, v in kv.items():
        m = re.match(r"^V9_STACK_LAYER(\d+)_(.+)$", k)
        if m:
            raw_layers.setdefault(int(m.group(1)), {})[m.group(2)] = v

    rev_date = ""
    is_sym_flag = ""
    imp_profiles: list[dict[str, str]] = []
    if "V9_STACKCUSTOMDATA" in kv:
        try:
            raw_xml = zlib.decompress(base64.b64decode(kv["V9_STACKCUSTOMDATA"])).decode(
                "utf-8-sig", errors="replace"
            )
            lt = raw_xml.find("<")
            if lt >= 0:
                root = ET.fromstring(raw_xml[lt:])
                ns = {"a": "http://altium.com/ns/LayerStackManager"}
                rev_date = root.attrib.get("RevisionDate", "")
                st = root.find(".//a:Stack", ns)
                if st is not None:
                    is_sym_flag = st.attrib.get("IsSymmetric", "")
                for imp in root.findall(".//a:ImpedanceProfile", ns):
                    imp_profiles.append(dict(imp.attrib))
        except Exception:
            pass

    layers: list[dict[str, Any]] = []
    tot_cu = 0.0
    tot_diel = 0.0
    tot_sm = 0.0
    for idx in sorted(raw_layers):
        ld = raw_layers[idx]
        name = ld.get("NAME", f"Layer{idx}")
        tc = _to_mm(ld.get("COPTHICK", ""))
        td = _to_mm(ld.get("DIELHEIGHT", ""))
        dk_raw = ld.get("DIELCONST", "")
        try:
            dk = float(dk_raw) if dk_raw else 0.0
        except ValueError:
            dk = 0.0
        mat = ld.get("DIELMATERIAL", "")
        is_sm = "SOLDER" in name.upper() or "OVERLAY" in name.upper() or "PASTE" in name.upper()
        if is_sm:
            kind = "soldermask"
            tot_sm += td
        elif tc > 0 and td <= 0:
            kind = "copper"
            tot_cu += tc
        elif td > 0 and tc <= 0:
            kind = "dielectric"
            tot_diel += td
        else:
            kind = "mixed"
            tot_cu += tc
            tot_diel += td
        layers.append(
            {
                "index": idx,
                "name": name,
                "kind": kind,
                "copper_mm": round(tc, 6),
                "dielectric_mm": round(td, 6),
                "material": mat,
                "dk": round(dk, 4) if dk > 0 else None,
            }
        )

    return {
        "source": str(p),
        "format": "altium-pcbdoc",
        "revision_date": rev_date,
        "is_symmetric_flag": is_sym_flag,
        "copper_layer_count": sum(1 for r in layers if r["copper_mm"] > 0),
        "total_copper_mm": round(tot_cu, 6),
        "total_dielectric_mm": round(tot_diel, 6),
        "total_soldermask_mm": round(tot_sm, 6),
        "total_thickness_mm": round(tot_cu + tot_diel + tot_sm, 6),
        "impedance_profiles": imp_profiles,
        "layers": layers,
    }


def parse_easyeda_pcb_records_stackup(
    pcb_records: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    source: str = "",
) -> dict[str, Any] | None:
    """Parse EasyEDA Pro ``PCB`` ``LAYER_PHYS`` + ``LAYER`` records into canonical stackup dict."""
    from pcbtwin.core.easyeda import LAYER_BOT, LAYER_INNER_END, LAYER_INNER_START, LAYER_TOP, MIL, _layer_stack_from_records

    active_stack = _layer_stack_from_records(pcb_records)
    active_cu_count = len(active_stack)
    layer_names: dict[int, str] = {}
    phys_rows: list[tuple[int, int, dict[str, Any]]] = []
    for order_idx, (h, b) in enumerate(pcb_records):
        rt = h.get("type")
        if rt == "LAYER":
            try:
                lid = int(b.get("layerId", b.get("id", 0)) or 0)
            except (TypeError, ValueError):
                lid = 0
            if not lid and isinstance(h.get("id"), str) and h["id"].startswith("["):
                try:
                    parts = json.loads(h["id"])
                    if len(parts) >= 2:
                        lid = int(parts[1])
                except Exception:
                    lid = 0
            if lid:
                layer_names[lid] = str(b.get("layerName") or b.get("name") or f"Layer{lid}")
        elif rt == "LAYER_PHYS":
            try:
                z_idx = int(b.get("zIndex", order_idx) if b.get("zIndex") is not None else order_idx)
            except (TypeError, ValueError):
                z_idx = order_idx
            phys_rows.append((z_idx, order_idx, h, b))

    if not phys_rows:
        return None

    phys_rows.sort(key=lambda item: (item[0], item[1]))
    parsed_entries: list[dict[str, Any]] = []
    raw_cu_vals: list[float] = []
    raw_diel_vals: list[float] = []
    for idx, (_z, _ord, h, b) in enumerate(phys_rows):
        try:
            lid = int(b.get("layerId", b.get("id", 0)) or 0)
        except (TypeError, ValueError):
            lid = 0
        if not lid and isinstance(h.get("id"), str) and h["id"].startswith("["):
            try:
                parts = json.loads(h["id"])
                if len(parts) >= 2:
                    lid = int(parts[1])
            except Exception:
                lid = 0
        raw_th = b.get("thickness", 0.0)
        raw_numeric: float | None = None
        explicit_unit_mm: float | None = None
        if isinstance(raw_th, (int, float)):
            raw_numeric = float(raw_th)
        elif raw_th is None or str(raw_th).strip() == "":
            raw_numeric = 0.0
        else:
            s_th = str(raw_th).strip()
            try:
                raw_numeric = float(s_th)
            except ValueError:
                explicit_unit_mm = _to_mm(s_th)
        name = str(b.get("name") or layer_names.get(lid) or f"Layer{lid or idx}")
        name_u = name.upper()
        is_cu = lid in (LAYER_TOP, LAYER_BOT) or (LAYER_INNER_START <= lid <= LAYER_INNER_END)
        is_sm = lid in {5, 6} or "SOLDER" in name_u
        if raw_numeric is not None and raw_numeric > 0:
            if is_cu:
                raw_cu_vals.append(raw_numeric)
            elif is_sm or lid in {3, 4, 7, 8} or "SILK" in name_u or "PASTE" in name_u:
                pass
            else:
                raw_diel_vals.append(raw_numeric)
        parsed_entries.append(
            {
                "idx": idx,
                "lid": lid,
                "name": name,
                "name_u": name_u,
                "body": b,
                "is_cu": is_cu,
                "is_sm": is_sm,
                "raw_numeric": raw_numeric,
                "explicit_unit_mm": explicit_unit_mm,
            }
        )

    cu_layer_count_raw = sum(
        1
        for e in parsed_entries
        if e["is_cu"] and ((e["explicit_unit_mm"] if e["explicit_unit_mm"] is not None else e["raw_numeric"] or 0.0) > 0)
    )
    # Do NOT switch on CANVAS.unit == "mm": most EasyEDA archives store LAYER_PHYS in mil
    # even when the canvas unit is mm. Detect direct-mm storage only from physically
    # unambiguous copper/dielectric thickness ranges.
    raw_sum_cu_diel = sum(raw_cu_vals) + sum(raw_diel_vals)
    is_mm_storage = (
        cu_layer_count_raw >= 2
        and bool(raw_cu_vals)
        and all(0.005 <= v <= 0.20 for v in raw_cu_vals)
        and all(0.03 <= v <= 3.0 for v in raw_diel_vals)
        and (0.30 <= raw_sum_cu_diel <= 5.0)
    )
    thickness_unit_detected = "mm" if is_mm_storage else "mil"
    unit_scale = 1.0 if is_mm_storage else MIL

    layers: list[dict[str, Any]] = []
    tot_cu = 0.0
    tot_diel = 0.0
    tot_sm = 0.0
    for entry in parsed_entries:
        idx = entry["idx"]
        lid = entry["lid"]
        b = entry["body"]
        name = entry["name"]
        name_u = entry["name_u"]
        if entry["explicit_unit_mm"] is not None:
            th_mm = entry["explicit_unit_mm"]
        else:
            th_mm = float(entry["raw_numeric"] or 0.0) * unit_scale
        # Skip 0-thickness silkscreen / paste mask entries
        if lid in {3, 4, 7, 8} or "SILK" in name_u or "PASTE" in name_u:
            if th_mm <= 1e-6:
                continue
        mat = str(b.get("material") or "")
        dk_raw = b.get("permittivity", b.get("dk"))
        dk_val: float | None = None
        if dk_raw not in (None, ""):
            try:
                fv = float(dk_raw)
                if fv > 0:
                    dk_val = round(fv, 4)
            except (TypeError, ValueError):
                dk_val = None

        if entry["is_sm"]:
            kind = "soldermask"
            tc, td = 0.0, th_mm
            tot_sm += td
        elif entry["is_cu"]:
            kind = "copper"
            tc, td = th_mm, 0.0
            tot_cu += tc
        else:
            kind = "dielectric"
            tc, td = 0.0, th_mm
            tot_diel += td

        layers.append(
            {
                "index": idx,
                "layer_id": lid,
                "name": name,
                "kind": kind,
                "copper_mm": round(tc, 6),
                "dielectric_mm": round(td, 6),
                "material": mat,
                "dk": dk_val,
            }
        )

    cu_count = sum(1 for r in layers if r["copper_mm"] > 0)
    return {
        "source": source,
        "format": "easyeda-layer-phys",
        "thickness_unit_detected": thickness_unit_detected,
        "revision_date": "",
        "is_symmetric_flag": "",
        "copper_layer_count": cu_count,
        "active_copper_layer_count": active_cu_count,
        "total_copper_mm": round(tot_cu, 6),
        "total_dielectric_mm": round(tot_diel, 6),
        "total_soldermask_mm": round(tot_sm, 6),
        "total_thickness_mm": round(tot_cu + tot_diel + tot_sm, 6),
        "impedance_profiles": [],
        "layers": layers,
    }


def load_stackup(source: str | Path) -> dict[str, Any]:
    """Load stackup from Altium ``.PcbDoc``, EasyEDA ``.epro2``/``.eprj3``/``.epcb2``, or JSON spec."""
    p = Path(source)
    ext = p.suffix.lower()
    if ext == ".pcbdoc":
        return parse_altium_stackup(p)
    if ext == ".json":
        raw = json.loads(p.read_text(encoding="utf-8"))
        if "stackup" in raw and isinstance(raw["stackup"], dict) and raw["stackup"].get("layers"):
            st = dict(raw["stackup"])
            st.setdefault("source", str(p))
            return st
        layers_in = raw.get("layers") or []
        if layers_in and all(isinstance(item, str) for item in layers_in):
            raise ValueError(
                f"JSON file {p} contains logical copper layer names only ({layers_in}) without a physical "
                "thickness/dielectric table; pass the .PcbDoc, .epro2/.epcb2, or an explicit stackup JSON spec."
            )
        layers: list[dict[str, Any]] = []
        tot_cu = 0.0
        tot_diel = 0.0
        tot_sm = 0.0
        for i, item in enumerate(layers_in):
            if not isinstance(item, dict):
                raise ValueError(f"Expected layer object dict at index {i} in {p}, got {type(item).__name__}")
            name = str(item.get("name", f"Layer{i}"))
            tc = _to_mm(item.get("copper_mm", item.get("cop_mm", item.get("copper", 0))))
            td = _to_mm(item.get("dielectric_mm", item.get("diel_mm", item.get("dielectric", 0))))
            dk = item.get("dk", item.get("er"))
            kind = str(item.get("kind", "")).lower()
            if not kind:
                if "solder" in name.lower():
                    kind = "soldermask"
                elif tc > 0 and td <= 0:
                    kind = "copper"
                elif td > 0 and tc <= 0:
                    kind = "dielectric"
                else:
                    kind = "mixed"
            if kind == "soldermask":
                tot_sm += td
            else:
                tot_cu += tc
                tot_diel += td
            layers.append(
                {
                    "index": i,
                    "name": name,
                    "kind": kind,
                    "copper_mm": round(tc, 6),
                    "dielectric_mm": round(td, 6),
                    "material": str(item.get("material", "")),
                    "dk": float(dk) if dk not in (None, "") else None,
                }
            )
        res_json: dict[str, Any] = {
            "source": str(p),
            "format": "json",
            "revision_date": str(raw.get("revision_date", "")),
            "is_symmetric_flag": str(raw.get("is_symmetric_flag", "")),
            "copper_layer_count": sum(1 for r in layers if r["copper_mm"] > 0),
            "total_copper_mm": round(tot_cu, 6),
            "total_dielectric_mm": round(tot_diel, 6),
            "total_soldermask_mm": round(tot_sm, 6),
            "total_thickness_mm": round(tot_cu + tot_diel + tot_sm, 6),
            "impedance_profiles": list(raw.get("impedance_profiles") or []),
            "layers": layers,
        }
        if raw.get("active_copper_layer_count") is not None:
            res_json["active_copper_layer_count"] = int(raw["active_copper_layer_count"])
        return res_json
    if p.is_dir() or ext in {".epro2", ".eprj3", ".epcb", ".epcb2"}:
        from pcbtwin.core.easyeda import parse_json_lines_records, split_multi_doc_stream

        if p.is_dir():
            pcb_files = sorted(list(p.rglob("*.epcb2")) + list(p.rglob("*.epcb")))
            if pcb_files:
                recs = parse_json_lines_records(pcb_files[0].read_text(encoding="utf-8", errors="replace"))
                parsed = parse_easyeda_pcb_records_stackup(recs, source=str(pcb_files[0]))
                if parsed is not None:
                    return parsed
        elif ext in {".epcb", ".epcb2"}:
            recs = parse_json_lines_records(p.read_text(encoding="utf-8", errors="replace"))
            parsed = parse_easyeda_pcb_records_stackup(recs, source=str(p))
            if parsed is not None:
                return parsed
        else:
            with zipfile.ZipFile(p, "r") as zf:
                epru_names = [n for n in zf.namelist() if n.lower().endswith(".epru")]
                for ename in epru_names:
                    txt = zf.read(ename).decode("utf-8", errors="replace")
                    for doc in split_multi_doc_stream(txt):
                        if doc["head"].get("docType") == "PCB":
                            parsed = parse_easyeda_pcb_records_stackup(doc["records"], source=str(p))
                            if parsed is not None:
                                return parsed
                for name in zf.namelist():
                    if name.lower().endswith(".epcb") or name.lower().endswith(".epcb2") or "stack" in name.lower():
                        txt = zf.read(name).decode("utf-8", errors="ignore")
                        recs = parse_json_lines_records(txt)
                        parsed = parse_easyeda_pcb_records_stackup(recs, source=str(p))
                        if parsed is not None:
                            return parsed
                        m = re.search(r'"boardThickness"\s*:\s*([0-9.]+)', txt)
                        if m:
                            th = float(m.group(1))
                            return {
                                "source": str(p),
                                "format": "easyeda-archive",
                                "revision_date": "",
                                "is_symmetric_flag": "",
                                "copper_layer_count": 0,
                                "total_copper_mm": 0.0,
                                "total_dielectric_mm": th,
                                "total_soldermask_mm": 0.0,
                                "total_thickness_mm": round(th, 6),
                                "impedance_profiles": [],
                                "layers": [],
                            }
        raise ValueError(f"No stackup table found inside EasyEDA archive: {p}")
    raise ValueError(f"Unsupported stackup source format: {p}")


def calc_microstrip_z0(w_mm: float, h_mm: float, t_mm: float = 0.035, er: float = 4.2) -> float:
    """IPC-2141 / Hammerstad-Jensen single-ended outer-layer microstrip impedance (Ohms)."""
    if w_mm <= 0 or h_mm <= 0 or er <= 1.0:
        raise ValueError("Invalid microstrip geometry")
    # Effective width correction for finite copper thickness
    we = w_mm + (t_mm / math.pi) * math.log(4.0 * math.e / math.sqrt((t_mm / h_mm) ** 2 + (t_mm / (w_mm * math.pi + 1.1 * t_mm * math.pi)) ** 2))
    u = we / h_mm
    er_eff = (er + 1.0) / 2.0 + ((er - 1.0) / 2.0) * (1.0 + 12.0 / u) ** -0.5
    if u <= 1.0:
        z0 = (60.0 / math.sqrt(er_eff)) * math.log(8.0 / u + 0.25 * u)
    else:
        z0 = (120.0 * math.pi) / (math.sqrt(er_eff) * (u + 1.393 + 0.667 * math.log(u + 1.444)))
    return round(z0, 2)


def calc_diff_microstrip_zdiff(
    w_mm: float, s_mm: float, h_mm: float, t_mm: float = 0.035, er: float = 4.2
) -> float:
    """Coupled outer-layer microstrip differential impedance (Ohms)."""
    z0 = calc_microstrip_z0(w_mm, h_mm, t_mm, er)
    coupling = 1.0 - 0.48 * math.exp(-0.96 * (s_mm / h_mm))
    return round(2.0 * z0 * coupling, 2)


def _cohn_stripline_cf(t_mm: float, b_mm: float) -> float:
    """Single-edge normalized fringing capacitance for finite-thickness stripline (Cohn 1955)."""
    r = min(max(t_mm, 0.0) / max(b_mm, 1e-9), 0.99)
    if r <= 1e-9:
        return (2.0 / math.pi) * math.log(2.0)
    return (1.0 / math.pi) * (
        (2.0 / (1.0 - r)) * math.log(1.0 / (1.0 - r) + 1.0)
        - (1.0 / (1.0 - r) - 1.0) * math.log(1.0 / ((1.0 - r) ** 2) - 1.0)
    )


def _estimate_width_for_target(
    calc_fn: Any,
    target_ohm: float,
    *,
    w_min: float = 0.02,
    w_max: float = 2.0,
) -> float | None:
    """Bisect trace width (mm) where decreasing impedance ``calc_fn(w)`` matches ``target_ohm``."""
    if target_ohm <= 0:
        return None
    z_hi = calc_fn(w_min)
    z_lo = calc_fn(w_max)
    if target_ohm >= z_hi:
        return round(w_min, 4)
    if target_ohm <= z_lo:
        return round(w_max, 4)
    lo, hi = w_min, w_max
    for _ in range(40):
        mid = 0.5 * (lo + hi)
        if calc_fn(mid) > target_ohm:
            lo = mid
        else:
            hi = mid
    return round(0.5 * (lo + hi), 4)


def _estimate_microstrip_width_for_z0(
    target_ohm: float,
    h_mm: float,
    t_mm: float,
    er: float,
    *,
    w_min: float = 0.02,
    w_max: float = 2.0,
) -> float | None:
    """Bisect outer-layer microstrip trace width (mm) achieving ``target_ohm``."""
    if h_mm <= 0 or er <= 1.0 or target_ohm <= 0:
        return None
    return _estimate_width_for_target(
        lambda w: calc_microstrip_z0(w, h_mm, t_mm, er),
        target_ohm,
        w_min=w_min,
        w_max=w_max,
    )


def _build_diff_90_guidance(
    zdiff_fn: Any,
    target_ohm: float = 90.0,
    spacings_mm: tuple[float, ...] = (0.127, 0.15, 0.20, 0.254),
) -> dict[str, Any]:
    """Compute differential width-for-spacing guidance and standard (W, S) Zdiff samples."""
    spacing_to_w: dict[str, float | None] = {}
    recommended: dict[str, Any] | None = None
    for s_mm in spacings_mm:
        z_hi = zdiff_fn(0.05, s_mm)
        z_lo = zdiff_fn(2.0, s_mm)
        if z_lo <= target_ohm <= z_hi:
            w_sol = _estimate_width_for_target(
                lambda w, _s=s_mm: zdiff_fn(w, _s),
                target_ohm,
                w_min=0.05,
                w_max=2.0,
            )
        else:
            w_sol = None
        spacing_to_w[f"{s_mm:g}mm"] = w_sol
        if w_sol is not None and 0.10 <= w_sol <= 0.60:
            if recommended is None or abs(s_mm - 0.15) < abs(recommended["spacing_mm"] - 0.15):
                recommended = {
                    "width_mm": w_sol,
                    "spacing_mm": s_mm,
                    "zdiff_ohm": zdiff_fn(w_sol, s_mm),
                }
    if recommended is None:
        for s_mm in spacings_mm:
            w_sol = spacing_to_w.get(f"{s_mm:g}mm")
            if w_sol is not None:
                recommended = {
                    "width_mm": w_sol,
                    "spacing_mm": s_mm,
                    "zdiff_ohm": zdiff_fn(w_sol, s_mm),
                }
                break
    sample_pairs = ((0.15, 0.15), (0.20, 0.15), (0.20, 0.20), (0.254, 0.127))
    zdiff_samples = {f"{w:g}/{s:g}mm": zdiff_fn(w, s) for w, s in sample_pairs}
    return {
        "target_ohm": target_ohm,
        "spacing_mm_to_width_mm": spacing_to_w,
        "recommended_pair_mm": recommended,
        "zdiff_at_ws_ohm": zdiff_samples,
    }


def calc_stripline_z0(w_mm: float, h1_mm: float, h2_mm: float, t_mm: float = 0.018, er: float = 4.2) -> float:
    """Asymmetric/symmetric stripline single-ended impedance (Ohms).

    Uses harmonic effective reference spacing ``h_eff = 2*h1*h2/(h1+h2)``
    (``b_eff = 2*h_eff + t``), IPC-2141 narrow-strip equation for ``w/(b_eff-t) < 0.35``,
    and exact Cohn wide-strip finite-thickness fringing for ``w/(b_eff-t) >= 0.35``.
    Reduces identically to symmetric Cohn/IPC-2141 stripline when ``h1 == h2``.
    """
    if w_mm <= 0 or h1_mm <= 0 or h2_mm <= 0 or t_mm < 0 or er <= 1.0:
        raise ValueError("Invalid stripline geometry")
    h_eff = (2.0 * h1_mm * h2_mm) / (h1_mm + h2_mm)
    b_eff = 2.0 * h_eff + t_mm
    if b_eff <= t_mm:
        raise ValueError("Invalid stripline geometry")
    u = w_mm / max(b_eff - t_mm, 1e-9)
    if u >= 0.35:
        cf = _cohn_stripline_cf(t_mm, b_eff)
        z0 = (94.15 / math.sqrt(er)) / (u + cf)
    else:
        arg = (4.0 * b_eff) / (0.67 * math.pi * (0.8 * w_mm + t_mm))
        z0 = (60.0 / math.sqrt(er)) * math.log(max(1.05, arg))
    return round(z0, 2)


def calc_diff_stripline_zdiff(
    w_mm: float, s_mm: float, h1_mm: float, h2_mm: float, t_mm: float = 0.018, er: float = 4.2
) -> float:
    """Coupled asymmetric/symmetric stripline differential impedance (Ohms)."""
    z0 = calc_stripline_z0(w_mm, h1_mm, h2_mm, t_mm, er)
    h_eff = (2.0 * h1_mm * h2_mm) / (h1_mm + h2_mm)
    b_eff = 2.0 * h_eff + t_mm
    coupling = 1.0 - 0.347 * math.exp(-2.9 * (s_mm / max(b_eff, 1e-6)))
    return round(2.0 * z0 * coupling, 2)


def _find_copper_layer_pos(layers: list[dict[str, Any]], layer_query: str) -> int | None:
    q = layer_query.strip().upper()
    cu_indices = [i for i, r in enumerate(layers) if r["copper_mm"] > 0]
    if not cu_indices:
        return None
    if q in {"TOP", "L1", "TOPLAYER", "TOP LAYER"}:
        return cu_indices[0]
    if q in {"BOT", "BOTTOM", "BOTTOMLAYER", "BOTTOM LAYER"}:
        return cu_indices[-1]
    m = re.match(r"^L(\d+)$", q)
    if m:
        num = int(m.group(1))
        if 1 <= num <= len(cu_indices):
            return cu_indices[num - 1]
    for i in cu_indices:
        if q in layers[i]["name"].upper():
            return i
    return None


def _adjacent_dielectric(layers: list[dict[str, Any]], pos: int, direction: int) -> tuple[float, float] | None:
    """Sum dielectric thickness and weighted Dk from copper layer at ``pos`` to next copper layer."""
    i = pos + direction
    h_tot = 0.0
    dk_weighted = 0.0
    while 0 <= i < len(layers):
        row = layers[i]
        if row["kind"] == "soldermask":
            i += direction
            continue
        if row["dielectric_mm"] > 0:
            dk = row["dk"] if row.get("dk") else 4.2
            h_tot += row["dielectric_mm"]
            dk_weighted += row["dielectric_mm"] * dk
        if row["copper_mm"] > 0:
            break
        i += direction
    if h_tot <= 0:
        return None
    return h_tot, dk_weighted / h_tot


def audit_stackup(
    stackup: dict[str, Any],
    *,
    nominal_thickness_mm: float | None = None,
    thickness_tol_mm: float = 0.12,
    max_asymmetry_mm: float = 0.03,
    suspicious_default_diel_mm: float = 0.32004,
    impedance_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Audit a parsed stackup for thickness bloat, asymmetry, default-FR4 leftovers & impedance drift."""
    findings: list[dict[str, Any]] = []
    layers = stackup.get("layers") or []
    total_mm = float(stackup.get("total_thickness_mm", 0.0))
    cu_count = int(stackup.get("copper_layer_count", 0) or 0)
    active_cu = stackup.get("active_copper_layer_count")
    if active_cu is not None and int(active_cu) > cu_count:
        findings.append(
            {
                "code": "STACKUP_MISSING_ACTIVE_COPPER_LAYERS",
                "severity": "error",
                "active_copper_layers": int(active_cu),
                "stackup_copper_layers": cu_count,
                "message": (
                    f"PCB uses {int(active_cu)} active copper layers while LAYER_PHYS defines only "
                    f"{cu_count} copper layers (untouched default stackup; configure physical stackup "
                    "or lock explicit fab stackup code at order time)."
                ),
            }
        )

    diel_rows = [r for r in layers if r["kind"] != "soldermask" and r["dielectric_mm"] > 0]
    cu_rows = [r for r in layers if r["copper_mm"] > 0]
    effective_cu_count = max(cu_count, len(cu_rows))
    min_pos_cu_mm = min((r["copper_mm"] for r in cu_rows), default=0.0)

    # 1a. Unconditional physical-plausibility guard (catches mm-vs-mil 39.37x scaling errors)
    if effective_cu_count >= 2 and total_mm > 0.0 and (
        total_mm < 0.20 or (0.0 < min_pos_cu_mm < 0.005)
    ):
        findings.append(
            {
                "code": "IMPLAUSIBLE_THICKNESS",
                "severity": "error",
                "copper_layer_count": effective_cu_count,
                "total_thickness_mm": round(total_mm, 6),
                "min_copper_mm": round(min_pos_cu_mm, 6),
                "message": (
                    f"Implausible physical stackup for {effective_cu_count}-layer board: "
                    f"total={total_mm:.6f} mm, min_copper={min_pos_cu_mm:.6f} mm "
                    "(likely mm-vs-mil 39.37x unit scaling error in source stackup metadata)."
                ),
            }
        )

    # 1b. Total board thickness check
    if nominal_thickness_mm is not None:
        delta = total_mm - nominal_thickness_mm
        if abs(delta) > thickness_tol_mm:
            findings.append(
                {
                    "code": "THICKNESS_OUT_OF_SPEC",
                    "severity": "error",
                    "actual_mm": round(total_mm, 4),
                    "nominal_mm": round(nominal_thickness_mm, 4),
                    "delta_mm": round(delta, 4),
                    "tol_mm": thickness_tol_mm,
                    "message": (
                        f"Total stackup thickness {total_mm:.3f} mm deviates from nominal "
                        f"{nominal_thickness_mm:.3f} mm by {delta:+.3f} mm (tol ±{thickness_tol_mm:.3f} mm)."
                    ),
                }
            )

    # 1c. Missing/zero dielectric permittivity guard (avoid silent Dk=4.2 fallback)
    missing_dk_layers = [
        str(r.get("name") or f"layer_{i}")
        for i, r in enumerate(diel_rows)
        if r.get("dk") is None or float(r.get("dk") or 0.0) <= 0.0
    ]
    if missing_dk_layers:
        findings.append(
            {
                "code": "MISSING_DK",
                "severity": "warning",
                "layers": missing_dk_layers,
                "fallback_dk": 4.2,
                "message": (
                    f"Dielectric layer(s) {', '.join(missing_dk_layers)} have missing/zero Dk; "
                    "impedance calculations fall back to default Dk=4.2 until explicit laminate Dk is set."
                ),
            }
        )

    # 2. Dielectric & copper mirror symmetry (excluding soldermask)

    for i in range(len(diel_rows) // 2):
        top_r = diel_rows[i]
        bot_r = diel_rows[-1 - i]
        diff = abs(top_r["dielectric_mm"] - bot_r["dielectric_mm"])
        if diff > max_asymmetry_mm:
            findings.append(
                {
                    "code": "ASYMMETRIC_DIELECTRIC",
                    "severity": "error",
                    "pair": [top_r["name"], bot_r["name"]],
                    "top_mm": top_r["dielectric_mm"],
                    "bottom_mm": bot_r["dielectric_mm"],
                    "delta_mm": round(diff, 4),
                    "message": (
                        f"Mirrored dielectrics {top_r['name']} ({top_r['dielectric_mm']:.4f} mm) vs "
                        f"{bot_r['name']} ({bot_r['dielectric_mm']:.4f} mm) differ by {diff:.4f} mm."
                    ),
                }
            )

    for i in range(len(cu_rows) // 2):
        top_r = cu_rows[i]
        bot_r = cu_rows[-1 - i]
        diff = abs(top_r["copper_mm"] - bot_r["copper_mm"])
        if diff > 0.005:
            findings.append(
                {
                    "code": "ASYMMETRIC_COPPER",
                    "severity": "warning",
                    "pair": [top_r["name"], bot_r["name"]],
                    "top_mm": top_r["copper_mm"],
                    "bottom_mm": bot_r["copper_mm"],
                    "delta_mm": round(diff, 4),
                    "message": (
                        f"Mirrored copper layers {top_r['name']} ({top_r['copper_mm']:.4f} mm) vs "
                        f"{bot_r['name']} ({bot_r['copper_mm']:.4f} mm) are asymmetric."
                    ),
                }
            )

    # 3. Default 12.6 mil (0.32004 mm) Altium leftover dielectric detection in >=6L boards
    if len(cu_rows) >= 6:
        for i, dr in enumerate(diel_rows):
            mirror = diel_rows[-1 - i]
            if (
                abs(dr["dielectric_mm"] - suspicious_default_diel_mm) <= 0.003
                and abs(dr["dielectric_mm"] - mirror["dielectric_mm"]) > max_asymmetry_mm
            ):
                findings.append(
                    {
                        "code": "DEFAULT_DIELECTRIC_OUTLIER",
                        "severity": "error",
                        "layer": dr["name"],
                        "dielectric_mm": dr["dielectric_mm"],
                        "mirror_layer": mirror["name"],
                        "mirror_mm": mirror["dielectric_mm"],
                        "message": (
                            f"Layer {dr['name']} has untouched default ~12.6 mil ({dr['dielectric_mm']:.4f} mm) "
                            f"dielectric vs mirrored {mirror['name']} ({mirror['dielectric_mm']:.4f} mm)."
                        ),
                    }
                )

    # 4. Controlled impedance checks against actual adjacent dielectric height & Dk
    imp_results: list[dict[str, Any]] = []
    for chk in impedance_checks or []:
        lay_q = str(chk["layer"])
        w_mm = float(chk["width_mm"])
        s_mm = chk.get("spacing_mm")
        target = float(chk["target_ohm"])
        tol_pct = float(chk.get("tol_pct", 10.0))
        pos = _find_copper_layer_pos(layers, lay_q)
        if pos is None:
            findings.append(
                {
                    "code": "IMPEDANCE_LAYER_NOT_FOUND",
                    "severity": "error",
                    "layer": lay_q,
                    "message": f"Copper layer {lay_q!r} not found in stackup.",
                }
            )
            continue
        t_mm = layers[pos]["copper_mm"] or 0.035
        cu_positions = [idx for idx, r in enumerate(layers) if r["copper_mm"] > 0]
        is_outer = pos == cu_positions[0] or pos == cu_positions[-1]
        if is_outer:
            direction = 1 if pos == cu_positions[0] else -1
            adj = _adjacent_dielectric(layers, pos, direction)
            if not adj:
                continue
            h_mm, dk = adj
            if s_mm is not None and float(s_mm) > 0:
                calc = calc_diff_microstrip_zdiff(w_mm, float(s_mm), h_mm, t_mm, dk)
                mode = "diff_microstrip"
            else:
                calc = calc_microstrip_z0(w_mm, h_mm, t_mm, dk)
                mode = "se_microstrip"
            ref_info = {"h_mm": round(h_mm, 5), "dk": round(dk, 3)}
        else:
            up = _adjacent_dielectric(layers, pos, -1)
            dn = _adjacent_dielectric(layers, pos, 1)
            if not up or not dn:
                continue
            h1, dk1 = up
            h2, dk2 = dn
            dk = (dk1 / h1 + dk2 / h2) / (1.0 / h1 + 1.0 / h2)
            if s_mm is not None and float(s_mm) > 0:
                calc = calc_diff_stripline_zdiff(w_mm, float(s_mm), h1, h2, t_mm, dk)
                mode = "diff_stripline"
            else:
                calc = calc_stripline_z0(w_mm, h1, h2, t_mm, dk)
                mode = "se_stripline"
            ref_info = {"h1_mm": round(h1, 5), "h2_mm": round(h2, 5), "dk": round(dk, 3)}

        err_pct = round(100.0 * (calc - target) / target, 2)
        res_item = {
            "layer": layers[pos]["name"],
            "mode": mode,
            "width_mm": w_mm,
            "spacing_mm": float(s_mm) if s_mm is not None else None,
            "target_ohm": target,
            "computed_ohm": calc,
            "error_pct": err_pct,
            **ref_info,
        }
        imp_results.append(res_item)
        if abs(err_pct) > tol_pct:
            findings.append(
                {
                    "code": "IMPEDANCE_MISMATCH",
                    "severity": "error",
                    **res_item,
                    "tol_pct": tol_pct,
                    "message": (
                        f"{layers[pos]['name']} ({mode}, W={w_mm}mm"
                        f"{'' if s_mm is None else f', S={s_mm}mm'}): computed {calc} Ohm vs "
                        f"target {target} Ohm ({err_pct:+.1f}%, tol ±{tol_pct:.1f}%)."
                    ),
                }
            )

    # 5. Reference microstrip impedance guidance & ultra-thin stackup notice (non-fatal info)
    ref_guidance: dict[str, Any] | None = None
    cu_positions = [idx for idx, r in enumerate(layers) if r["copper_mm"] > 0]
    if len(cu_positions) >= 2 and total_mm >= 0.20:
        outer_candidates: list[tuple[str, float, float, float]] = []
        top_adj = _adjacent_dielectric(layers, cu_positions[0], 1)
        if top_adj is not None:
            outer_candidates.append(
                (str(layers[cu_positions[0]].get("name") or "TOP"), top_adj[0], layers[cu_positions[0]]["copper_mm"] or 0.035, top_adj[1])
            )
        bot_adj = _adjacent_dielectric(layers, cu_positions[-1], -1)
        if bot_adj is not None:
            outer_candidates.append(
                (str(layers[cu_positions[-1]].get("name") or "BOT"), bot_adj[0], layers[cu_positions[-1]]["copper_mm"] or 0.035, bot_adj[1])
            )
        if outer_candidates:
            ref_layer, h_out, t_out, dk_out = min(outer_candidates, key=lambda x: x[1])
            std_widths = (0.10, 0.12, 0.127, 0.15, 0.20, 0.254)
            z0_by_w = {
                f"{w:g}mm": calc_microstrip_z0(w, h_out, t_out, dk_out)
                for w in std_widths
            }
            w50 = _estimate_microstrip_width_for_z0(50.0, h_out, t_out, dk_out)
            outer_diff90 = _build_diff_90_guidance(
                lambda w, s: calc_diff_microstrip_zdiff(w, s, h_out, t_out, dk_out)
            )
            inner_guidance: list[dict[str, Any]] = []
            asym_inners: list[dict[str, Any]] = []
            for in_pos in cu_positions[1:-1]:
                up = _adjacent_dielectric(layers, in_pos, -1)
                dn = _adjacent_dielectric(layers, in_pos, 1)
                if not up or not dn:
                    continue
                h1, dk1 = up
                h2, dk2 = dn
                t_in = layers[in_pos]["copper_mm"] or 0.0175
                dk_in = (dk1 / h1 + dk2 / h2) / (1.0 / h1 + 1.0 / h2)
                near_h = min(h1, h2)
                far_h = max(h1, h2)
                ratio = far_h / max(near_h, 1e-6)
                is_asym = ratio > 2.5
                w50_in = _estimate_width_for_target(
                    lambda w, _h1=h1, _h2=h2, _t=t_in, _dk=dk_in: calc_stripline_z0(w, _h1, _h2, _t, _dk),
                    50.0,
                    w_min=0.02,
                    w_max=2.0,
                )
                z0_in_by_w = {
                    f"{w:g}mm": calc_stripline_z0(w, h1, h2, t_in, dk_in)
                    for w in std_widths
                }
                diff90_in = _build_diff_90_guidance(
                    lambda w, s, _h1=h1, _h2=h2, _t=t_in, _dk=dk_in: calc_diff_stripline_zdiff(
                        w, s, _h1, _h2, _t, _dk
                    )
                )
                item: dict[str, Any] = {
                    "layer": str(layers[in_pos].get("name") or f"L{cu_positions.index(in_pos) + 1}"),
                    "h1_mm": round(h1, 5),
                    "h2_mm": round(h2, 5),
                    "copper_mm": round(t_in, 5),
                    "dk": round(dk_in, 3),
                    "asymmetry_ratio": round(ratio, 3),
                    "is_asymmetric": is_asym,
                    "estimated_50ohm_width_mm": w50_in,
                    "z0_at_widths_ohm": z0_in_by_w,
                    "diff_90ohm_stripline": diff90_in,
                }
                if is_asym:
                    rec_in = diff90_in.get("recommended_pair_mm")
                    if rec_in:
                        item["zdiff_without_near_plane_est_ohm"] = calc_diff_microstrip_zdiff(
                            rec_in["width_mm"], rec_in["spacing_mm"], far_h, t_in, dk_in
                        )
                    else:
                        item["zdiff_without_near_plane_est_ohm"] = calc_diff_microstrip_zdiff(
                            0.20, 0.20, far_h, t_in, dk_in
                        )
                    asym_inners.append(item)
                inner_guidance.append(item)
            ref_guidance = {
                "reference_layer": ref_layer,
                "outer_prepreg_mm": round(h_out, 5),
                "outer_copper_mm": round(t_out, 5),
                "outer_dk": round(dk_out, 3),
                "estimated_50ohm_width_mm": w50,
                "z0_at_widths_ohm": z0_by_w,
                "outer_diff_90ohm_microstrip": outer_diff90,
                "inner_layers": inner_guidance,
                "is_asymmetric_inner_stackup": bool(asym_inners),
            }
            if asym_inners:
                sample_in = asym_inners[0]
                rec_s = sample_in["diff_90ohm_stripline"].get("recommended_pair_mm")
                if rec_s:
                    pair_desc = f"W={rec_s['width_mm']:.3f}mm/S={rec_s['spacing_mm']:.3f}mm"
                    z_ref = rec_s["zdiff_ohm"]
                else:
                    pair_desc = "W=0.200mm/S=0.200mm"
                    z_ref = sample_in["diff_90ohm_stripline"]["zdiff_at_ws_ohm"]["0.2/0.2mm"]
                z_jump = sample_in["zdiff_without_near_plane_est_ohm"]
                asym_names = [a["layer"] for a in asym_inners]
                findings.append(
                    {
                        "code": "ASYMMETRIC_INNER_REFERENCE_NOTICE",
                        "severity": "info",
                        "layers": asym_names,
                        "max_asymmetry_ratio": max(a["asymmetry_ratio"] for a in asym_inners),
                        "prepreg_mm": round(min(sample_in["h1_mm"], sample_in["h2_mm"]), 5),
                        "core_mm": round(max(sample_in["h1_mm"], sample_in["h2_mm"]), 5),
                        "estimated_zdiff_dual_plane_ohm": z_ref,
                        "estimated_zdiff_missing_near_plane_ohm": z_jump,
                        "message": (
                            f"Asymmetric inner-layer stackup detected ({', '.join(asym_names)}: "
                            f"core {max(sample_in['h1_mm'], sample_in['h2_mm']):.4f} mm / "
                            f"prepreg {min(sample_in['h1_mm'], sample_in['h2_mm']):.4f} mm = "
                            f"{sample_in['asymmetry_ratio']:.2f}x > 2.5x): inner differential pairs "
                            f"(e.g. {pair_desc}) MUST maintain continuous coverage on BOTH adjacent "
                            f"reference planes; omitting the closer outer GND plane causes a large "
                            f"Zdiff jump (est. {z_ref:.1f}Ω -> {z_jump:.1f}Ω)."
                        ),
                    }
                )
            is_ultra_thin = nominal_thickness_mm is None and total_mm < 1.2
            is_thin_prepreg = h_out < 0.10
            if is_ultra_thin or is_thin_prepreg:
                reasons: list[str] = []
                if is_ultra_thin:
                    reasons.append(f"total thickness {total_mm:.3f} mm (< 1.20 mm)")
                if is_thin_prepreg:
                    reasons.append(f"outer prepreg {h_out:.4f} mm (< 0.10 mm)")
                sample_str = ", ".join(f"{k}={v:.2f}Ω" for k, v in z0_by_w.items())
                findings.append(
                    {
                        "code": "THIN_STACKUP_IMPEDANCE_NOTICE",
                        "severity": "info",
                        "total_thickness_mm": round(total_mm, 4),
                        "outer_prepreg_mm": round(h_out, 5),
                        "outer_dk": round(dk_out, 3),
                        "estimated_50ohm_width_mm": w50,
                        "z0_at_widths_ohm": z0_by_w,
                        "message": (
                            f"Thin stackup detected ({'; '.join(reasons)}): estimated 50Ω SE microstrip "
                            f"width is ~{w50:.3f} mm ({ref_layer}, Dk={dk_out:.2f}); reference Z0: {sample_str}."
                        ),
                    }
                )

    err_count = sum(1 for f in findings if f["severity"] == "error")
    return {
        "ok": err_count == 0,
        "source": stackup.get("source", ""),
        "format": stackup.get("format", ""),
        "copper_layer_count": stackup.get("copper_layer_count", 0),
        "total_thickness_mm": total_mm,
        "nominal_thickness_mm": nominal_thickness_mm,
        "error_count": err_count,
        "warning_count": sum(1 for f in findings if f["severity"] == "warning"),
        "info_count": sum(1 for f in findings if f["severity"] == "info"),
        "reference_impedance_guidance": ref_guidance,
        "impedance_results": imp_results,
        "findings": findings,
    }
