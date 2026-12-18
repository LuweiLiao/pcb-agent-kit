"""EasyEDA Pro / JLCEDA Pro native CLI schematic JavaScript generators.

Generates project-agnostic async JavaScript snippets for ``lceda-pro invoke --session <id> --code-file``:
  1. ``build_sch_dump_js``   - Extracts true canvas geometry (components, pins, wire segments,
     resolved visible attributes, free texts, rectangles) into the JSON schema consumed by
     ``pcbtwin sch-audit``.
  2. ``build_sch_polish_js`` - Normalizes tiny library default fonts (< 9pt -> 10pt), hides
     redundant red ``GND`` text on upright blue Ground flags, and mathematically centers 100% of
     wire net labels horizontally (``rotation: 0``) on their widest unobstructed sub-segment.
  3. ``build_sch_engine_js`` - Reusable two-pass schematic builder library respecting the EasyEDA
     Pro ONLINE cloud persistence rule:
       Pass 1: ``SCH_Source*`` components + native ``Reuse Block / Group ID / Channel ID`` +
               ``setNoConnect`` + ``updateAttribute`` -> ``waitCanvasSynced``
       Pass 2: Pure Canvas orthogonal wires / rails / boxes / notes + strictly upright ``rot=0``
               net flags + ``polishPageTypographyAndLabels`` + ``auditPageCleanliness``.
"""
from __future__ import annotations

import json
from typing import Any


def build_sch_dump_js(schematics: list[str] | None = None) -> str:
    """Emit async JS for ``lceda-pro invoke`` to dump all (or selected) schematic pages."""
    filter_json = json.dumps(schematics or [], ensure_ascii=False)
    return f"""// pcbtwin EasyEDA Pro schematic geometry dumper (use with `lceda-pro invoke --code-file`)
const __targetNames = new Set({filter_json});
const __schs = await eda.dmt_Schematic.getAllSchematicsInfo() || [];
const __selected = __targetNames.size ? __schs.filter(s => __targetNames.has(s.name)) : __schs;
const __out = [];

for (const sch of __selected) {{
  const pages = sch.page || [];
  for (let idx = 0; idx < pages.length; idx++) {{
    const pg = pages[idx];
    const tab = await eda.dmt_EditorControl.openDocument(pg.uuid);
    if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
    await new Promise(r => setTimeout(r, 150));

    const compsRaw = await eda.sch_PrimitiveComponent.getAll() || [];
    const attrsRaw = await eda.sch_PrimitiveAttribute.getAll() || [];
    const wiresRaw = await eda.sch_PrimitiveWire.getAll() || [];
    const textsRaw = await eda.sch_PrimitiveText.getAll() || [];
    const rectsRaw = await eda.sch_PrimitiveRectangle.getAll() || [];

    const attrsByParent = {{}};
    for (const a of attrsRaw) {{
      const pid = a.getState_ParentPrimitiveId?.();
      if (!pid) continue;
      if (!attrsByParent[pid]) attrsByParent[pid] = {{}};
      attrsByParent[pid][a.getState_Key?.()] = a.getState_Value?.();
    }}
    const resolveExpr = (pid, val) => {{
      if (typeof val !== 'string') return '';
      const m = val.match(/^=\\{{(.+)\\}}$/);
      if (m && attrsByParent[pid]) return String(attrsByParent[pid][m[1]] ?? val);
      return val;
    }};

    const sheetIds = new Set();
    const comps = [];
    const compIds = new Set();
    for (const c of compsRaw) {{
      const cid = c.getState_PrimitiveId();
      const ctype = c.getState_ComponentType?.();
      if (ctype === 'sheet') {{ sheetIds.add(cid); continue; }}
      compIds.add(cid);
      let cPins = [];
      try {{
        const gp = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(cid) || [];
        cPins = gp.map(p => ({{
          num: String(p.getState_PinNumber?.() ?? ''),
          name: String(p.getState_PinName?.() ?? ''),
          x: p.getState_X?.(),
          y: p.getState_Y?.(),
          rot: p.getState_Rotation?.(),
          len: p.getState_PinLength?.(),
          nc: !!p.getState_NoConnect?.(),
        }}));
      }} catch (e) {{}}
      comps.push({{
        id: cid,
        type: ctype,
        des: c.getState_Designator?.() || '',
        name: c.getState_Name?.() || '',
        net: c.getState_Net?.() || '',
        x: c.getState_X?.(),
        y: c.getState_Y?.(),
        rot: c.getState_Rotation?.() || 0,
        mirror: !!c.getState_Mirror?.(),
        subPart: c.getState_SubPartName?.() || '',
        pins: cPins,
      }});
    }}

    const wireIds = new Set();
    const wires = [];
    for (const w of wiresRaw) {{
      const wid = w.getState_PrimitiveId();
      wireIds.add(wid);
      wires.push({{
        id: wid,
        net: w.getState_Net?.() || '',
        line: w.getState_Line?.() || [],
      }});
    }}

    const visAttrs = [];
    for (const a of attrsRaw) {{
      const pid = a.getState_ParentPrimitiveId?.();
      if (!pid || sheetIds.has(pid)) continue;
      if (a.getState_ValueVisible?.() !== true && a.getState_KeyVisible?.() !== true) continue;
      const ax = a.getState_X?.();
      const ay = a.getState_Y?.();
      if (ax === null || ax === undefined || ay === null || ay === undefined) continue;
      const key = a.getState_Key?.() || '';
      const text = resolveExpr(pid, a.getState_Value?.() || '');
      if (!text) continue;
      const parentKind = wireIds.has(pid) ? 'wire' : (compIds.has(pid) ? 'comp' : 'other');
      visAttrs.push({{
        id: a.getState_PrimitiveId(),
        parent: pid,
        parentKind,
        key,
        text,
        x: ax,
        y: ay,
        rot: a.getState_Rotation?.(),
        fs: a.getState_FontSize?.(),
        align: a.getState_AlignMode?.(),
      }});
    }}

    const texts = textsRaw.map(t => ({{
      id: t.getState_PrimitiveId(),
      x: t.getState_X?.(),
      y: t.getState_Y?.(),
      rot: t.getState_Rotation?.() || 0,
      fs: t.getState_FontSize?.() || 8,
      align: t.getState_AlignMode?.() ?? 1,
      color: t.getState_TextColor?.() || '',
      text: t.getState_Content?.() || '',
    }}));

    const rects = rectsRaw.map(r => ({{
      id: r.getState_PrimitiveId(),
      x: r.getState_TopLeftX?.() ?? r.getState_X?.(),
      y: r.getState_TopLeftY?.() ?? r.getState_Y?.(),
      w: r.getState_Width?.(),
      h: r.getState_Height?.(),
      color: r.getState_LineColor?.() || '',
    }}));

    __out.push({{
      schematic: sch.name,
      pageIndex: idx + 1,
      pageName: pg.name,
      pageUuid: pg.uuid,
      comps,
      wires,
      visAttrs,
      texts,
      rects,
    }});
  }}
}}
return __out;
"""


