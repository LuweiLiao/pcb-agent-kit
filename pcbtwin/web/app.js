// 底板孪生前端：2D 整板视图 + 模块拖动 + 实时飞线 + 方案对比；3D 见 view3d.js
const $ = (id) => document.getElementById(id);
const api = async (url, opt = {}) => {
  const r = await fetch(url, { headers: { 'Content-Type': 'application/json' }, ...opt });
  return r.json();
};

let board, modules, modOf = {}, modMap = {}, nets = {}, netList = [], bundles = [];
const LAYERS = ['TOP', 'L2', 'L3', 'L4', 'L5', 'L6', 'L7', 'BOT'];   // 核心板 8 层（11-23）：L2、L7 为 GND，L6 为电源，TOP/L3/L4/L5/BOT 走信号（10 层的旧 L7 -> L5，旧 L5 -> L6，旧 L6/L9 -> L7）
const CUCOL = { TOP: '#FF0000', L2: '#00A000', L3: '#BC8E00', L4: '#70DBFA', L5: '#FF69B4', L6: '#9966FF', L7: '#9ACD32', BOT: '#0000FF' };   // 颜色跟着数据走：旧 L7 信号的粉色给 L5，旧 L5 电源的紫色给 L6，旧 L6 GND 的黄绿给 L7
const cuShow = { TOP: false, L2: false, L3: false, L4: false, L5: false, L6: false, L7: false, BOT: false };
const isPower = (n) => /^(\+|VDD|Vpwm|PWM-VDD|VBUS|USB_VBUS|VS\d)/i.test(n);

const view = { s: 18, ox: 0, oy: 0, side: 'top' };
const panes = {
  A: { cv: $('cvA'), name: 'snapshot', pl: {}, metrics: null, editable: false },
  B: { cv: $('cvB'), name: '', pl: {}, metrics: null, editable: false },
};
let base = null;          // snapshot metrics
let sel = [];             // selected refs
let drag = null, pan = null, undo = [];
let hiNet = '';             // 高亮网：别的网压暗
let hiTrack = '';           // 高亮的一段线或一个孔（design 里的 id）
let iso = false;            // 只看这一网：别的网完全不画
let _hk = null, _hs = new Set();
const hiSet = () => { if (_hk !== hiNet) { _hk = hiNet; _hs = new Set(hiNet.split(',').map((s) => s.trim()).filter(Boolean)); } return _hs; };   // 高亮框可填多个网，逗号隔开
const isHi = (n) => hiSet().has(n);
const dimNet = (n) => hiNet && !isHi(n);
const dimA = (n, a = 1) => (!hiNet || isHi(n) ? a : iso ? 0 : 0.1);   // 高亮时别的网的透明度

function hue(s) { let h = 0; for (const ch of s) h = (h * 31 + ch.charCodeAt(0)) >>> 0; return h % 360; }
function modColor(m, a = 1) { return modMap[m]?.fixed ? `rgba(150,150,150,${a})` : `hsla(${hue(m)},70%,58%,${a})`; }

function pose(pl, r) { const o = pl[r]; const c = board.comps[r]; return o ? [o.x, o.y, o.vrot] : [c.x, c.y, c.vrot]; }
function xf(pl, r, pts) {
  const [x, y, a] = pose(pl, r); const t = a * Math.PI / 180, ca = Math.cos(t), sa = Math.sin(t);
  return pts.map(([px, py]) => [x + px * ca - py * sa, y + px * sa + py * ca]);
}
// ---- 换面：pl[r].flip=true = 相对 board.json 里原来所在的面换到另一面（位置不变，vrot 取反，x 镜像；与服务端 metrics.Board 同一套算法）----
function isFlip(pl, r) { const o = pl[r]; return !!(o && o.flip); }
function sideOf(pl, r) { const s = board.comps[r].side; return isFlip(pl, r) ? (s === 'TOP' ? 'BOT' : 'TOP') : s; }
function padLayers(pl, r, p) { if (p.th || !isFlip(pl, r)) return p.layers; return p.layers.map((L) => (L === 'TOP' ? 'BOT' : L === 'BOT' ? 'TOP' : L)); }
function outlineLocal(pl, r) { const c = board.comps[r]; return isFlip(pl, r) ? c.voutline.map(([x, y]) => [-x, y]) : c.voutline; }
function padXY(pl, r) { const c = board.comps[r]; const f = isFlip(pl, r) ? -1 : 1; return xf(pl, r, c.pads.map((p) => [f * p.vx, p.vy])); }

// 世界(mm, y 向上) <-> 屏幕
function w2s(cv, x, y) {
  const W = cv.clientWidth, H = cv.clientHeight;
  const sx = view.side === 'bot' ? -1 : 1;
  return [W / 2 + (sx * x - view.ox) * view.s, H / 2 - (y - view.oy) * view.s];
}
function s2w(cv, X, Y) {
  const W = cv.clientWidth, H = cv.clientHeight;
  const sx = view.side === 'bot' ? -1 : 1;
  return [((X - W / 2) / view.s + view.ox) * sx, -(Y - H / 2) / view.s + view.oy];
}

function prim(pts) {
  const n = pts.length; if (n < 2) return [];
  const inT = new Array(n).fill(false); inT[0] = true;
  const d = pts.map((p) => Math.hypot(p[0] - pts[0][0], p[1] - pts[0][1])); const par = new Array(n).fill(0); const out = [];
  for (let k = 1; k < n; k++) {
    let j = -1, bd = Infinity;
    for (let i = 0; i < n; i++) if (!inT[i] && d[i] < bd) { bd = d[i]; j = i; }
    out.push([pts[par[j]], pts[j]]); inT[j] = true;
    for (let i = 0; i < n; i++) if (!inT[i]) { const nd = Math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1]); if (nd < d[i]) { d[i] = nd; par[i] = j; } }
  }
  return out;
}

function ratsnest(pl) {
  const pads = {}; for (const r in board.comps) pads[r] = padXY(pl, r);
  const sig = [], pwr = [];
  for (const n of netList) {
    const pts = nets[n].map(([r, i]) => pads[r][i]);
    (isPower(n) ? pwr : sig).push(...prim(pts));
  }
  return { sig, pwr };
}

// ---- AD 风格画法：黑底、AD 默认层色、各层不透明叠画、当前层最上；贴片焊盘随层色，通孔/过孔银色 ----
const SILK = { TOP: '#FFFF00', BOT: '#808000' };
const MULTI = '#C0C0C0', HOLE = '#4a4a4a', BOARD = '#000000', WS = '#1b1b1b', EDGE = '#FF00FF', GRAY = '#3a3a3a';
const DCOL = { TOP: '#FF0000', L2: '#00A000', L3: '#BC8E00', L4: '#70DBFA', L5: '#FF69B4', L6: '#9966FF', L7: '#9ACD32', BOT: '#0000FF' };
const desShow = { TOP: true, L2: true, L3: true, L4: true, L5: true, L6: true, L7: true, BOT: true };
let curL = 'TOP', single = false;
function layerOrder() {     // 远面先画，当前层最后
  const o = view.side === 'top' ? [...LAYERS].reverse() : [...LAYERS];
  return [...o.filter((L) => L !== curL), curL];
}
function colOf(L) { return single && L !== curL ? GRAY : DCOL[L]; }
function padPath(g, p, w, h) {
  g.beginPath();
  if (p.shape === 'circle') g.arc(0, 0, w / 2, 0, 7);
  else if (p.shape === 'oval') g.roundRect(-w / 2, -h / 2, w, h, Math.min(w, h) / 2);
  else g.rect(-w / 2, -h / 2, w, h);
}
function eachPad(P, fn) {        // fn(c, r, p, X, Y, ang, xy)
  const cv = P.cv;
  for (const r in board.comps) {
    const c = board.comps[r];
    if (!(sideOf(P.pl, r) === 'TOP' ? $('showTop').checked : $('showBot').checked)) continue;
    const pads = padXY(P.pl, r); const [, , vr] = pose(P.pl, r);
    c.pads.forEach((p, i) => {
      const [X, Y] = w2s(cv, pads[i][0], pads[i][1]);
      const pa = isFlip(P.pl, r) ? -p.arot + vr + c.vrot : p.arot + vr - c.vrot;      // 换面件：焊盘转角随 x 镜像取反
      const ang = (pa * Math.PI) / 180 * (view.side === 'bot' ? 1 : -1);
      fn(c, r, p, X, Y, ang, pads[i]);
    });
  }
}
function drawGrid(g, cv) {
  const W = cv.clientWidth, H = cv.clientHeight;
  const [xa0, yb] = s2w(cv, 0, 0), [xb0, ya] = s2w(cv, W, H);
  const xa = Math.min(xa0, xb0), xb = Math.max(xa0, xb0);
  for (const [step, colr, minpx] of [[1, '#161616', 7], [10, '#2a2a2a', 2]]) {
    if (step * view.s < minpx) continue;
    g.strokeStyle = colr; g.lineWidth = 1; g.beginPath();
    for (let x = Math.ceil(xa / step) * step; x <= xb; x += step) { const X = Math.round(w2s(cv, x, 0)[0]) + 0.5; g.moveTo(X, 0); g.lineTo(X, H); }
    for (let y = Math.ceil(ya / step) * step; y <= yb; y += step) { const Y = Math.round(w2s(cv, 0, y)[1]) + 0.5; g.moveTo(0, Y); g.lineTo(W, Y); }
    g.stroke();
  }
}
function drawText(g, s, X, Y, px, colr, rot = 0) {
  g.save(); g.translate(X, Y); if (rot) g.rotate(rot);
  g.font = `${px}px Consolas, "Microsoft YaHei", monospace`; g.textAlign = 'center'; g.textBaseline = 'middle';
  g.fillStyle = colr; g.fillText(s, 0, 0); g.restore();
}
const upright = (a) => { let r = a % Math.PI; if (r > Math.PI / 2 + 1e-3) r -= Math.PI; if (r < -Math.PI / 2 - 1e-3) r += Math.PI; return r; };

