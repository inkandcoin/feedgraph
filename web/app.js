// @ts-check
/* 节点图编辑器：结构改动写回这张图的 TOML，坐标只留在本地。
   三条边界：① 布局是视图状态 ② 每次改动先过 Graph.load + topo 校验 ③ 失败整份回滚 */

/* ---------- 类型：只描述「线上数据」的形状，源头是 Python 那边 ----------
   graph_json() → Graph / GNode / Endpoint，`api/types` → NType，`Schema` 就是节点的 SCHEMA。
   值一律 unknown：参数是 TOML 里手写的，节点自己解释，这里不该替它们收窄。 */
/** @typedef {Record<string, unknown>} Params */
/** @typedef {{type?:string, label?:string, default?:unknown, enum?:string[],
 *   enum_labels?:Record<string,string>}} ParamSpec */
/** @typedef {{type:string, properties?:Record<string,ParamSpec>, required?:string[]}} Schema */
/** @typedef {{node_id:string, entries_in?:number, entries_out?:number, cache_hits?:number,
 *   cache_miss?:number, tokens_in?:number, tokens_out?:number, seconds?:number,
 *   note?:string}} Metrics */
/** @typedef {{id:string, label:string, base_url:string, models?:string[], default?:boolean,
 *   readonly?:boolean, has_key?:boolean, key_hint?:string}} Endpoint */
/** @typedef {{type:string, base:string, schema:Schema, display_only:string[], doc:string}} NType */
/** @typedef {{id:string, type:string, name?:string, display?:string, params:Params,
 *   inputs:string[], depth?:number, schema?:Schema, metrics?:Metrics|null}} GNode */
/** @typedef {{id:string, name:string, nodes:GNode[], endpoints?:Endpoint[],
 *   mt_endpoints?:{id:string, label:string, engine:string, default?:boolean}[],
 *   graphs?:{id:string, name:string}[], layout?:Record<string, {x:number, y:number}>,
 *   auth?:{enabled:boolean, user?:string}, error?:string}} Graph */
/** @typedef {HTMLInputElement|HTMLTextAreaElement|HTMLSelectElement} Field */

/* ---------- DOM：类型出口全在这四个函数 ----------
   裸 querySelector 只报 Element，而这里到处是 .dataset / .value / .disabled。
   断言集中在下面四处（并假定查到的都是 HTML 标签），别散进业务代码。 */
/** @param {string} sel @param {ParentNode} [root] @returns {HTMLElement} */
const $ = (sel, root = document) => /** @type {HTMLElement} */ (root.querySelector(sel));
/** @param {string} sel @param {ParentNode} [root] @returns {HTMLElement[]} */
const $$ = (sel, root = document) =>
  /** @type {HTMLElement[]} */ (Array.from(root.querySelectorAll(sel)));
/** @param {string} sel @param {ParentNode} [root] @returns {Field} */
const field = (sel, root = document) => /** @type {Field} */ (root.querySelector(sel));
/** @param {string} sel @param {ParentNode} [root] @returns {HTMLDialogElement} */
const askDialog = (sel, root = document) =>
  /** @type {HTMLDialogElement} */ (root.querySelector(sel));

// 卡片的**默认**尺寸（跟 app.css 的 .node 对齐）。真正连线用实测尺寸，见 geo()。
const W = 236, H = 114, GAP_X = 96, GAP_Y = 40, PAD = 48;
// 手机上「适应窗口」要能一直缩小到装得下，0.62 这个地板会把图挤出屏幕
const MIN_SCALE = 0.32;
const COLOR = { source: 'var(--src)', batch: 'var(--batch)', map: 'var(--map)',
                reduce: 'var(--reduce)', sink: 'var(--sink)' };

const stage = document.getElementById('stage');
const world = document.getElementById('world');
const wires = document.getElementById('wires');
const sideBody = document.getElementById('side-body');
const sideTitle = document.getElementById('side-title');
const logBox = document.getElementById('log');
const hint = document.getElementById('hint');
const toast = document.getElementById('toast');

/** @type {Graph|null} */
let G = null;
/** @type {NType[]|null} */
let types = null;
let scale = 1, ox = 0, oy = 0, selected = null;
let sideTab = 'config';           // 侧栏当前标签：config（配置）| output（输出）
const multi = new Set();          // 多选（Shift/⌘ 点节点）；目前没有批量动作，留给以后的
let multiMode = false;            // 手机上没法按 Shift，给一个开关
const pos = {};
const layoutKey = () => `feedgraph.layout.${(G && G.id) || 'default'}`;
// 每个节点**实际渲染**出来的宽高。连线必须用这个：卡片高度取决于内容（参数行、
// 计量行、名字换行），拿常量算出来的落点会一直偏在连接点上方。
const size = {};

const el = (t, c) => { const e = document.createElement(t); if (c) e.className = c; return e; };
const esc = s => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
const num = n => n >= 1000 ? (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k' : String(n ?? 0);
const baseOf = t => (types || []).find(x => x.type === t)?.base || t.split('.')[0];
// 提示语里说「哪个节点」用显示名，跟卡片第一行同一套；找不到（比如刚删掉）就退回 id。
const labelOf = id => (G.nodes.find(x => x.id === id) || {}).display || id;

/** @param {string} key @param {Record<string, string | number>} [vars] @returns {string} */
function canvasT(key, vars) {
  return window.GL && window.GL.t ? window.GL.t(key, vars) : key;
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (_) {}
  // 局域网 http 下没有 clipboard API：退回选中 + execCommand
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;opacity:0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch (_) { return false; }
}

/* 清单节点自己的「导入」：.opml 拉平、.txt 一行一个，都只是往上面的输入框里追加。
   解析在服务端做（canonical URL 在那边才算得准），但**不写盘**——看见的是输入框里的行，
   点「保存参数」才落 TOML。 */
function listBlock(n) {
  return `<h4>${esc(canvasT('canvas.bulk_import'))}</h4>
    <div class="note">选一个 <code>.opml</code>（拉平）或 <code>.txt</code>（一行一个），
      追加到上面的清单里；已经在图里的地址会自动跳过。导入只改输入框，点「保存参数」才生效。</div>
    <input type="file" id="listfile" accept=".opml,.xml,.txt,text/xml,text/plain">
    <div class="fg-status" id="listmsg"></div>`;
}

async function importIntoList(n, file) {
  const msg = document.getElementById('listmsg');
  const box = /** @type {HTMLTextAreaElement|null} */ (document.querySelector('#params textarea[data-k="urls"]'));
  if (!box) { if (msg) msg.textContent = '找不到清单输入框'; return; }
  const text = await file.text();
  const r = await fetch(`api/source/parse`, { method: 'POST', body: text });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { if (msg) { msg.textContent = j.error || '解析失败'; msg.className = 'fg-status err'; } return; }
  const cur = new Set(box.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean));
  let added = 0, dup = 0;
  for (const it of j.items || []) {
    const url = (it.url || '').trim();
    if (!url || cur.has(url) || it.dup) { dup++; continue; }
    cur.add(url);
    box.value += (box.value && !box.value.endsWith('\n') ? '\n' : '') + url;
    added++;
  }
  if (msg) {
    msg.textContent = `读到 ${j.total} 条：追加 ${added}，跳过 ${dup}（已有或重复）`;
    msg.className = 'fg-status ok';
  }
  const btn = /** @type {HTMLButtonElement|null} */ (document.getElementById('save'));
  if (btn) btn.disabled = false;
}

// 源节点：一个 feed 地址。
function sourceBlock(n) {
  const url = (n.params && n.params.url) || '';
  const r = n.resolved || {};
  const when = r.last_fetch ? r.last_fetch.slice(0, 16).replace('T', ' ') : '';
  const ok = (r.last_status || '').startsWith('fetched') || r.last_status === 'not_modified';
  let health;
  if (!r.last_status) health = `<div class="note">${esc(canvasT('canvas.never_fetched'))}</div>`;
  else {
    health = `<div class="note ${ok ? '' : 'bad'}">上次抓取：${esc(when)} · `
      + `<b>${esc(r.last_status)}</b>${r.last_items ? ` · ${esc(r.last_items)} 条` : ''}`
      + (!ok && r.fail_streak ? ` · 连续失败 ${esc(r.fail_streak)} 次` : '')
      + (!ok && r.last_error ? `<br>${esc(r.last_error)}` : '')
      + (r.paused_until ? `<br>暂停抓取到 ${esc(String(r.paused_until).slice(0, 16).replace('T', ' '))}`
        + '（连续失败到阈值后按 6h 起、2 倍递增，最多 24h）' : '')
      + '</div>';
  }
  return `<h4>这个源</h4>
    <div class="note"><code>${esc(url || '（还没填 url）')}</code><br>
      窗口 <b>${esc(n.params.days)}</b> 天${(n.params.kinds || '')
        ? ` · 只看 <b>${esc(n.params.kinds)}</b>` : ''}<br>
      「抓一次」只跑这个源（抓 feed → 写日志），不碰下游、不花模型的钱。</div>
    ${health}
    <button type="button" class="btn sm ghost" id="findfeed">${esc(canvasT('canvas.find_feed'))}</button>
    <div id="feedcands" class="feedcands"></div>`;
}