_POLISH_AND_AUDIT_HELPERS_JS = r"""
// Automated Typography & Wire-Label Polisher (cures RC-1, RC-2, RC-5 globally)
async function polishPageTypographyAndLabels(options = {}) {
  const minFont = Number(options.minFontSize ?? 10);
  const hideGndText = options.hideGndText !== false;
  const labelOverrides = options.labelOverrides || {};

  const approxWidth = (s, fs = 10) => {
    const sc = (fs || 10) / 10.0;
    let w = 0;
    for (const ch of String(s || '')) {
      const o = ch.charCodeAt(0);
      if (o > 0x2E80) w += 10.2 * sc;
      else if ('MW\u03a9'.includes(ch)) w += 7.4 * sc;
      else if ("il1I.,:;!'|".includes(ch)) w += 3.3 * sc;
      else if ('_- /()'.includes(ch)) w += 4.5 * sc;
      else if ((ch >= 'A' && ch <= 'Z') || (ch >= '0' && ch <= '9')) w += 5.6 * sc;
      else w += 4.8 * sc;
    }
    return w;
  };
  const parseSegs = (line) => {
    const segs = [];
    if (!Array.isArray(line) || !line.length) return segs;
    if (Array.isArray(line[0])) {
      for (const sub of line) segs.push(...parseSegs(sub));
      return segs;
    }
    if (line.length >= 4 && line.length % 4 === 0) {
      for (let i = 0; i < line.length; i += 4) {
        const [x1, y1, x2, y2] = [line[i], line[i + 1], line[i + 2], line[i + 3]];
        if (Math.abs(x1 - x2) > 1e-4 || Math.abs(y1 - y2) > 1e-4) segs.push([x1, y1, x2, y2]);
      }
    } else {
      for (let i = 0; i < line.length - 2; i += 2) {
        const [x1, y1, x2, y2] = [line[i], line[i + 1], line[i + 2], line[i + 3]];
        if (Math.abs(x1 - x2) > 1e-4 || Math.abs(y1 - y2) > 1e-4) segs.push([x1, y1, x2, y2]);
      }
    }
    return segs;
  };

  const comps = await eda.sch_PrimitiveComponent.getAll() || [];
  const wires = await eda.sch_PrimitiveWire.getAll() || [];
  const attrs = await eda.sch_PrimitiveAttribute.getAll() || [];
  const rects = await eda.sch_PrimitiveRectangle.getAll() || [];

  const compIds = new Set();
  const gndFlagIds = new Set();
  const sheetIds = new Set();
  const allPins = [];
  for (const c of comps) {
    const cid = c.getState_PrimitiveId();
    const ct = c.getState_ComponentType?.();
    if (ct === 'sheet') { sheetIds.add(cid); continue; }
    compIds.add(cid);
    if (ct === 'netflag') {
      const netName = String(c.getState_Net?.() || c.getState_Name?.() || '').toUpperCase();
      if (netName === 'GND') gndFlagIds.add(cid);
      continue;
    }
    try {
      const ps = await eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId(cid) || [];
      for (const p of ps) allPins.push({ x: p.getState_X?.(), y: p.getState_Y?.() });
    } catch (e) {}
  }

  const wireMap = new Map();
  const vSegs = [];
  const deg = new Map();
  const bump = (x, y) => {
    const k = `${Math.round(x * 2) / 2},${Math.round(y * 2) / 2}`;
    deg.set(k, (deg.get(k) || 0) + 1);
  };
  for (const w of wires) {
    const wid = w.getState_PrimitiveId();
    const segs = parseSegs(w.getState_Line?.() || []);
    wireMap.set(wid, { net: w.getState_Net?.() || '', segs });
    for (const [x1, y1, x2, y2] of segs) {
      bump(x1, y1); bump(x2, y2);
      if (Math.abs(x1 - x2) < 1e-3) {
        vSegs.push({ x: x1, y0: Math.min(y1, y2), y1: Math.max(y1, y2) });
      }
    }
  }
  const junctions = [];
  for (const [k, d] of deg.entries()) {
    if (d >= 3) {
      const [jx, jy] = k.split(',').map(Number);
      junctions.push({ x: jx, y: jy });
    }
  }
  const boxBorders = rects.map(r => {
    const rx0 = r.getState_TopLeftX?.() ?? r.getState_X?.();
    const ry1 = r.getState_TopLeftY?.() ?? r.getState_Y?.();
    return { x0: rx0, x1: rx0 + r.getState_Width?.(), y0: ry1 - r.getState_Height?.(), y1: ry1 };
  });

  let fixedFonts = 0;
  let fixedLabels = 0;
  let hiddenGndTexts = 0;
  for (const a of attrs) {
    const pid = a.getState_ParentPrimitiveId?.();
    if (!pid || sheetIds.has(pid)) continue;
    const aid = a.getState_PrimitiveId();

    if (hideGndText && gndFlagIds.has(pid)) {
      const k = a.getState_Key?.();
      if ((k === 'Name' || k === 'Global Net Name') && a.getState_ValueVisible?.() !== false) {
        await eda.sch_PrimitiveAttribute.modify(aid, { valueVisible: false });
        hiddenGndTexts++;
      }
      continue;
    }

    if (a.getState_ValueVisible?.() !== true) continue;

    if (compIds.has(pid)) {
      const fs = a.getState_FontSize?.();
      if (fs !== null && fs !== undefined && fs < minFont - 1) {
        await eda.sch_PrimitiveAttribute.modify(aid, { fontSize: minFont });
        fixedFonts++;
      }
      continue;
    }

    if (wireMap.has(pid) && a.getState_Key?.() === 'Name') {
      const net = a.getState_Value?.() || '';
      if (!net) continue;
      if (labelOverrides[net]) {
        const ov = labelOverrides[net];
        await eda.sch_PrimitiveAttribute.modify(aid, { x: ov.x, y: ov.y, rotation: ov.rot ?? 0 });
        fixedLabels++;
        continue;
      }
      const winfo = wireMap.get(pid);
      const tw = approxWidth(net, a.getState_FontSize?.() || minFont);
      const byY = new Map();
      for (const [x1, y1, x2, y2] of winfo.segs) {
        if (Math.abs(y1 - y2) < 1e-3) {
          const rk = Math.round(y1 * 2) / 2;
          if (!byY.has(rk)) byY.set(rk, []);
          byY.get(rk).push([Math.min(x1, x2), Math.max(x1, x2)]);
        }
      }
      const candidates = [];
      for (const [y, rawInts] of byY.entries()) {
        rawInts.sort((u, v) => u[0] - v[0]);
        const merged = [];
        for (const [a0, b0] of rawInts) {
          if (merged.length && a0 <= merged[merged.length - 1][1] + 0.5) {
            merged[merged.length - 1][1] = Math.max(merged[merged.length - 1][1], b0);
          } else {
            merged.push([a0, b0]);
          }
        }
        for (const [sx0, sx1] of merged) {
          const cuts = new Set([sx0, sx1]);
          const blocked = new Set();
          const markCut = (cx) => {
            if (cx >= sx0 - 1 && cx <= sx1 + 1) {
              const clamped = Math.max(sx0, Math.min(sx1, cx));
              cuts.add(clamped);
              blocked.add(clamped);
            }
          };
          for (const vs of vSegs) {
            if (vs.y0 <= y + 10.5 && vs.y1 >= y - 0.5) markCut(vs.x);
          }
          for (const j of junctions) {
            if (j.y >= y - 2 && j.y <= y + 11.5) markCut(j.x);
          }
          for (const p of allPins) {
            if (Math.abs(p.y - y) < 2) markCut(p.x);
          }
          for (const b of boxBorders) {
            if (y >= b.y0 - 1 && y <= b.y1 + 1) { markCut(b.x0); markCut(b.x1); }
          }
          const sorted = Array.from(cuts).sort((u, v) => u - v);
          for (let i = 0; i < sorted.length - 1; i++) {
            const p0 = sorted[i], p1 = sorted[i + 1];
            const padL = blocked.has(p0) ? 7 : 4;
            const padR = blocked.has(p1) ? 7 : 4;
            const aClean = p0 + padL;
            const bClean = p1 - padR;
            const avail = bClean - aClean;
            if (avail > 2) candidates.push({ y, aClean, bClean, avail, rawLen: p1 - p0 });
          }
        }
      }
      if (candidates.length) {
        candidates.sort((u, v) => v.avail - u.avail);
        const best = candidates[0];
        let nx = Math.round(((best.aClean + best.bClean - tw) / 2) * 2) / 2;
        if (best.avail >= tw) nx = Math.max(best.aClean, Math.min(best.bClean - tw, nx));
        await eda.sch_PrimitiveAttribute.modify(aid, { x: nx, y: best.y, rotation: 0 });
        fixedLabels++;
      } else if ((a.getState_Rotation?.() || 0) !== 0) {
        await eda.sch_PrimitiveAttribute.modify(aid, { rotation: 0 });
        fixedLabels++;
      }
    }
  }
  return { fixedFonts, fixedLabels, hiddenGndTexts };
}

async function auditPageCleanliness() {
  const overlaps = await eda.sch_Document.checkComponentOverlaps?.();
  const comps = await eda.sch_PrimitiveComponent.getAll() || [];
  const wires = await eda.sch_PrimitiveWire.getAll() || [];
  const attrs = await eda.sch_PrimitiveAttribute.getAll() || [];
  const wireIds = new Set(wires.map(w => w.getState_PrimitiveId()));
  const badFlags = [];
  for (const c of comps) {
    if (c.getState_ComponentType?.() === 'netflag') {
      const rot = c.getState_Rotation?.() || 0;
      if (rot !== 0) {
        badFlags.push({ id: c.getState_PrimitiveId(), net: c.getState_Net?.() || c.getState_Name?.(), rot, x: c.getState_X?.(), y: c.getState_Y?.() });
      }
    }
  }
  const badWireLabels = [];
  for (const a of attrs) {
    if (wireIds.has(a.getState_ParentPrimitiveId?.()) && a.getState_Key?.() === 'Name' && a.getState_ValueVisible?.() === true && (a.getState_Value?.() || '') !== '') {
      const rot = a.getState_Rotation?.() || 0;
      if (rot !== 0) {
        badWireLabels.push({ id: a.getState_PrimitiveId(), net: a.getState_Value?.(), rot, x: a.getState_X?.(), y: a.getState_Y?.() });
      }
    }
  }
  return { overlaps: overlaps?.overlaps || [], badFlags, badWireLabels };
}
"""