function draw(P) {
  const cv = P.cv; const dpr = window.devicePixelRatio || 1;
  if (cv.width !== cv.clientWidth * dpr) { cv.width = cv.clientWidth * dpr; cv.height = cv.clientHeight * dpr; }
  const g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.fillStyle = WS; g.fillRect(0, 0, cv.clientWidth, cv.clientHeight);
  const poly = (pts, close = true) => { g.beginPath(); pts.forEach(([x, y], i) => { const [X, Y] = w2s(cv, x, y); i ? g.lineTo(X, Y) : g.moveTo(X, Y); }); if (close) g.closePath(); };
  const ring = (pts) => { pts.forEach(([x, y], i) => { const [X, Y] = w2s(cv, x, y); i ? g.lineTo(X, Y) : g.moveTo(X, Y); }); g.closePath(); };
  const line = (pts) => { g.beginPath(); pts.forEach((p, i) => { const [X, Y] = w2s(cv, p[0], p[1]); i ? g.lineTo(X, Y) : g.moveTo(X, Y); }); g.stroke(); };
  // 板：黑底 + 栅格 + 开槽 + 板框
  g.save(); poly(board.outline); g.fillStyle = BOARD; g.fill(); g.clip(); drawGrid(g, cv); g.restore();
  for (const co of board.cutouts || []) { poly(co); g.fillStyle = WS; g.fill(); g.strokeStyle = EDGE; g.lineWidth = 1; g.stroke(); }
  poly(board.outline); g.strokeStyle = EDGE; g.lineWidth = 1; g.stroke();
  const d = P.design, desOn = !!(d && $('showDes').checked);
  const near = view.side === 'top' ? 'TOP' : 'BOT';
  const sideOn = { TOP: $('showTop').checked, BOT: $('showBot').checked };
  g.lineCap = 'round'; g.lineJoin = 'round';
  // 各铜层：AD 快照铜 → 铺铜 → 线 → 本层贴片焊盘
  for (const L of layerOrder()) {
    if (!desShow[L]) continue;
    const col = colOf(L);
    if (cuShow[L]) {
      g.strokeStyle = col; g.fillStyle = col; g.globalAlpha = 0.5;
      const rep = new Set((d && d.replace_nets) || []);   // [pcbtwin] 方案里重画的网：不画 AD 原来的线
      const dropT = new Set(((d && d.drop_ad) || {}).tracks || []);   // [pcbtwin] 方案里拆掉的 AD 原线（按下标）
      for (let ti = 0; ti < board.tracks.length; ti++) { const t = board.tracks[ti]; if (t[0] !== L || rep.has(t[1]) || dropT.has(ti)) continue; { g.lineWidth = Math.max(1, t[6] * view.s); g.beginPath(); g.moveTo(...w2s(cv, t[2], t[3])); g.lineTo(...w2s(cv, t[4], t[5])); g.stroke(); } }
      for (const rg of board.regions) if (rg[0] === L) { poly(rg[2]); g.fill(); }
      g.globalAlpha = 1;
    }
    if (desOn && P.poured && $('showPour').checked) {
      g.fillStyle = col;
      for (const q of P.poured) if (q.layer === L) {
        g.globalAlpha = dimA(q.net);
        g.beginPath(); for (const [ext, holes] of q.polys) for (const rg of [ext, ...holes]) ring(rg); g.fill('evenodd');
      }
      g.globalAlpha = 1;
      if (hiNet) { g.strokeStyle = '#fff'; g.lineWidth = 1; g.setLineDash([4, 3]); for (const q of d.pours || []) if (q.layer === L && isHi(q.net)) { poly(q.pts); g.stroke(); } g.setLineDash([]); }
    }
    if (desOn) {
      g.strokeStyle = col;
      for (const t of d.tracks) if (t.layer === L) { g.globalAlpha = dimA(t.net); g.lineWidth = Math.max(1, t.w * view.s); line(t.pts); }
      g.globalAlpha = 1;
    }
    if ((L === 'TOP' || L === 'BOT') && sideOn[L]) {
      g.fillStyle = col;
      eachPad(P, (c, r, p, X, Y, ang) => {
        if (p.th || !padLayers(P.pl, r, p).includes(L)) return;
        g.save(); g.translate(X, Y); g.rotate(ang); padPath(g, p, p.w * view.s, p.h * view.s);
        g.globalAlpha = dimA(p.net); g.fill(); g.restore();
      });
      g.globalAlpha = 1;
    }
  }
  // 多层：通孔焊盘、过孔（银色 + 孔）
  eachPad(P, (c, r, p, X, Y, ang) => {
    if (!p.th) return;
    g.save(); g.translate(X, Y); g.rotate(ang); padPath(g, p, p.w * view.s, p.h * view.s);
    g.globalAlpha = dimA(p.net); g.fillStyle = MULTI; g.fill();
    if (p.hole_shape === 'slot' && p.slot_length && p.slot_width && p.slot_length > p.slot_width) {
      const srot = ((p.slot_rot || 0) * Math.PI) / 180 * (view.side === 'bot' ? 1 : -1);
      const half = (p.slot_length - p.slot_width) / 2 * view.s;
      g.rotate(srot - ang);
      g.strokeStyle = HOLE; g.lineWidth = Math.max(1, p.slot_width * view.s); g.lineCap = 'round';
      g.beginPath(); g.moveTo(-half, 0); g.lineTo(half, 0); g.stroke();
    } else if (p.hole) {
      g.beginPath(); g.arc(0, 0, Math.max(1, p.hole / 2 * view.s), 0, 7); g.fillStyle = HOLE; g.fill();
    }
    g.restore();
  });
  if (desOn) for (const v of d.vias) {
    const [X, Y] = w2s(cv, v.x, v.y); g.globalAlpha = dimA(v.net); if (!g.globalAlpha) continue;
    g.fillStyle = MULTI; g.beginPath(); g.arc(X, Y, Math.max(2, v.d / 2 * view.s), 0, 7); g.fill();
    g.fillStyle = HOLE; g.beginPath(); g.arc(X, Y, Math.max(1, v.h / 2 * view.s), 0, 7); g.fill();
  }
  g.globalAlpha = 1;
  if (desOn && hiTrack) drawHiTrack(P, g, cv, line);
  if (Object.values(cuShow).some((v) => v)) { g.strokeStyle = MULTI; g.lineWidth = 1; const repV = new Set((d && d.replace_nets) || []); const dropV = new Set(((d && d.drop_ad) || {}).vias || []); for (let vi = 0; vi < board.vias.length; vi++) { const v = board.vias[vi]; if (repV.has(v[4]) || dropV.has(vi)) continue; const [X, Y] = w2s(cv, v[0], v[1]); g.beginPath(); g.arc(X, Y, Math.max(1.5, v[2] / 2 * view.s), 0, 7); g.stroke(); } }
  // 丝印：器件框 + 位号（远面先画）；可选按模块着色
  const modOn = $('showMod').checked;
  for (const side of [near === 'TOP' ? 'BOT' : 'TOP', near]) {
    if (!sideOn[side]) continue;
    const far = side !== near;
    for (const r in board.comps) {
      const c = board.comps[r]; if (sideOf(P.pl, r) !== side || outlineLocal(P.pl, r).length < 3) continue;
      const ol = xf(P.pl, r, outlineLocal(P.pl, r)), isSel = sel.includes(r) && P === panes.A;
      poly(ol);
      if (modOn) { g.fillStyle = modColor(c.module, far ? 0.08 : 0.22); g.fill(); }
      if (isSel) { g.fillStyle = 'rgba(255,255,255,0.15)'; g.fill(); }
      g.strokeStyle = isSel ? '#fff' : modOn ? modColor(c.module, far ? 0.5 : 0.95) : SILK[side];
      g.globalAlpha = hiNet && !isSel ? 0.25 : 1; g.lineWidth = isSel ? 2 : Math.min(2, Math.max(1, 0.1 * view.s)); g.stroke(); g.globalAlpha = 1;
      if (!$('showRef').checked) continue;
      const xs = ol.map((q) => q[0]), ys = ol.map((q) => q[1]);
      const bw = Math.max(...xs) - Math.min(...xs), bh = Math.max(...ys) - Math.min(...ys);
      const fitPx = (a, b) => Math.min(b * view.s * 0.55, a * view.s * 1.6 / r.length, 0.9 * view.s, 28);   // a 沿字方向，b 垂直
      const pxH = fitPx(bw, bh), pxV = fitPx(bh, bw), vert = pxV > pxH * 1.2, px = vert ? pxV : pxH;
      if (px >= 7) drawText(g, r, ...w2s(cv, (Math.max(...xs) + Math.min(...xs)) / 2, (Math.max(...ys) + Math.min(...ys)) / 2), px,
        hiNet ? '#666' : SILK[side], vert ? -Math.PI / 2 : 0);
    }
  }
  // 放大后在焊盘、当前层走线上标网名（AD 同样做法）
  if (view.s >= 40 && $('showNetName').checked) {
    eachPad(P, (c, r, p, X, Y, ang) => {
      if (!p.net || !(p.th || padLayers(P.pl, r, p).includes(near)) || !sideOn[sideOf(P.pl, r)]) return;
      const lw = Math.max(p.w, p.h) * view.s, sw = Math.min(p.w, p.h) * view.s;
      const px = Math.min(sw * 0.45, lw * 1.5 / Math.max(3, p.net.length), 14);
      if (px < 6) return;
      drawText(g, p.net, X, Y, px, dimNet(p.net) ? '#555' : '#f0f0f0', upright((p.w >= p.h ? 0 : Math.PI / 2) + ang));
    });
    if (desOn && desShow[curL]) for (const t of d.tracks) if (t.layer === curL) {
      let best = null;
      for (let i = 1; i < t.pts.length; i++) { const l = Math.hypot(t.pts[i][0] - t.pts[i - 1][0], t.pts[i][1] - t.pts[i - 1][1]); if (!best || l > best[0]) best = [l, t.pts[i - 1], t.pts[i]]; }
      const px = Math.min(t.w * view.s * 0.85, 14); if (!best || px < 7 || best[0] * view.s < t.net.length * px * 0.7) continue;
      const A = w2s(cv, ...best[1]), B = w2s(cv, ...best[2]);
      drawText(g, t.net, (A[0] + B[0]) / 2, (A[1] + B[1]) / 2, px, dimNet(t.net) ? '#444' : '#000', upright(Math.atan2(B[1] - A[1], B[0] - A[0])));
    }
  }
  // 飞线（摆件阶段；有设计线时只画检查器给的剩余飞线，见 drawDesign）
  if ($('showRat').checked && !hiNet && !(d && d.tracks.length)) {
    const rn = ratsnest(P.pl);
    g.lineWidth = 1;
    g.strokeStyle = 'rgba(255,255,255,0.55)';
    for (const [a, b] of rn.sig) { g.beginPath(); g.moveTo(...w2s(cv, ...a)); g.lineTo(...w2s(cv, ...b)); g.stroke(); }
    g.strokeStyle = 'rgba(255,90,90,0.35)';
    for (const [a, b] of rn.pwr) { g.beginPath(); g.moveTo(...w2s(cv, ...a)); g.lineTo(...w2s(cv, ...b)); g.stroke(); }
  }
  // 试布线结果（只对当前方案）
  if (P.route && P.route.route && $('showRoute').checked) {
    for (const [net, L, wd, pts] of P.route.route.wires) { g.strokeStyle = DCOL[L] || '#aaa'; g.globalAlpha = 0.85; g.lineWidth = Math.max(1, wd * view.s); line(pts); }
    g.globalAlpha = 1; g.strokeStyle = '#fff'; g.lineWidth = 1;
    for (const [net, x, y] of P.route.route.vias) { const [X, Y] = w2s(cv, x, y); g.beginPath(); g.arc(X, Y, Math.max(1.5, 0.2 * view.s), 0, 7); g.stroke(); }
    const open = new Set(P.route.summary.open_list.map((o) => o[0]));
    g.setLineDash([4, 3]); g.strokeStyle = '#ff2b2b'; g.lineWidth = 2;
    for (const n of open) { if (!nets[n]) continue; const pts = nets[n].map(([r, i]) => padXY(P.pl, r)[i]); for (const [a, b] of prim(pts)) { g.beginPath(); g.moveTo(...w2s(cv, ...a)); g.lineTo(...w2s(cv, ...b)); g.stroke(); } }
    g.setLineDash([]);
  }
  // 模块束
  if ($('showBund').checked) {
    const cen = {};
    for (const m of modules) { const ps = m.refs.map((r) => pose(P.pl, r)); cen[m.name] = [ps.reduce((s, p) => s + p[0], 0) / ps.length, ps.reduce((s, p) => s + p[1], 0) / ps.length]; }
    for (const [a, b, n] of bundles) {
      g.strokeStyle = 'rgba(120,200,255,0.55)'; g.lineWidth = Math.max(1, n * 0.9);
      g.beginPath(); g.moveTo(...w2s(cv, ...cen[a])); g.lineTo(...w2s(cv, ...cen[b])); g.stroke();
    }
    g.fillStyle = '#fff'; g.font = '11px "Microsoft YaHei"';
    for (const m of modules) if (!m.fixed) { const [X, Y] = w2s(cv, ...cen[m.name]); g.fillText(m.name, X + 3, Y - 3); }
  }
  drawDesign(P, g, cv, poly);
  if (window.twinExt) window.twinExt.draw(P, g, cv);   // [pcbtwin 挂钩 1] 叠加：勾选网的焊盘框和剩余飞线（twin-ext.js）
}