let sayTimer = 0;
function say(msg, bad = false) {
  toast.textContent = msg;
  toast.className = bad ? 'err' : 'ok';
  toast.hidden = false;
  clearTimeout(sayTimer);
  sayTimer = setTimeout(() => { toast.hidden = true; }, bad ? 6000 : 2600);
}

// 有 await 的函数里抛错（以前这里是引用了一个不存在的函数）只会变成 unhandled rejection：
// 界面看起来就是「点了没反应」。统一接住弹一句，别让人对着死按钮猜。
window.addEventListener('unhandledrejection', e => {
  const r = e.reason;
  say(`出错了：${(r && r.message) || String(r)}`, true);
});

// 会话过期就把人送回登录页，否则每个请求都变成一句「响应不是 JSON」
const _fetch = window.fetch;
window.fetch = async (...args) => {
  const r = await _fetch(...args);
  if (r.status === 401 && !location.pathname.startsWith('/login')) {
    location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
  }
  return r;
};

async function api(method, path, body) {
  const r = await fetch(path, { method, body: body ? JSON.stringify(body) : undefined });
  const j = await r.json().catch(() => ({ error: '响应不是 JSON' }));
  if (j.error) { say(j.error, true); return null; }
  return j;
}

function autoLayout() {
  /** @type {Record<string, string[]>} */
  const byDepth = {};
  G.nodes.forEach(n => (byDepth[n.depth ?? 0] ||= []).push(n.id));
  Object.entries(byDepth).forEach(([d, ids]) => ids.forEach((id, i) => {
    if (!pos[id]) pos[id] = { x: PAD + Number(d) * (W + GAP_X), y: PAD + i * (H + GAP_Y) };
  }));
  Object.entries(G.layout || {}).forEach(([id, p]) => { if (pos[id]) pos[id] = p; });
}

/* 节点在世界里的框：位置来自 pos，宽高优先用实测的（没测过才退回常量）。 */
function geo(id) {
  const p = pos[id] || { x: 0, y: 0 };
  const s = size[id];
  return { x: p.x, y: p.y, w: s ? s.w : W, h: s ? s.h : H };
}

/* 连线两端就是两个连接点的圆心：右边缘 / 左边缘，竖直正中。 */
function edgePath(a, b) {
  const A = geo(a), B = geo(b);
  const x1 = A.x + A.w, y1 = A.y + A.h / 2;
  const x2 = B.x, y2 = B.y + B.h / 2;
  const dx = Math.max(40, Math.abs(x2 - x1) / 2);
  return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
}

function links() {
  const out = [];
  G.nodes.forEach(n => (n.inputs || []).forEach(u => out.push([u, n.id])));
  return out;
}

/* 卡片上那一行参数摘要。指向节点的参数（`body_from`）显示名字——
   这一行本来就窄，写一串十六进制等于没写。schema 里的 enum_labels 就是那份映射。 */
function shortParams(n) {
  const p = (n && n.params) || {};
  const props = (n && n.schema && n.schema.properties) || {};
  // 空值不露：`body_from=` 只会让人以为这里配错了（空 = 按连线推断）。
  const keys = Object.keys(p).filter(k => p[k] !== '');
  if (!keys.length) return canvasT('canvas.no_params');
  return keys.slice(0, 3).map(k => {
    const v = p[k];
    const names = (props[k] || {}).enum_labels || {};
    let shown = typeof v === 'string' && names[v] ? names[v] : (typeof v === 'string' ? v : JSON.stringify(v));
    // 提示词这类长字符串在卡片上只露开头（本来那一行就窄）
    if (typeof shown === 'string' && shown.length > 24) shown = shown.slice(0, 24) + '…';
    return `${k}=${shown}`;
  }).join('  ');
}

function metricsRow(m) {
  if (!m) return `<div class="m"><span>${esc(canvasT('canvas.not_run'))}</span></div>`;
  const tok = (m.tokens_in || 0) + (m.tokens_out || 0);
  return `<div class="m">
    <span>in <b>${m.entries_in}</b></span><span>out <b>${m.entries_out}</b></span>
    ${m.cache_hits || m.cache_miss ? `<span class="hit">hit <b>${m.cache_hits}</b></span>` : ''}
    ${m.cache_miss ? `<span>miss <b>${m.cache_miss}</b></span>` : ''}
    ${tok ? `<span class="tok">${num(tok)}t</span>` : ''}
    <span>${(m.seconds || 0).toFixed(1)}s</span></div>`;
}

// 所有「改了状态要重画」都走这里。以前是 10 处手写 render()，加功能时最容易漏的就是它。
function commit(mutate) {
  if (mutate) mutate();
  render();
}

function drawWires() {
  wires.innerHTML = '';
  links().forEach(([a, b]) => {
    if (!pos[a] || !pos[b]) return;
    const p = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    p.setAttribute('d', edgePath(a, b));
    p.setAttribute('class', 'wire');
    p.addEventListener('click', ev => { ev.stopPropagation(); dropEdge(a, b); });
    wires.appendChild(p);
  });
}

function render() {
  world.querySelectorAll('.node').forEach(n => n.remove());
  G.nodes.forEach(n => {
    const box = el('div', 'node');
    box.dataset.id = n.id;
    box.style.left = pos[n.id].x + 'px';
    box.style.top = pos[n.id].y + 'px';
    if (selected === n.id || multi.has(n.id)) box.classList.add('sel');
    const kind = baseOf(n.type);
    const named = n.display && n.display !== n.id;
    const isSink = n.type.startsWith('sink.');       // 目前没有 sink 类型，留着是为了将来的出口

    box.innerHTML = `
      <div class="bar" style="background:${COLOR[kind] || '#666'}"></div>
      <div class="id">${esc(named ? n.display : n.id)}</div>
      <div class="type">${named ? esc(n.id) + ' · ' : ''}${esc(n.type)}</div>
      <div class="params" title="${esc(JSON.stringify(n.params))}">${esc(shortParams(n))}</div>
      <div class="pbar"><i></i></div>
      <div class="pstat"></div>
      ${metricsRow(n.metrics)}
      ${(n.inputs || []).length ? '<div class="port in" title="这是它的输入"></div>' : ''}
      ${isSink ? '' : `<div class="port out" title="拖到另一个节点以连线"></div>
      <div class="stub"><i></i><button class="plus" title="在它后面加一个节点">+</button></div>`}`;
    const plus = box.querySelector('.stub .plus');
    if (plus) plus.onclick = ev => {
      ev.stopPropagation();
      openPalette({ after: n.id });
    };
    box.addEventListener('pointerdown', e => {
      if (e.button > 0) return;
      if (e.target.classList.contains('out')) { startLink(e, n.id); return; }
      if (e.target.closest('.stub')) return;        // 点「+」不该顺手把节点拖走
      startDrag(e, n.id, box);
    });
    box.addEventListener('click', ev => {
      if (dragMoved) return;
      if (multiMode || ev.shiftKey || ev.metaKey || ev.ctrlKey) {
        commit(() => {
          if (multi.has(n.id)) multi.delete(n.id); else multi.add(n.id);
          if (multi.size) selected = null;
        });
        if (multi.size) showBatch(); else showIdle();
        return;
      }
      commit(() => multi.clear());
      select(n.id);
    });
    world.appendChild(box);
    size[n.id] = { w: box.offsetWidth, h: box.offsetHeight };   // 实测：连线要对齐连接点
  });
  drawWires();                 // 必须在量完尺寸之后，否则线会停在上一个高度上
  applyTransform();
}

function applyTransform() {
  world.style.transform = `translate(${ox}px,${oy}px) scale(${scale})`;
  let maxX = 0, maxY = 0;
  Object.keys(pos).forEach(id => {
    const g = geo(id);
    maxX = Math.max(maxX, g.x + g.w);
    maxY = Math.max(maxY, g.y + g.h);
  });
  wires.setAttribute('width', `${maxX + 40}`);
  wires.setAttribute('height', `${maxY + 40}`);
}

