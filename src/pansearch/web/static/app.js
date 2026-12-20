(() => {
  'use strict';

  const $ = s => document.querySelector(s);
  const resultsEl = $('#results'), summaryEl = $('#summary'), sourcesEl = $('#sources');
  const sourceDetailEl = $('#sourceDetail'), toolbarEl = $('#toolbar');
  const batchBarEl = $('#batchBar'), kwInput = $('#kw'), kwDropdownEl = $('#kwDropdown');
  const DEFAULT_TITLE = 'pansearch · 全网网盘资源搜索器';
  const PAGE = 30, FETCH_LIMIT = 300, VERIFY_MAX = 60;
  const FAV_KEY = 'pansearch-favorites-v1';

  const TYPES = [
    ['', '全部'], ['baidu', '百度网盘'], ['quark', '夸克'], ['aliyun', '阿里云盘'],
    ['115', '115'], ['xunlei', '迅雷'], ['tianyi', '天翼'], ['123', '123网盘'],
    ['uc', 'UC'], ['pikpak', 'PikPak'], ['mobile', '移动云盘'], ['guangya', '光鸭'],
    ['lanzou', '蓝奏云'], ['ctfile', '城通'], ['doc', '在线文档'], ['gdrive', 'Google Drive'],
    ['onedrive', 'OneDrive'], ['mega', 'Mega'], ['ed2k', '电驴'], ['magnet', '磁力'], ['direct', '直链']
  ];
  const TYPE_LABELS = Object.fromEntries(TYPES);
  const SOURCE_LABELS = {
    telegram: 'TG 频道', pansou: 'PanSou', panagg: '盘搜聚合', bilibili: 'B 站', btsearch: 'BT',
    apisources: '公开 API', sitesearch: '资源站', community: '技术社区', websearch: '搜索引擎'
  };
  const SOURCE_KINDS = {
    telegram: ['tg', 'telegram'],
    pansou: ['pansou'],
    panagg: ['panagg'],
    bilibili: ['bilibili'],
    btsearch: ['bt', 'btsearch'],
    apisources: ['api', 'apisources'],
    sitesearch: ['forum', 'sitesearch'],
    community: ['community'],
    websearch: ['websearch']
  };
  const STATUS_TEXT = {ok: '正常', empty: '无结果', degraded: '部分失败', timeout: '超时', error: '失败'};
  const DEAD = new Set(['dead', 'not_found']);

  let activeType = '', shown = PAGE;
  let activeSearch = null, activeVerify = null, activeTypeFetch = null;
  let generation = 0, stoppedByUser = false, typeLoading = '';
  let last = null, lastPending = false, lastSecs = '0';
  let sortBy = 'relevance', quickAlive = false, quickHasPwd = false;
  let activeSourceFilter = '', localFilter = '';
  let historyData = {recent: [], popular: []};
  let dropdownIdx = -1, dropdownItems = [];
  let favorites = [];
  let favUrlSet = new Set();
  let lastByUrl = new Map();
  const hayCache = new WeakMap();
  let cachedHlKey = null, cachedHlRe = null;
  let localFilterTimer = null;

  function rebuildLastIndex() {
    lastByUrl = new Map();
    if (!last || !Array.isArray(last.results)) return;
    for (const r of last.results) lastByUrl.set(r.url, r);
  }

  const cards = new Map();           // url -> {sig, el}
  const checking = new Set();        // urls currently being verified
  const requested = new Set();       // urls already auto-verified in this search
  const selected = new Set();        // multi-selected urls
  const expanded = new Set();        // expanded detail drawer urls
  const fetchedTypes = new Set();    // pan types already fully fetched via /api/search?types=...

  // ---- 基础工具 ----
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => (
      {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]
    ));
  }

  function toast(msg) {
    const t = $('#toast');
    t.textContent = msg;
    t.classList.add('show');
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => t.classList.remove('show'), 1800);
  }

  async function copyText(text) {
    const val = String(text == null ? '' : text);
    if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
      try {
        await navigator.clipboard.writeText(val);
        return true;
      } catch (e) { /* 非 HTTPS 局域网或权限受限时走 textarea 兜底 */ }
    }
    try {
      const ta = document.createElement('textarea');
      ta.value = val;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0';
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      ta.setSelectionRange(0, val.length);
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return !!ok;
    } catch (e) {
      return false;
    }
  }

  function formatWan(n) {
    const v = Number(n || 0);
    if (v >= 10000) return (v / 10000).toFixed(v >= 100000 ? 0 : 1) + '万';
    return String(v);
  }

  function currentSourcesParam() {
    return $('#tgOnly').checked ? 'telegram' : '';
  }

  // ---- 3 态主题切换（自动 / 浅色 / 深色）----
  const THEME_STATES = ['', 'light', 'dark'];
  const THEME_META = {
    '': {text: '◐ 自动', aria: '切换主题：当前跟随系统'},
    light: {text: '☀ 浅色', aria: '切换主题：当前浅色模式'},
    dark: {text: '☾ 深色', aria: '切换主题：当前深色模式'}
  };
  function applyTheme(mode) {
    const valid = THEME_STATES.includes(mode) ? mode : '';
    if (valid) document.documentElement.dataset.theme = valid;
    else delete document.documentElement.dataset.theme;
    const m = THEME_META[valid];
    const btn = $('#theme');
    btn.textContent = m.text;
    btn.setAttribute('aria-label', m.aria);
  }
  try {
    const saved = localStorage.getItem('pansearch-theme') || '';
    applyTheme(saved);
  } catch (e) {
    applyTheme('');
  }
  $('#theme').addEventListener('click', () => {
    const cur = document.documentElement.dataset.theme || '';
    const next = THEME_STATES[(THEME_STATES.indexOf(cur) + 1) % THEME_STATES.length];
    applyTheme(next);
    try {
      if (next) localStorage.setItem('pansearch-theme', next);
      else localStorage.removeItem('pansearch-theme');
    } catch (e) {}
  });

  // ---- 后端状态胶囊（/api/status）----
  async function loadStatus(force = false) {
    const pillText = $('#statusText'), pillDot = $('#statusDot'), bodyEl = $('#statusBody');
    try {
      const resp = await fetch('/api/status?probe_local=true' + (force ? '&_=' + Date.now() : ''));
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const st = await resp.json();
      const idx = st.index || {}, cache = st.cache || {}, svc = st.services || {};
      const statusCls = st.status === 'fail' ? 'fail' : (st.status === 'warn' ? 'warn' : 'ok');
      pillDot.className = 'dot s-' + statusCls;
      const idxPart = idx.exists ? ('索引 ' + formatWan(idx.messages)) : '未建本地索引';
      const psPart = svc.pansou_local ? 'PanSou 本地' : 'PanSou 公共兜底';
      pillText.textContent = idxPart + ' · ' + psPart;

      const rows = [
        '<div class="status-row"><span>本地 TG 索引</span><b>' +
          (idx.exists ? (formatWan(idx.messages) + ' 条 / ' + idx.channels + ' 频道 / ' + idx.size_mb + ' MB') : '未初始化') + '</b></div>',
        '<div class="status-row"><span>含网盘链接消息</span><b>' + formatWan(idx.with_links || 0) + ' 条</b></div>',
        '<div class="status-row"><span>验活缓存 / 死链</span><b>' + (cache.total || 0) + ' / ' + (cache.dead || 0) + '</b></div>',
        '<div class="status-row"><span>PanSou 服务</span><span class="' + (svc.pansou_local ? 'status-ok' : 'status-warn') + '">' +
          (svc.pansou_local ? '本地实例在线' : '使用公共兜底') + '</span></div>',
        '<div class="status-row"><span>SearXNG 服务</span><span class="' + (svc.searxng_local ? 'status-ok' : 'status-warn') + '">' +
          (svc.searxng_local ? '本地实例在线' : '未检测到本地端口') + '</span></div>'
      ];
      if ((st.warnings || []).length) {
        rows.push('<div class="status-warns">' + st.warnings.map(w => '⚠ ' + esc(w)).join('<br>') + '</div>');
      }
      bodyEl.innerHTML = rows.join('');
    } catch (e) {
      pillDot.className = 'dot s-warn';
      pillText.textContent = '状态未知';
      bodyEl.innerHTML = '<div class="status-warns">无法获取状态：' + esc(e.message) + '</div>';
    }
  }
  $('#statusPill').addEventListener('click', e => {
    e.stopPropagation();
    const pop = $('#statusPopover');
    const willOpen = pop.hidden;
    closeDropdowns();
    pop.hidden = !willOpen;
    $('#statusPill').setAttribute('aria-expanded', String(willOpen));
  });
  $('#statusRefresh').addEventListener('click', () => loadStatus(true));

  // ---- 收藏（localStorage）----
  function loadFavorites() {
    try {
      const raw = JSON.parse(localStorage.getItem(FAV_KEY) || '[]');
      favorites = Array.isArray(raw) ? raw.filter(x => x && x.url) : [];
    } catch (e) {
      favorites = [];
    }
    syncFavCount();
  }
  function saveFavorites() {
    try { localStorage.setItem(FAV_KEY, JSON.stringify(favorites)); } catch (e) {}
    syncFavCount();
  }
  function isFavorite(url) {
    return favUrlSet.has(url);
  }
  function syncFavCount() {
    favUrlSet = new Set(favorites.map(f => f.url));
    const n = String(favorites.length);
    $('#favCount').textContent = n;
    $('#favDrawerCount').textContent = n;
  }
  function toggleFavorite(res) {
    const idx = favorites.findIndex(f => f.url === res.url);
    if (idx >= 0) {
      favorites.splice(idx, 1);
      saveFavorites();
      toast('已取消收藏');
    } else {
      favorites.unshift({
        url: res.url,
        title: res.title || res.display_title || '',
        display_title: res.display_title || res.title || '',
        pan_type: res.pan_type,
        pan_label: res.pan_label,
        copy_text: res.copy_text || res.url,
        pwd: res.pwd || null,
        status: res.status || 'unchecked',
        status_label: res.status_label || '未校验',
        alive: !!res.alive,
        size: res.size || null,
        shared_at: res.shared_at || null,
        saved_at: new Date().toISOString().slice(0, 10)
      });
      saveFavorites();
      toast('已加入本地收藏');
    }
    if (last) renderResults();
    if (!$('#favDrawer').hidden) renderFavoritesDrawer();
  }
  function openFavDrawer() {
    closeDropdowns();
    renderFavoritesDrawer();
    $('#drawerBackdrop').hidden = false;
    $('#favDrawer').hidden = false;
    $('#favClose').focus();
  }
  function closeFavDrawer() {
    $('#drawerBackdrop').hidden = true;
    $('#favDrawer').hidden = true;
  }
  function renderFavoritesDrawer() {
    syncFavCount();
    const listEl = $('#favList');
    if (!favorites.length) {
      listEl.innerHTML = '<div class="empty">还没有收藏任何资源。<br>点击结果卡片右上角的 ☆ 即可收藏，支持一键复验与导出。</div>';
      return;
    }
    listEl.innerHTML = favorites.map(f => (
      '<div class="fav-card' + (DEAD.has(f.status) ? ' dead' : '') + '">' +
        '<div class="fav-title">' + esc(f.display_title || f.title || f.url) + '</div>' +
        '<div class="fav-meta">' +
          '<span class="badge ' + statusClass(f.status) + '">' + esc(f.status_label || f.status) + '</span>' +
          '<span class="badge pan">' + esc(f.pan_label || f.pan_type || '') + '</span>' +
          (f.pwd ? '<button type="button" class="pwd" data-fav-pwd="' + esc(f.pwd) + '" title="点击复制提取码">' + esc(f.pwd) + '</button>' : '') +
          (f.size ? '<span class="badge">' + esc(f.size) + '</span>' : '') +
          (f.saved_at ? '<span class="badge">收藏于 ' + esc(f.saved_at) + '</span>' : '') +
        '</div>' +
        '<div class="fav-ops">' +
          '<button type="button" class="mini" data-fav-copy="' + esc(f.copy_text || f.url) + '">复制</button>' +
          '<a class="mini" href="' + esc(f.url) + '" target="_blank" rel="noopener noreferrer">打开</a>' +
          '<button type="button" class="mini danger" data-fav-rm="' + esc(f.url) + '">移除</button>' +
        '</div>' +
      '</div>'
    )).join('');
  }
  async function reverifyFavorites() {
    if (!favorites.length) { toast('收藏列表为空'); return; }
    const btn = $('#favReverify');
    btn.disabled = true;
    btn.textContent = '复验中…';
    let alive = 0, dead = 0, failed = 0;
    try {
      for (let i = 0; i < favorites.length; i += VERIFY_MAX) {
        const chunk = favorites.slice(i, i + VERIFY_MAX);
        const resp = await fetch('/api/verify', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({
            items: chunk.map(f => ({url: f.url, pwd: f.pwd || null})),
            no_cache: true
          })
        });
        if (!resp.ok) { failed += chunk.length; continue; }
        const data = await resp.json();
        const got = new Map(((data && data.results) || []).map(v => [v.url, v]));
        chunk.forEach(f => {
          const v = got.get(f.url);
          if (!v) return;
          f.status = v.status;
          f.status_label = v.status_label;
          f.alive = !!v.alive;
          if (!f.title && v.title) f.title = v.title;
          if (!f.display_title && v.display_title) f.display_title = v.display_title;
          if (!f.size && v.size) f.size = v.size;
          if (f.alive) alive++;
          else if (DEAD.has(f.status)) dead++;
        });
      }
      saveFavorites();
      renderFavoritesDrawer();
      toast('复验完成：有效 ' + alive + ' · 失效 ' + dead + (failed ? ' · 失败 ' + failed : ''));
    } catch (e) {
      toast('复验收藏失败：' + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = '一键复验收藏';
    }
  }
  $('#favBtn').addEventListener('click', openFavDrawer);
  $('#favClose').addEventListener('click', closeFavDrawer);
  $('#drawerBackdrop').addEventListener('click', closeFavDrawer);
  $('#favReverify').addEventListener('click', reverifyFavorites);
  $('#favCopyAll').addEventListener('click', async () => {
    if (!favorites.length) return;
    const txt = favorites.map(f => (f.title || f.display_title || '未命名') + '\n' + (f.copy_text || f.url)).join('\n\n');
    toast((await copyText(txt)) ? ('已复制全部 ' + favorites.length + ' 条收藏') : '复制失败，请手动选择');
  });
  $('#favExportMd').addEventListener('click', () => {
    if (!favorites.length) return;
    downloadBlob('pansearch-favorites.md', buildMarkdown(favorites, '本地收藏'), 'text/markdown;charset=utf-8');
  });
  $('#favExportJson').addEventListener('click', () => {
    if (!favorites.length) return;
    downloadBlob('pansearch-favorites.json', buildJson(favorites, {source: 'favorites'}), 'application/json;charset=utf-8');
  });
  $('#favClear').addEventListener('click', () => {
    if (!favorites.length) return;
    favorites = [];
    saveFavorites();
    renderFavoritesDrawer();
    if (last) renderResults();
    toast('已清空收藏');
  });
  $('#favList').addEventListener('click', async e => {
    const pwdBtn = e.target.closest('[data-fav-pwd]');
    if (pwdBtn) {
      toast((await copyText(pwdBtn.dataset.favPwd)) ? '已复制提取码' : '复制失败，请手动选择');
      return;
    }
    const copyBtn = e.target.closest('[data-fav-copy]');
    if (copyBtn) {
      toast((await copyText(copyBtn.dataset.favCopy)) ? '已复制链接' : '复制失败，请手动选择');
      return;
    }
    const rmBtn = e.target.closest('[data-fav-rm]');
    if (rmBtn) {
      favorites = favorites.filter(f => f.url !== rmBtn.dataset.favRm);
      saveFavorites();
      renderFavoritesDrawer();
      if (last) renderResults();
      toast('已移除收藏');
    }
  });

  // ---- 搜索历史与前缀下拉 ----
  async function loadHistory() {
    try {
      const resp = await fetch('/api/history?limit=20');
      if (!resp.ok) return;
      const data = await resp.json();
      historyData = {
        recent: Array.isArray(data.recent) ? data.recent : [],
        popular: Array.isArray(data.popular) ? data.popular : []
      };
      if (!last && !activeSearch) renderHome();
    } catch (e) {}
  }
  async function deleteHistoryItem(kw) {
    try {
      await fetch('/api/history?kw=' + encodeURIComponent(kw), {method: 'DELETE'});
      historyData.recent = historyData.recent.filter(x => x.kw !== kw);
      historyData.popular = historyData.popular.filter(x => x.kw !== kw);
      if (!last && !activeSearch) renderHome();
      renderKwDropdown();
      toast('已删除历史记录');
    } catch (e) {
      toast('删除失败');
    }
  }
  async function clearAllHistory() {
    try {
      await fetch('/api/history', {method: 'DELETE'});
      historyData = {recent: [], popular: []};
      if (!last && !activeSearch) renderHome();
      hideKwDropdown();
      toast('已清空搜索历史');
    } catch (e) {
      toast('清空失败');
    }
  }

  function matchHistory(prefix) {
    const q = (prefix || '').trim().toLowerCase();
    const seen = new Set();
    const all = [];
    for (const r of historyData.recent) {
      if (!seen.has(r.kw)) { seen.add(r.kw); all.push({kw: r.kw, meta: r.hits + ' 条'}); }
    }
    for (const p of historyData.popular) {
      if (!seen.has(p.kw)) { seen.add(p.kw); all.push({kw: p.kw, meta: p.count + ' 次'}); }
    }
    if (!q) return all.slice(0, 8);
    const starts = [], includes = [];
    for (const item of all) {
      const low = item.kw.toLowerCase();
      if (low === q) continue;
      if (low.startsWith(q)) starts.push(item);
      else if (low.includes(q)) includes.push(item);
    }
    return [...starts, ...includes].slice(0, 8);
  }
  function renderKwDropdown() {
    dropdownItems = matchHistory(kwInput.value);
    dropdownIdx = -1;
    if (!dropdownItems.length || document.activeElement !== kwInput) {
      hideKwDropdown();
      return;
    }
    kwDropdownEl.innerHTML = dropdownItems.map((item, i) => (
      '<button type="button" class="kw-opt" role="option" data-kw-pick="' + esc(item.kw) + '" data-idx="' + i + '">' +
        '<span>' + esc(item.kw) + '</span><span class="meta">' + esc(item.meta) + '</span>' +
      '</button>'
    )).join('');
    kwDropdownEl.hidden = false;
    kwInput.setAttribute('aria-expanded', 'true');
  }
  function hideKwDropdown() {
    kwDropdownEl.hidden = true;
    kwInput.setAttribute('aria-expanded', 'false');
    dropdownIdx = -1;
  }
  kwInput.addEventListener('focus', renderKwDropdown);
  kwInput.addEventListener('input', renderKwDropdown);
  kwInput.addEventListener('keydown', e => {
    if (kwDropdownEl.hidden || !dropdownItems.length) return;
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      dropdownIdx = (dropdownIdx + 1) % dropdownItems.length;
      syncDropdownActive();
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      dropdownIdx = (dropdownIdx - 1 + dropdownItems.length) % dropdownItems.length;
      syncDropdownActive();
    } else if (e.key === 'Enter' && dropdownIdx >= 0) {
      e.preventDefault();
      kwInput.value = dropdownItems[dropdownIdx].kw;
      hideKwDropdown();
      doSearch();
    }
  });
  function syncDropdownActive() {
    kwDropdownEl.querySelectorAll('.kw-opt').forEach((el, i) => el.classList.toggle('active', i === dropdownIdx));
  }
  kwDropdownEl.addEventListener('mousedown', e => {
    const btn = e.target.closest('[data-kw-pick]');
    if (!btn) return;
    e.preventDefault();
    kwInput.value = btn.dataset.kwPick;
    hideKwDropdown();
    doSearch();
  });

  function renderHome() {
    toolbarEl.hidden = true;
    batchBarEl.hidden = true;
    sourcesEl.innerHTML = '';
    sourceDetailEl.hidden = true;
    summaryEl.innerHTML = '';
    cards.clear();
    const recent = historyData.recent || [], popular = historyData.popular || [];
    if (!recent.length && !popular.length) {
      resultsEl.innerHTML = '<div class="empty">输入关键词开始检索全网公开网盘链接。<br>' +
        '支持 <code>-排除词</code>、<code>pan:baidu</code>、<code>fmt:4k</code>、<code>after:2025</code> 等内联语法。</div>';
      return;
    }
    let html = '<div class="home-panel">';
    if (recent.length) {
      html += '<div class="home-section"><div class="home-head"><strong>最近搜索</strong>' +
        '<button type="button" class="mini" data-clear-history="1">清空历史</button></div>' +
        '<div class="hist-list">' + recent.map(r => (
          '<span class="hist-chip">' +
            '<button type="button" class="hist-kw" data-hist-kw="' + esc(r.kw) + '" title="上次 ' + r.hits + ' 条（存活 ' + r.alive + '）">' +
              esc(r.kw) + '</button>' +
            '<button type="button" class="hist-del" data-hist-del="' + esc(r.kw) + '" aria-label="删除历史 ' + esc(r.kw) + '">×</button>' +
          '</span>'
        )).join('') + '</div></div>';
    }
    if (popular.length) {
      html += '<div class="home-section"><div class="home-head"><strong>常搜词（近 30 天）</strong></div>' +
        '<div class="hist-list">' + popular.map(p => (
          '<span class="hist-chip">' +
            '<button type="button" class="hist-kw" data-hist-kw="' + esc(p.kw) + '">' +
              esc(p.kw) + '<span class="cnt">×' + p.count + '</span></button>' +
          '</span>'
        )).join('') + '</div></div>';
    }
    html += '</div>';
    resultsEl.innerHTML = html;
  }

  // ---- 内联语法提示按钮 ----
  document.querySelector('.op-hint').addEventListener('click', e => {
    const btn = e.target.closest('[data-op]');
    if (!btn) return;
    const op = btn.dataset.op;
    const cur = kwInput.value.trim();
    kwInput.value = cur ? (cur + ' ' + op) : op;
    kwInput.focus();
  });

  // ---- 网盘类型筛选芯片（含 >300 排名自动补拉）----
  $('#typeFilters').innerHTML = TYPES.map(([v, label]) => (
    '<button type="button" class="chip' + (v ? '' : ' on') + '" data-type="' + v + '" aria-pressed="' + !v + '">' +
      label + '<span class="n"></span></button>'
  )).join('');

  $('#typeFilters').addEventListener('click', e => {
    const chip = e.target.closest('.chip');
    if (!chip) return;
    activeType = chip.dataset.type;
    shown = PAGE;
    syncChips();
    syncUrl(false);
    if (!last) return;
    if (activeType && !lastPending) {
      const localCount = (last.results || []).filter(r => r.pan_type === activeType).length;
      const serverCount = (last.type_counts && last.type_counts[activeType]) || 0;
      if (serverCount > localCount && !fetchedTypes.has(activeType)) {
        fetchTypeSlice(activeType);
        return;
      }
    }
    renderResults();
    verifyShown();
  });

  function syncChips() {
    const counts = (last && last.type_counts) || {};
    const total = last ? last.total : 0;
    document.querySelectorAll('#typeFilters .chip').forEach(c => {
      const v = c.dataset.type, on = v === activeType;
      c.classList.toggle('on', on);
      c.setAttribute('aria-pressed', String(on));
      const n = v ? (counts[v] || 0) : total;
      c.querySelector('.n').textContent = last ? n : '';
      c.classList.toggle('zero', !!last && !n && !on);
    });
  }

  async function fetchTypeSlice(typeVal) {
    if (!last) return;
    if (activeTypeFetch) activeTypeFetch.abort();
    const controller = new AbortController();
    activeTypeFetch = controller;
    const gen = generation;
    typeLoading = typeVal;
    resultsEl.setAttribute('aria-busy', 'true');
    resultsEl.innerHTML = '<div class="empty"><span class="spinner"></span>正在加载更多「' +
      esc(TYPE_LABELS[typeVal] || typeVal) + '」结果…</div>';
    const params = new URLSearchParams({
      kw: last.keyword,
      types: typeVal,
      limit: FETCH_LIMIT,
      alive_only: $('#aliveOnly').checked,
      verify: $('#doVerify').checked,
      strict: $('#strict').checked,
      sfw: $('#sfw').checked
    });
    const src = currentSourcesParam();
    if (src) params.set('sources', src);
    try {
      const resp = await fetch('/api/search?' + params, {signal: controller.signal});
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const data = await resp.json();
      if (gen !== generation) return;
      fetchedTypes.add(typeVal);
      let addedAlive = 0;
      for (const r of (data.results || [])) {
        if (!lastByUrl.has(r.url)) {
          last.results.push(r);
          lastByUrl.set(r.url, r);
          if (r.alive) addedAlive++;
        }
      }
      if (data.type_counts && typeof data.type_counts[typeVal] === 'number') {
        last.type_counts[typeVal] = data.type_counts[typeVal];
      }
      if (addedAlive) last.alive_count = (last.alive_count || 0) + addedAlive;
      typeLoading = '';
      resultsEl.setAttribute('aria-busy', 'false');
      syncChips();
      renderToolbarMeta();
      renderSummary();
      renderResults();
      renderBatchBar();
      verifyShown();
    } catch (err) {
      if (err.name === 'AbortError' || gen !== generation) return;
      typeLoading = '';
      resultsEl.setAttribute('aria-busy', 'false');
      toast('补拉「' + (TYPE_LABELS[typeVal] || typeVal) + '」失败：' + err.message);
      renderResults();
    } finally {
      if (activeTypeFetch === controller) activeTypeFetch = null;
    }
  }

  // ---- 开关互斥联动 ----
  function coordinateToggles(changedId) {
    if (changedId === 'strict' && $('#strict').checked) {
      let adjusted = false;
      if (!$('#aliveOnly').checked) { $('#aliveOnly').checked = true; adjusted = true; }
      if (!$('#doVerify').checked) { $('#doVerify').checked = true; adjusted = true; }
      if (adjusted) toast('严格剔除已自动开启「只看存活」与「校验链接」');
    } else if ((changedId === 'aliveOnly' || changedId === 'doVerify') && !$( '#' + changedId ).checked) {
      if ($('#strict').checked) {
        $('#strict').checked = false;
        toast('已同时关闭「严格剔除」');
      }
    }
  }
  ['aliveOnly', 'strict', 'doVerify', 'sfw', 'tgOnly'].forEach(id => {
    $('#' + id).addEventListener('change', () => {
      coordinateToggles(id);
      if (kwInput.value.trim()) doSearch();
      else syncUrl(false);
    });
  });

  // ---- 表单提交与停止流 ----
  function setGoRunning(running) {
    const btn = $('#go');
    btn.textContent = running ? '停止' : '搜索';
    btn.classList.toggle('stopping', running);
  }
  function stopActiveStream() {
    if (!activeSearch) return;
    stoppedByUser = true;
    activeSearch.abort();
    activeSearch = null;
    setGoRunning(false);
    resultsEl.setAttribute('aria-busy', 'false');
    if (last) {
      lastPending = false;
      render();
      verifyShown();
    } else {
      resultsEl.innerHTML = '<div class="empty">已手动停止搜索。<div class="empty-actions">' +
        '<button type="button" class="mini primary" data-action="retry">重新搜索</button></div></div>';
    }
  }

  $('#form').addEventListener('submit', e => {
    e.preventDefault();
    hideKwDropdown();
    if (activeSearch) { stopActiveStream(); return; }
    doSearch();
  });

  // ---- URL 同步与浏览器后退完全重置 ----
  function syncUrl(push) {
    const p = new URLSearchParams();
    const kw = kwInput.value.trim();
    if (kw) p.set('q', kw);
    if (activeType) p.set('type', activeType);
    if ($('#strict').checked) p.set('strict', '1');
    if (!$('#aliveOnly').checked) p.set('all', '1');
    if (!$('#sfw').checked) p.set('sfw', '0');
    if (!$('#doVerify').checked) p.set('verify', '0');
    const src = currentSourcesParam();
    if (src) p.set('sources', src);
    const url = location.pathname + (p.toString() ? '?' + p : '');
    if (url === location.pathname + location.search) return;
    history[push ? 'pushState' : 'replaceState'](null, '', url);
  }

  function readUrl() {
    const p = new URLSearchParams(location.search);
    kwInput.value = p.get('q') || '';
    activeType = p.get('type') || '';
    $('#strict').checked = p.get('strict') === '1';
    $('#aliveOnly').checked = p.get('all') !== '1';
    $('#sfw').checked = p.get('sfw') !== '0';
    $('#doVerify').checked = p.get('verify') !== '0';
    $('#tgOnly').checked = (p.get('sources') || '') === 'telegram';
    if ($('#strict').checked) {
      $('#aliveOnly').checked = true;
      $('#doVerify').checked = true;
    }
    syncChips();
    return !!kwInput.value.trim();
  }

  function resetHome(pushUrl = false) {
    if (activeSearch) { activeSearch.abort(); activeSearch = null; }
    if (activeVerify) { activeVerify.abort(); activeVerify = null; }
    if (activeTypeFetch) { activeTypeFetch.abort(); activeTypeFetch = null; }
    generation++;
    stoppedByUser = false;
    typeLoading = '';
    last = null;
    lastPending = false;
    shown = PAGE;
    sortBy = 'relevance';
    quickAlive = false;
    quickHasPwd = false;
    activeSourceFilter = '';
    localFilter = '';
    $('#sortBy').value = 'relevance';
    $('#localFilter').value = '';
    $('#quickAlive').classList.remove('on');
    $('#quickAlive').setAttribute('aria-pressed', 'false');
    $('#quickHasPwd').classList.remove('on');
    $('#quickHasPwd').setAttribute('aria-pressed', 'false');
    clearTimeout(localFilterTimer);
    localFilterTimer = null;
    cards.clear();
    lastByUrl.clear();
    checking.clear();
    requested.clear();
    selected.clear();
    expanded.clear();
    fetchedTypes.clear();
    setGoRunning(false);
    resultsEl.setAttribute('aria-busy', 'false');
    document.title = DEFAULT_TITLE;
    syncChips();
    renderBatchBar();
    renderHome();
    if (pushUrl) {
      kwInput.value = '';
      activeType = '';
      syncChips();
      syncUrl(true);
    }
  }

  $('#homeLink').addEventListener('click', e => {
    e.preventDefault();
    resetHome(true);
    kwInput.focus();
  });

  window.addEventListener('popstate', () => {
    if (readUrl()) {
      doSearch(false);
    } else {
      resetHome(false);
    }
  });

  // ---- 快捷键与全局点击关闭浮层 ----
  function closeDropdowns() {
    $('#statusPopover').hidden = true;
    $('#statusPill').setAttribute('aria-expanded', 'false');
    $('#exportMenu').hidden = true;
    $('#exportMenuBtn').setAttribute('aria-expanded', 'false');
    $('#batchExportMenu').hidden = true;
    $('#batchExportBtn').setAttribute('aria-expanded', 'false');
  }
  document.addEventListener('click', e => {
    if (!e.target.closest('.popover-wrap') && !e.target.closest('.dropdown-wrap')) {
      closeDropdowns();
    }
    if (!e.target.closest('.searchbox')) hideKwDropdown();
  });
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') {
      if (!$('#favDrawer').hidden) { closeFavDrawer(); return; }
      if (!$('#statusPopover').hidden || !$('#exportMenu').hidden || !$('#batchExportMenu').hidden) {
        closeDropdowns();
        return;
      }
      if (!kwDropdownEl.hidden) { hideKwDropdown(); return; }
      if (activeSearch) { stopActiveStream(); return; }
      if (document.activeElement && typeof document.activeElement.blur === 'function') {
        document.activeElement.blur();
      }
      return;
    }
    if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const ae = document.activeElement;
      const tag = ae && ae.tagName;
      const editable = ae && (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || ae.isContentEditable);
      if (!editable) {
        e.preventDefault();
        kwInput.focus();
      }
    }
  });

  // ---- 二次筛选 / 多维排序 / 关键词高亮 ----
  function extractHighlightTerms(keyword, extra) {
    const tokens = [];
    const pushClean = raw => {
      const cleaned = raw.replace(/^["'“”‘’]+|["'“”‘’]+$/g, '').trim();
      if (cleaned.length >= 1) tokens.push(cleaned);
    };
    const rawKw = String(keyword || '');
    const re = /-"[^"]*"|"[^"]*"|\S+/g;
    let m;
    while ((m = re.exec(rawKw)) !== null) {
      const tok = m[0];
      if (tok.startsWith('-')) continue;
      if (/^(?:pan|fmt|ext|after)[:：]/i.test(tok)) continue;
      if (tok.startsWith('"') && tok.endsWith('"')) {
        pushClean(tok.slice(1, -1));
      } else {
        tok.split(/[\s,，、/|·:：;；()（）\[\]【】《》<>]+/).forEach(pushClean);
      }
    }
    for (const tok of String(extra || '').trim().split(/\s+/)) {
      if (tok && !tok.startsWith('-')) pushClean(tok);
    }
    return [...new Set(tokens.filter(Boolean))].sort((a, b) => b.length - a.length).slice(0, 12);
  }

  function highlightText(text, keyword, extra) {
    const raw = String(text || '');
    if (!raw) return '';
    const key = String(keyword || '') + '\u0002' + String(extra || '');
    if (key !== cachedHlKey) {
      cachedHlKey = key;
      const terms = extractHighlightTerms(keyword, extra);
      cachedHlRe = terms.length
        ? new RegExp('(' + terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|') + ')', 'gi')
        : null;
    }
    if (!cachedHlRe) return esc(raw);
    const parts = raw.split(cachedHlRe);
    let out = '';
    for (let i = 0; i < parts.length; i++) {
      if (!parts[i]) continue;
      out += (i % 2 === 1) ? ('<mark>' + esc(parts[i]) + '</mark>') : esc(parts[i]);
    }
    return out;
  }

  function matchesSourceFilter(r, srcName) {
    if (!srcName) return true;
    const kinds = r.kinds || [];
    const sources = r.sources || [];
    const expectedKinds = SOURCE_KINDS[srcName] || [srcName];
    if (kinds.some(k => expectedKinds.includes(k))) return true;
    return sources.some(s => {
      const low = String(s).toLowerCase();
      return low === srcName || low.startsWith(srcName + ':') ||
        expectedKinds.some(k => low === k || low.startsWith(k + ':'));
    });
  }

  function parseLocalFilter(text) {
    const includes = [], excludes = [];
    for (const tok of String(text || '').trim().split(/\s+/)) {
      if (!tok) continue;
      if (tok.startsWith('-') && tok.length > 1) excludes.push(tok.slice(1).toLowerCase());
      else includes.push(tok.toLowerCase());
    }
    return {includes, excludes};
  }

  function aliveSortRank(r) {
    if (r.status === 'alive' && (!r.pwd || r.pwd_verified)) return 5;
    if (r.status === 'alive') return 4;
    if (r.status === 'need_pwd') return 3;
    if (r.status === 'wrong_pwd') return 2;
    if (!DEAD.has(r.status)) return 1;
    return 0;
  }

  function visibleList() {
    if (!last) return [];
    const all = last.results || [];
    const hideDead = $('#aliveOnly').checked;
    const lf = parseLocalFilter(localFilter);
    const filtered = all.filter(r => {
      if (activeType && r.pan_type !== activeType) return false;
      if (hideDead && DEAD.has(r.status)) return false;
      if (quickAlive && !r.alive) return false;
      if (quickHasPwd && !r.pwd) return false;
      if (activeSourceFilter && !matchesSourceFilter(r, activeSourceFilter)) return false;
      if (lf.includes.length || lf.excludes.length) {
        let hay = hayCache.get(r);
        if (hay === undefined) {
          hay = [r.title, r.display_title, r.pan_label, r.size, r.url, ...(r.sources || [])]
            .filter(Boolean).join(' ').toLowerCase();
          hayCache.set(r, hay);
        }
        for (const inc of lf.includes) if (!hay.includes(inc)) return false;
        for (const exc of lf.excludes) if (hay.includes(exc)) return false;
      }
      return true;
    });
    if (sortBy === 'relevance') return filtered;
    const copy = filtered.slice();
    if (sortBy === 'newest') {
      copy.sort((a, b) => (b.shared_at || '').localeCompare(a.shared_at || '') || (b.score || 0) - (a.score || 0));
    } else if (sortBy === 'hits') {
      copy.sort((a, b) => (b.hit_count || 1) - (a.hit_count || 1) ||
        (b.sources || []).length - (a.sources || []).length || (b.score || 0) - (a.score || 0));
    } else if (sortBy === 'alive') {
      copy.sort((a, b) => aliveSortRank(b) - aliveSortRank(a) || (b.score || 0) - (a.score || 0));
    }
    return copy;
  }

  // ---- 工具栏事件 ----
  $('#sortBy').addEventListener('change', e => {
    sortBy = e.target.value;
    renderResults();
  });
  $('#quickAlive').addEventListener('click', () => {
    quickAlive = !quickAlive;
    $('#quickAlive').classList.toggle('on', quickAlive);
    $('#quickAlive').setAttribute('aria-pressed', String(quickAlive));
    shown = PAGE;
    renderResults();
  });
  $('#quickHasPwd').addEventListener('click', () => {
    quickHasPwd = !quickHasPwd;
    $('#quickHasPwd').classList.toggle('on', quickHasPwd);
    $('#quickHasPwd').setAttribute('aria-pressed', String(quickHasPwd));
    shown = PAGE;
    renderResults();
  });
  $('#localFilter').addEventListener('input', e => {
    localFilter = e.target.value;
    shown = PAGE;
    clearTimeout(localFilterTimer);
    localFilterTimer = setTimeout(renderResults, 50);
  });
  $('#activeSrcWrap').addEventListener('click', e => {
    if (e.target.closest('[data-clear-src]')) {
      activeSourceFilter = '';
      renderSources();
      renderToolbarMeta();
      renderResults();
    }
  });
  $('#selectAllBtn').addEventListener('click', () => {
    const list = visibleList().slice(0, shown);
    const allSelected = list.length > 0 && list.every(r => selected.has(r.url));
    if (allSelected) list.forEach(r => selected.delete(r.url));
    else list.forEach(r => selected.add(r.url));
    renderResults();
    renderBatchBar();
  });
  $('#selectAliveBtn').addEventListener('click', () => {
    const list = visibleList().filter(r => r.alive);
    if (!list.length) { toast('当前可见列表中没有已确认有效的链接'); return; }
    list.forEach(r => selected.add(r.url));
    renderResults();
    renderBatchBar();
    toast('已选中 ' + list.length + ' 条有效结果');
  });

  function toggleMenu(btnId, menuId) {
    const menu = $(menuId);
    const willOpen = menu.hidden;
    closeDropdowns();
    menu.hidden = !willOpen;
    $(btnId).setAttribute('aria-expanded', String(willOpen));
  }
  $('#exportMenuBtn').addEventListener('click', e => {
    e.stopPropagation();
    toggleMenu('#exportMenuBtn', '#exportMenu');
  });
  $('#batchExportBtn').addEventListener('click', e => {
    e.stopPropagation();
    toggleMenu('#batchExportBtn', '#batchExportMenu');
  });
  $('#exportMenu').addEventListener('click', e => {
    const btn = e.target.closest('[data-export]');
    if (!btn) return;
    closeDropdowns();
    exportItems(visibleList(), btn.dataset.export, 'pansearch-' + slugName(last && last.keyword));
  });
  $('#batchExportMenu').addEventListener('click', e => {
    const btn = e.target.closest('[data-batch-export]');
    if (!btn) return;
    closeDropdowns();
    exportItems(selectedItems(), btn.dataset.batchExport, 'pansearch-selected-' + slugName(last && last.keyword));
  });

  // ---- 批量栏与导出引擎（CSV BOM + RFC-4180 + 防公式注入 / JSON / Markdown）----
  function selectedItems() {
    if (!last) return [];
    const out = [];
    selected.forEach(u => {
      const item = lastByUrl.get(u);
      if (item) out.push(item);
    });
    return out;
  }

  function renderBatchBar() {
    if (!last) { batchBarEl.hidden = true; return; }
    const hideDead = $('#aliveOnly').checked;
    for (const u of [...selected]) {
      const r = lastByUrl.get(u);
      if (!r || (hideDead && DEAD.has(r.status))) selected.delete(u);
    }
    const n = selected.size;
    $('#batchCount').textContent = String(n);
    $('#batchCopyAll').textContent = '复制选中 (' + n + ')';
    batchBarEl.hidden = n === 0;
  }

  $('#batchCopyAll').addEventListener('click', async () => {
    const items = selectedItems();
    if (!items.length) return;
    const text = items.map(r => (r.title || r.display_title || '未命名') + '\n' + (r.copy_text || r.url)).join('\n\n');
    toast((await copyText(text)) ? ('已复制 ' + items.length + ' 条资源') : '复制失败，请手动选择');
  });
  $('#batchCopyLinks').addEventListener('click', async () => {
    const items = selectedItems();
    if (!items.length) return;
    const text = items.map(r => r.copy_text || r.url).join('\n');
    toast((await copyText(text)) ? ('已复制 ' + items.length + ' 条链接') : '复制失败，请手动选择');
  });
  $('#batchClear').addEventListener('click', () => {
    selected.clear();
    renderBatchBar();
    renderResults();
  });

  function slugName(kw) {
    return String(kw || 'results').trim().replace(/[\\/:*?"<>|\s]+/g, '_').slice(0, 40) || 'results';
  }
  function csvCell(val) {
    let s = String(val == null ? '' : val);
    // 防 CSV 公式注入（Excel/Sheets）：= + - @ 或前导制表符/回车统一加单引号前缀
    if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
    if (/[",\r\n]/.test(s)) return '"' + s.replace(/"/g, '""') + '"';
    return s;
  }
  function buildCsv(items) {
    const header = ['标题', '网盘', '状态', '链接', '提取码', '复制文本', '大小', '分享时间', '来源', '命中次数', '来源页面'];
    const lines = [header.map(csvCell).join(',')];
    for (const r of items) {
      lines.push([
        r.title || r.display_title || '',
        r.pan_label || r.pan_type || '',
        r.status_label || r.status || '',
        r.url || '',
        r.pwd || '',
        r.copy_text || r.url || '',
        r.size || '',
        r.shared_at || '',
        (r.sources || []).join('; '),
        r.hit_count || 1,
        (r.origins || [])[0] || ''
      ].map(csvCell).join(','));
    }
    return '\uFEFF' + lines.join('\r\n');
  }
  function mdCell(val) {
    return String(val == null ? '' : val).replace(/\|/g, '\\|').replace(/\r?\n/g, ' ');
  }
  function buildMarkdown(items, heading) {
    const lines = [
      '# pansearch 导出：' + (heading || '搜索结果'),
      '',
      '> 共 ' + items.length + ' 条 ｜ 导出时间 ' + new Date().toLocaleString(),
      '',
      '| # | 标题 | 网盘 | 状态 | 链接 | 提取码 | 大小 | 时间 |',
      '|---:|---|---|---|---|---|---|---|'
    ];
    items.forEach((r, idx) => {
      const title = mdCell(r.display_title || r.title || '（无标题）');
      const link = r.url ? ('[打开](' + r.url.replace(/\)/g, '%29') + ')') : '';
      lines.push('| ' + (idx + 1) + ' | ' + title + ' | ' + mdCell(r.pan_label || r.pan_type || '') +
        ' | ' + mdCell(r.status_label || r.status || '') + ' | ' + link + ' | ' +
        mdCell(r.pwd || '') + ' | ' + mdCell(r.size || '') + ' | ' + mdCell(r.shared_at || '') + ' |');
    });
    return lines.join('\n') + '\n';
  }
  function buildJson(items, meta) {
    return JSON.stringify({
      exported_at: new Date().toISOString(),
      count: items.length,
      ...(meta || {}),
      results: items
    }, null, 2);
  }
  function downloadBlob(filename, content, mime) {
    const blob = new Blob([content], {type: mime});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    toast('已导出 ' + filename);
  }
  function exportItems(items, fmt, baseName) {
    if (!items.length) { toast('当前没有可导出的结果'); return; }
    if (fmt === 'csv') downloadBlob(baseName + '.csv', buildCsv(items), 'text/csv;charset=utf-8');
    else if (fmt === 'md') downloadBlob(baseName + '.md', buildMarkdown(items, last && last.keyword), 'text/markdown;charset=utf-8');
    else downloadBlob(baseName + '.json', buildJson(items, {keyword: last && last.keyword}), 'application/json;charset=utf-8');
  }

  // ---- 按需验活与单卡重验 ----
  function applyVerifyUpdate(r, v) {
    const wasAlive = !!r.alive;
    const wasDead = DEAD.has(r.status);
    r.status = v.status;
    r.status_label = v.status_label;
    r.alive = !!v.alive;
    if ('pwd_verified' in v) r.pwd_verified = v.pwd_verified;
    if ('errno' in v) r.errno = v.errno;
    if ('note' in v) r.note = v.note;
    if ('method' in v) r.method = v.method;
    if (v.title && !r.title) {
      r.title = v.title;
      r.display_title = v.display_title || v.title;
      hayCache.delete(r);
    } else if (v.display_title && !r.display_title) {
      r.display_title = v.display_title;
      hayCache.delete(r);
    }
    if (v.size && !r.size) {
      r.size = v.size;
      hayCache.delete(r);
    }

    const nowAlive = !!r.alive;
    const nowDead = DEAD.has(r.status);
    if (nowAlive && !wasAlive) last.alive_count = (last.alive_count || 0) + 1;
    else if (!nowAlive && wasAlive) last.alive_count = Math.max(0, (last.alive_count || 0) - 1);

    // 同步已收藏项状态
    const fav = favorites.find(f => f.url === r.url);
    if (fav) {
      fav.status = r.status;
      fav.status_label = r.status_label;
      fav.alive = r.alive;
      if (!fav.title && r.title) fav.title = r.title;
      if (!fav.size && r.size) fav.size = r.size;
      saveFavorites();
      if (!$('#favDrawer').hidden) renderFavoritesDrawer();
    }

    if ($('#aliveOnly').checked && nowDead && !wasDead) {
      if (last.type_counts && typeof last.type_counts[r.pan_type] === 'number') {
        last.type_counts[r.pan_type] = Math.max(0, last.type_counts[r.pan_type] - 1);
      }
      last.total = Math.max(0, (last.total || 0) - 1);
      last.pruned = (last.pruned || 0) + 1;
      selected.delete(r.url);
      return true;
    }
    return false;
  }

  async function verifyShown() {
    if (!last || lastPending || !$('#doVerify').checked) return;
    const gen = generation;
    const batch = visibleList().slice(0, shown)
      .filter(r => r.status === 'unchecked' && !requested.has(r.url)).slice(0, VERIFY_MAX);
    if (!batch.length) return;
    batch.forEach(r => { requested.add(r.url); checking.add(r.url); });
    renderResults();

    const controller = new AbortController();
    activeVerify = controller;
    let data = null, failed = false;
    try {
      const resp = await fetch('/api/verify', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        signal: controller.signal,
        body: JSON.stringify({items: batch.map(r => ({url: r.url, pwd: r.pwd}))})
      });
      if (resp.ok) data = await resp.json();
      else failed = true;
    } catch (e) {
      if (e.name === 'AbortError' || gen !== generation) return;
      failed = true;
    } finally {
      if (activeVerify === controller) activeVerify = null;
    }
    if (gen !== generation) return;
    batch.forEach(r => checking.delete(r.url));
    if (failed || !data) {
      // 失败的 URL 从 requested 移除，允许再次触发或手动重验
      batch.forEach(r => requested.delete(r.url));
      renderResults();
      toast('按需验活失败，可点击卡片详情中的「重验」重试');
      return;
    }

    const got = new Map(((data && data.results) || []).map(v => [v.url, v]));
    let vanished = false;
    batch.forEach(r => {
      const v = got.get(r.url);
      if (!v) { requested.delete(r.url); return; }
      if (applyVerifyUpdate(r, v)) vanished = true;
    });
    if (vanished) {
      syncChips();
      renderBatchBar();
    }
    renderSummary();
    renderResults();
    if (vanished || got.size > 0) verifyShown();
  }

  async function reverifyCard(url) {
    if (!last) return;
    const r = lastByUrl.get(url);
    if (!r || checking.has(url)) return;
    const gen = generation;
    checking.add(url);
    renderResults();
    try {
      const resp = await fetch('/api/verify', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({items: [{url: r.url, pwd: r.pwd}], no_cache: true})
      });
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const data = await resp.json();
      if (gen !== generation) return;
      const v = (data.results || [])[0];
      checking.delete(url);
      if (v) {
        const vanished = applyVerifyUpdate(r, v);
        if (vanished) { syncChips(); renderBatchBar(); }
        renderSummary();
        renderResults();
        toast('重验完成：' + r.status_label);
      }
    } catch (err) {
      if (gen !== generation) return;
      checking.delete(url);
      renderResults();
      toast('重验失败：' + err.message);
    }
  }

  // ---- 流式搜索主流程 ----
  async function doSearch(push = true) {
    const kw = kwInput.value.trim();
    if (!kw) return;
    if (activeSearch) activeSearch.abort();
    if (activeVerify) { activeVerify.abort(); activeVerify = null; }
    if (activeTypeFetch) { activeTypeFetch.abort(); activeTypeFetch = null; }
    const controller = new AbortController();
    activeSearch = controller;
    stoppedByUser = false;
    typeLoading = '';
    const gen = ++generation;
    syncUrl(push);
    document.title = kw + ' · pansearch';
    last = null; lastPending = true; shown = PAGE;
    activeSourceFilter = '';
    localFilter = '';
    $('#localFilter').value = '';
    clearTimeout(localFilterTimer);
    localFilterTimer = null;
    cards.clear(); lastByUrl.clear(); checking.clear(); requested.clear();
    selected.clear(); expanded.clear(); fetchedTypes.clear();
    syncChips();
    renderBatchBar();
    toolbarEl.hidden = true;
    sourceDetailEl.hidden = true;
    setGoRunning(true);
    resultsEl.setAttribute('aria-busy', 'true');
    resultsEl.innerHTML = '<div class="empty"><span class="spinner"></span>正在检索，有结果后立即显示…</div>';
    summaryEl.innerHTML = ''; sourcesEl.innerHTML = '';

    const params = new URLSearchParams({
      kw,
      limit: FETCH_LIMIT,
      alive_only: $('#aliveOnly').checked,
      verify: $('#doVerify').checked,
      strict: $('#strict').checked,
      sfw: $('#sfw').checked
    });
    const srcParam = currentSourcesParam();
    if (srcParam) params.set('sources', srcParam);

    const t0 = Date.now();
    let complete = false;
    try {
      const resp = await fetch('/api/search/stream?' + params, {signal: controller.signal});
      if (!resp.ok) throw new Error('HTTP ' + resp.status);
      const reader = resp.body.getReader(), decoder = new TextDecoder();
      let buffer = '';
      const receive = line => {
        if (!line.trim() || gen !== generation) return;
        const event = JSON.parse(line);
        if (event.event === 'error') throw new Error(event.data.message);
        if (event.event !== 'progress' && event.event !== 'complete') return;
        complete = event.event === 'complete';
        last = event.data;
        rebuildLastIndex();
        lastPending = !complete;
        lastSecs = ((Date.now() - t0) / 1000).toFixed(1);
        render();
        if (complete) {
          setGoRunning(false);
          resultsEl.setAttribute('aria-busy', 'false');
          loadHistory();
          if (activeType) {
            const localCount = (last.results || []).filter(r => r.pan_type === activeType).length;
            const serverCount = (last.type_counts && last.type_counts[activeType]) || 0;
            if (serverCount > localCount && !fetchedTypes.has(activeType)) {
              fetchTypeSlice(activeType);
              return;
            }
          }
          verifyShown();
        }
      };
      while (true) {
        const {value, done} = await reader.read();
        if (gen !== generation) return;
        buffer += decoder.decode(value, {stream: !done});
        const lines = buffer.split('\n');
        buffer = lines.pop();
        for (const line of lines) receive(line);
        if (done) { if (buffer.trim()) receive(buffer); break; }
      }
      if (!complete) throw new Error('连接中断，搜索尚未完成');
    } catch (err) {
      if (err.name === 'AbortError' || stoppedByUser || gen !== generation) return;
      setGoRunning(false);
      resultsEl.setAttribute('aria-busy', 'false');
      if (last) {
        lastPending = false;
        render();
        summaryEl.insertAdjacentHTML('beforeend',
          '<div class="warn">已保留部分结果：' + esc(err.message) +
          ' <button type="button" class="mini" data-action="retry">重试</button></div>');
      } else {
        resultsEl.innerHTML = '<div class="empty">搜索失败：' + esc(err.message) +
          '<div class="empty-actions"><button type="button" class="mini primary" data-action="retry">重试</button></div></div>';
      }
    } finally {
      if (gen === generation) {
        activeSearch = null;
        if (!typeLoading) resultsEl.setAttribute('aria-busy', 'false');
        setGoRunning(false);
      }
    }
  }

  // ---- 渲染 ----
  function render() {
    renderSources();
    renderSummary();
    syncChips();
    renderToolbarMeta();
    renderResults();
    renderBatchBar();
  }

  function renderToolbarMeta() {
    toolbarEl.hidden = !last || !(last.results || []).length;
    $('#activeSrcWrap').innerHTML = activeSourceFilter
      ? ('<button type="button" class="chip small on" data-clear-src="1">来源：' +
          esc(SOURCE_LABELS[activeSourceFilter] || activeSourceFilter) + ' ×</button>')
      : '';
  }

  function renderSources() {
    const rep = (last && last.source_report) || {};
    const names = [...new Set([...((last && last.used_sources) || []), ...Object.keys(rep)])];
    sourcesEl.innerHTML = names.map(n => {
      const r = rep[n];
      const cls = r ? r.status : (lastPending ? 'run' : 'empty');
      const tip = r ? (STATUS_TEXT[r.status] || r.status) + (r.error ? '：' + r.error : '') : '检索中';
      const isAct = activeSourceFilter === n;
      return '<button type="button" class="src' + (isAct ? ' active' : '') + '" data-source="' + esc(n) +
        '" aria-pressed="' + isAct + '" title="' + esc(tip) + '">' +
        '<span class="dot s-' + esc(cls) + '"></span>' +
        esc(SOURCE_LABELS[n] || n) + (r ? (' ' + r.hits + ' · ' + r.seconds + 's') : '') + '</button>';
    }).join('');
  }

  sourcesEl.addEventListener('click', e => {
    const btn = e.target.closest('[data-source]');
    if (!btn || !last) return;
    const name = btn.dataset.source;
    const rep = (last.source_report || {})[name];
    if (rep && rep.error) {
      sourceDetailEl.innerHTML = '<span><b>' + esc(SOURCE_LABELS[name] || name) + '</b>（' +
        esc(STATUS_TEXT[rep.status] || rep.status) + '）：<span class="warn">' + esc(rep.error) + '</span></span>' +
        '<button type="button" class="mini" id="closeSrcDetail">关闭</button>';
      sourceDetailEl.hidden = false;
    } else {
      sourceDetailEl.hidden = true;
    }
    if (!rep || rep.hits > 0 || activeSourceFilter === name) {
      activeSourceFilter = activeSourceFilter === name ? '' : name;
      shown = PAGE;
      renderSources();
      renderToolbarMeta();
      renderResults();
    }
  });
  sourceDetailEl.addEventListener('click', e => {
    if (e.target.closest('#closeSrcDetail')) sourceDetailEl.hidden = true;
  });

  function renderSummary() {
    const d = last, vs = d.verify_stats || {};
    const head = [];
    if (lastPending) head.push('<span class="spinner"></span>已找到部分结果，正在继续检索与校验');
    head.push('去重后 <b>' + d.dedup_count + '</b> 条（原始 ' + d.raw_hits + '）');
    head.push('存活 <b>' + d.alive_count + '</b>');
    head.push('耗时 <b>' + lastSecs + 's</b>');
    if (d.from_cache) head.push('来自查询缓存');
    let html = '<div>' + head.join(' ｜ ') + '</div>';

    if (stoppedByUser) {
      html += '<div class="warn">已手动停止，保留已获取结果 <button type="button" class="mini" data-action="retry">重新搜索</button></div>';
    }
    if ((d.degraded || []).length) {
      html += '<div class="warn">⚠ ' + d.degraded.map(n => esc(SOURCE_LABELS[n] || n)).join('、') +
        ' 失败/超时，本次结果可能不全（点击上方数据源胶囊查看详情）</div>';
    }
    if (vs.unsupported && !d.strict) {
      html += '<div class="warn">⚠ ' + vs.unsupported + ' 条结果来自不支持验活的网盘（迅雷/PikPak/城通/光鸭/OneDrive/电驴等），' +
        '未经验证 —— 勾选「严格剔除」可一并去掉</div>';
    }

    const more = [];
    if (d.pruned) more.push('剔除失效 <b>' + d.pruned + '</b>');
    if (d.dead_skipped) more.push('跳过已知死链 <b>' + d.dead_skipped + '</b>');
    if (d.irrelevant_pruned) more.push('过滤无关 <b>' + d.irrelevant_pruned + '</b>');
    if (d.excluded_pruned) more.push('内联语法过滤 <b>' + d.excluded_pruned + '</b>');
    if (d.adult_pruned || d.nsfw_pruned) {
      more.push('过滤成人源 <b>' + ((d.adult_pruned || 0) + (d.nsfw_pruned || 0)) + '</b>');
    }
    if (d.verify_timeout_skipped) more.push('验活超时待校验 <b>' + d.verify_timeout_skipped + '</b>');
    if (d.verify_budget_skipped) more.push('超出验活预算 <b>' + d.verify_budget_skipped + '</b>');
    if (vs.checked !== undefined) {
      more.push('验活请求 <b>' + (vs.checked || 0) + '</b>（缓存命中 ' + (vs.cache_hit || 0) +
        (vs.early ? '，边抓边验 ' + vs.early : '') + '）');
    }
    const lines = [];
    if (more.length) lines.push(more.join(' ｜ '));
    const bs = vs.by_service || {};
    if (Object.keys(bs).length) {
      lines.push('按网盘验活：' + Object.entries(bs).map(([n, s]) =>
        esc(n) + ' ' + s.alive + '活/' + s.dead + '死' + (s.other ? '/' + s.other + '其他' : '')
      ).join(' ｜ '));
    }
    const qs = d.queries_used || [];
    if (qs.length > 1) lines.push('自动补搜：' + qs.slice(1).map(esc).join('、'));
    const timings = Object.entries(d.timings || {}).filter(([k]) => k !== 'elapsed');
    if (timings.length) {
      lines.push('阶段耗时：' + timings.map(([k, v]) => esc(k) + ' ' + Number(v).toFixed(2) + 's').join(' ｜ '));
    }
    Object.entries(d.errors || {}).forEach(([k, v]) =>
      lines.push('<span class="warn">⚠ ' + esc(SOURCE_LABELS[k] || k) + '：' + esc(String(v).slice(0, 160)) + '</span>'));
    if (lines.length) {
      const open = summaryEl.querySelector('details') && summaryEl.querySelector('details').open;
      html += '<details' + (open ? ' open' : '') + '><summary>详细统计</summary><div class="more">' +
        lines.join('<br>') + '</div></details>';
    }
    summaryEl.innerHTML = html;
  }

  function statusClass(s) {
    if (s === 'alive' || s === 'need_pwd') return 'ok';
    if (s === 'wrong_pwd' || s === 'unknown') return 'warn';
    if (s === 'dead' || s === 'not_found') return 'bad';
    return '';
  }

  function cardDetailHtml(r) {
    const origins = r.origins || [];
    const sources = r.sources || [];
    const metaParts = [];
    if (r.method) metaParts.push('验活方式: <b>' + esc(r.method) + '</b>');
    if (r.errno !== null && r.errno !== undefined) metaParts.push('errno: <b>' + esc(r.errno) + '</b>');
    if (r.pwd) metaParts.push('提取码校验: <b>' + (r.pwd_verified ? '已通过' : '未验证') + '</b>');
    if (r.score) metaParts.push('相关分: <b>' + Number(r.score).toFixed(2) + '</b>');
    if (r.work_group) metaParts.push('作品归组: <b>' + esc(r.work_group) + '</b>');
    return '<div class="card-detail">' +
      (r.title ? ('<div class="detail-row"><b>完整标题：</b>' + esc(r.title) + '</div>') : '') +
      (sources.length ? ('<div class="detail-row"><b>全部来源（' + sources.length + '）：</b>' + sources.map(esc).join('、') + '</div>') : '') +
      (origins.length ? ('<div class="detail-row"><b>全部来源页（' + origins.length + '）：</b><ul class="detail-origins">' +
        origins.map(o => '<li><a href="' + esc(o) + '" target="_blank" rel="noopener noreferrer">' + esc(o) + '</a></li>').join('') +
        '</ul></div>') : '') +
      '<div class="detail-foot">' +
        '<span>' + (metaParts.join(' ｜ ') || '暂无附加验活元信息') + '</span>' +
        '<button type="button" class="mini" data-reverify="' + esc(r.url) + '"' + (checking.has(r.url) ? ' disabled' : '') + '>' +
          (checking.has(r.url) ? '<span class="spinner"></span>重验中' : '重验') + '</button>' +
      '</div></div>';
  }

  function cardHtml(r) {
    const isSel = selected.has(r.url);
    const isExp = expanded.has(r.url);
    const isFav = isFavorite(r.url);
    const badges = [
      checking.has(r.url)
        ? '<span class="badge"><span class="spinner"></span>校验中</span>'
        : '<span class="badge ' + statusClass(r.status) + '">' + esc(r.status_label) + '</span>',
      '<span class="badge pan">' + esc(r.pan_label) + '</span>'
    ];
    if (r.hit_count > 1) badges.push('<span class="badge">命中 ' + r.hit_count + ' 次</span>');
    if (r.group_size > 1) badges.push('<span class="badge">同作品 ' + r.group_size + ' 条</span>');
    if (r.size) badges.push('<span class="badge">' + esc(r.size) + '</span>');
    if (r.shared_at) badges.push('<span class="badge">' + esc(r.shared_at) + '</span>');
    const srcs = r.sources || [];
    srcs.slice(0, 3).forEach(s => badges.push('<span class="badge">' + esc(s) + '</span>'));
    if (srcs.length > 3) badges.push('<span class="badge">+' + (srcs.length - 3) + ' 源</span>');
    const origin = (r.origins || [])[0];
    const titleHtml = (r.display_title || r.title)
      ? highlightText(r.display_title || r.title, last && last.keyword, localFilter)
      : '<span style="color:var(--dim)">（无标题）</span>';

    return '<div class="card-head">' +
        '<input type="checkbox" class="card-check" data-select="' + esc(r.url) + '"' + (isSel ? ' checked' : '') + ' aria-label="选中此资源">' +
        '<div class="title">' + titleHtml + '</div>' +
        '<button type="button" class="icon-btn' + (isFav ? ' fav-on' : '') + '" data-fav="' + esc(r.url) + '" aria-pressed="' + isFav + '" title="' + (isFav ? '取消收藏' : '收藏此资源') + '">' + (isFav ? '★' : '☆') + '</button>' +
      '</div>' +
      '<div class="badges">' + badges.join('') + '</div>' +
      '<div class="linkrow">' +
        '<a class="link" href="' + esc(r.url) + '" target="_blank" rel="noopener noreferrer">' + esc(r.url) + '</a>' +
        '<div class="link-actions">' +
          (r.pwd ? '<button type="button" class="pwd" data-copy-pwd="' + esc(r.pwd) + '" title="点击复制提取码">' + esc(r.pwd) + '</button>' : '') +
          '<button type="button" class="mini" data-copy="' + esc(r.copy_text) + '">复制' + (r.pwd ? '链接+提取码' : '链接') + '</button>' +
          '<a class="mini" href="' + esc(r.url) + '" target="_blank" rel="noopener noreferrer">打开</a>' +
          '<button type="button" class="mini" data-expand="' + esc(r.url) + '" aria-expanded="' + isExp + '">' + (isExp ? '收起' : '详情') + '</button>' +
        '</div>' +
      '</div>' +
      (r.note ? '<div class="note">' + esc(r.note) + '</div>' : '') +
      (origin && !isExp ? '<div class="note">来源页：<a href="' + esc(origin) + '" target="_blank" rel="noopener noreferrer">' +
        esc(origin.slice(0, 96)) + '</a></div>' : '') +
      (isExp ? cardDetailHtml(r) : '');
  }

  function renderEmptyState(all) {
    if (lastPending) {
      return '<div class="empty"><span class="spinner"></span>正在继续检索' +
        (last.strict ? '，严格模式等待链接校验完成' : '') + '…</div>';
    }
    const actions = [];
    let msg = '没有找到符合条件的结果。';
    if (localFilter || quickAlive || quickHasPwd || activeSourceFilter) {
      msg = '当前结果内筛选条件过严，没有匹配条目。';
      actions.push('<button type="button" class="mini primary" data-action="clear-local">清除结果内筛选</button>');
    }
    if (activeType && (all.length > 0 || (last.total || 0) > 0)) {
      msg = '当前网盘类型下没有匹配结果。';
      actions.push('<button type="button" class="mini primary" data-action="all-types">切到全部网盘</button>');
    }
    if (last.strict) {
      actions.push('<button type="button" class="mini" data-action="disable-strict">关闭严格剔除</button>');
    }
    const adultCount = (last.adult_pruned || 0) + (last.nsfw_pruned || 0);
    if (adultCount > 0 && $('#sfw').checked) {
      actions.push('<button type="button" class="mini" data-action="disable-sfw">关闭过滤成人源查看 ' + adultCount + ' 条</button>');
    }
    const deadCount = (last.pruned || 0) + (last.dead_skipped || 0);
    if (deadCount > 0 && $('#aliveOnly').checked) {
      actions.push('<button type="button" class="mini" data-action="show-dead">显示已失效的 ' + deadCount + ' 条</button>');
    }
    if ($('#tgOnly').checked) {
      actions.push('<button type="button" class="mini" data-action="all-sources">切到全网搜索</button>');
    }
    actions.push('<button type="button" class="mini" data-action="retry">重试</button>');
    return '<div class="empty">' + esc(msg) +
      '<div class="empty-actions">' + actions.join('') + '</div></div>';
  }

  function renderResults() {
    if (!last || typeLoading) return;
    const all = last.results || [];
    const list = visibleList();
    if (!list.length) {
      cards.clear();
      resultsEl.innerHTML = renderEmptyState(all);
      return;
    }
    const hlKey = (last.keyword || '') + '\u0002' + localFilter;
    const nodes = list.slice(0, shown).map(r => {
      const sig = [
        r.status, r.status_label, r.alive, r.pwd_verified, r.errno, r.method,
        checking.has(r.url), r.display_title, r.title, r.pwd, r.note, r.hit_count,
        (r.sources || []).length, r.size, r.shared_at, (r.origins || [])[0] || '',
        r.group_size || 1, selected.has(r.url), expanded.has(r.url), isFavorite(r.url), hlKey
      ].join('\u0001');
      let c = cards.get(r.url);
      if (!c) {
        c = {sig: null, el: document.createElement('div')};
        cards.set(r.url, c);
      }
      if (c.sig !== sig) {
        // 仅对确认失效（dead / not_found）降透明度；未校验/不支持验活的卡片不置灰
        c.el.className = 'card' + (DEAD.has(r.status) ? ' dead' : '') + (selected.has(r.url) ? ' selected' : '');
        c.el.innerHTML = cardHtml(r);
        c.sig = sig;
      }
      return c.el;
    });
    const rest = list.length - shown;
    if (rest > 0) {
      const b = document.createElement('button');
      b.type = 'button';
      b.className = 'morebtn';
      b.textContent = '显示更多（还有 ' + rest + ' 条' +
        (last.total > all.length && !activeType ? '，另有 ' + (last.total - all.length) + ' 条低分结果未载入' : '') + '）';
      nodes.push(b);
    }
    resultsEl.replaceChildren(...nodes);
  }

  // ---- 结果区与摘要区事件委托 ----
  function handleRecoveryAction(action) {
    if (action === 'retry') { doSearch(false); return; }
    if (action === 'clear-local') {
      localFilter = ''; $('#localFilter').value = '';
      quickAlive = false; $('#quickAlive').classList.remove('on'); $('#quickAlive').setAttribute('aria-pressed', 'false');
      quickHasPwd = false; $('#quickHasPwd').classList.remove('on'); $('#quickHasPwd').setAttribute('aria-pressed', 'false');
      activeSourceFilter = '';
      renderSources(); renderToolbarMeta(); renderResults();
      return;
    }
    if (action === 'all-types') {
      activeType = ''; shown = PAGE; syncChips(); syncUrl(false); renderResults(); verifyShown();
      return;
    }
    if (action === 'disable-strict') { $('#strict').checked = false; doSearch(); return; }
    if (action === 'disable-sfw') { $('#sfw').checked = false; doSearch(); return; }
    if (action === 'show-dead') {
      $('#aliveOnly').checked = false;
      coordinateToggles('aliveOnly');
      doSearch();
      return;
    }
    if (action === 'all-sources') { $('#tgOnly').checked = false; doSearch(); return; }
  }

  summaryEl.addEventListener('click', e => {
    const act = e.target.closest('[data-action]');
    if (act) handleRecoveryAction(act.dataset.action);
  });

  resultsEl.addEventListener('click', async e => {
    const histKw = e.target.closest('[data-hist-kw]');
    if (histKw) { kwInput.value = histKw.dataset.histKw; doSearch(); return; }
    const histDel = e.target.closest('[data-hist-del]');
    if (histDel) { deleteHistoryItem(histDel.dataset.histDel); return; }
    if (e.target.closest('[data-clear-history]')) { clearAllHistory(); return; }

    const act = e.target.closest('[data-action]');
    if (act) { handleRecoveryAction(act.dataset.action); return; }

    const pwdBtn = e.target.closest('[data-copy-pwd]');
    if (pwdBtn) {
      toast((await copyText(pwdBtn.dataset.copyPwd)) ? '已复制提取码' : '复制失败，请手动选择');
      return;
    }
    const copyBtn = e.target.closest('[data-copy]');
    if (copyBtn) {
      toast((await copyText(copyBtn.dataset.copy)) ? '已复制链接' : '复制失败，请手动选择');
      return;
    }
    const favBtn = e.target.closest('[data-fav]');
    if (favBtn && last) {
      const r = lastByUrl.get(favBtn.dataset.fav);
      if (r) toggleFavorite(r);
      return;
    }
    const expBtn = e.target.closest('[data-expand]');
    if (expBtn) {
      const u = expBtn.dataset.expand;
      if (expanded.has(u)) expanded.delete(u); else expanded.add(u);
      renderResults();
      return;
    }
    const revBtn = e.target.closest('[data-reverify]');
    if (revBtn) { reverifyCard(revBtn.dataset.reverify); return; }

    if (e.target.closest('.morebtn')) { shown += PAGE; renderResults(); verifyShown(); }
  });

  resultsEl.addEventListener('change', e => {
    const chk = e.target.closest('[data-select]');
    if (!chk) return;
    const u = chk.dataset.select;
    if (chk.checked) selected.add(u); else selected.delete(u);
    renderBatchBar();
    renderResults();
  });

  // ---- 启动初始化 ----
  loadFavorites();
  loadStatus(false);
  loadHistory();
  if (readUrl()) doSearch(false);
  else { renderHome(); kwInput.focus(); }
})();