// ---- 叠加：骨架带、剩余飞线、检查标记（铜已在 draw 里按层画）----
function drawDesign(P, g, cv, poly) {
  if ($('showSk').checked && P.skeleton) {
    g.lineCap = 'butt'; g.lineJoin = 'round';
    for (const b of P.skeleton) {
      if (b.layer && !desShow[b.layer]) continue;
      g.strokeStyle = DCOL[b.layer] || '#9cf'; g.globalAlpha = 0.22; g.lineWidth = Math.max(2, b.w * view.s);
      g.beginPath(); b.pts.forEach((p, i) => { const [X, Y] = w2s(cv, p[0], p[1]); i ? g.lineTo(X, Y) : g.moveTo(X, Y); }); g.stroke();
      g.globalAlpha = 0.9; g.lineWidth = 1; g.setLineDash([5, 4]); g.stroke(); g.setLineDash([]);
      const m = b.pts[Math.floor(b.pts.length / 2)]; const [X, Y] = w2s(cv, m[0], m[1]);
      g.fillStyle = '#fff'; g.font = '11px "Microsoft YaHei"'; g.fillText(`${b.name}${b.n ? ' ×' + b.n : ''} ${b.layer || ''}`, X + 4, Y - 4);
    }
    g.globalAlpha = 1;
  }
  const d = P.design, ck = P.check && !P.check.pending ? P.check : null;   // 检查还在后台算时不画飞线和标记
  if (ck && $('showRat').checked && d && (d.tracks.length || d.vias.length)) {
    g.lineWidth = 1; g.strokeStyle = 'rgba(255,255,255,0.85)';
    for (const [rn, a, b] of ck.rats) { if (dimNet(rn)) continue; g.beginPath(); g.moveTo(...w2s(cv, ...a)); g.lineTo(...w2s(cv, ...b)); g.stroke(); }
  }
  if (ck && $('showChk').checked) {
    for (const it of ck.items) {
      if (dimNet(it.net) || it.sev === 'info') continue;
      const [X, Y] = w2s(cv, it.at[0], it.at[1]);
      g.strokeStyle = it.sev === 'err' ? '#00FF00' : '#ffc040'; g.lineWidth = it === P.focus ? 3 : 1.5;
      g.beginPath(); g.arc(X, Y, it === P.focus ? 10 : 6, 0, 7); g.stroke();
    }
  }
}

// 鼠标下的铜（AD 悬停提示）：过孔 → 线（当前层优先）→ 焊盘
function hitCopper(P, x, y) {
  const d = P.design, tol = 2 / view.s;
  if (d && $('showDes').checked) {
    for (const v of d.vias) if (Math.hypot(v.x - x, v.y - y) <= v.d / 2 + tol) return { kind: '过孔', net: v.net, layer: '多层', w: v.d, id: v.id };
    for (const L of [...layerOrder()].reverse()) {
      if (!desShow[L]) continue;
      for (const t of d.tracks) if (t.layer === L) for (let i = 1; i < t.pts.length; i++) {
        const [ax, ay] = t.pts[i - 1], [bx, by] = t.pts[i], dx = bx - ax, dy = by - ay, l2 = dx * dx + dy * dy;
        const u = l2 ? Math.max(0, Math.min(1, ((x - ax) * dx + (y - ay) * dy) / l2)) : 0;
        if (Math.hypot(ax + u * dx - x, ay + u * dy - y) <= t.w / 2 + tol) return { kind: '线', net: t.net, layer: L, w: t.w, id: t.id };
      }
    }
  }
  let res = null;
  eachPad(P, (c, r, p, X, Y, ang, xy) => {
    if (!res && Math.hypot(xy[0] - x, xy[1] - y) <= Math.max(p.w, p.h) / 2 + tol && Math.hypot(xy[0] - x, xy[1] - y) <= Math.min(p.w, p.h) / 2 + tol * 3)
      res = { kind: '焊盘', net: p.net || '(无网)', layer: p.th ? '多层' : padLayers(P.pl, r, p)[0], w: 0, id: `${r}.${p.pin}` };
  });
  return res;
}
function buildStatus() {
  $('ltabs').innerHTML = LAYERS.map((L) => `<span class="ltab${L === curL ? ' on' : ''}${desShow[L] ? '' : ' off'}" data-l="${L}" title="点击 = 当前层；Ctrl+点击 = 显示/隐藏"><i style="background:${DCOL[L]}"></i>${L}</span>`).join('') +
    `<span class="ltab sm${single ? ' on' : ''}" id="tabSingle" title="Shift+S">单层模式</span>`;
  $('ltabs').querySelectorAll('.ltab[data-l]').forEach((el) => el.addEventListener('click', (e) => {
    const L = el.dataset.l;
    if (e.ctrlKey) { desShow[L] = !desShow[L]; const cb = $('desLayers').querySelector(`input[data-l="${L}"]`); if (cb) cb.checked = desShow[L]; }
    else { curL = L; desShow[L] = true; const cb = $('desLayers').querySelector(`input[data-l="${L}"]`); if (cb) cb.checked = true; }
    buildStatus(); drawAll();
  }));
  $('tabSingle').addEventListener('click', () => { single = !single; buildStatus(); drawAll(); });
}