/* ---------- 选中与参数 ---------- */
// 端点下拉：空值表示「默认端点」，所以第一项必须是 ""，否则默认端点的节点会被悄悄写成第一项
function endpointOptions(cur) {
  const t = (key, vars) => (window.GL && window.GL.t ? window.GL.t(key, vars) : key);
  const eps = G.endpoints || [];
  const def = eps.find(e => e.default) || eps[0];
  const defLabel = def ? t('canvas.default_with', { label: def.label }) : t('canvas.default_unconfigured');
  const rows = [`<option value=""${cur ? '' : ' selected'}>${esc(defLabel)}</option>`];
  eps.forEach(e => rows.push(
    `<option value="${esc(e.id)}"${e.id === cur ? ' selected' : ''}>${esc(e.label)}</option>`));
  return rows.join('');
}

function allModels() {
  const seen = new Set();
  (G.endpoints || []).forEach(e => (e.models || []).forEach(m => { if (m) seen.add(m); }));
  return [...seen];
}

// 翻译端点下拉：空值表示「默认翻译端点」
function mtEndpointOptions(cur) {
  const t = (key, vars) => (window.GL && window.GL.t ? window.GL.t(key, vars) : key);
  const eps = G.mt_endpoints || [];
  const def = eps.find(e => e.default) || eps[0];
  const defLabel = def ? t('canvas.default_with', { label: def.label }) : t('canvas.default_unconfigured');
  const rows = [`<option value=""${cur ? '' : ' selected'}>${esc(defLabel)}</option>`];
  eps.forEach(e => rows.push(
    `<option value="${esc(e.id)}"${e.id === cur ? ' selected' : ''}>${esc(e.label)}</option>`));
  return rows.join('');
}

// 节点实际用的端点：参数留空 = 默认端点。返回那一条 endpoint 记录（可能没有）。
function endpointOf(id) {
  const eps = G.endpoints || [];
  if (id) return eps.find(e => e.id === id) || null;
  return eps.find(e => e.default) || eps[0] || null;
}

// 模型下拉：只列**这个端点**声明过的模型。端点的模型列表是空的就退回可输入，
// 否则一个空下拉等于没法选（自定义网关 / 刚加还没拉列表的端点都会遇到）。
function modelControl(epId, cur) {
  const ep = endpointOf(epId);
  const models = (ep && ep.models) || [];
  if (!models.length) {
    return `<input type="text" data-k="model" data-t="string" list="fg-models"
      value="${esc(cur)}" spellcheck="false" placeholder="这个端点还没列模型，直接填">`;
  }
  // 不给「留空」这一项：模型是必填的，存成空串跑到调用时才炸。真没设过值时
  // 才补一个空选项，让人知道现在是空的。
  const opts = cur ? [] : [`<option value="" selected>（未设置）</option>`];
  models.forEach(m => opts.push(
    `<option value="${esc(m)}"${m === cur ? ' selected' : ''}>${esc(m)}</option>`));
  // 已经设成列表外的值（换了端点、端点删了模型）：留着它，否则一保存就被悄悄改掉
  if (cur && !models.includes(cur))
    opts.push(`<option value="${esc(cur)}" selected>${esc(cur)}（不在该端点列表里）</option>`);
  return `<select data-k="model" data-t="string">${opts.join('')}</select>`;
}

function paramRow(n, k, v, spec) {
  const t = spec.type || 'string';
  const only = ((n.display_only || []).includes(k) ? '<span class="tag">不影响缓存</span>' : '')
    + (Array.isArray(spec.enum) && spec.enum_labels ? '<span class="tag">指向节点</span>' : '');
  const auto = k === 'label' ? (n.resolved || {}).label
             : k === 'lang' ? (n.resolved || {}).lang : '';
  const isRef = Array.isArray(spec.enum) && !!spec.enum_labels;   // 值是节点 id 的那种
  const refNow = isRef ? ((spec.enum_labels || {})[v || spec.auto] || spec.auto || '') : '';
  const dflt = auto ? `<span class="dflt">自动：${esc(auto)}（填了覆盖）</span>`
    : isRef
      ? `<span class="dflt">默认跟着连线走${refNow ? `（现在用 ${esc(refNow)}）` : ''}；选了别的就固定成它</span>`
      : spec.prompt_default !== undefined
        ? '<span class="dflt">留空 = 用内置默认提示词；改的时候保留「只输出 JSON」那段约定</span>'
        : spec.default !== undefined
          ? `<span class="dflt">默认 ${esc(JSON.stringify(spec.default))}</span>` : '';
  let input;
  if (k === 'endpoint')
    input = `<select data-k="endpoint" data-role="endpoint" data-t="string">${
      endpointOptions(v || '')}</select>`;
  else if (k === 'mt_endpoint')
    input = `<select data-k="mt_endpoint" data-t="string">${
      mtEndpointOptions(v || '')}</select>`;
  else if (k === 'model') {
    // 只有**带 endpoint 参数**的节点才有「端点 → 模型」这层关系；
    // 没有 endpoint 的节点（比如摘要里的子模型名）保持可输入 + 提示。
    const hasEndpoint = !!((n.schema && n.schema.properties) || {}).endpoint;
    input = hasEndpoint
      ? modelControl(n.params.endpoint || '', v || '')
      : `<input type="text" data-k="model" data-t="string" list="fg-models"
          value="${esc(v)}" spellcheck="false" placeholder="embedding 模型名">`;
  }
  else if (t === 'boolean') input = `<input type="checkbox" data-k="${esc(k)}" data-t="boolean" ${v ? 'checked' : ''}>`;
  else if (t === 'integer' || t === 'number')
    input = `<input type="number" data-k="${esc(k)}" data-t="${t}" value="${esc(v)}" step="${t === 'integer' ? 1 : 'any'}">`;
  else if (spec.prompt_default !== undefined) {
    // 提示词：空 = 用内置默认。默认全文放在 details 里（只读），不然没人知道自己在改什么。
    input = `<textarea data-k="${esc(k)}" data-t="string" rows="7" spellcheck="false"
        placeholder="留空 = 用内置默认提示词">${esc(v || '')}</textarea>
      <details class="pdoc"${v ? '' : ' open'}><summary>内置默认提示词</summary><pre>${esc(spec.prompt_default)}</pre></details>
      <button type="button" class="ghost reset" data-reset="${esc(k)}" ${v ? '' : 'disabled'}>${v ? '恢复默认' : '当前就是默认'}</button>`;
  }
  else if (t === 'array') {
    // 清单（`urls`）：一行一个，比 JSON 数组好写。TOML 里仍然是一行数组——
    // tomledit 是按行改的，多行数组会让后面的行变成孤儿。
    input = `<textarea data-k="${esc(k)}" data-t="array" rows="10" spellcheck="false">${
      esc((Array.isArray(v) ? v : []).join('\n'))}</textarea>
      <div class="note">一行一个（空行忽略）。也可以留空、改在 <code>file</code> 里引用一份清单文件。</div>`;
  }
  else if (spec.multiline) {
    // 普通多行字符串（比如过滤标准）：没有「默认全文」那套，就是一个能换行的输入框
    input = `<textarea data-k="${esc(k)}" data-t="string" rows="4" spellcheck="false">${esc(v || '')}</textarea>`;
  }
  else if (spec.enum) {
    // 带标签的下拉：值是节点 id，显示的是那个节点的名字（`body_from` 就是这种）。
    // 参数留空 = 跟着连线走；这时下拉里默认选「链上最近的那个」（服务端给的 spec.auto），
    // 看着就是一个普通的默认选中项，不是额外的「自动」选项。
    const names = spec.enum_labels || {};
    const cur = v || spec.auto || '';
    const opts = spec.enum.map(o => `<option value="${esc(o)}"${o === cur ? ' selected' : ''}>${
      esc(names[o] || o)}</option>`);
    if (cur && !spec.enum.includes(cur))
      opts.unshift(`<option value="${esc(cur)}" selected>${esc(cur)}（不在上游）</option>`);
    if (!opts.length) opts.push('<option value="">（没有可选的上游）</option>');
    input = `<select data-k="${esc(k)}" data-t="string">${opts.join('')}</select>`;
  }
  else input = `<input type="text" data-k="${esc(k)}" data-t="string" value="${esc(v)}" spellcheck="false"
      ${auto ? `placeholder="${esc(auto)}"` : ''}>`;
  return `<div class="prow"><label title="${esc(k)}">${esc(spec.title || k)}${only}<i>${esc(t)}</i></label>
    <div class="pctl">${input}</div><div class="pmeta">${dflt}</div></div>`;
}