def build_sch_polish_js(
    schematics: list[str] | None = None,
    *,
    min_font_size: float = 10.0,
    hide_gnd_text: bool = True,
    label_overrides: dict[str, dict[str, Any]] | None = None,
    save: bool = True,
) -> str:
    """Emit async JS for ``lceda-pro invoke`` to polish fonts, GND flags, and wire net labels."""
    filter_json = json.dumps(schematics or [], ensure_ascii=False)
    opts_json = json.dumps(
        {
            "minFontSize": min_font_size,
            "hideGndText": hide_gnd_text,
            "labelOverrides": label_overrides or {},
        },
        ensure_ascii=False,
    )
    save_js = "await eda.sch_Document.save(); await new Promise(r => setTimeout(r, 300));" if save else ""
    return (
        "// pcbtwin EasyEDA Pro schematic typography & wire-label polisher\n"
        + _POLISH_AND_AUDIT_HELPERS_JS
        + f"""
const __targetNames = new Set({filter_json});
const __opts = {opts_json};
const __schs = await eda.dmt_Schematic.getAllSchematicsInfo() || [];
const __selected = __targetNames.size ? __schs.filter(s => __targetNames.has(s.name)) : __schs;
const __report = [];

for (const sch of __selected) {{
  for (const pg of (sch.page || [])) {{
    const tab = await eda.dmt_EditorControl.openDocument(pg.uuid);
    if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
    await eda.sch_Document.waitForAllDocsConsistent({{ timeoutMs: 8000 }});
    const pol = await polishPageTypographyAndLabels(__opts);
    try {{ await eda.dmt_EditorControl.zoomToAllPrimitives(tab); }} catch (_) {{}}
    {save_js}
    const clean = await auditPageCleanliness();
    __report.push({{
      schematic: sch.name,
      pageName: pg.name,
      ...pol,
      overlaps: clean.overlaps.length,
      badFlags: clean.badFlags,
      badWireLabels: clean.badWireLabels,
    }});
  }}
}}
return __report;
"""
    )


