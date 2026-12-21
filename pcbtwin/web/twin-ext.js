// pcbtwin 扩展：挂在 twin-core 原样复制的 app.js 上（app.js 只加了 4 处挂钩，见 README），不改 twin-core 的外观和交互。
// 加的东西：左侧分类网络树（大类 → 组 → 网，整组勾选，why/置信度，改分类）、右侧对话面板（发送、agent 说明流、方案卡片、
// 接受/退回 + 意见）、顶栏端口和 agent 状态、停止等待、勾选网高亮 + 剩余飞线（白虚线）、事件总线 SSE、自检钩子。
// 勾选网 = 把 twin-core 的高亮网设成“逗号隔开的多网”（twin-core 本来就支持），压暗别的网用它自己的画法；
// 这里只在 draw 末尾补画勾选网的焊盘白框和剩余飞线（剩余飞线由服务端 /design/check 算，含 GND）。
const $ = (id) => document.getElementById(id);
const api = async (url, opt = {}) => {
  const r = await fetch(url, { headers: { 'Content-Type': 'application/json' }, ...opt });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(j.error || r.statusText), { status: r.status, body: j });
  return j;
};
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
const CATS = ['电源', '地', '时钟', '高速总线', '差分', 'SPI', 'I2C', 'UART', 'CAN', 'PWM', 'ADC', '调试', 'GPIO', 'LED', '普通信号', '不布线'];
const FOLD0 = ['不布线'];                       // 默认折叠的大类
const Q = new URLSearchParams(location.search);

const picked = new Set();                       // 网络树勾选的网
const folded = new Set();                       // 折叠的节点：c:<大类> / g:<大类>/<组>
let netsDoc = { nets: {} }, treeFilter = '', agentState = 'disconnected', lastSeq = 0, replaying = false;
const items = {};                               // id -> 请求/方案/评审
const core = () => window.twinCore;

// ---------- 画布叠加（app.js 挂钩 1 调）----------
function draw(P, g, cv) {
  const C = core(); if (!C || P !== C.panes.A || !picked.size) return;
  const B = C.board, sx = C.view.side === 'bot' ? 1 : -1;
  g.save(); g.globalAlpha = 1;
  // 勾选网的焊盘：白框（GND 也画；twin-core 的 nets 表不含 GND，这里直接用 board.json 的 nets）
  g.strokeStyle = '#ffffff'; g.lineWidth = 1.5;
  for (const n of picked) for (const [r, , i] of B.nets[n] || []) {
    const c = B.comps[r], p = c && c.pads[i]; if (!p) continue;
    const [X, Y] = C.w2s(cv, p.ax, p.ay);
    g.save(); g.translate(X, Y); g.rotate(sx * p.arot * Math.PI / 180);
    const w = Math.max(4, p.w * C.view.s) + 3, h = Math.max(4, p.h * C.view.s) + 3;
    if (p.shape === 'circle') { g.beginPath(); g.arc(0, 0, w / 2, 0, 7); g.stroke(); } else g.strokeRect(-w / 2, -h / 2, w, h);
    g.restore();
  }
  // 剩余飞线：白虚线（未布通的连接）
  const ck = P.check && !P.check.pending ? P.check : null;
  if (ck) {
    g.setLineDash([5, 4]); g.lineWidth = 1.3; g.strokeStyle = '#ffffff';
    for (const [n, a, b] of [...(ck.rats || []), ...(ck.rats_gnd || [])]) {
      if (!picked.has(n)) continue;
      g.beginPath(); g.moveTo(...C.w2s(cv, a[0], a[1])); g.lineTo(...C.w2s(cv, b[0], b[1])); g.stroke();
    }
    g.setLineDash([]);
  }
  g.restore();
}
function applyPick() {      // 勾选 -> twin-core 高亮（逗号隔开的多网）
  const C = core(); if (!C) return;
  C.setHi([...picked].join(','));
  renderTree();
}

// ---------- 网络树 ----------
function netState(n) {
  const ck = core()?.panes.A.check;
  return ck && ck.net_map ? ck.net_map[n] : undefined;
}
const ST = { done: '<b class="xst done" title="已布通">●</b>', part: '<b class="xst part" title="部分布线">◐</b>', none: '<b class="xst none" title="未布">○</b>',
  single: '<b class="xst single" title="单脚网">·</b>' };