function select(id) {
  selected = id;
  commit();
  const n = G.nodes.find(x => x.id === id);
  if (!n) return;
  sideTitle.textContent = n.display && n.display !== n.id
    ? `${n.display} · ${n.type}` : `${n.id} · ${n.type}`;
  const m = /** @type {Metrics} */ (n.metrics || {});
  const props = (n.schema && n.schema.properties) || {};
  const rows = Object.entries(n.params || {}).map(([k, v]) => paramRow(n, k, v, props[k] || {})).join('');
  const tok = (m.tokens_in || 0) + (m.tokens_out || 0);
  const cfgActive = sideTab !== 'output';

  const tm = n.totals || null;
  const cum = tm && tm.runs
    ? `<div class="side-cum">累计 <b>${tm.runs}</b> 次 · <b>${num((tm.tokens_in || 0) + (tm.tokens_out || 0))}</b> tokens · <b>${(tm.seconds || 0).toFixed(1)}s</b>${tm.last ? ` · 最近 ${esc(tm.last.slice(5, 16).replace('T', ' '))}` : ''}</div>`
    : '';
  sideBody.innerHTML = `
    <div class="side-metrics">
      <div class="sm-cell"><span class="sm-k">进/出</span><span class="sm-v">${m.entries_in ?? '—'}/${m.entries_out ?? '—'}</span></div>
      <div class="sm-cell"><span class="sm-k">命中/算</span><span class="sm-v">${m.cache_hits ?? 0}/${m.cache_miss ?? 0}</span></div>
      <div class="sm-cell"><span class="sm-k">tokens</span><span class="sm-v">${tok ? num(tok) : '0'}</span></div>
      <div class="sm-cell"><span class="sm-k">耗时</span><span class="sm-v">${(m.seconds ?? 0).toFixed(1)}s</span></div>
    </div>
    ${cum}
    <div class="side-acts">
      ${n.type === 'source.rss' ? `<button id="fetch">${esc(canvasT('canvas.fetch_once'))}</button>` : ''}
      <button id="clearcache" title="${esc(canvasT('canvas.clear_cache_title'))}">${esc(canvasT('canvas.clear_cache'))}</button>
      <button id="ren">${esc(canvasT('canvas.rename_node'))}</button>
      <button id="del" class="danger">${esc(canvasT('canvas.delete_node'))}</button>
    </div>
    <div class="side-tabs">
      <button type="button" class="side-tab${cfgActive ? ' active' : ''}" data-stab="config">${esc(canvasT('canvas.tab_config'))}</button>
      <button type="button" class="side-tab${cfgActive ? '' : ' active'}" data-stab="output">${esc(canvasT('canvas.tab_output'))} <span id="outcount" class="count"></span></button>
    </div>
    <div id="tab-config"${cfgActive ? '' : ' hidden'}>
      <h4>${esc(canvasT('canvas.params_head'))}</h4>
      <div id="params">${rows || `<div class="empty">${esc(canvasT('canvas.no_params'))}</div>`}</div>
      <div class="savebar"><button id="save" class="primary">${esc(canvasT('canvas.save_params'))}</button><span id="savemsg"></span></div>
      <h4>${esc(canvasT('canvas.inputs_head'))}</h4>
      <pre>${(n.inputs || []).length
        ? esc(n.inputs.map(uid => {
            const u = G.nodes.find(x => x.id === uid);
            return u && u.display !== uid ? `${u.display}（${uid}）` : uid;
          }).join('\n'))
        : '（源节点，无输入）'}</pre>
      ${n.type === 'source.rss' ? sourceBlock(n) : ''}
      ${n.type === 'source.rsslist' ? listBlock(n) : ''}
    </div>
    <div id="tab-output"${cfgActive ? ' hidden' : ''}>
      <div id="outlist" class="outlist"><div class="empty">读取中…</div></div>
    </div>`;

  $$('[data-stab]', sideBody).forEach(btn => {
    btn.onclick = () => {
      sideTab = btn.dataset.stab;
      $$('[data-stab]', sideBody).forEach(b => b.classList.toggle('active', b.dataset.stab === sideTab));
      document.getElementById('tab-config').hidden = sideTab !== 'config';
      document.getElementById('tab-output').hidden = sideTab !== 'output';
    };
  });
  const saveBtn = document.getElementById('save');
  if (saveBtn) saveBtn.onclick = () => saveParams(n);
  $$('[data-reset]', sideBody).forEach(btn => {
    btn.onclick = () => resetParam(n, btn.dataset.reset);
  });
  // 换端点 = 换模型列表：只换那个控件，别整块重绘（会丢掉还没保存的其它改动）
  const epSel = field('[data-role=endpoint]', sideBody);
  const modelBox = field('[data-k=model]', sideBody);
  if (epSel && modelBox) {
    epSel.onchange = () => {
      const cur = modelBox.value;
      modelBox.outerHTML = modelControl(epSel.value, cur);
      const fresh = field('[data-k=model]', sideBody);
      if (fresh && fresh.tagName === 'SELECT' && cur) fresh.value = cur;
    };
  }
  const delBtn = document.getElementById('del');
  if (delBtn) delBtn.onclick = () => dropNode(n.id);
  const renBtn = document.getElementById('ren');
  if (renBtn) renBtn.onclick = () => renameNode(n);
  const cacheBtn = document.getElementById('clearcache');
  if (cacheBtn) cacheBtn.onclick = async () => {
    const who = labelOf(n.id);
    if (!await confirmAs(`清空「${who}」的派生缓存？下次运行会重新计算（可能重新花钱）。\n\n`
      + '翻译的段缓存是全局共享的，不在这里清。', '清空')) return;
    const j = await api('POST', `api/node/${encodeURIComponent(n.id)}/cache`);
    if (!j) return;
    say(j.cleared ? `已清空 ${j.cleared} 条缓存` : '这个节点没有派生缓存');
  };
  const fetchBtn = document.getElementById('fetch');
  if (fetchBtn) fetchBtn.onclick = () => fetchSource(n.id);
  const listFile = /** @type {HTMLInputElement|null} */ (document.getElementById('listfile'));
  if (listFile) listFile.onchange = () => {
    const f = listFile.files && listFile.files[0];
    if (f) importIntoList(n, f);
  };
  const findBtn = document.getElementById('findfeed');
  if (findBtn) findBtn.onclick = async () => {
    const page = await promptAs('网页地址：从页面上找 RSS / Atom / JSON Feed 链接',
      (n.params && n.params.url) || '');
    if (!page) return;
    const j = await api('POST', 'api/feed/find', { url: page });
    if (!j) return;
    const box = document.getElementById('feedcands');
    if (!j.feeds || !j.feeds.length) {
      box.innerHTML = '<div class="note">这个页面上没有声明 feed 链接'
        + '（有的站只把它放在 sitemap 里，只能手填地址）。</div>';
      return;
    }
    box.innerHTML = j.feeds.map(f =>
      `<button type="button" class="cand" data-u="${esc(f.url)}">${esc(f.title || f.url)}`
      + `<i>${esc(f.url)}</i></button>`).join('');
    box.querySelectorAll('.cand').forEach(b => b.onclick = async () => {
      const r = await api('POST', `api/node/${encodeURIComponent(n.id)}/params`,
        { params: { url: b.dataset.u } });
      if (!r) return;
      applyGraph(r.graph);
      select(n.id);
      say(canvasT('canvas.feed_filled'));
    });
  };
  loadOutput(n);
}

async function saveParams(n) {
  const msg = document.getElementById('savemsg');
  const updates = {};
  const props = (n.schema && n.schema.properties) || {};
  $$('#params input, #params select, #params textarea').forEach(raw => {
    const inp = /** @type {Field} */ (raw);
    const k = inp.dataset.k, t = inp.dataset.t;
    const v = t === 'boolean' ? /** @type {HTMLInputElement} */ (inp).checked : t === 'integer' ? parseInt(inp.value, 10)
      : t === 'number' ? parseFloat(inp.value)
      : t === 'array' ? [...new Set(inp.value.split(/\r?\n/).map(x => x.trim()).filter(Boolean))]
      : inp.value;
    // 参数存的是空（= 跟着连线走）而下拉显示的是推断出来的那个：没动它就不该写回，
    // 否则第一次保存就把「自动」变成了写死的值。
    const old = n.params[k];
    const eff = (old === '' || old == null) && props[k] && props[k].auto
      ? props[k].auto : old;
    if (JSON.stringify(v) !== JSON.stringify(eff)) updates[k] = v;
  });
  if (!Object.keys(updates).length) { msg.textContent = '没有改动'; msg.className = 'ok'; return; }
  const j = await api('POST', `api/node/${encodeURIComponent(n.id)}/params`, { params: updates });
  if (!j) return;
  applyGraph(j.graph);
  select(n.id);
  document.getElementById('savemsg').textContent = `已写回 ${j.updated.join(', ')}`;
  document.getElementById('savemsg').className = 'ok';
}