def build_sch_engine_js() -> str:
    """Emit the reusable two-pass EasyEDA Pro schematic builder helper library.

    Follows the verified ONLINE cloud persistence rule:
      - Pass 1: ``SCH_SourcePrimitiveComponent.add`` (with native Reuse Block metadata),
        ``updateAttribute``, ``SCH_SourcePin.setNoConnect`` -> ``waitCanvasSynced``
      - Pass 2: Pure Canvas API orthogonal wires/rails/boxes/notes + strictly upright
        ``rot=0`` Power/GND flags + ``polishPageTypographyAndLabels`` + ``auditPageCleanliness``.
    """
    return (
        r"""// pcbtwin EasyEDA Pro Two-Pass Modular Schematic Engine (ONLINE + local .eprj3 safe)
const devCache = (globalThis.__devCache = globalThis.__devCache || {});
const symSideCache = (globalThis.__symSideCache = globalThis.__symSideCache || {});

async function resolveDev(spec) {
  const key = spec.custom ? ('C:' + spec.lib + ':' + spec.name) : ('L:' + spec.cid);
  if (devCache[key]) return devCache[key];
  let info;
  if (spec.custom) {
    let hit = null;
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        const found = await eda.lib_Device.search(spec.name, spec.lib, undefined, undefined, 10, 1);
        hit = (found || []).find(d => d.name === spec.name);
        if (hit) break;
      } catch (e) {}
      await new Promise(r => setTimeout(r, 700 * (attempt + 1)));
    }
    if (!hit) throw new Error('Custom device not found: ' + spec.name);
    info = { libraryUuid: spec.lib, name: spec.name, symbolUuid: hit.symbolUuid };
  } else {
    let item = null;
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        const d = await eda.lib_Device.getByLcscIds(spec.cid);
        item = Array.isArray(d) ? d[0] : d;
        if (item) break;
      } catch (e) {}
      await new Promise(r => setTimeout(r, 600 * (attempt + 1)));
    }
    if (!item) throw new Error('LCSC device not found after retries: ' + spec.cid);
    info = { libraryUuid: item.libraryUuid, name: item.name, symbolUuid: item.symbolUuid };
  }
  devCache[key] = info;
  return info;
}

function rotateSide(side, rot, mirror) {
  let s = side;
  if (mirror) {
    if (s === 'left') s = 'right';
    else if (s === 'right') s = 'left';
  }
  const order = ['right', 'top', 'left', 'bottom'];
  const idx = order.indexOf(s);
  if (idx < 0) return 'left';
  const steps = ((Math.round((rot || 0) / 90) % 4) + 4) % 4;
  return order[(idx + steps) % 4];
}

async function getSymbolPinSides(dev, subPartName) {
  const key = dev.symbolUuid + ':' + (subPartName || '');
  if (symSideCache[key]) return symSideCache[key];
  const g = await eda.lib_Symbol.getGeometry(dev.symbolUuid, dev.libraryUuid, subPartName);
  const map = {};
  for (const p of (g?.pins || [])) map[String(p.pinNumber)] = p.side;
  symSideCache[key] = map;
  return map;
}

async function waitPageConsistent(pageUuid, maxMs = 20000) {
  const t0 = Date.now();
  while (Date.now() - t0 < maxMs) {
    const c = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 2500 });
    if (c?.ok) return true;
    const me = (c?.details || []).find(d => d.doc === pageUuid);
    if (me && me.pendingTasks === 0 && me.lastStatus === 'success') return true;
    await new Promise(r => setTimeout(r, 400));
  }
  return false;
}

async function waitCanvasSynced(pageUuid, expectedCount, maxMs = 90000) {
  const t0 = Date.now();
  while (Date.now() - t0 < maxMs) {
    const c = await eda.sch_Document.waitForAllDocsConsistent({ timeoutMs: 2500 });
    const me = (c?.details || []).find(d => d.doc === pageUuid);
    const myOk = !!c?.ok || (!!me && me.pendingTasks === 0 && me.lastStatus === 'success');
    const comps = (await eda.sch_PrimitiveComponent.getAll() || []).filter(x => x.getState_Designator?.());
    if (myOk && comps.length >= expectedCount) {
      await new Promise(r => setTimeout(r, 600));
      const comps2 = (await eda.sch_PrimitiveComponent.getAll() || []).filter(x => x.getState_Designator?.());
      if (comps2.length >= expectedCount) return comps2.length;
    }
    await new Promise(r => setTimeout(r, 600));
  }
  const comps = (await eda.sch_PrimitiveComponent.getAll() || []).filter(x => x.getState_Designator?.());
  throw new Error(`waitCanvasSynced timeout after ${maxMs}ms: got ${comps.length}, expected >= ${expectedCount}`);
}

async function prepareFreshA4Page(pageUuid) {
  const tab = await eda.dmt_EditorControl.openDocument(pageUuid);
  if (tab) await eda.dmt_EditorControl.waitForDocumentReady(tab);
  await waitPageConsistent(pageUuid, 15000);
  const comps = await eda.sch_PrimitiveComponent.getAll() || [];
  const toDel = [];
  for (const c of comps) {
    if (c.getState_ComponentType?.() !== 'sheet') toDel.push(c.getState_PrimitiveId());
  }
  if (toDel.length) await eda.sch_PrimitiveComponent.delete(toDel);
  const wires = await eda.sch_PrimitiveWire.getAll() || [];
  if (wires.length) await eda.sch_PrimitiveWire.delete(wires.map(w => w.getState_PrimitiveId()));
  const texts = await eda.sch_PrimitiveText.getAll() || [];
  if (texts.length) await eda.sch_PrimitiveText.delete(texts.map(t => t.getState_PrimitiveId()));
  const rects = await eda.sch_PrimitiveRectangle.getAll() || [];
  if (rects.length) await eda.sch_PrimitiveRectangle.delete(rects.map(r => r.getState_PrimitiveId()));
  await eda.sch_Document.save();
  await waitPageConsistent(pageUuid, 15000);
}

// Pass 1: Source API components + native Reuse Block metadata + setNoConnect + exact attrPos
async function placeComponentsPass1(ctx, compSpecs) {
  const { projectId, schematicName, pageName } = ctx;
  const P = {};
  for (const spec of compSpecs) {
    const dev = await resolveDev(spec);
    const props = Object.assign({}, spec.props || {});
    if (spec.reuse) {
      props['Reuse Block'] = String(spec.reuse.block);
      props['Group ID'] = String(spec.reuse.group ?? '1');
      props['Channel ID'] = String(spec.reuse.channel);
    }
    const addOpts = {
      projectId, schematicName, pageName,
      libraryUuid: dev.libraryUuid,
      name: dev.name,
      x: spec.x, y: spec.y,
      designator: spec.des,
      rotation: spec.rot || 0,
      mirror: !!spec.mirror,
    };
    if (spec.subPartName) addOpts.subPartName = spec.subPartName;
    if (Object.keys(props).length) addOpts.properties = props;

    const res = await eda.sch_SourcePrimitiveComponent.add(addOpts);
    if (!res || !res.ok) throw new Error(`add failed ${spec.des}: ${JSON.stringify(res)}`);
    const pid = res.value.primitiveId;
    const key = spec.alias || spec.des;

    if (spec.attrPos) {
      for (const [akey, cfg] of Object.entries(spec.attrPos)) {
        const uopts = { projectId, schematicName, pageName, primitiveId: pid, key: akey };
        if (cfg.x !== undefined) uopts.x = cfg.x;
        else if (cfg.dx !== undefined) uopts.x = spec.x + cfg.dx;
        if (cfg.y !== undefined) uopts.y = cfg.y;
        else if (cfg.dy !== undefined) uopts.y = spec.y + cfg.dy;
        if (cfg.rot !== undefined) uopts.rotation = cfg.rot;
        if (cfg.vv !== undefined) uopts.valueVisible = cfg.vv;
        if (cfg.kv !== undefined) uopts.keyVisible = cfg.kv;
        await eda.sch_SourcePrimitiveComponent.updateAttribute(uopts);
      }
    }

    const gres = await eda.sch_SourcePin.getGeometry({ projectId, schematicName, pageName, primitiveId: pid });
    let pins = (gres && gres.ok && Array.isArray(gres.value)) ? gres.value : [];
    if (spec.subPartName && pins.length) {
      const subSet = new Set(Object.keys(await getSymbolPinSides(dev, spec.subPartName)));
      pins = pins.filter(p => subSet.has(String(p.pinNumber)));
    }
    if (!pins.length) {
      const cres = await eda.sch_SourcePrimitiveComponent.get({ projectId, schematicName, pageName, primitiveId: pid });
      if (!cres || !cres.ok) throw new Error(`get failed ${spec.des}: ${JSON.stringify(cres)}`);
      const baseSides = await getSymbolPinSides(dev, spec.subPartName);
      const subSet = spec.subPartName ? new Set(Object.keys(baseSides)) : null;
      pins = (cres.value?.pins || [])
        .filter(p => !subSet || subSet.has(String(p.pinNumber ?? p.number)))
        .map(p => {
          const pnum = String(p.pinNumber ?? p.number);
          return { pinId: p.pinId || p.id, pinNumber: pnum, x: p.x, y: p.y, side: rotateSide(baseSides[pnum] || 'left', spec.rot || 0, !!spec.mirror) };
        });
    }

    P[key] = {};
    const ncSet = new Set((spec.nc || []).map(String));
    for (const p of pins) {
      const pnum = String(p.pinNumber);
      P[key][pnum] = { x: p.x, y: p.y, side: p.side };
      if (ncSet.has(pnum)) {
        const nc = await eda.sch_SourcePin.setNoConnect({
          projectId, schematicName, pageName, primitiveId: pid, pinId: p.pinId, noConnect: true,
        });
        if (!nc || !nc.ok) throw new Error(`setNoConnect failed ${spec.des}.${pnum}: ${JSON.stringify(nc)}`);
      }
    }
  }
  return P;
}

// Pass 2: Pure Canvas orthogonal wires, red module boxes, notes, and strictly upright rot=0 flags
async function drawPagePass2(P, ops) {
  function pt(ref) {
    if (Array.isArray(ref)) return { x: ref[0], y: ref[1], side: null };
    const [des, pin] = ref.split('.');
    const p = P[des]?.[pin];
    if (!p) throw new Error(`Pin ref not found: ${ref}`);
    return p;
  }

  async function addWire(coords, net = undefined) {
    const clean = [];
    for (let i = 0; i < coords.length; i += 2) {
      const x = coords[i], y = coords[i + 1];
      if (clean.length >= 2 && clean[clean.length - 2] === x && clean[clean.length - 1] === y) continue;
      clean.push(x, y);
    }
    if (clean.length < 4) return null;
    const w = net ? await eda.sch_PrimitiveWire.create(clean, net) : await eda.sch_PrimitiveWire.create(clean);
    if (!w) throw new Error(`wire create failed coords=${JSON.stringify(clean)} net=${net}`);
    return w;
  }

  async function placeUprightFlag(kind, net, x, y) {
    if (kind === 'Ground') {
      const f = await eda.sch_PrimitiveComponent.createNetFlag('Ground', net || 'GND', x, y, 0, false);
      if (!f) throw new Error(`Ground flag failed at (${x},${y})`);
      const fid = f.getState_PrimitiveId();
      if (!net || String(net).toUpperCase() === 'GND') {
        try {
          const aids = await eda.sch_PrimitiveAttribute.getAllPrimitiveId(fid) || [];
          const ats = aids.length ? (await eda.sch_PrimitiveAttribute.get(aids) || []) : [];
          for (const a of ats) {
            const k = a.getState_Key();
            if ((k === 'Name' || k === 'Global Net Name') && a.getState_ValueVisible() !== false) {
              await eda.sch_PrimitiveAttribute.modify(a.getState_PrimitiveId(), { valueVisible: false });
            }
          }
        } catch (e) {}
      }
      return fid;
    }
    const f = await eda.sch_PrimitiveComponent.createNetFlag('Power', net, x, y, 0, false);
    if (!f) throw new Error(`Power flag failed ${net} at (${x},${y})`);
    return f.getState_PrimitiveId();
  }

  let wCount = 0;
  for (const op of ops) {
    if (op.op === 'box') {
      const bcol = op.color || '#C83232';
      await eda.sch_PrimitiveRectangle.create(op.x, op.y, op.w, op.h, 0, 0, bcol, 'none', 1, 0);
      if (op.title) await eda.sch_PrimitiveText.create(op.x + 12, op.y - 12, op.title, 0, bcol, null, op.titleSize || 11, true, false, false, 1);
      const notes = op.notes || [];
      for (let i = 0; i < notes.length; i++) {
        const ny = op.y - op.h + 10 + (notes.length - 1 - i) * 14;
        await eda.sch_PrimitiveText.create(op.x + 12, ny, notes[i], 0, '#555555', null, 8, false, false, false, 3);
      }
    } else if (op.op === 'text') {
      await eda.sch_PrimitiveText.create(op.x, op.y, op.content, op.rot || 0, op.color || '#555555', null, op.size || 8, !!op.bold, false, false, op.align || 1);
    } else if (op.op === 'flag') {
      await placeUprightFlag(op.kind, op.net, op.x, op.y);
    } else if (op.op === 'wire') {
      const coords = [];
      for (const item of op.pts) {
        if (typeof item === 'string') { const p = pt(item); coords.push(p.x, p.y); }
        else if (Array.isArray(item)) coords.push(item[0], item[1]);
        else if (item && typeof item === 'object') { const p = pt(item.ref); coords.push(p.x + (item.dx || 0), p.y + (item.dy || 0)); }
      }
      await addWire(coords, op.net);
      wCount++;
    } else if (op.op === 'conn') {
      const a = pt(op.a), b = pt(op.b), mode = op.mode || 'hv';
      let coords;
      if (mode === 'direct' || a.x === b.x || a.y === b.y) coords = [a.x, a.y, b.x, b.y];
      else if (mode === 'hv') coords = [a.x, a.y, b.x, a.y, b.x, b.y];
      else if (mode === 'vh') coords = [a.x, a.y, a.x, b.y, b.x, b.y];
      else if (mode === 'viaX') coords = [a.x, a.y, op.x, a.y, op.x, b.y, b.x, b.y];
      else if (mode === 'viaY') coords = [a.x, a.y, a.x, op.y, b.x, op.y, b.x, b.y];
      await addWire(coords, op.net);
      wCount++;
    } else if (op.op === 'stub') {
      const p = pt(op.ref), len = op.len || 110, side = op.side || p.side;
      let ex = p.x, ey = p.y;
      if (side === 'left') ex -= len;
      else if (side === 'right') ex += len;
      else if (side === 'top') ey += len;
      else if (side === 'bottom') ey -= len;
      await addWire([p.x, p.y, ex, ey], op.net);
      wCount++;
    } else if (op.op === 'pinGnd') {
      const p = pt(op.ref), len = op.len || 20, side = op.side || p.side;
      if (side === 'bottom') {
        const ey = p.y - len;
        await placeUprightFlag('Ground', op.net || 'GND', p.x, ey);
        await addWire([p.x, p.y, p.x, ey]);
      } else if (side === 'top') {
        const dx = op.dx ?? 20, topY = p.y + 10, ey = topY - (op.drop ?? 20);
        await addWire([p.x, p.y, p.x, topY, p.x + dx, topY, p.x + dx, ey]);
        await placeUprightFlag('Ground', op.net || 'GND', p.x + dx, ey);
      } else {
        const ex = p.x + (side === 'left' ? -len : len), ey = p.y - (op.drop ?? 15);
        await addWire([p.x, p.y, ex, p.y, ex, ey]);
        await placeUprightFlag('Ground', op.net || 'GND', ex, ey);
      }
      wCount++;
    } else if (op.op === 'pinPwr') {
      const p = pt(op.ref), len = op.len || 20, side = op.side || p.side;
      if (side === 'top') {
        const ey = p.y + len;
        await placeUprightFlag('Power', op.net, p.x, ey);
        await addWire([p.x, p.y, p.x, ey]);
      } else if (side === 'bottom') {
        const dx = op.dx ?? 20, botY = p.y - 10, ey = botY + (op.rise ?? 25);
        await addWire([p.x, p.y, p.x, botY, p.x + dx, botY, p.x + dx, ey]);
        await placeUprightFlag('Power', op.net, p.x + dx, ey);
      } else {
        const ex = p.x + (side === 'left' ? -len : len), ey = p.y + (op.dy ?? 15);
        await addWire([p.x, p.y, ex, p.y, ex, ey]);
        await placeUprightFlag('Power', op.net, ex, ey);
      }
      wCount++;
    } else if (op.op === 'railH') {
      const pts = op.refs.map(r => pt(r)), xs = pts.map(p => p.x);
      const minX = op.minX !== undefined ? op.minX : Math.min(...xs);
      const maxX = op.maxX !== undefined ? op.maxX : Math.max(...xs);
      const ry = op.y;
      if (maxX > minX) { await addWire([minX, ry, maxX, ry], op.net); wCount++; }
      if (op.flagKind) {
        const fx = op.flagX !== undefined ? op.flagX : Math.round(((minX + maxX) / 2) / 5) * 5;
        const fy = ry + (op.flagDy !== undefined ? op.flagDy : (op.flagKind === 'Power' ? 20 : -20));
        await placeUprightFlag(op.flagKind, op.flagNet, fx, fy);
        await addWire([fx, fy, fx, ry]);
        wCount++;
      }
      for (const p of pts) if (p.y !== ry) { await addWire([p.x, p.y, p.x, ry]); wCount++; }
    } else if (op.op === 'railV') {
      const pts = op.refs.map(r => pt(r)), ys = pts.map(p => p.y);
      const minY = op.minY !== undefined ? op.minY : Math.min(...ys);
      const maxY = op.maxY !== undefined ? op.maxY : Math.max(...ys);
      const rx = op.x;
      if (maxY > minY) { await addWire([rx, minY, rx, maxY], op.net); wCount++; }
      if (op.flagKind) {
        const fy = op.flagY !== undefined ? op.flagY : (op.flagKind === 'Power' ? maxY + 20 : minY - 20);
        const touchY = fy > maxY ? maxY : (fy < minY ? minY : fy);
        await placeUprightFlag(op.flagKind, op.flagNet, rx, fy);
        await addWire([rx, fy, rx, touchY]);
        wCount++;
      }
      for (const p of pts) if (p.x !== rx) { await addWire([p.x, p.y, rx, p.y]); wCount++; }
    }
  }
  return wCount;
}
"""
        + _POLISH_AND_AUDIT_HELPERS_JS
    )