function treeData() {
  const all = Object.keys(core().board.nets);
  for (const n in netsDoc.nets) if (!all.includes(n)) all.push(n);
  const T = new Map(CATS.map((c) => [c, new Map()]));
  for (const n of all) {
    const k = netsDoc.nets[n] || { cat: '普通信号', group: '(未分类)' };
    if (!T.has(k.cat)) T.set(k.cat, new Map());
    const G = T.get(k.cat), g = k.group || '(无组)';
    if (!G.has(g)) G.set(g, []);
    G.get(g).push(n);
  }
  for (const G of T.values()) for (const l of G.values()) l.sort((a, b) => a.localeCompare(b, 'zh', { numeric: true }));
  return T;
}
const cbState = (l) => { const k = l.filter((n) => picked.has(n)).length; return k === 0 ? '' : k === l.length ? 'all' : 'mixed'; };
const cb = (list) => { const s = cbState(list); return `<input type="checkbox" data-nets="${esc(JSON.stringify(list))}"${s === 'all' ? ' checked' : ''}${s === 'mixed' ? ' class="mixed"' : ''}>`; };
function renderTree() {
  const el = $('xtreeBody'); if (!el || !core()) return;
  const T = treeData(), f = treeFilter.toLowerCase(), hi = core().hiNet, out = [];
  let total = 0;
  for (const [cat, G] of T) {
    const nets = [...G.entries()].flatMap(([g, l]) => l.filter((n) => !f || n.toLowerCase().includes(f) || g.toLowerCase().includes(f)));
    if (!nets.length) continue;
    total += nets.length;
    const ck = 'c:' + cat, fo = folded.has(ck) && !f;
    out.push(`<div class="xc" data-key="${esc(ck)}"><span class="xtw">${fo ? '▸' : '▾'}</span>${cb(nets)}<span>${esc(cat)}</span><span class="xcnt">${nets.length}</span></div>`);
    if (fo) continue;
    for (const [grp, l0] of G) {
      const list = l0.filter((n) => nets.includes(n)); if (!list.length) continue;
      const gk = `g:${cat}/${grp}`, gf = folded.has(gk) && !f;
      out.push(`<div class="xg" data-key="${esc(gk)}"><span class="xtw">${gf ? '▸' : '▾'}</span>${cb(list)}<span>${esc(grp)}</span><span class="xcnt">${list.length}</span></div>`);
      if (gf) continue;
      for (const n of list) {
        const k = netsDoc.nets[n] || {};
        out.push(`<div class="xl${hi.split(',').includes(n) ? ' hi' : ''}${k.by === 'user' ? ' user' : ''}" data-net="${esc(n)}">${cb([n])}` +
          `${ST[netState(n)] || '<b class="xst single">?</b>'}<span class="xnn">${esc(n)}</span>` +
          `<span class="xed" title="改分类">✎</span><span class="xconf c-${esc(k.conf || '')}" title="置信度">${esc(k.conf || '')}</span>` +
          `<div class="xwhy">${esc(k.why || '')}${k.by === 'user' ? ` <span class="dim">（用户改过，原 ${esc(k.prev?.cat || '')} / ${esc(k.prev?.group || '')}）</span>` : ''}</div></div>`);
      }
    }
  }
  el.innerHTML = out.join('') || '<div class="help" style="padding:8px">没有匹配的网</div>';
  for (const x of el.querySelectorAll('input.mixed')) x.indeterminate = true;
  $('xtreeSum').textContent = `${total} 网 · 勾选 ${picked.size}`;
  $('xsendNets').textContent = picked.size ? `带 ${picked.size} 根网：${[...picked].slice(0, 6).join(', ')}${picked.size > 6 ? ' …' : ''}` : '没有勾选网（只发文字）';
}
function bindTree() {
  $('xtreeBody').addEventListener('click', (e) => {
    const t = e.target;
    if (t.tagName === 'INPUT') { for (const n of JSON.parse(t.dataset.nets)) t.checked ? picked.add(n) : picked.delete(n); applyPick(); return; }
    if (t.classList.contains('xed')) return editNet(t.closest('.xl').dataset.net);
    const row = t.closest('.xc, .xg');
    if (row) { const k = row.dataset.key; folded.has(k) ? folded.delete(k) : folded.add(k); renderTree(); return; }
    const leaf = t.closest('.xl');
    if (leaf) { const n = leaf.dataset.net; core().focusNet(core().hiNet === n ? '' : n); renderTree(); }
  });
  $('xtreeQ').addEventListener('input', (e) => { treeFilter = e.target.value.trim(); renderTree(); });
  $('xpickNone').onclick = () => { picked.clear(); applyPick(); };
}
function editNet(n) {
  const k = netsDoc.nets[n] || {}, dlg = $('xdlg');
  const groups = [...new Set(Object.values(netsDoc.nets).map((v) => v.group).filter(Boolean))].sort();
  dlg.innerHTML = `<div class="xdh">改分类：<b>${esc(n)}</b></div>
    <label>大类 <select id="xeCat">${CATS.map((c) => `<option${c === k.cat ? ' selected' : ''}>${c}</option>`).join('')}</select></label>
    <label>组 <input id="xeGrp" list="xgrpList" value="${esc(k.group || '')}"><datalist id="xgrpList">${groups.map((g) => `<option value="${esc(g)}">`).join('')}</datalist></label>
    <label>依据 <textarea id="xeWhy" rows="3">${esc(k.why || '')}</textarea></label>
    <label>置信度 <select id="xeConf">${['高', '中', '低'].map((c) => `<option${c === k.conf ? ' selected' : ''}>${c}</option>`).join('')}</select></label>
    <div class="xbtns"><button id="xeOk" class="xpri">保存</button><button id="xeNo">取消</button></div>`;
  dlg.style.display = 'block';
  for (const el of dlg.querySelectorAll('input,textarea')) el.addEventListener('keydown', (e) => e.stopPropagation());
  $('xeNo').onclick = () => { dlg.style.display = 'none'; };
  $('xeOk').onclick = async () => {
    const body = { cat: $('xeCat').value, group: $('xeGrp').value.trim(), why: $('xeWhy').value.trim(), conf: $('xeConf').value };
    try { const r = await api('/api/nets/' + encodeURIComponent(n), { method: 'PUT', body: JSON.stringify(body) }); netsDoc.nets[n] = r.cls; dlg.style.display = 'none'; renderTree(); }
    catch (err) { alert('保存失败：' + err.message); }
  };
}