function applyGraph(g) {
  G = g;
  autoLayout();
  commit(() => multi.clear());
}

function showIdle() {
  sideTitle.textContent = '未选中';
  sideBody.innerHTML = '<div class="empty">点击任意节点查看配置与输出。<br>'
    + 'Shift/⌘ 点节点可多选，然后批量设置参数或删除。</div>';
}

function showBatch() {
  selected = null;
  const ids = [...multi];
  sideTitle.textContent = `已选 ${ids.length} 个节点`;
  const rows = ids.map(id => {
    const n = G.nodes.find(x => x.id === id);
    return `<li>${esc(labelOf(id))}<i>${esc(n ? n.type : '')}</i></li>`;
  }).join('');
  sideBody.innerHTML = `
    <div class="empty" style="text-align:left">批量动作只作用于选中的 ${ids.length} 个节点；
      继续 Shift/⌘ 点击可增减。</div>
    <ul class="batch-list">${rows}</ul>
    <div class="side-acts">
      <button id="batch-params">批量设置参数</button>
      <button id="batch-del" class="danger">删除选中</button>
    </div>
    <div id="batch-msg" class="note"></div>`;
  document.getElementById('batch-params').onclick = batchParams;
  document.getElementById('batch-del').onclick = batchDelete;
}

async function batchDelete() {
  const ids = [...multi];
  if (!ids.length) return;
  if (!await confirmAs(`删除选中的 ${ids.length} 个节点？`, '删除')) return;
  const j = await api('POST', 'api/nodes/delete', { ids });
  if (!j) return;
  multi.clear();
  ids.forEach(id => delete pos[id]);
  applyGraph(j.graph);
  showIdle();
  say(`已删除 ${j.removed.length} 个节点`
    + (j.dependents.length ? `；已从 ${j.dependents.length} 个下游摘掉引用` : ''));
}

async function batchParams() {
  const ids = [...multi];
  if (!ids.length) return;
  const key = await promptAs('要设置的参数名（例如 model / period / summary_prompt）');
  if (!key) return;
  const raw = await promptAs(`「${key}」的值：数字 / true / false 按 JSON 解析，其余按字符串`, '');
  if (raw === null) return;
  let value;
  try { value = JSON.parse(raw); } catch { value = raw; }
  const j = await api('POST', 'api/nodes/params', { ids, params: { [key]: value } });
  if (!j) return;
  applyGraph(j.graph);
  ids.forEach(id => multi.add(id));       // applyGraph 会清空多选，这里恢复
  showBatch();
  const skipped = j.skipped || [];
  const msg = document.getElementById('batch-msg');
  if (msg) {
    msg.textContent = `已设置 ${j.updated.length} 个`
      + (skipped.length ? `，跳过 ${skipped.length} 个：`
        + skipped.map(x => `${x.id}（${x.why}）`).join('；') : '');
  }
  say(`批量设置 ${key}：成功 ${j.updated.length}，跳过 ${skipped.length}`);
}

// 「恢复默认」：把自定义提示词清空（存空 = 服务端用内置那份），只写这一个键。
async function resetParam(n, k) {
  const j = await api('POST', `api/node/${encodeURIComponent(n.id)}/params`, {
    params: { [k]: '' },
  });
  if (!j) return;
  applyGraph(j.graph);
  select(n.id);
  const msg = document.getElementById('savemsg');
  if (msg) { msg.textContent = `${k} 已恢复默认`; msg.className = 'ok'; }
}

/* ---------- 结构编辑 ---------- */
async function startLink(ev, fromId) {
  ev.stopPropagation();
  const temp = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  temp.setAttribute('class', 'wire temp');
  wires.appendChild(temp);
  const box = ev.currentTarget;
  const pid = ev.pointerId;
  box.setPointerCapture(pid);

  const move = e => {
    const r = stage.getBoundingClientRect();
    const x2 = (e.clientX - r.left - ox) / scale, y2 = (e.clientY - r.top - oy) / scale;
    const A = geo(fromId);
    const x1 = A.x + A.w, y1 = A.y + A.h / 2;
    const dx = Math.max(40, Math.abs(x2 - x1) / 2);
    temp.setAttribute('d', `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`);
  };
  const end = async e => {
    box.removeEventListener('pointermove', move);
    box.removeEventListener('pointerup', end);
    box.removeEventListener('pointercancel', end);
    if (box.hasPointerCapture(pid)) box.releasePointerCapture(pid);
    temp.remove();
    // 指针被捕获后 e.target 恒为起点节点，落点要按坐标自己找
    const hit = document.elementFromPoint(e.clientX, e.clientY);
    const tgt = /** @type {HTMLElement|null} */ (hit && hit.closest('.node'));
    if (!tgt) return say('没落在节点上——从右边的小圆点拖到另一个节点才算连上', true);
    const to = tgt.dataset.id;
    if (to === fromId) return say('不能连自己', true);
    const j = await api('POST', 'api/edge', { from: fromId, to });
    if (j) {
      applyGraph(j.graph);
      select(to);
      say(`已连 ${labelOf(fromId)} → ${labelOf(to)}`);
    }
  };
  box.addEventListener('pointermove', move);
  box.addEventListener('pointerup', end);
  box.addEventListener('pointercancel', end);
}

async function dropEdge(a, b) {
  if (!await confirmAs(`删掉连线 ${labelOf(a)} → ${labelOf(b)}？`, '删除')) return;
  const j = await api('DELETE', `api/edge/${encodeURIComponent(a)}/${encodeURIComponent(b)}`);
  if (j) { applyGraph(j.graph); say(`已删 ${labelOf(a)} → ${labelOf(b)}`); }
}

/* 只抓这个源：不碰下游，所以不会花模型的钱。 */
async function fetchSource(id) {
  const n = G.nodes.find(x => x.id === id);
  say(`正在抓取${n ? `「${n.display}」` : ''}…`);
  startProgress(true);
  const j = await api('POST', `api/node/${encodeURIComponent(id)}/fetch`, {});
  stopProgress();
  paintProgress({ status: 'idle', nodes: [] });
  if (!j) return null;
  if (j.graph) applyGraph(j.graph);
  select(id);
  say(j.count ? `抓到 ${j.count} 条（只有这个源，没跑下游）` : '这个源目前没有窗口内的条目', !j.count);
  return j;
}

/* 改名 = 改 name。id 是系统生成的，出现在 inputs / body_from / 布局 /
   预览 / 派生缓存里，改它等于把这些引用全弄断——所以界面上根本不给改。 */
async function renameNode(n) {
  const name = await promptAs(
    `这个节点叫什么？（只影响显示；id ${n.id} 不变）`,
    n.name || n.id,
    true,   // 允许清空：空名字 = 显示回落到 id
  );
  if (name === null) return;
  if (name === (n.name || '')) return;
  const j = await api('POST', `api/node/${encodeURIComponent(n.id)}/name`, { name });
  if (!j) return;
  applyGraph(j.graph);
  select(n.id);
  say(name ? `已改名为「${name}」` : '已清空名字（显示回落）');
}

/* ---------- 节点面板 ---------- */
async function dropNode(id) {
  const n = G.nodes.find(x => x.id === id);
  const kids = G.nodes.filter(x => (x.inputs || []).includes(id)).map(x => x.display || x.id);
  const warn = kids.length ? `\n\n它会被同时从这些节点的输入里摘掉：${kids.join(', ')}` : '';
  const who = labelOf(id);
  if (!await confirmAs(`删除节点「${who}」（${n.type}）？${warn}`, '删除')) return;
  const j = await api('DELETE', `api/node/${encodeURIComponent(id)}`);
  if (j) {
    delete pos[id];
    selected = null;
    applyGraph(j.graph);
    sideTitle.textContent = '未选中';
    sideBody.innerHTML = '<div class="empty">节点已删除。选中另一个节点继续。</div>';
    say(`已删除「${who}」`);
  }
}

async function openPalette(opts = {}) {
  const after = opts.after || null;
  if (!types) types = await (await fetch('api/types')).json();
  const head = document.querySelector('#palette .phead');
  if (head) head.innerHTML = (after ? `在 ${esc(after)} 之后加节点` : '加一个节点')
    + ' <span class="pclose" id="pclose">✕</span>';
  document.getElementById('pclose').onclick = () => { document.getElementById('palette').hidden = true; };

  // 源节点没有输入，不能当后继
  const list = types.filter(t => !after || t.base !== 'source');
  const body = document.getElementById('pbody');
  body.innerHTML = list.map(t => `
    <div class="ptype" data-type="${esc(t.type)}">
      <div class="pt"><span class="dot" style="background:${COLOR[t.base] || '#666'}"></span>${esc(t.type)}</div>
      <div class="pd">${esc(t.doc || t.base)}</div>
    </div>`).join('');
  $$('.ptype', body).forEach(d => d.onclick = () => {
    if (d.dataset.type === 'source.rss') return sourceForm(after);   // 源：可以一次加多条
    createNode(d.dataset.type, null, null, after ? [after] : undefined);
  });
  document.getElementById('palette').hidden = false;
}