function showDesign(P) {
  if (P !== panes.A) return;
  showNets();
  const d = P.design, ck = P.check;
  $('dname').textContent = P.name;
  if (!d) { $('dsum').textContent = '（无）'; $('dlist').innerHTML = ''; return; }
  if (!ck || ck.pending) { $('dsum').innerHTML = `<div>线 ${d.tracks.length} 条 · 孔 ${d.vias.length} 个</div><div class="help">检查后台计算中，算好自动显示…</div>`; $('dlist').innerHTML = ''; return; }
  const s = ck.summary, st = s.net_state || {};
  $('dsum').innerHTML = `<div>线 ${d.tracks.length} 条 · 孔 ${d.vias.length} 个 · 网：完成 <b class="ok">${st.done || 0}</b> / 部分 ${st.part || 0} / 未动 ${st.none || 0}</div>` +
    (ck.stale ? `<div class="help" style="color:#ffc040">下面是上一版的检查结果，新版正在后台重算（上次用时 ${ck.sec} s）</div>` : '') +
    `<div>剩余飞线 ${s.open_connections} · 错误 <b class="${s.err ? 'up' : 'ok'}">${s.err}</b> · 提醒 ${s.warn}</div>` +
    `<div class="help">${Object.entries(s.by_kind).map(([k, v]) => `${k.replace('err:', '✗').replace('warn:', '!')} ${v}`).join('，')}</div>`;
  $('dlist').innerHTML = ck.items.slice(0, 400).map((it, i) => `<div class="${it.sev}" data-i="${i}">${it.sev === 'err' ? '✗' : it.sev === 'info' ? 'i' : '!'} [${it.kind}] ${it.msg}</div>`).join('');
  $('dlist').querySelectorAll('div').forEach((el) => el.addEventListener('click', () => {
    const it = ck.items[+el.dataset.i]; P.focus = it;
    if (it.net && it.net !== hiNet) { hiNet = it.net; hiTrack = ''; $('hiNet').value = hiNet; showNets(); }
    view.s = Math.max(view.s, 60); view.ox = it.at[0] * (view.side === 'bot' ? -1 : 1); view.oy = it.at[1]; drawAll();
  }));
}
const dURL = (P) => '/api/scenario/' + encodeURIComponent(P.name) + '/design';
async function loadPoured(P) {
  if (!P.name || !P.design || !(P.design.pours && P.design.pours.length)) { P.poured = null; return; }
  if (!$('showPour').checked) return;            // 不看铺铜就不取
  const r = await api(dURL(P) + '/poured?cached=1');
  if (!r.pending) { P.poured = r.pours; P.pouredStale = !!r.stale; }
  syncTag(); drawAll();
}
async function loadCheck(P) {
  if (!P.name) return;
  const r = await api(dURL(P) + '/check?cached=1');
  if (!r.pending || !P.check) P.check = r;
  showDesign(P); syncTag(); drawAll();
}
async function loadDesign(P) {
  if (!P.name) return;
  P.design = await api(dURL(P));
  showDesign(P); drawAll();                      // 走线先画出来
  loadPoured(P); loadCheck(P);                   // 慢的两样不等
}
// 实时同步：服务端推送方案文件变化和后台算好的铺铜/检查
function syncTag() {
  const P = panes.A, el = $('sync'); if (!el) return;
  const t = P.syncAt ? P.syncAt.toLocaleTimeString() : '—';
  const ck = !P.check || P.check.pending ? '检查计算中' : P.check.stale ? '检查重算中' : '检查已是最新';
  const hasPour = !!(P.design && P.design.pours && P.design.pours.length);   // [pcbtwin] 方案里没有铺铜就不显示铺铜状态
  const pr = !hasPour || !$('showPour').checked ? '' : !P.poured ? ' · 铺铜计算中' : P.pouredStale ? ' · 铺铜重算中' : '';
  el.textContent = `${P.live ? '● 已连上' : '○ 未连上'} · 同步 ${t} · ${ck}${pr}`;
  el.style.color = P.live ? '#7c7' : '#f77';
}
function watch(P) {
  // [pcbtwin] 不再给每个方案单开一条 SSE：浏览器对同一地址最多 6 条连接，长连接一多，普通请求会排队卡死。
  // 方案变化改由 twin-ext 的事件总线（type=route，带方案名）通知，见 twinCore.onRoute。
  if (P.es) { P.es.close(); P.es = null; }
  P.live = true; syncTag();
}
async function onRouteEvent(sc) {
  for (const P of [panes.A, panes.B]) {
    if (!P.name || P.name !== sc) continue;
    const s = await api('/api/scenario/' + encodeURIComponent(P.name));
    P.pl = s.placements || {}; P.skeleton = s.skeleton || null; P.syncAt = new Date();
    if (P.check) P.check.stale = true; P.pouredStale = true;
    await loadDesign(P);
    if (window.view3d && P === panes.A) window.view3d.update(P.pl);
  }
}
function watchOld(P) {
  if (P.es) { P.es.close(); P.es = null; }
  if (!P.name) return;
  const es = new EventSource('/api/events?sc=' + encodeURIComponent(P.name)); P.es = es;
  es.addEventListener('hello', () => { P.live = true; syncTag(); });
  es.addEventListener('scenario', async () => {
    const s = await api('/api/scenario/' + encodeURIComponent(P.name));
    P.pl = s.placements || {}; P.skeleton = s.skeleton || null; P.syncAt = new Date();
    if (P.check) P.check.stale = true; P.pouredStale = true;
    await loadDesign(P);
    if (window.view3d && P === panes.A) window.view3d.update(P.pl);
  });
  es.addEventListener('poured', () => loadPoured(P));
  es.addEventListener('check', () => loadCheck(P));
  es.onerror = () => { P.live = false; syncTag(); };   // EventSource 会自己重连
  es.onopen = () => { P.live = true; syncTag(); };
}