// ---------- 对话面板 ----------
function chatAdd(html, cls) {
  const el = document.createElement('div'); el.className = 'xmsg ' + cls; el.innerHTML = html;
  const box = $('xchatBody'), atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  box.appendChild(el); if (atEnd) box.scrollTop = box.scrollHeight;
  return el;
}
const tm = (t) => (t ? `<span class="xtm">${esc(String(t).slice(11, 19))}</span>` : '');
const chips = (ns) => (ns && ns.length ? `<div class="xchips">${ns.map((n) => `<span data-n="${esc(n)}">${esc(n)}</span>`).join('')}</div>` : '');
function metricsHtml(m) {
  const rows = Object.entries(m || {}).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</td></tr>`);
  return rows.length ? `<table class="small xmet">${rows.join('')}</table>` : '';
}
function propCard(p) {
  const st = { open: '待评审', accept: '已接受', reject: '已退回' }[p.state] || p.state;
  const src = `/api/shot?id=${encodeURIComponent(p.id)}`;
  return `<div class="xph"><b>方案 ${esc(p.name)}</b> <span class="xpst s-${esc(p.state)}">${st}</span>${tm(p.time)}</div>` +
    (p.text ? `<div class="xptx">${esc(p.text)}</div>` : '') + metricsHtml(p.metrics) +
    (p.shot ? `<a href="${src}" target="_blank"><img class="xshot" src="${src}" alt="${esc(p.shot)}"></a><div class="help">${esc(p.shot)}</div>` : '') +
    (p.state === 'open' ? `<div class="xrv"><textarea placeholder="意见（退回时写清楚哪里不行）" rows="2"></textarea><div class="xbtns"><button class="xpri" data-act="accept">接受</button><button data-act="reject">退回</button></div></div>` : '');
}
function onEvent(typ, d, seq) {
  if (seq) lastSeq = Math.max(lastSeq, seq);
  if (typ === 'request') { items[d.id] = d; chatAdd(`<div class="xmh">你 ${tm(d.time)} <span class="dim">${esc(d.id)}</span> <span class="xrst" data-rid="${esc(d.id)}">${d.state === 'queued' ? '排队中' : '已领取'}</span></div><div>${esc(d.text) || '<span class="dim">（无文字）</span>'}</div>${chips(d.nets)}`, 'user'); }
  else if (typ === 'taken') { const el = document.querySelector(`.xrst[data-rid="${CSS.escape(d.id)}"]`); if (el) el.textContent = 'agent 已领取'; if (d.kind === 'request') chatAdd(`<span class="dim">agent 领取了 ${esc(d.id)}</span>`, 'sys'); }
  else if (typ === 'say') chatAdd(`<div class="xmh">agent ${tm(d.time)}${d.request ? ` <span class="dim">${esc(d.request)}</span>` : ''}</div><div class="xsay">${esc(d.text)}</div>`, 'agent');
  else if (typ === 'proposal') { items[d.id] = d; const el = chatAdd(propCard(d), 'prop'); el.dataset.pid = d.id; }
  else if (typ === 'review') {
    const p = items[d.proposal]; if (p) { p.state = d.verdict; const el = document.querySelector(`.xmsg.prop[data-pid="${CSS.escape(d.proposal)}"]`); if (el) el.innerHTML = propCard(p); }
    chatAdd(`<div class="xmh">你 ${tm(d.time)}：${d.verdict === 'accept' ? '接受' : '退回'}方案 ${esc(d.proposal_name || d.proposal)}</div>${d.comment ? `<div>${esc(d.comment)}</div>` : ''}`, 'user');
  }
  else if (typ === 'net') { if (!replaying) { netsDoc.nets[d.net] = d.cls; renderTree(); } chatAdd(`<span class="dim">分类修改：${esc(d.net)} → ${esc(d.cls.cat)} / ${esc(d.cls.group || '')}</span>`, 'sys'); }
  else if (typ === 'route') {   // 走线变更：画布在这里刷新（twin-core 不再单开 SSE）；对话里不刷屏，同一方案连续变更只留最后一条
    if (!replaying && core().onRoute) core().onRoute(d.scenario);
    if (!replaying) { const last = $('xchatBody').lastElementChild; if (last && last.dataset.rsc === d.scenario) last.remove(); }
    const el = chatAdd(`<span class="dim">画线中（${esc(d.scenario || '')}）：${d.summary.tracks} 段 · ${d.summary.vias} 孔 · ${d.summary.len_mm} mm</span>`, 'sys');
    if (el) el.dataset.rsc = d.scenario;
  }
  else if (typ === 'agent') setAgent(d);
  else if (typ === 'server') chatAdd(`<span class="dim">${esc(d.text)}</span>`, 'sys');
}
const AG = { disconnected: ['接单端未连接', 'off'], connected: ['接单端已连接', 'on'], waiting: ['正在等待派单', 'wait'], working: ['正在处理派单', 'work'] };
function setAgent(st) {
  agentState = st.state;
  const [t, c] = AG[st.state] || [st.state, 'off'];
  const el = $('xagent'); el.textContent = t + (st.queued ? ` · 排队 ${st.queued}` : ''); el.className = 'xag ' + c;
  el.title = st.waiting_since ? `开始等待 ${st.waiting_since}；同一时间只允许一个 agent 等待，另一个会得到“已有 agent 在等待”` : st.busy_with ? `正在处理 ${st.busy_with}` : '';
  $('xstopWait').disabled = st.state !== 'waiting';
}
function bindChat() {
  $('xsend').onclick = async () => {
    const text = $('xreq').value.trim(), nets = [...picked];
    if (!text && !nets.length) return;
    try { await api('/api/request', { method: 'POST', body: JSON.stringify({ nets, text }) }); $('xreq').value = ''; }
    catch (err) { alert('发送失败：' + err.message); }
  };
  $('xreq').addEventListener('keydown', (e) => { if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) $('xsend').click(); });
  $('xstopWait').onclick = () => api('/api/agent/cancel', { method: 'POST', body: '{}' });
  $('xchatBody').addEventListener('click', async (e) => {
    const chip = e.target.closest('.xchips span'); if (chip) { core().focusNet(chip.dataset.n); renderTree(); return; }
    const b = e.target.closest('button[data-act]'); if (!b) return;
    const card = b.closest('.xmsg.prop'), comment = card.querySelector('textarea').value.trim();
    if (b.dataset.act === 'reject' && !comment && !confirm('不写意见就退回？')) return;
    // 写了意见却点“接受”，多半是想退回：先问一句
    if (b.dataset.act === 'accept' && comment && !confirm('你写了意见，确定是“接受”这个方案吗？\n（要改请点“取消”，再点“退回”）')) return;
    try { await api('/api/review', { method: 'POST', body: JSON.stringify({ proposal: card.dataset.pid, verdict: b.dataset.act, comment }) }); }
    catch (err) { alert('提交失败：' + err.message); }
  });
}
function showWriteLock(lock) {
  const el = $('xwriter');
  const busy = !!(lock.owner || lock.queued);
  const message = lock.owner ? `${lock.owner} 正在布线 · 剩余 ${lock.remaining} 秒` : '写锁空闲';
  el.textContent = message + (lock.queued ? ` · 排队 ${lock.queued}` : '');
  el.title = busy ? message + '，可继续查看和检查。等待写锁释放后再修改。' : '所有方案共用一把写锁';
  el.classList.toggle('busy', busy);
  $('btnCopy').disabled = busy;
}

async function connectBus() {
  const log = await api('/api/log');          // 历史先补齐（分类和走线以磁盘为准，只显示记录），再从 seq 之后订阅
  replaying = true;
  for (const e of log.events) if (e.type !== 'agent') onEvent(e.type, e.data, e.seq);
  replaying = false;
  lastSeq = log.seq;
  const es = new EventSource('/api/events?since=' + lastSeq);
  for (const t of ['request', 'taken', 'say', 'proposal', 'review', 'net', 'route', 'agent', 'server']) es.addEventListener(t, (m) => onEvent(t, JSON.parse(m.data), +m.lastEventId));
  es.addEventListener('write_lock', (m) => showWriteLock(JSON.parse(m.data)));
  es.addEventListener('hello', (m) => {
    const h = JSON.parse(m.data);
    if (h.web && ext.web && h.web !== ext.web) { location.reload(); return; }   // 前端文件改过：自动刷新
    ext.web = ext.web || h.web;
    setAgent(h.status); $('xsse').textContent = '对话 SSE 已连'; $('xsse').className = 'xsse on';
    // 每次连上（含断线重连、服务重启后）都把画布按磁盘上的方案重载一遍，断线期间漏掉的走线变化不会丢
    if (ext.helloSeen && core().onRoute) for (const P of [core().panes.A, core().panes.B]) if (P.name) core().onRoute(P.name);
    ext.helloSeen = true;
  });
  es.onerror = () => {
    $('xsse').textContent = '对话 SSE 重连中'; $('xsse').className = 'xsse off';
    $('xwriter').textContent = '写锁状态待重连';
    $('btnCopy').disabled = true;
  };
  ext.es = es;
}

// ---------- 版面：插进 twin-core 的页面（#bar 末尾、#main 两侧），twin-core 自己的元素不动 ----------
function mount() {
  $('bar').insertAdjacentHTML('beforeend', `<span class="sep"></span><span id="xport" class="xbadge"></span>
    <span id="xagent" class="xag off">agent 未连接</span><button id="xstopWait" disabled title="让正在等待的 agent 的长轮询立刻返回（agent_wait 退出码 2）">停止等待</button>
    <span id="xsse" class="xsse off">对话 SSE 未连</span>
    <button id="xsideToggle" title="显示/隐藏 twin-core 原来的右侧面板（网络统计、走线设计、评价）">详细面板</button>`);
  $('main').insertAdjacentHTML('afterbegin', `<div id="xtree">
    <div class="xhd">网络分类 <small id="xtreeSum" class="dim"></small></div>
    <div class="nbar xbar"><input id="xtreeQ" placeholder="筛选网名 / 组"><button id="xpickNone" title="清空勾选">清空勾选</button></div>
    <div id="xtreeBody"></div></div>`);
  $('main').insertAdjacentHTML('beforeend', `<div id="xchat">
    <div class="xhd">对话</div><div id="xwriter" role="status">正在读取写锁状态</div><div id="xchatBody"></div>
    <div id="xcomposer"><div id="xsendNets" class="dim"></div>
      <textarea id="xreq" rows="3" placeholder="写要求（Ctrl+Enter 发送），勾选的网会一起带上"></textarea>
      <div class="xbtns"><button id="xsend" class="xpri">发送</button></div></div></div><div id="xdlg"></div>`);
  $('xsideToggle').onclick = () => { $('side_panel').classList.toggle('xhide'); core().drawAll(); };
  for (const id of ['xtreeQ', 'xreq']) $(id).addEventListener('keydown', (e) => e.stopPropagation());   // 输入框里打字别触发 twin-core 的快捷键
}

// ---------- 入口（app.js 挂钩 4b 在 main() 末尾调）----------
const ext = {
  noMove: true,          // app.js 挂钩 2/3：布线孪生不挪件
  draw,
  async init() {
    mount(); bindTree(); bindChat();
    const [h, nd] = await Promise.all([api('/api/health'), api('/api/nets')]);
    netsDoc = nd;
    document.title = `${h.title || h.board} · 布线孪生 :${h.port}`;
    $('xport').textContent = `端口 ${h.port}`; $('xport').title = `实例 ${h.name} · pid ${h.pid} · 启动 ${h.started}\n${h.pcbdoc}`;
    for (const c of FOLD0) folded.add('c:' + c);
    // twin-core 的检查结果回来时刷新网络树的布通状态（loadCheck 是 twin-core 内部函数，这里看引用变没变）
    let lastCk = null;
    setInterval(() => { const ck = core().panes.A.check; if (ck !== lastCk) { lastCk = ck; renderTree(); } }, 500);
    renderTree();
    setAgent(await api('/api/agent/status'));
    await connectBus();
    // 网址参数：?net=a,b（pick=1 时同时勾选）&layer=L3&single=1&x=&y=&zoom=（twin-core 已处理 net/layer/single/zoom，这里补 x/y 和多网勾选）
    if (Q.get('net') && Q.get('pick') === '1') { for (const n of Q.get('net').split(',')) picked.add(n.trim()); applyPick(); }
    if (Q.get('layer')) core().setLayer(Q.get('layer').toUpperCase(), Q.get('single') ? Q.get('single') === '1' : null);
    if (Q.get('x') && Q.get('y')) { const v = core().view; if (Q.get('zoom')) v.s = +Q.get('zoom'); v.ox = +Q.get('x') * (v.side === 'bot' ? -1 : 1); v.oy = +Q.get('y'); core().drawAll(); }
    // 自检钩子（照 autolab）：在 twin-core 的 window.twin 上补 layer / pick / ext，最后 ready=true
    Object.assign(window.twin, {
      layer: (L, sgl) => core().setLayer(L, sgl),
      pick: (ns) => { picked.clear(); for (const n of ns || []) picked.add(n); applyPick(); return [...picked]; },
      picked: () => [...picked],
      ext: () => ({ agent: agentState, lastSeq, msgs: $('xchatBody').childElementCount, picked: [...picked], hiNet: core().hiNet,
        nets: Object.keys(core().board.nets).length, classified: Object.keys(netsDoc.nets).length }),
    });
    window.twin.ready = true;     // twin-core 原来的 ready 是函数，扩展初始化完成后改成 true；自检请判 twin.ready === true
  },
};
window.twinExt = ext;