/* 加源：**一个节点就是一个源**。
   源一多，画布读不出形状、抓取还是串行的（节点之间没有并发）——那种规模用「RSS 清单」节点，
   一个方块读一份清单。所以这里只收一个地址，不再粘多行建一堆方块。 */
async function sourceForm(after) {
  const head = document.querySelector('#palette .phead');
  if (head) head.innerHTML = '加一个源<span class="pclose" id="pclose">✕</span>';
  const body = document.getElementById('pbody');
  document.getElementById('pclose').onclick = () => { document.getElementById('palette').hidden = true; };
  const opts = (G.nodes || []).map(n =>
    `<option value="${esc(n.id)}"${n.id === after ? ' selected' : ''}>${esc(n.display)}</option>`).join('');
  body.innerHTML = `
    <div class="prow"><label>feed 地址<i>一个节点一个源</i></label>
      <div class="pctl"><input type="text" id="srcurl" spellcheck="false"
        placeholder="https://example.com/blog/atom.xml"></div></div>
    <div class="note">要一次加很多源？用「RSS 清单」节点：一个方块读一份清单，
      6 线程并发抓、还能每源限量。一个源一个方块，源一多画布就读不出形状了。</div>
    <div class="prow"><label>接到谁<i>这个源的下游</i></label>
      <div class="pctl"><select id="srcattach"><option value="">（先不接）</option>${opts}</select></div></div>
    <div class="savebar"><button id="srcadd" class="primary">加</button><span id="srcmsg"></span></div>`;
  document.getElementById('srcurl').focus();
  document.getElementById('srcadd').onclick = async (ev) => {
    const url = field('#srcurl').value.trim();
    const msg = /** @type {HTMLElement} */ (document.getElementById('srcmsg'));
    if (!url) { msg.textContent = '先填地址'; msg.className = 'err'; return; }
    const btn = /** @type {HTMLButtonElement} */ (ev.currentTarget);
    btn.disabled = true; btn.textContent = '加…';
    const target = field('#srcattach').value;
    const made = await api('POST', 'api/node', { type: 'source.rss', params: { url } });
    if (!made) {
      msg.textContent = '没加上（地址或参数不合法）'; msg.className = 'err';
      btn.disabled = false; btn.textContent = '加'; return;
    }
    if (target) await api('POST', 'api/edge', { from: made.id, to: target });
    document.getElementById('palette').hidden = true;
    const g = await (await fetch('api/graph')).json();
    applyGraph(g);
    saveLayout();
    if (target) select(target);
    say(`已加一个源${target ? '，接到 ' + labelOf(target) : ''}`);
  };
}
/* 老链接 `?feed`：直接开「加源」面板 */
function sourcesHint() {
  say('加源是「+ 节点 → RSS 源」');
  setTimeout(() => { document.getElementById('add').click(); }, 300);
}

async function createNode(type, params, name, inputs) {
  document.getElementById('palette').hidden = true;
  // 源没有上游；出口也没有下游——面板打开时选中的那个不能当上游
  const anchor = selected && !(G.nodes.find(x => x.id === selected) || { type: '' }).type.startsWith('sink.')
    ? [selected] : [];
  const ups = type.startsWith('source.') ? []
    : (inputs !== undefined ? inputs : anchor);
  const body = { type, inputs: ups };          // id 由服务端生成，这里只给名字
  if (params) body.params = params;
  if (name) body.name = name;
  const j = await api('POST', 'api/node', body);
  if (!j) return null;
  placeNewNode(j.id, ups);
  saveLayout();
  applyGraph(j.graph);
  select(j.id);
  say(`已加「${j.name || labelOf(j.id)}」（${type}）`);
  return j;
}

/* 新节点摆放：有上游就贴它右边，避让已有节点；否则落在视口中央 */
function placeNewNode(id, ups) {
  const parent = ups && ups.length ? pos[ups[0]] : null;
  if (parent) {
    const pw = geo(ups[0]).w;
    let x = parent.x + pw + GAP_X, y = parent.y;
    for (let guard = 0; guard < 20; guard++) {
      const clash = Object.entries(pos).some(([k, p]) =>
        k !== id && Math.abs(p.x - x) < pw * 0.6 && Math.abs(p.y - y) < H + GAP_Y * 0.5);
      if (!clash) break;
      y += H + GAP_Y;
    }
    pos[id] = { x, y };
  } else {
    const r = stage.getBoundingClientRect();
    const g = geo(id);
    pos[id] = { x: Math.round((r.width / 2 - ox) / scale - g.w / 2),
                y: Math.round((r.height / 2 - oy) / scale - g.h / 2) };
  }
}

/* ---------- 输出预览 ---------- */
async function loadOutput(n) {
  const list = document.getElementById('outlist');
  if (!list) return;
  const j = await (await fetch(`api/node/${encodeURIComponent(n.id)}`)).json();
  document.getElementById('outcount').textContent = j.count ? `${j.count} 条` : '';
  if (!j.entries || !j.entries.length) {
    const fix = j.suggest_days
      ? `<div class="fixbar"><button id="widen">把 days 调到 ${j.suggest_days}</button>
           <span>窗口外的历史不会自动进图</span></div>` : '';
    list.innerHTML = `<div class="empty">${esc(j.hint || '没有产出')}</div>${fix}`;
    const btn = document.getElementById('widen');
    if (btn) btn.onclick = async () => {
      const r = await api('POST', `api/node/${encodeURIComponent(n.id)}/params`,
                          { params: { days: j.suggest_days } });
      if (!r) return;
      applyGraph(r.graph);
      select(n.id);
      say(`days 改成 ${j.suggest_days} 了，点「运行」取数`);
    };
    return;
  }
  list.innerHTML = j.entries.map(e => `
    <div class="oitem" data-eid="${esc(e.id)}">
      <div class="otitle">${esc(e.title)}</div>
      <div class="oex">${esc(e.excerpt || '')}</div>
      <div class="ometa">${(e.published || '').slice(0, 10)} · ${e.cjk ? e.cjk + ' 汉字' : e.words + ' 词'}</div>
      <div class="obody" hidden></div>
    </div>`).join('') +
    // 点开先给**页面**（人看的），订阅地址照样在：加 .atom 就是给阅读器的
    `<a class="feedlink" href="/feed/${encodeURIComponent(G.id)}/${encodeURIComponent(n.id)}/" target="_blank" rel="noreferrer">↗ 页面预览</a>
     <a class="feedlink" href="/feed/${encodeURIComponent(G.id)}/${encodeURIComponent(n.id)}.atom" target="_blank" rel="noreferrer">Atom（订阅地址）</a>
     <a class="feedlink" href="/feed/${encodeURIComponent(G.id)}/${encodeURIComponent(n.id)}.json" target="_blank" rel="noreferrer">JSON Feed</a>`;
  $$('.oitem', list).forEach(it => it.onclick = () => openEntry(n, it));
}

async function openEntry(n, item) {
  const box = item.querySelector('.obody');
  if (!box.hidden) { box.hidden = true; item.classList.remove('open'); return; }
  item.classList.add('open');
  box.hidden = false;
  if (box.dataset.loaded) return;
  box.innerHTML = '<div class="empty">读取中…</div>';
  const r = await (await fetch(`api/node/${encodeURIComponent(n.id)}/entry/${encodeURIComponent(item.dataset.eid)}`)).json();
  box.innerHTML = `<div class="obodyin">${r.body_html || esc(r.error || '')}</div>`;
  box.dataset.loaded = '1';
}

/* ---------- 拖拽 / 平移 / 缩放（Pointer Events：鼠标、触摸、手写笔同一套） ---------- */
let dragMoved = false;