// ---------- 网络浏览：统计、列表、一段一段看 ----------
const DEG = 180 / Math.PI;
function bendIssues(pts) {          // 一段线里的拐角毛病：非 45° 斜线、90° 拐、锐角
  const out = [];
  for (let i = 1; i < pts.length; i++) {
    const dx = pts[i][0] - pts[i - 1][0], dy = pts[i][1] - pts[i - 1][1];
    if (Math.hypot(dx, dy) < 0.02) continue;
    const a = Math.atan2(dy, dx) * DEG, r = Math.abs(a - Math.round(a / 45) * 45);
    if (r > 0.5) out.push({ kind: '非45°', at: pts[i - 1] });
  }
  for (let i = 1; i + 1 < pts.length; i++) {
    const ax = pts[i][0] - pts[i - 1][0], ay = pts[i][1] - pts[i - 1][1], bx = pts[i + 1][0] - pts[i][0], by = pts[i + 1][1] - pts[i][1];
    const la = Math.hypot(ax, ay), lb = Math.hypot(bx, by); if (la < 0.02 || lb < 0.02) continue;
    const turn = Math.acos(Math.max(-1, Math.min(1, (ax * bx + ay * by) / la / lb))) * DEG;
    if (turn > 90.5) out.push({ kind: '锐角', at: pts[i] });
    else if (turn > 89.5) out.push({ kind: '90°拐', at: pts[i] });
  }
  return out;
}
const tlen = (pts) => { let s = 0; for (let i = 1; i < pts.length; i++) s += Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); return s; };
function netStats(P) {
  const d = P.design; if (!d) return [];
  const pxy = {}, S = {};
  const get = (n) => (S[n] ||= { net: n, len: 0, vias: 0, tracks: 0, layers: new Set(), bends: 0, issues: 0, pour: false, mst: 0 });
  for (const tr of d.tracks) { const s = get(tr.net); s.len += tlen(tr.pts); s.tracks++; s.layers.add(tr.layer); s.bends += bendIssues(tr.pts).length; }
  for (const v of d.vias) get(v.net).vias++;
  for (const q of d.pours || []) get(q.net).pour = true;
  if (P.check && P.check.items) for (const it of P.check.items) if (it.net && it.sev !== 'info' && S[it.net]) S[it.net].issues++;
  for (const n in S) {
    const pts = (nets[n] || []).map(([r, i]) => (pxy[r] ||= padXY(P.pl, r))[i]);
    S[n].mst = prim(pts).reduce((a, [u, w]) => a + Math.hypot(u[0] - w[0], u[1] - w[1]), 0);
    S[n].detour = !S[n].pour && S[n].mst > 0.3 ? S[n].len / S[n].mst : null;
  }
  return Object.values(S);
}
const LORD = Object.fromEntries(LAYERS.map((L, i) => [L, i]));
let netRows = [];
function showNets() {
  const P = panes.A; if (!$('nlist')) return;
  const f = $('nfilter').value.trim().toLowerCase(), k = $('nsort').value;
  const key = { detour: (s) => -(s.detour || 0), vias: (s) => -s.vias, len: (s) => -s.len, issues: (s) => -(s.issues * 1000 + s.bends), name: () => 0 }[k];
  netRows = netStats(P).filter((s) => !f || s.net.toLowerCase().includes(f)).sort((a, b) => key(a) - key(b) || a.net.localeCompare(b.net));
  $('nlist').innerHTML = `<table class="small nt"><tr><th>网</th><th>长mm</th><th>孔</th><th>绕远</th><th>问题</th><th>层</th></tr>` + netRows.map((s, i) => {
    const bad = (s.detour || 0) >= 2 ? ' bad' : (s.detour || 0) >= 1.5 ? ' mid' : '';
    const ly = [...s.layers].sort((a, b) => LORD[a] - LORD[b]).join(' ');
    return `<tr data-i="${i}" class="${isHi(s.net) ? 'cur' : ''}"><td>${s.net}</td><td class="n">${s.len.toFixed(1)}</td><td class="n">${s.vias}</td>` +
      `<td class="n${bad}">${s.pour ? '铺铜' : s.detour ? s.detour.toFixed(2) : '—'}</td><td class="n${s.issues ? ' bad' : ''}">${s.issues || ''}${s.bends ? `<span class="mid">∠${s.bends}</span>` : ''}</td><td class="ly">${ly}</td></tr>`;
  }).join('') + '</table>';
  $('nlist').querySelectorAll('tr[data-i]').forEach((el) => el.addEventListener('click', () => focusNet(netRows[+el.dataset.i].net)));
  const cur = $('nlist').querySelector('tr.cur'); if (cur) cur.scrollIntoView({ block: 'nearest' });
  showTracks();
}
let trackRows = [];
function showTracks() {
  const P = panes.A, d = P.design;
  if (!hiNet || !d) { $('ninfo').innerHTML = '<div class="help">点上面一行或双击铜皮 = 高亮这个网；[ ] 换网，, . 一段一段看，I 只看这一网，Esc 取消</div>'; $('tlist').innerHTML = ''; return; }
  if (hiSet().size > 1) {
    const ss = netStats(P).filter((x) => isHi(x.net));
    $('ninfo').innerHTML = ss.map((s) => `<div><b>${s.net}</b> 长 ${s.len.toFixed(1)} · 孔 ${s.vias} · 绕远 ${s.detour ? s.detour.toFixed(2) : '—'}</div>`).join('');
    trackRows = []; $('tlist').innerHTML = ''; return;
  }
  const s = netStats(P).find((x) => x.net === hiNet);
  trackRows = [...d.tracks.filter((x) => x.net === hiNet).sort((a, b) => LORD[a.layer] - LORD[b.layer]).map((x) => ({ kind: '线', o: x })),
    ...d.vias.filter((x) => x.net === hiNet).map((x) => ({ kind: '孔', o: x }))];
  const pads = (nets[hiNet] || []).map(([r, i]) => `${r}.${board.comps[r].pads[i].pin}`);
  $('ninfo').innerHTML = `<div><b>${hiNet}</b> · ${s ? `长 ${s.len.toFixed(2)} mm · 孔 ${s.vias} · 线 ${s.tracks} 段 · 焊盘最短连线 ${s.mst.toFixed(2)} mm${s.detour ? ` · 绕远 <b class="${s.detour >= 2 ? 'up' : ''}">${s.detour.toFixed(2)}</b>` : ''}` : '没有设计线'}</div>` +
    `<div class="help">焊盘 ${pads.length}：${pads.slice(0, 24).join(' ')}${pads.length > 24 ? ' …' : ''}</div>`;
  $('tlist').innerHTML = trackRows.map((r, i) => {
    const o = r.o;
    if (r.kind === '孔') return `<div data-i="${i}" class="${o.id === hiTrack ? 'cur' : ''}">孔 (${o.x.toFixed(2)}, ${o.y.toFixed(2)}) ${o.d}/${o.h} <span class="dim">${o.id}</span></div>`;
    const b = bendIssues(o.pts), bs = [...new Set(b.map((x) => x.kind))].join(' ');
    return `<div data-i="${i}" class="${o.id === hiTrack ? 'cur' : ''}"><span style="color:${DCOL[o.layer]}">■</span> ${o.layer} ${tlen(o.pts).toFixed(2)} mm · ${Math.round(o.w / 0.0254)} mil · ${o.pts.length - 1} 折 ${bs ? `<b class="warn">⚠${bs}</b>` : ''} <span class="dim">${o.id}</span></div>`;
  }).join('');
  $('tlist').querySelectorAll('div[data-i]').forEach((el) => el.addEventListener('click', () => focusTrack(trackRows[+el.dataset.i].o.id)));
  const cur = $('tlist').querySelector('.cur'); if (cur) cur.scrollIntoView({ block: 'nearest' });
}
function zoomTo(pts, pad = 1.5, maxS = 120) {
  if (!pts.length) return;
  const xs = pts.map((q) => q[0]), ys = pts.map((q) => q[1]), cv = panes.A.cv;
  const w = Math.max(...xs) - Math.min(...xs) + 2 * pad, h = Math.max(...ys) - Math.min(...ys) + 2 * pad;
  view.s = Math.min(maxS, cv.clientWidth / w, cv.clientHeight / h);
  view.ox = (Math.max(...xs) + Math.min(...xs)) / 2 * (view.side === 'bot' ? -1 : 1); view.oy = (Math.max(...ys) + Math.min(...ys)) / 2;
}
function netPts(P, n) {
  if (n.includes(',')) return n.split(',').flatMap((m) => netPts(P, m.trim()));
  const d = P.design, out = [], pxy = {};
  for (const [r, i] of nets[n] || []) out.push((pxy[r] ||= padXY(P.pl, r))[i]);
  if (d) { for (const x of d.tracks) if (x.net === n) out.push(...x.pts); for (const v of d.vias) if (v.net === n) out.push([v.x, v.y]); }
  return out;
}
function focusNet(n, zoom = true) {
  hiNet = n || ''; hiTrack = ''; $('hiNet').value = hiNet;
  if (hiNet && zoom) zoomTo(netPts(panes.A, hiNet));
  showNets(); drawAll();
}
function findItem(id) {
  const d = panes.A.design; if (!d) return null;
  const x = d.tracks.find((q) => q.id === id); if (x) return { kind: '线', o: x };
  const v = d.vias.find((q) => q.id === id); return v ? { kind: '孔', o: v } : null;
}
function focusTrack(id, zoom = true) {
  const it = findItem(id); if (!it) return false;
  if (it.o.net !== hiNet) { hiNet = it.o.net; $('hiNet').value = hiNet; }
  hiTrack = id;
  if (it.kind === '线') { curL = it.o.layer; desShow[curL] = true; buildStatus(); }
  if (zoom) zoomTo(it.kind === '线' ? it.o.pts : [[it.o.x, it.o.y]], 1.0, 80);
  showNets(); drawAll(); return true;
}
function stepNet(k) {
  if (!netRows.length) showNets(); if (!netRows.length) return;
  const i = netRows.findIndex((s) => s.net === hiNet);
  focusNet(netRows[(i + k + netRows.length) % netRows.length].net);
}
function stepTrack(k) {
  if (!hiNet) return stepNet(k);
  if (!trackRows.length) return;
  const i = trackRows.findIndex((r) => r.o.id === hiTrack);
  focusTrack(trackRows[i < 0 ? (k > 0 ? 0 : trackRows.length - 1) : (i + k + trackRows.length) % trackRows.length].o.id);
}
function drawHiTrack(P, g, cv, line) {
  const it = findItem(hiTrack); if (!it) return;
  g.globalAlpha = 1;
  if (it.kind === '孔') {
    const [X, Y] = w2s(cv, it.o.x, it.o.y);
    g.strokeStyle = '#fff'; g.lineWidth = 3; g.beginPath(); g.arc(X, Y, Math.max(6, it.o.d / 2 * view.s + 4), 0, 7); g.stroke(); return;
  }
  const t = it.o, wpx = Math.max(1, t.w * view.s);
  g.strokeStyle = '#ffffff'; g.lineWidth = wpx + 6; line(t.pts);
  g.strokeStyle = colOf(t.layer); g.lineWidth = wpx; line(t.pts);
  t.pts.forEach((q, i) => {
    const [X, Y] = w2s(cv, q[0], q[1]);
    g.fillStyle = i === 0 ? '#3f3' : i === t.pts.length - 1 ? '#f44' : '#fff';
    g.beginPath(); g.arc(X, Y, i === 0 || i === t.pts.length - 1 ? 5 : 3, 0, 7); g.fill();
  });
  const [X0, Y0] = w2s(cv, ...t.pts[0]), [X1, Y1] = w2s(cv, ...t.pts[t.pts.length - 1]);
  g.font = 'bold 12px "Microsoft YaHei"'; g.fillStyle = '#3f3'; g.fillText('起', X0 + 7, Y0 - 7); g.fillStyle = '#f44'; g.fillText('止', X1 + 7, Y1 - 7);
  for (const b of bendIssues(t.pts)) {
    const [X, Y] = w2s(cv, b.at[0], b.at[1]);
    g.strokeStyle = '#ff0'; g.lineWidth = 2; g.beginPath(); g.arc(X, Y, 9, 0, 7); g.stroke();
    g.fillStyle = '#ff0'; g.fillText(b.kind, X + 11, Y + 4);
  }
}
window.twin = {          // 给 ego 截图/自检用
  focusNet: (n, zoom = true) => { focusNet(n, zoom); return !!(nets[n] || netStats(panes.A).find((s) => s.net === n)); },
  focusTrack: (id, zoom = true) => focusTrack(id, zoom),
  iso: (on = true) => { iso = !!on; $('iso').checked = iso; drawAll(); },
  stats: () => netStats(panes.A).map((s) => ({ ...s, layers: [...s.layers] })),
  tracks: (n) => (panes.A.design ? panes.A.design.tracks.filter((x) => x.net === n).map((x) => ({ id: x.id, layer: x.layer, len: +tlen(x.pts).toFixed(3), w: x.w, bends: bendIssues(x.pts) })) : []),
  view: (s, x, y) => { if (s) view.s = s; if (x != null) { view.ox = x * (view.side === 'bot' ? -1 : 1); view.oy = y; } drawAll(); },
  ready: () => !!(panes.A.design),
};

// [pcbtwin 挂钩 4a] 给 twin-ext.js 的内部状态和函数（app.js 是 module，外面拿不到 let 变量）
window.twinCore = {
  panes, view, LAYERS, DCOL, w2s, s2w, prim, padXY, zoomTo, netPts, focusNet, drawAll, buildStatus, showNets,
  // 切方案（截图工具用）：先刷新下拉列表，再加载方案；新建的方案也能切到
  onRoute: (sc) => onRouteEvent(sc),
  openScenario: async (n) => { await refreshList(); $('scA').value = n; await loadScenario(panes.A, n); return panes.A.name; },
  get board() { return board; }, get nets() { return nets; }, get hiNet() { return hiNet; },
  setHi: (n) => { hiNet = n || ''; hiTrack = ''; $('hiNet').value = hiNet; showNets(); drawAll(); },
  setLayer: (L, s) => { if (LAYERS.includes(L)) { curL = L; desShow[L] = true; } if (s != null) single = !!s; buildStatus(); drawAll(); return { curL, single }; },
  reload: () => loadDesign(panes.A),
};

function drawAll() { draw(panes.A); if (panes.B.name) draw(panes.B); }

function hit(P, X, Y) {
  const [x, y] = s2w(P.cv, X, Y);
  const near = view.side === 'top' ? 'TOP' : 'BOT';
  let best = null;
  for (const r in board.comps) {
    const c = board.comps[r];
    if (!(sideOf(P.pl, r) === 'TOP' ? $('showTop').checked : $('showBot').checked)) continue;
    if (outlineLocal(P.pl, r).length < 3) continue;
    const ol = xf(P.pl, r, outlineLocal(P.pl, r));
    let ins = false;
    for (let i = 0, j = ol.length - 1; i < ol.length; j = i++) {
      const [xi, yi] = ol[i], [xj, yj] = ol[j];
      if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / (yj - yi) + xi)) ins = !ins;
    }
    if (!ins) continue;
    let A = 0; for (let i = 0, j = ol.length - 1; i < ol.length; j = i++) A += (ol[j][0] + ol[i][0]) * (ol[j][1] - ol[i][1]);
    const score = Math.abs(A) + (sideOf(P.pl, r) === near ? 0 : 1e6);
    if (!best || score < best.score) best = { r, score };
  }
  return best && best.r;
}

function fmt(v) { return typeof v === 'number' ? (Math.round(v * 10) / 10).toString() : v; }
function showMetrics() {
  const m = panes.A.metrics, mb = panes.B.name ? panes.B.metrics : null;
  if (!m) return;
  $('mname').textContent = panes.A.name + (mb ? ' vs ' + panes.B.name : ' （对照：AD 当前）');
  const ref = mb || base;
  const rows = [['信号飞线总长 mm', 'signal_ratsnest_mm'], ['电源飞线总长 mm', 'power_ratsnest_mm'], ['飞线交叉数', 'ratsnest_crossings'],
    ['模块束总长（网数×距离）', 'module_bundle_len'], ['模块束交叉（加权）', 'module_bundle_crossings'],
    ['同面外形重叠', (x) => x.collisions.length], ['CN1/CN2 背面禁放', (x) => x.cn_backside.length], ['挪过的件', 'moved_parts']];
  $('mt').innerHTML = rows.map(([t, k]) => {
    const g = (x) => (typeof k === 'function' ? k(x) : x[k]);
    const v = g(m), r = ref ? g(ref) : null, d = r == null ? '' : v - r;
    const cls = d > 0 ? 'up' : d < 0 ? 'dn' : '';
    return `<tr><td>${t}</td><td class="n">${fmt(v)}</td><td class="n ${cls}">${d === '' || d === 0 ? '' : (d > 0 ? '+' : '') + fmt(d)}</td></tr>`;
  }).join('');
  $('bx').innerHTML = m.bundle_crossing_top.slice(0, 10).map(([a, b, w]) => `<div>${a.join('—')} ✕ ${b.join('—')} <b>${w}</b></div>`).join('');
  $('coll').innerHTML = [...m.collisions.map(([a, b, s]) => `<div>重叠 ${a} / ${b} ${s} mm²</div>`),
    ...m.cn_backside.map(([a, b]) => `<div>背面禁放 ${a} 在 ${b} 下</div>`)].join('') || '<div>无</div>';
}

function showSel() {
  if (!sel.length) { $('sel').textContent = '未选中'; return; }
  const c = board.comps[sel[0]];
  const m = c.module;
  $('sel').innerHTML = `<b>${sel.length > 1 ? '模块 ' + m : sel[0]}</b> ${sel.length} 件 ${c.fixed ? '（接口，固定）' : ''}<br>` +
    `<small>${sel.slice(0, 30).join(' ')}${sel.length > 30 ? ' …' : ''}</small>`;
}

function showRoute(P) {
  if (P !== panes.A) return;
  const r = P.route;
  if (!r || !r.summary) { $('rt').textContent = r && r.state === 'running' ? '试布中…' : '未试布（点上方“试布线”）'; return; }
  const s = r.summary;
  const stale = s.scenario_moved !== Object.keys(P.pl).length ? '<div class="up">⚠ 试布后又挪过件，结果已过期</div>' : '';
  const L = Object.entries(s.wire_mm_by_layer).map(([k, v]) => `${k} ${Math.round(v)}`).join(' / ');
  const sig = s.open_list.filter((o) => o[2] === 'sig'), pw = s.open_list.filter((o) => o[2] === 'pwr');
  $('rt').innerHTML = stale + `<div>未布通：<b class="${s.open_nets ? 'up' : 'dn'}">${s.open_nets}</b>（信号 ${sig.length}，电源 ${pw.length}）</div>` +
    `<div>过孔 ${s.vias}（信号 ${s.signal_vias}）· 线长 ${Math.round(s.wire_mm_total)} mm</div><div>各层 mm：${L}</div>` +
    `<div style="color:#f88">${sig.map((o) => o[0]).join(' ')}</div><div style="color:#c8c">${pw.map((o) => o[0]).join(' ')}</div>` + qualHtml(s.quality);
}
function qualHtml(q) {
  if (!q) return '';
  const dir = Object.entries(q.layer_dir).map(([L, d]) => `${L} 横${Math.round(100 * (d.H || 0))}/竖${Math.round(100 * (d.V || 0))}/斜${Math.round(100 * (d.D || 0))}`).join('<br>');
  const bund = q.bundles.slice(0, 10).map((b) => `<tr><td>${b[0]}—${b[1]}</td><td>${b[2]}</td><td>${b[3]} ${Math.round(100 * b[4])}%</td><td>${b[5]}</td><td>${b[6]}</td></tr>`).join('');
  const worst = q.detour_worst.slice(0, 8).map((w) => `${w[0]} ${w[3]}×`).join('，');
  return `<h4>走线质量</h4><div>绕远比（实际/飞线）<b>${q.detour}</b> · 绕远&gt;2倍的网 ${q.detour_gt2}</div>` +
    `<div>每网过孔 ${q.vias_per_net} · 过孔≥3 的网 ${q.nets_ge3_vias} · 两脚网零过孔 ${Math.round(100 * q.two_pin_no_via)}%</div>` +
    `<div>模块束同层率 <b>${Math.round(100 * q.bundle_layer_share)}%</b></div>` +
    `<div class="help">各层走向：<br>${dir}</div>` +
    `<table class="small"><tr><th>束</th><th>根</th><th>主层</th><th>孔/根</th><th>绕远</th></tr>${bund}</table>` +
    `<div class="help">绕远最多：${worst}</div>`;
}
async function pollRoute(P) {
  const r = await api('/api/scenario/' + encodeURIComponent(P.name) + '/route');
  P.route = r; showRoute(P); drawAll();
  if (r.state === 'running') setTimeout(() => pollRoute(P), 5000);
}
async function loadScenario(P, name) {
  P.name = name;
  const s = await api('/api/scenario/' + encodeURIComponent(name));
  P.pl = s.placements || {};
  P.skeleton = s.skeleton || null;
  P.editable = !s.readonly;
  api('/api/scenario/' + encodeURIComponent(name) + '/metrics').then((m) => { P.metrics = m; showMetrics(); });
  $(P === panes.A ? 'tagA' : 'tagB').textContent = name + (s.readonly ? '（只读：AD 当前）' : '');
  P.check = null; P.poured = null; P.syncAt = new Date();
  watch(P);
  await loadDesign(P);
  showMetrics(); drawAll();
  if (window.view3d && P === panes.A) window.view3d.update(P.pl);
  pollRoute(P);
}