function startDrag(e, id, box) {
  if (e.button > 0) return;                      // 只认主键（右键/中键不拖）
  e.stopPropagation();
  dragMoved = false;
  const sx = e.clientX, sy = e.clientY, p0 = { ...pos[id] };
  const pid = e.pointerId;
  box.setPointerCapture(pid);                    // 手指/鼠标移出元素也继续收到事件

  const move = ev => {
    const dx = (ev.clientX - sx) / scale, dy = (ev.clientY - sy) / scale;
    if (Math.abs(dx) > 2 || Math.abs(dy) > 2) dragMoved = true;
    pos[id] = { x: Math.round(p0.x + dx), y: Math.round(p0.y + dy) };
    box.style.left = pos[id].x + 'px';
    box.style.top = pos[id].y + 'px';
    links().forEach(([a, b], i) => {
      const p = wires.children[i];
      if (p && p.getAttribute) p.setAttribute('d', edgePath(a, b));
    });
  };
  const end = () => {
    box.removeEventListener('pointermove', move);
    box.removeEventListener('pointerup', end);
    box.removeEventListener('pointercancel', end);
    if (box.hasPointerCapture(pid)) box.releasePointerCapture(pid);
    if (dragMoved) saveLayout();
  };
  box.addEventListener('pointermove', move);
  box.addEventListener('pointerup', end);
  box.addEventListener('pointercancel', end);
}

function saveLayout() {
  localStorage.setItem(layoutKey(), JSON.stringify(pos));
  fetch('api/layout', { method: 'POST', body: JSON.stringify(pos) }).catch(() => {});
}

const pointers = new Map();        // 只跟踪落在空白处的指针：单指平移，双指缩放
let pan = null, pinch = null;

function stagePoint(ev) {
  const r = stage.getBoundingClientRect();
  return { x: ev.clientX - r.left, y: ev.clientY - r.top };
}

function beginPinch() {
  const [a, b] = [...pointers.values()];
  pinch = {
    d0: Math.hypot(a.x - b.x, a.y - b.y) || 1,
    k0: scale, ox0: ox, oy0: oy,
    mx: (a.x + b.x) / 2, my: (a.y + b.y) / 2,
  };
  pan = null;
}

function movePinch() {
  const [a, b] = [...pointers.values()];
  if (!a || !b) return;
  const d = Math.hypot(a.x - b.x, a.y - b.y) || 1;
  const k = Math.min(1.6, Math.max(MIN_SCALE, pinch.k0 * (d / pinch.d0)));
  const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
  // 让两指中点下的那个世界坐标点保持不动
  ox = mx - (pinch.mx - pinch.ox0) * (k / pinch.k0);
  oy = my - (pinch.my - pinch.oy0) * (k / pinch.k0);
  scale = k;
  applyTransform();
}

// 什么算「画布空白」：工具栏、侧栏、弹窗、节点、连线都不算。
// 这条不写清楚的话，点按钮也会被 stage 抢走 pointer capture，
// 于是 pointerup 被重定向到 stage → click 落在 stage 上 → 按钮一个个都变死的。
function isCanvasBlank(t) {
  if (!t || !t.closest) return false;
  if (t.closest('#toolbar, #side, #log, #palette, #settings, #toast, .pcard, .node, .glabel')) {
    return false;
  }
  return !(t.classList && t.classList.contains('wire'));
}

stage.addEventListener('pointerdown', e => {
  if (e.button > 0) return;
  if (!isCanvasBlank(e.target)) return;
  const p = stagePoint(e);
  pointers.set(e.pointerId, p);
  stage.setPointerCapture(e.pointerId);
  if (pointers.size === 2) return beginPinch();
  if (pointers.size > 2) return;
  pan = { x: e.clientX, y: e.clientY, ox, oy };
  stage.classList.add('dragging');
});

stage.addEventListener('pointermove', e => {
  if (!pointers.has(e.pointerId)) return;
  pointers.set(e.pointerId, stagePoint(e));
  if (pinch) return movePinch();
  if (!pan) return;
  ox = pan.ox + (e.clientX - pan.x);
  oy = pan.oy + (e.clientY - pan.y);
  applyTransform();
});

function endStagePointer(e) {
  pointers.delete(e.pointerId);
  if (stage.hasPointerCapture?.(e.pointerId)) stage.releasePointerCapture(e.pointerId);
  if (pinch) {
    pinch = null;
    if (pointers.size === 1) {          // 从双指退回单指：别让页面突然跳一下
      const rest = [...pointers.values()][0];
      const r = stage.getBoundingClientRect();
      pan = { x: r.left + rest.x, y: r.top + rest.y, ox, oy };
    }
    return;
  }
  pan = null;
  stage.classList.remove('dragging');
}
stage.addEventListener('pointerup', endStagePointer);
stage.addEventListener('pointercancel', endStagePointer);

stage.addEventListener('wheel', e => {
  e.preventDefault();
  const k = e.deltaY < 0 ? 1.08 : 1 / 1.08;
  const r = stage.getBoundingClientRect();
  const mx = e.clientX - r.left, my = e.clientY - r.top;
  ox = mx - (mx - ox) * k; oy = my - (my - oy) * k;
  scale = Math.min(1.6, Math.max(MIN_SCALE, scale * k));
  applyTransform();
}, { passive: false });

function fit() {
  let maxX = 0, maxY = 0, minX = 1e9, minY = 1e9;
  Object.keys(pos).forEach(id => {
    const g = geo(id);
    maxX = Math.max(maxX, g.x + g.w); maxY = Math.max(maxY, g.y + g.h);
    minX = Math.min(minX, g.x); minY = Math.min(minY, g.y);
  });
  if (minX === 1e9) return;
  const r = stage.getBoundingClientRect();
  const k = Math.min(1.15, Math.min((r.width - 90) / (maxX - minX), (r.height - 110) / (maxY - minY)));
  scale = Math.max(MIN_SCALE, k);
  ox = (r.width - (maxX - minX) * scale) / 2 - minX * scale;
  oy = (r.height - (maxY - minY) * scale) / 2 - minY * scale;
  applyTransform();
}

document.getElementById('fit').onclick = fit;
document.getElementById('add').onclick = openPalette;
document.getElementById('pclose').onclick = () => { document.getElementById('palette').hidden = true; };

document.addEventListener('keydown', e => {
  if (e.key !== 'Delete' && e.key !== 'Backspace') return;
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;
  if (multi.size) { e.preventDefault(); batchDelete(); return; }
  if (!selected) return;
  e.preventDefault();
  dropNode(selected);
});

/* ---------- 运行进度：/api/run 还挂着的时候，另开一个请求轮询 ---------- */
let progTimer = null;
let progOwner = false;        // true = 这一趟是我们自己按「运行」发起的

function stopProgress() {
  if (progTimer) clearInterval(progTimer);
  progTimer = null;
  progOwner = false;
}

function paintProgress(snap) {
  /** @type {Record<string, any>} */
  const by = {};
  (snap.nodes || []).forEach(n => { by[n.id] = n; });
  $$('.node', world).forEach(box => {
    const st = by[box.dataset.id];
    box.classList.remove('run-wait', 'run-now', 'run-done');
    const bar = $('.pbar > i', box);
    const txt = $('.pstat', box);
    if (!st || snap.status === 'idle') {
      if (bar) bar.style.width = '0';
      if (txt) txt.textContent = '';
      box.classList.remove('running');
      return;
    }
    box.classList.add('running');                 // 打开进度条的位置
    box.classList.add(st.state === 'now' ? 'run-now'
      : st.state === 'done' ? 'run-done' : 'run-wait');
    if (bar) bar.style.width = st.total ? `${(st.done / st.total) * 100}%`
      : (st.state === 'now' ? '100%' : '0');
    if (txt) txt.textContent = st.state === 'done' ? `✓ ${st.seconds}s`
      : st.state === 'now' ? (st.total ? `${st.done}/${st.total}` : '运行中…') : '';
  });
  // 顶栏那句：谁在跑、第几条
  const now = (snap.nodes || []).find(n => n.state === 'now');
  const doneCount = (snap.nodes || []).filter(n => n.state === 'done').length;
  document.getElementById('run').textContent = snap.status === 'running'
    ? (now ? `${now.name || now.id} ${now.total ? `${now.done}/${now.total}` : '…'}` : '运行中…')
    : '运行';
  if (snap.status === 'running') {
    logBox.className = 'show';
    logBox.textContent = `${doneCount}/${(snap.nodes || []).length} 个节点完成`
      + (now ? ` · 正在跑 ${now.name || now.id}（${now.type}）` : '')
      + (now && now.total ? ` ${now.done}/${now.total}` : '')
      + ` · ${snap.elapsed}s`;
  }
}

async function pollProgress() {
  try {
    const r = await fetch('api/progress');
    if (!r.ok) return;
    const snap = await r.json();
    paintProgress(snap);
    // 旁观（例如定时任务在跑）时，它一结束就收手；自己发起的那趟由 POST 收尾
    if (!progOwner && snap.status !== 'running') {
      stopProgress();
      if (selected) select(selected); else commit();
    }
  } catch (_) {}
}