let latest = 'snapshot';
async function refreshList() {
  const rows = await api('/api/scenarios?full=1'), names = rows.map((r) => r.name);
  latest = (rows.find((r) => r.name !== 'snapshot') || { name: 'snapshot' }).name;
  const when = (r) => r.mtime ? new Date(r.mtime * 1000).toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' }) : 'AD 当前';
  const opt = (r) => `<option value="${r.name}">${r.name}　${when(r)}${r.name === latest ? '（最新）' : ''}</option>`;
  const cur = rows.filter((r) => !r.old), old = rows.filter((r) => r.old);
  for (const id of ['scA', 'scB']) {
    const el = $(id), v = el.value;
    el.innerHTML = (id === 'scB' ? '<option value="">（不对比）</option>' : '') + cur.map(opt).join('') +
      (old.length ? `<optgroup label="旧方案（${old.length} 个）">${old.map(opt).join('')}</optgroup>` : '');
    el.value = v && names.includes(v) ? v : (id === 'scA' ? (panes.A.name || latest) : '');
  }
}

async function commitMove(refs, dx, dy, drot) {
  if (window.twinExt?.noMove) return;   // [pcbtwin 挂钩 3] R 键转件也不做
  if (!panes.A.editable) { alert('“snapshot”是 AD 当前状态，只读。先点“另存为…”建一个方案再挪。'); await loadScenario(panes.A, panes.A.name); return; }
  undo.push(JSON.stringify(panes.A.pl));
  const r = await api('/api/scenario/' + encodeURIComponent(panes.A.name) + '/move', { method: 'POST', body: JSON.stringify({ refs, dx, dy, drot }) });
  if (r.error) { alert(r.error); return; }
  const s = await api('/api/scenario/' + encodeURIComponent(panes.A.name));
  panes.A.pl = s.placements; panes.A.metrics = r.metrics; showMetrics(); drawAll();
  if (window.view3d) window.view3d.update(panes.A.pl);
}

async function doFlip() {
  if (!panes.A.editable) { alert('“snapshot”是 AD 当前状态，只读。先点“另存为…”建一个方案再换面。'); return; }
  const refs = sel.filter((r) => !board.comps[r].fixed);
  if (!refs.length) { alert('先选中要换面的器件（点 = 选整个模块，Alt+点 = 只选一个件；接口固定件不能换面）。'); return; }
  undo.push(JSON.stringify(panes.A.pl));
  const r = await api('/api/scenario/' + encodeURIComponent(panes.A.name) + '/flip', { method: 'POST', body: JSON.stringify({ refs }) });
  if (r.error) { undo.pop(); alert(r.error); return; }
  await loadScenario(panes.A, panes.A.name);
}