function startProgress(owner = false) {
  stopProgress();
  progOwner = owner;
  pollProgress();
  progTimer = setInterval(pollProgress, 400);
}

document.getElementById('run').onclick = async () => {
  const btn = /** @type {HTMLButtonElement} */ (document.getElementById('run'));
  btn.disabled = true; btn.textContent = '运行中…';
  startProgress(true);
  const j = await api('POST', 'api/run', {});
  if (!j) {                      // 409 之类：继续轮询，让用户看着别人那一趟跑完
    setTimeout(() => { stopProgress(); btn.disabled = false; btn.textContent = '运行';
                       if (selected) select(selected); else commit(); }, 200);
    return;
  }
  stopProgress();
  paintProgress({ status: 'idle', nodes: [] });   // 收尾：清掉节点上的进度
  btn.disabled = false; btn.textContent = '运行';
  (j.metrics || []).forEach(m => {
    const n = G.nodes.find(x => x.id === m.node_id);
    if (n) n.metrics = m;
  });
  if (selected) select(selected); else commit();
  logBox.className = 'show';
  logBox.textContent = (j.logs || []).join('\n') + `\n—— ${j.seconds}s`;
};

async function renameGraph() {
  const name = (await promptAs('图的名字', G.name));
  if (!name || name === G.name) return;
  const r = await fetch('/api/graphs/' + encodeURIComponent(G.id) + '/meta', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name })
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.error || '改名失败', true);
  say(`已改名为「${name}」`);
  G.name = name;
  commit();
}

async function duplicateGraph() {
  const name = (await promptAs('新图名称', G.name + ' 副本'));
  if (!name) return;
  const r = await fetch('/api/graphs', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ from: G.id, name })
  });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.error || '复制失败', true);
  location.href = '/graph/' + encodeURIComponent(j.key) + '/';
}

async function dropGraph() {
  if (!await confirmAs(`删除图 ${G.id}？文件会被删掉（日志和派生缓存不受影响）。`, '删除')) return;
  const r = await fetch('/api/graphs/' + encodeURIComponent(G.id), { method: 'DELETE' });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return say(j.error || '删除失败', true);
  location.href = '/';
}
function promptAs(msg, dv = '', allowEmpty = false) {
  return new Promise(resolve => {
    const dlg = askDialog('#ask');
    const inp = /** @type {HTMLInputElement} */ (document.getElementById('ask-input'));
    document.getElementById('ask-title').textContent = msg;
    inp.value = dv || '';
    let done = false;
    const ok = document.getElementById('ask-ok');
    ok.textContent = '确定';
    ok.classList.remove('danger');
    const finish = v => {
      if (done) return;
      done = true;
      form.onsubmit = null;
      cancel.onclick = null;
      dlg.oncancel = null;
      if (dlg.open) dlg.close();
      resolve(v);
    };
    const form = /** @type {HTMLFormElement} */ (document.getElementById('ask-form'));
    const cancel = /** @type {HTMLElement} */ (document.getElementById('ask-cancel'));
    form.onsubmit = e => {
      e.preventDefault();
      const v = inp.value.trim();
      finish(allowEmpty ? v : (v || null));
    };
    cancel.onclick = () => finish(null);
    dlg.oncancel = e => { e.preventDefault(); finish(null); };
    dlg.showModal();
    setTimeout(() => { inp.focus(); inp.select(); }, 0);
  });
}

function confirmAs(msg, okText = '确定') {
  return new Promise(resolve => {
    const dlg = askDialog('#ask');
    const inp = /** @type {HTMLInputElement} */ (document.getElementById('ask-input'));
    document.getElementById('ask-title').textContent = msg;
    inp.hidden = true;
    const ok = document.getElementById('ask-ok');
    ok.textContent = okText;
    ok.classList.add('danger');
    let done = false;
    const finish = v => {
      if (done) return;
      done = true;
      form.onsubmit = null;
      cancel.onclick = null;
      dlg.oncancel = null;
      inp.hidden = false;
      ok.classList.remove('danger');
      if (dlg.open) dlg.close();
      resolve(v);
    };
    const form = /** @type {HTMLFormElement} */ (document.getElementById('ask-form'));
    const cancel = /** @type {HTMLElement} */ (document.getElementById('ask-cancel'));
    form.onsubmit = e => { e.preventDefault(); finish(true); };
    cancel.onclick = () => finish(false);
    dlg.oncancel = e => { e.preventDefault(); finish(false); };
    dlg.showModal();
    setTimeout(() => ok.focus(), 0);
  });
}

(async function boot() {
  try {
    G = await (await fetch('api/graph')).json();
  } catch (e) {
    sideBody.innerHTML = '<div class="empty">读不到图：' + esc(e) + '</div>';
    return;
  }
  if (G.error) { sideBody.innerHTML = '<div class="empty">' + esc(G.error) + '</div>'; return; }
  // 只说这张图自己：名字和几个节点。图册里有多少张图跟「我在看哪张」无关。
  hint.textContent = [G.name, `${G.nodes.length} 个节点`].join(' · ');
  if (G.auth && !G.auth.enabled) hint.textContent += ' · 未设登录（仅本机可访问）';
  const renBtn = /** @type {HTMLButtonElement} */ (document.getElementById('rename-graph'));
  renBtn.onclick = renameGraph;
  const dupBtn = document.getElementById('duplicate');
  dupBtn.onclick = duplicateGraph;
  const dropBtn = /** @type {HTMLButtonElement} */ (document.getElementById('drop'));
  dropBtn.onclick = dropGraph;
  document.getElementById('home').onclick = () => { location.href = '/'; };
  // 「订阅」是这张图自己的（`/graph/<id>/feeds`），跟端点/设置那种站级入口不是一类
  document.getElementById('subs').onclick = () => { location.href = 'feeds'; };
  // include（引用一段节点）不进概念模型：画布上没有「多选 / 提取」按钮了。
  // 代码留着给需要的人，Shift/⌘ 点节点仍可多选，只是没有动作可触发。

  autoLayout();
  try {
    const saved = JSON.parse(localStorage.getItem(layoutKey()) || 'null');
    if (saved) Object.entries(saved).forEach(([id, p]) => { if (pos[id]) pos[id] = p; });
  } catch (_) {}
  const dl = document.createElement('datalist');
  dl.id = 'fg-models';
  allModels().forEach(m => { const o = document.createElement('option'); o.value = m; dl.appendChild(o); });
  document.body.appendChild(dl);
  commit();
  fit();
  const want = new URLSearchParams(location.search).get('node');
  if (want && G.nodes.some(n => n.id === want)) select(want);
  if (new URLSearchParams(location.search).has('palette')) openPalette();
  const nextOf = new URLSearchParams(location.search).get('next');
  if (nextOf) { select(nextOf); openPalette({ after: nextOf }); }
  if (new URLSearchParams(location.search).has('feed')) sourcesHint();   // 老链接：带去看源清单
  // 打开页面时如果正有一趟在跑（定时任务、或者别的标签页），直接接着看进度
  (async () => {
    try {
      const r = await fetch('api/progress');
      const snap = await r.json();
      if (snap.status === 'running') startProgress(false);
    } catch (_) {}
  })();
  if (new URLSearchParams(location.search).has('selftest')) selftest();
})();

/* 开发用自检：?selftest 跑一次「建节点 → 删节点」，把结果写进 title。
   它真的会写图的 TOML 再写回来，所以只在开发者手里用。 */
async function selftest() {
  const log = [];
  const before = G.nodes.length;
  try {
    window.confirm = () => true;
    await createNode('filter.topn');
    const added = G.nodes.length;
    // 走「在选中节点后面加一个」那条路径
    const succ = await api('POST', 'api/node', { type: 'map.summarize', inputs: ['zh'] });
    const withInput = succ && (succ.graph.nodes.find(x => x.id === succ.id)?.inputs || []);
    if (succ) await api('DELETE', `api/node/${encodeURIComponent(succ.id)}`);
    await dropNode(G.nodes[G.nodes.length - 1].id);
    // 回归护栏：工具栏按钮不能被当成画布空白（否则点击会被 pointer capture 抢走）
    const runBtn = document.getElementById('run');
    const side = document.getElementById('side');
    log.push(`canvasBlankIsSafe=${!isCanvasBlank(runBtn) && !isCanvasBlank(side)
      && isCanvasBlank(world)}`);
    log.push(`before=${before}`, `afterAdd=${added}`, `afterDel=${G.nodes.length}`,
             `successor=${JSON.stringify(withInput)}`,
             `ok=${G.nodes.length === before}`);
  } catch (e) {
    log.push('error=' + e);
  }
  document.title = 'SELFTEST ' + log.join(' ');
}