function bindCanvas() {
  const cv = panes.A.cv;
  cv.addEventListener('contextmenu', (e) => e.preventDefault());
  cv.addEventListener('dblclick', (e) => {
    const rect = cv.getBoundingClientRect(); const [x, y] = s2w(cv, e.clientX - rect.left, e.clientY - rect.top);
    const cu = hitCopper(panes.A, x, y); const n = cu && cu.net !== '(无网)' ? cu.net : '';
    if (cu && (cu.kind === '线' || cu.kind === '过孔') && !(n === hiNet && cu.id === hiTrack)) { focusTrack(cu.id, false); return; }
    focusNet(n && n !== hiNet ? n : '', false);
  });
  cv.addEventListener('mousedown', (e) => {
    if (e.button === 2 || e.button === 1) { pan = { X: e.clientX, Y: e.clientY, ox: view.ox, oy: view.oy }; return; }
    const rect = cv.getBoundingClientRect(); const X = e.clientX - rect.left, Y = e.clientY - rect.top;
    const r = hit(panes.A, X, Y);
    if (!r) { sel = []; showSel(); drawAll(); return; }
    const c = board.comps[r];
    sel = e.altKey ? [r] : (modMap[c.module]?.refs || [r]);
    showSel(); drawAll();
    if (c.fixed || window.twinExt?.noMove) return;   // [pcbtwin 挂钩 2] 布线孪生不挪件：只选中，不拖
    const [wx, wy] = s2w(cv, X, Y);
    drag = { wx, wy, prev: structuredClone(panes.A.pl), orig: Object.fromEntries(sel.map((q) => [q, pose(panes.A.pl, q)])), dx: 0, dy: 0 };
  });
  window.addEventListener('mousemove', (e) => {
    const rect = cv.getBoundingClientRect(); const X = e.clientX - rect.left, Y = e.clientY - rect.top;
    if (pan) { view.ox = pan.ox - (e.clientX - pan.X) / view.s; view.oy = pan.oy + (e.clientY - pan.Y) / view.s; drawAll(); return; }
    if (drag) {
      const [wx, wy] = s2w(cv, X, Y);
      drag.dx = Math.round((wx - drag.wx) / 0.05) * 0.05; drag.dy = Math.round((wy - drag.wy) / 0.05) * 0.05;
      for (const q in drag.orig) { const [x, y, v] = drag.orig[q]; panes.A.pl[q] = { ...(drag.prev[q] || {}), x: x + drag.dx, y: y + drag.dy, vrot: v }; }      // 保留 flip 字段
      drawAll(); return;
    }
    const inside = X >= 0 && Y >= 0 && X < cv.clientWidth && Y < cv.clientHeight;
    const tip = $('tip');
    if (!inside) { tip.style.display = 'none'; return; }
    const [mx, my] = s2w(cv, X, Y);
    $('xy').textContent = `X ${mx.toFixed(3)}  Y ${my.toFixed(3)} mm   ·   X ${(mx / 0.0254).toFixed(0)}  Y ${(my / 0.0254).toFixed(0)} mil`;
    const cu = hitCopper(panes.A, mx, my), r = hit(panes.A, X, Y);
    const lines = [];
    if (cu) lines.push(`<b>${cu.net}</b>  ${cu.kind} ${cu.layer}${cu.w && cu.kind === '线' ? '  ' + Math.round(cu.w / 0.0254) + ' mil' : ''}  <span class="dim">${cu.id}</span>`);
    if (r) { const c = board.comps[r]; lines.push(`${r}  ${c.comment || ''}  <span class="dim">[${c.module}] ${sideOf(panes.A.pl, r) === 'TOP' ? '顶面' : '底面'}${isFlip(panes.A.pl, r) ? '（已换面）' : ''} ${c.lcsc || ''}</span>`); }
    if (lines.length) { tip.style.display = 'block'; tip.style.left = e.clientX + 14 + 'px'; tip.style.top = e.clientY + 12 + 'px'; tip.innerHTML = lines.join('<br>'); }
    else tip.style.display = 'none';
  });
  window.addEventListener('mouseup', async () => {
    if (pan) { pan = null; return; }
    if (!drag) return;
    const d = drag; drag = null;
    panes.A.pl = d.prev;   // 先还原，再由服务端按同样的位移写入并回传评价
    if (Math.abs(d.dx) + Math.abs(d.dy) > 1e-6) await commitMove(Object.keys(d.orig), d.dx, d.dy, 0); else drawAll();
  });
  for (const P of [panes.A, panes.B]) P.cv.addEventListener('wheel', (e) => {
    e.preventDefault(); const rect = P.cv.getBoundingClientRect(); const X = e.clientX - rect.left, Y = e.clientY - rect.top;
    const [wx, wy] = s2w(P.cv, X, Y); view.s *= e.deltaY < 0 ? 1.15 : 1 / 1.15;
    const [wx2, wy2] = s2w(P.cv, X, Y); const sx = view.side === 'bot' ? -1 : 1;
    view.ox += sx * (wx - wx2); view.oy += wy - wy2; drawAll();
  }, { passive: false });
  window.addEventListener('keydown', async (e) => {
    if (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT') return;
    if ((e.key === 'r' || e.key === 'R') && sel.length && !board.comps[sel[0]].fixed) await commitMove(sel, 0, 0, e.shiftKey ? -90 : 90);
    if ((e.key === 'f' || e.key === 'F') && !e.ctrlKey && !e.metaKey && !e.altKey && sel.length) await doFlip();
    if (e.key === 'z' && e.ctrlKey) doUndo();
    if (e.key === 'Escape') { sel = []; hiNet = ''; hiTrack = ''; $('hiNet').value = ''; showSel(); showNets(); drawAll(); }
    if (e.key === ']') stepNet(1);
    if (e.key === '[') stepNet(-1);
    if (e.key === '.') stepTrack(1);
    if (e.key === ',') stepTrack(-1);
    if ((e.key === 'i' || e.key === 'I') && !e.ctrlKey) { iso = !iso; $('iso').checked = iso; drawAll(); }
    if (e.key === '+' || e.key === '-' || e.key === '*') {          // AD：小键盘 +/- 换当前层
      const vis = LAYERS.filter((L) => desShow[L]); const i = vis.indexOf(curL);
      curL = vis[(i + (e.key === '-' ? vis.length - 1 : 1)) % vis.length] || curL; buildStatus(); drawAll();
    }
    if ((e.key === 'S' || e.key === 's') && e.shiftKey) { single = !single; buildStatus(); drawAll(); }
  });
}

async function doUndo() {
  if (!undo.length || !panes.A.editable) return;
  const pl = JSON.parse(undo.pop());
  await api('/api/scenario/' + encodeURIComponent(panes.A.name), { method: 'PUT', body: JSON.stringify({ placements: pl }) });
  await loadScenario(panes.A, panes.A.name);
}

function fit() {
  const xs = board.outline.map((p) => p[0]), ys = board.outline.map((p) => p[1]);
  const cv = panes.A.cv; const W = cv.clientWidth, H = cv.clientHeight;
  view.s = Math.min(W / (Math.max(...xs) - Math.min(...xs) + 6), H / (Math.max(...ys) - Math.min(...ys) + 6));
  view.ox = (Math.max(...xs) + Math.min(...xs)) / 2 * (view.side === 'bot' ? -1 : 1); view.oy = (Math.max(...ys) + Math.min(...ys)) / 2;
}

async function main() {
  board = await (await fetch('data/board.json')).json();
  const moduleData = await fetch('data/modules.json');
  modules = moduleData.ok ? (await moduleData.json()).modules : [];
  for (const m of modules) { modMap[m.name] = m; for (const r of m.refs) modOf[r] = m.name; }
  for (const r in board.comps) {
    const c = board.comps[r]; const sx = c.mirror ? -1 : 1;
    c.pads.forEach((p, i) => { p.vx = sx * p.lx; p.vy = p.ly; if (p.net && p.net !== 'GND') (nets[p.net] ||= []).push([r, i]); });
    c.voutline = (c.outline || []).map(([x, y]) => [sx * x, y]);
    c.module = modOf[r] || r;
  }
  netList = Object.keys(nets);
  const bc = {};
  for (const n of netList) {
    if (isPower(n)) continue;
    const ms = [...new Set(nets[n].map(([r]) => board.comps[r].module))].sort();
    for (let i = 0; i < ms.length; i++) for (let j = i + 1; j < ms.length; j++) { const k = ms[i] + '\u0000' + ms[j]; bc[k] = (bc[k] || 0) + 1; }
  }
  bundles = Object.entries(bc).map(([k, n]) => [...k.split('\u0000'), n]);
  // 铜层开关
  $('cuLayers').innerHTML = LAYERS.map((L) => `<label style="color:${CUCOL[L]}"><input type="checkbox" data-l="${L}">${L}</label>`).join('');
  $('cuLayers').querySelectorAll('input').forEach((el) => el.addEventListener('change', () => { cuShow[el.dataset.l] = el.checked; drawAll(); }));
  $('showCu').addEventListener('change', () => { const on = $('showCu').checked; $('cuLayers').classList.toggle('on', on); $('cuLayers').querySelectorAll('input').forEach((el) => { el.checked = on; cuShow[el.dataset.l] = on; }); drawAll(); });
  for (const id of ['showTop', 'showBot', 'showRat', 'showBund', 'showDes', 'showChk', 'showSk', 'showPour', 'showMod', 'showRef', 'showNetName']) $(id).addEventListener('change', drawAll);
  $('showPour').addEventListener('change', () => { for (const P of [panes.A, panes.B]) if (P.name && !P.poured) loadPoured(P); syncTag(); });
  $('netlist').innerHTML = [...netList].sort().map((n) => `<option value="${n}">`).join('');
  $('hiNet').addEventListener('change', () => focusNet($('hiNet').value.trim()));
  $('nfilter').addEventListener('input', showNets);
  $('nsort').addEventListener('change', showNets);
  $('iso').addEventListener('change', () => { iso = $('iso').checked; drawAll(); });
  $('desLayers').innerHTML = LAYERS.map((L) => `<label style="color:${DCOL[L]}"><input type="checkbox" data-l="${L}" checked>${L}</label>`).join('');
  $('desLayers').querySelectorAll('input').forEach((el) => el.addEventListener('change', () => { desShow[el.dataset.l] = el.checked; buildStatus(); drawAll(); }));
  buildStatus();
  $('side').addEventListener('change', () => { view.side = $('side').value; curL = view.side === 'top' ? 'TOP' : 'BOT'; buildStatus(); fit(); drawAll(); });
  $('scA').addEventListener('change', async () => { undo = []; await loadScenario(panes.A, $('scA').value); });
  $('scB').addEventListener('change', async () => {
    const n = $('scB').value; $('paneB').classList.toggle('hidden', !n); panes.B.name = n;
    if (n) await loadScenario(panes.B, n); else { panes.B.metrics = null; showMetrics(); }
    drawAll();
  });
  $('btnCopy').addEventListener('click', async () => {
    const to = prompt('新方案名（英文/数字/中文都行）', 'plan-' + new Date().toISOString().slice(5, 16).replace(/[-:T]/g, ''));
    if (!to) return;
    const result = await api('/api/scenario/' + encodeURIComponent(panes.A.name) + '/copy', { method: 'POST', body: JSON.stringify({ to }) });
    if (!result.ok) { alert(result.error || '复制失败'); return; }
    await refreshList(); $('scA').value = to; await loadScenario(panes.A, to);
  });
  $('btnUndo').addEventListener('click', doUndo);
  $('btnFlip').addEventListener('click', doFlip);
  $('showRoute').addEventListener('change', drawAll);
  $('btnRoute').addEventListener('click', async () => {
    const r = await api('/api/scenario/' + encodeURIComponent(panes.A.name) + '/tryroute', { method: 'POST' });
    if (!r.ok) { alert(r.error); return; }
    $('rt').textContent = '试布中…（约 20 分钟，后台不弹窗）'; pollRoute(panes.A);
  });
  $('btnExport').addEventListener('click', async () => {
    const r = await api('/api/scenario/' + encodeURIComponent(panes.A.name) + '/export');
    const w = window.open('', '_blank'); w.document.write('<pre>' + JSON.stringify(r, null, 1) + '</pre>');
  });
  document.querySelectorAll('input[name=view]').forEach((el) => el.addEventListener('change', async () => {
    const is3 = document.querySelector('input[name=view]:checked').value === '3d';
    $('paneA').classList.toggle('hidden', is3); $('paneB').classList.toggle('hidden', is3 || !panes.B.name); $('pane3d').classList.toggle('hidden', !is3);
    if (is3) {
      if (!window.view3d) { const m = await import('./view3d.js'); window.view3d = await m.init($('pane3d'), board); }
      window.view3d.update(panes.A.pl);
    } else drawAll();
  }));
  window.addEventListener('resize', drawAll);
  bindCanvas();
  await refreshList();
  api('/api/scenario/snapshot/metrics').then((m) => { base = m; showMetrics(); });
  fit();
  const q = new URLSearchParams(location.search);
  if (q.get('net')) { hiNet = q.get('net'); $('hiNet').value = hiNet; }
  if (q.get('iso')) { iso = true; $('iso').checked = true; }
  if (q.get('sort')) $('nsort').value = q.get('sort');
  if (q.get('b')) { $('scB').value = q.get('b'); $('scB').dispatchEvent(new Event('change')); }
  await loadScenario(panes.A, q.get('a') || latest); $('scA').value = panes.A.name;
  showSel();
  // 验证钩子（无头浏览器截图和自检用，不影响正常使用）：?side=bot&layer=L4&single=1&zoom=40&hover=x,y&dbl=x,y（x,y 为板中心原点 mm）
  if (q.get('side') === 'bot') { $('side').value = 'bot'; $('side').dispatchEvent(new Event('change')); }
  if (LAYERS.includes(q.get('layer'))) { curL = q.get('layer'); buildStatus(); }
  if (q.get('single')) { single = true; buildStatus(); }
  if (q.get('tab')) { const el = $('ltabs').querySelector('.ltab[data-l="' + q.get('tab') + '"]'); if (el) el.click(); }   // tab=L4：走真实的层标签点击处理
  if (q.get('zoom')) { view.s = +q.get('zoom'); }
  const at = (k) => (q.get(k) || '').split(',').map(Number);
  const ctr = q.get('dbl') ? at('dbl') : q.get('hover') ? at('hover') : null;
  if (q.get('zoom') && ctr) { view.ox = ctr[0] * (view.side === 'bot' ? -1 : 1); view.oy = ctr[1]; }
  if (q.get('cu')) { $('showCu').checked = true; $('showCu').dispatchEvent(new Event('change')); }   // cu=1：显示 PcbDoc 现有铜（走线、铺铜、过孔）
  if (q.get('track')) focusTrack(q.get('track'), !q.get('zoom'));
  else if (q.get('net') && !q.get('zoom')) focusNet(q.get('net'));
  drawAll();
  const fire =(type, target, p) => { const [X, Y] = w2s(panes.A.cv, p[0], p[1]); const r = panes.A.cv.getBoundingClientRect(); target.dispatchEvent(new MouseEvent(type, { clientX: r.left + X, clientY: r.top + Y, bubbles: true })); };
  if (q.get('dbl')) fire('dblclick', panes.A.cv, at('dbl'));
  if (q.get('hover')) fire('mousemove', window, at('hover'));
  setInterval(syncTag, 5000);
  if (window.twinExt) await window.twinExt.init();   // [pcbtwin 挂钩 4b] 网络树、对话面板、SSE（twin-ext.js）
}
main();
