const nativeFetch = window.fetch.bind(window);
const OFFLINE_RETRY_SEC = Number((document.querySelector('meta[name="offline-retry"]') || {}).content) || 30;
let eventsOpen = false;

function csrfToken() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.content : '';
}

const REQUEST_TIMEOUT_MS = 8000;
const RANGE_REQUEST_TIMEOUT_MS = 20000;

function apiError(message, code, status = 0) {
  return Object.assign(new Error(message), { code, status });
}

async function apiFetch(url, opts = {}, consumeResponse) {
  const options = Object.assign({}, opts);
  const configuredTimeout = Number(options.timeoutMs);
  const timeoutMs = Number.isFinite(configuredTimeout) && configuredTimeout > 0
    ? configuredTimeout : REQUEST_TIMEOUT_MS;
  const timeoutToast = options.timeoutToast !== false;
  // These settings belong to this wrapper, not the browser's fetch API.
  delete options.timeoutMs;
  delete options.timeoutToast;
  const headers = Object.assign({}, options.headers || {});
  const method = String(options.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') {
    headers['X-CSRF-Token'] = csrfToken();
  }
  options.headers = headers;
  const controller = new AbortController();
  const externalSignal = options.signal;
  const abortFromCaller = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) controller.abort();
    else externalSignal.addEventListener('abort', abortFromCaller, { once: true });
  }
  options.signal = controller.signal;
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
  try {
    const res = await nativeFetch(url, options);
    if (res.status === 401) {
      window.location.href = '/login';
      throw apiError('登录状态已失效', 'HTTP_ERROR', res.status);
    }
    if (res.status === 429) {
      showToast('操作过于频繁，请稍后再试');
      throw apiError('请求过于频繁', 'HTTP_ERROR', res.status);
    }
    if (res.status === 403) {
      showToast('会话校验失败，请刷新页面后重试');
      throw apiError('CSRF 校验失败', 'HTTP_ERROR', res.status);
    }
    return consumeResponse ? await consumeResponse(res) : res;
  } catch (e) {
    if (externalSignal && externalSignal.aborted) throw e;
    if (timedOut) {
      if (timeoutToast) showToast('请求超时，将在下一轮自动重试');
      throw Object.assign(apiError('请求超时', 'REQUEST_TIMEOUT'), { timeoutMs });
    }
    if (e && (e.code || e.name === 'AbortError')) throw e;
    throw Object.assign(apiError('网络连接失败', 'NETWORK_ERROR'), { cause: e });
  } finally {
    clearTimeout(timer);
    if (externalSignal) externalSignal.removeEventListener('abort', abortFromCaller);
  }
}

function apiFetchJson(url, opts) {
  // Keep cancellation and timeout active until the response body is consumed.
  return apiFetch(url, opts, async res => {
    if (!res.ok) throw apiError('HTTP ' + res.status, 'HTTP_ERROR', res.status);
    try {
      return await res.json();
    } catch (error) {
      if (error && error.name === 'SyntaxError') {
        throw apiError('返回数据格式异常', 'INVALID_JSON');
      }
      throw error;
    }
  });
}

async function doLogout() {
  try { await apiFetch('/logout', { method: 'POST' }); } catch (_) {}
  window.location.href = '/login';
}

function fmtEventTime(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts));
  return isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', { hour12: false });
}

function renderEvents(payload) {
  const list = document.getElementById('alertList');
  const countEl = document.getElementById('alertCount');
  const btn = document.getElementById('alertBtn');
  const events = (payload && payload.events) || [];
  const unread = (payload && payload.unread) || 0;
  if (countEl) {
    countEl.textContent = String(unread);
    countEl.classList.toggle('zero', unread === 0);
  }
  if (btn) btn.classList.toggle('has-unread', unread > 0);
  if (!list) return;
  if (!events.length) {
    list.innerHTML = emptyStateHTML('暂无告警事件', '节点状态正常时不会产生新的告警');
    return;
  }
  list.innerHTML = events.map(e =>
    '<div class="alert-item ' + (e.level === 'warning' ? 'warn' : 'info') + '">' +
    esc(e.message || '') + '<time>' + esc(fmtEventTime(e.ts_ms)) + ' · ' +
    esc(e.server_id || '') + '</time></div>'
  ).join('');
}

async function refreshEvents() {
  try {
    const res = await apiFetch('/api/events?limit=2000');
    if (!res.ok) return;
    const payload = await res.json();
    const all = payload.events || [];
    // 右上角面板：有未读就全部展示未读；全读后只展示最近 5 条
    const unreadList = all.filter(e => !Number(e.acknowledged));
    renderEvents({
      events: unreadList.length ? unreadList : all.slice(0, 5),
      unread: payload.unread,
    });
    // 集群总览：警告区域显示全部事件（含已读）
    renderOverviewEvents(payload);
  } catch (_) {}
}

function toggleAlertPanel(force) {
  const panel = document.getElementById('alertPanel');
  if (!panel) return;
  eventsOpen = typeof force === 'boolean' ? force : !eventsOpen;
  panel.classList.toggle('show', eventsOpen);
  if (eventsOpen) refreshEvents();
}

async function ackAllEvents() {
  try {
    await apiFetch('/api/events/ack', { method: 'POST' });
    await refreshEvents();
    showToast('已全部标记为已读');
  } catch (_) {}
}


const OVERVIEW_ID = '__overview__';
let current = OVERVIEW_ID;
let historyHours = 1;
let historyLoading = '';
let historyRangeVersion = 0;
let lastHistoryKey = '';
let lastHistoryAt = 0;
let historyRequest = null;
const historyResponseCache = new Map();
var hiddenHistorySeries = new Set();
let lastHistoryPoints = [];
let gpuUsageHours = 24;
let gpuUsageLoading = '';
let gpuUsageRangeVersion = 0;
let lastGpuUsageKey = '';
let lastGpuUsageAt = 0;
let gpuUsageRequest = null;
const gpuUsageResponseCache = new Map();
let lastGpuUsageItems = [];
let servers = {};
let cache = {};
let probing = new Set();
let isFetching = false;
let autoRefresh = true;
let pollIntervalMs = 1000;
let autoTimer = null;
let switchEpoch = 0;
let consecutiveErrors = 0;

// 局部刷新签名与用户展开状态保留
let lastViewSig = '';
let lastTabsKeys = '';
let lastUsersStructSig = '';
let lastProcSigs = {};
const expandedCmdKeys = new Set();
// 次要区块默认折叠；key 存在于集合中表示折叠。跨节点切换保持。
const collapsedDetailGroups = new Set(['sys-disk', 'users', 'gpu-usage']);

const ICONS = {
  cpu: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="4" width="16" height="16" rx="2"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M20 9h3M20 14h3M1 9h3M1 14h3"/></svg>`,
  mem: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 19v-3M10 19v-3M14 19v-3M18 19v-3M3 7h18v9H3z"/><path d="M7 11h2M11 11h2M15 11h2"/></svg>`,
  gpu: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="6" width="20" height="12" rx="2"/><circle cx="8" cy="12" r="2.5"/><circle cx="16" cy="12" r="2.5"/><path d="M6 18v2M18 18v2"/></svg>`,
  load: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>`,
  host: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="2" width="20" height="8" rx="2"/><rect x="2" y="14" width="20" height="8" rx="2"/><line x1="6" y1="6" x2="6.01" y2="6"/><line x1="6" y1="18" x2="6.01" y2="18"/></svg>`,
  os: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg>`,
  kernel: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg>`,
  link: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>`,
  temp: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 14.76V3.5a2.5 2.5 0 0 0-5 0v11.26a4.5 4.5 0 1 0 5 0z"/></svg>`,
  fan: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10.827 16.379a6.082 6.082 0 0 1-8.618-7.002l5.412 1.45a6.082 6.082 0 0 1 7.002-8.618l-1.45 5.412a6.082 6.082 0 0 1 8.618 7.002l-5.412-1.45a6.082 6.082 0 0 1-7.002 8.618l1.45-5.412Z"/><circle cx="12" cy="12" r="1"/></svg>`,
  power: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/></svg>`,
  users: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>`,
  disk: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>`,
  offline: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="1" y1="1" x2="23" y2="23"/><path d="M16.72 11.06A10.94 10.94 0 0 1 19 12.55"/><path d="M5 12.55a10.94 10.94 0 0 1 5.17-2.39"/><path d="M10.71 5.05A16 16 0 0 1 22.58 9"/><path d="M1.42 9a15.91 15.91 0 0 1 4.7-2.88"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/></svg>`
};

document.addEventListener('DOMContentLoaded', () => {
  initDelegates();
  fetchAll();
  startAutoRefresh();
  refreshEvents();
  setInterval(refreshEvents, 10000);
  setInterval(() => { if (current !== OVERVIEW_ID) loadHistory(); }, 30000);
  setInterval(() => { if (current !== OVERVIEW_ID) loadGpuUsage(); }, 60000);
  window.addEventListener('resize', updateTabIndicator);
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      stopAutoRefresh();
    } else if (autoRefresh) {
      fetchAll();
      startAutoRefresh();
    }
  });
});

function initDelegates() {
  // 统一点击委托（安全处理复制、命令行展开与节点切换）
  document.addEventListener('click', e => {
    const detailToggle = e.target.closest('[data-detail-toggle]');
    if (detailToggle) {
      e.preventDefault();
      const key = detailToggle.dataset.detailToggle;
      const group = document.querySelector(`[data-detail-group="${CSS.escape(key)}"]`);
      const willOpen = !group || !group.open;
      if (group) group.open = willOpen;
      if (willOpen) collapsedDetailGroups.delete(key);
      else collapsedDetailGroups.add(key);
      return;
    }
    if (eventsOpen && !e.target.closest('.alert-wrap')) toggleAlertPanel(false);
    if (e.target.closest('#alertAckBtn')) {
      ackAllEvents();
      return;
    }
    if (e.target.closest('[data-alert]')) {
      toggleAlertPanel();
      return;
    }
    const retryEl = e.target.closest('[data-range-retry]');
    if (retryEl) {
      e.preventDefault();
      if (retryEl.dataset.rangeRetry === 'history') loadHistory(true);
      else if (retryEl.dataset.rangeRetry === 'gpuUsage') loadGpuUsage(true);
      return;
    }
    const rangeEl = e.target.closest('[data-hist-hours]');
    if (rangeEl) {
      const hours = Number(rangeEl.dataset.histHours) || 1;
      if (hours !== historyHours) historyRangeVersion++;
      historyHours = hours;
      document.querySelectorAll('[data-hist-hours]').forEach(b =>
        b.classList.toggle('active', Number(b.dataset.histHours) === historyHours));
      loadHistory();
      return;
    }
    const usageRangeEl = e.target.closest('[data-gpu-usage-hours]');
    if (usageRangeEl) {
      const hours = Number(usageRangeEl.dataset.gpuUsageHours) || 24;
      if (hours !== gpuUsageHours) gpuUsageRangeVersion++;
      gpuUsageHours = hours;
      document.querySelectorAll('[data-gpu-usage-hours]').forEach(b =>
        b.classList.toggle('active', Number(b.dataset.gpuUsageHours) === gpuUsageHours));
      loadGpuUsage();
      return;
    }
    const seriesEl = e.target.closest('[data-hist-series]');
    if (seriesEl) {
      const key = seriesEl.dataset.histSeries;
      if (hiddenHistorySeries.has(key)) {
        hiddenHistorySeries.delete(key);
      } else if (hiddenHistorySeries.size < HIST_SERIES.length - 1) {
        hiddenHistorySeries.add(key);
      } else {
        showToast('至少保留一条曲线');
      }
      refreshHistoryChart();
      return;
    }
    if (e.target.closest('[data-logout]')) {
      doLogout();
      return;
    }
    const copyEl = e.target.closest('[data-copy]');
    if (copyEl) {
      e.stopPropagation();
      copyText(copyEl.dataset.copy, copyEl.dataset.copyLabel);
      return;
    }
    const cmdEl = e.target.closest('.cmd-cell[data-cmd-key]');
    if (cmdEl) {
      const key = cmdEl.dataset.cmdKey;
      const expanded = cmdEl.classList.toggle('expanded');
      if (expanded) expandedCmdKeys.add(key);
      else expandedCmdKeys.delete(key);
      return;
    }
    const switchBtn = e.target.closest('[data-switch-server]');
    if (switchBtn) {
      switchServer(switchBtn.dataset.switchServer);
      return;
    }
    const probeBtn = e.target.closest('[data-probe-server]');
    if (probeBtn) {
      manualRefresh(probeBtn.dataset.probeServer);
    }
  });

  document.getElementById('toggleRefreshBtn').addEventListener('click', toggleAutoRefresh);
  document.getElementById('refreshBtn').addEventListener('click', () => manualRefresh(current));
  document.getElementById('intervalSelect').addEventListener('change', e => {
    pollIntervalMs = Math.max(1000, Number(e.target.value) || 1000);
    if (autoRefresh) startAutoRefresh();
    showToast(`刷新间隔已设为 ${pollIntervalMs / 1000}s`);
  });
}

function showToast(msg) {
  const el = document.getElementById('toast');
  if (!el) return;
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove('show'), 2000);
}

function fallbackCopy(text) {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand('copy'); } catch (_) { ok = false; }
  ta.remove();
  return ok;
}

function copyText(text, label) {
  if (!text) return;
  const msg = label ? `已复制 ${label}` : `已复制 ${text}`;
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text)
      .then(() => showToast(msg))
      .catch(() => showToast(fallbackCopy(text) ? msg : '复制失败，请手动选中复制'));
  } else {
    showToast(fallbackCopy(text) ? msg : '复制失败，请手动选中复制');
  }
}

function startAutoRefresh() {
  stopAutoRefresh();
  autoTimer = setInterval(fetchAll, pollIntervalMs);
}

function stopAutoRefresh() {
  if (autoTimer) {
    clearInterval(autoTimer);
    autoTimer = null;
  }
}

function toggleAutoRefresh() {
  autoRefresh = !autoRefresh;
  const btn = document.getElementById('toggleRefreshBtn');
  const statusBox = document.getElementById('refreshStatus');
  const dot = document.getElementById('refreshDot');
  const label = document.getElementById('refreshStatusLabel');
  if (autoRefresh) {
    startAutoRefresh();
    fetchAll();
    btn.className = 'toggle-refresh-btn ripple-btn on';
    btn.textContent = '⏸ 暂停';
    btn.title = '暂停自动实时刷新';
    statusBox.classList.remove('paused');
    dot.classList.remove('paused');
    label.textContent = '实时采集';
  } else {
    stopAutoRefresh();
    btn.className = 'toggle-refresh-btn ripple-btn off';
    btn.textContent = '▶ 开启刷新';
    btn.title = '恢复自动实时刷新';
    statusBox.classList.add('paused');
    dot.classList.add('paused');
    label.textContent = '已暂停';
  }
}

function setConnectionError(hasError) {
  const banner = document.getElementById('connAlert');
  const box = document.getElementById('refreshStatus');
  const dot = document.getElementById('refreshDot');
  if (hasError) {
    consecutiveErrors++;
    if (consecutiveErrors >= 2) banner.classList.add('show');
    box.classList.add('error');
    dot.classList.add('error');
  } else {
    consecutiveErrors = 0;
    banner.classList.remove('show');
    box.classList.remove('error');
    dot.classList.remove('error');
  }
}

function pulseRefreshDot() {
  const dot = document.getElementById('refreshDot');
  if (!dot) return;
  dot.classList.remove('active');
  void dot.offsetWidth;
  dot.classList.add('active');
}

function pickInitialServer() {
  const ids = Object.keys(servers);
  if (ids.length === 1) return ids[0];
  return OVERVIEW_ID;
}

async function fetchAll() {
  if (isFetching) return;
  isFetching = true;
  const reqTarget = current;
  const reqEpoch = switchEpoch;
  try {
    const srvRes = await apiFetch('/api/servers');
    if (!srvRes.ok) throw new Error(`HTTP ${srvRes.status}`);
    servers = await srvRes.json();

    // 若配置的节点只有一个且当前仍是概览，自动切入该单机节点
    if (current === OVERVIEW_ID && Object.keys(servers).length === 1) {
      current = Object.keys(servers)[0];
    } else if (current !== OVERVIEW_ID && !servers[current]) {
      current = pickInitialServer();
    }

    renderTabs();

    if (reqTarget === OVERVIEW_ID && current === OVERVIEW_ID) {
      if (reqEpoch === switchEpoch) {
        renderFleetOverview();
        const latestTs = Object.values(servers).map(s => s.timestamp).filter(Boolean).sort().pop() || '--:--:--';
        document.getElementById('lastUpdate').textContent = latestTs;
        pulseRefreshDot();
      }
    } else {
      const targetId = current;
      const dataRes = await apiFetch(`/api/server/${encodeURIComponent(targetId)}`);
      if (!dataRes.ok) throw new Error(`HTTP ${dataRes.status}`);
      const data = await dataRes.json();
      cache[targetId] = data;
      if (targetId === current && reqEpoch === switchEpoch) {
        renderDashboard(data);
        document.getElementById('lastUpdate').textContent = data.timestamp || '--:--:--';
        pulseRefreshDot();
      }
    }
    setConnectionError(false);
  } catch (e) {
    console.error(e);
    setConnectionError(true);
  } finally {
    isFetching = false;
  }
}

function setRefreshBtnState(isLoading) {
  const btn = document.getElementById('refreshBtn');
  const txt = document.getElementById('refreshBtnText');
  if (!btn) return;
  btn.disabled = isLoading;
  btn.classList.toggle('loading', isLoading);
  txt.textContent = isLoading ? '探测中...' : '刷新';
}

async function manualRefresh(targetId = current) {
  if (targetId === OVERVIEW_ID) {
    const ids = Object.keys(servers);
    if (!ids.length) return;
    setRefreshBtnState(true);
    try {
      await Promise.all(ids.map(id => apiFetch(`/api/server/${encodeURIComponent(id)}/refresh`, { method: 'POST' })));
      await fetchAll();
      showToast('已探测全部节点');
    } catch (e) {
      console.error(e);
      setConnectionError(true);
    } finally {
      setRefreshBtnState(false);
    }
    return;
  }

  if (probing.has(targetId)) return;
  probing.add(targetId);
  if (targetId === current) setRefreshBtnState(true);
  const offBtn = document.getElementById(`probeBtn-${targetId}`);
  if (offBtn) {
    offBtn.disabled = true;
    offBtn.textContent = '正在探测...';
  }
  try {
    const [dataRes, srvRes] = await Promise.all([
      apiFetch(`/api/server/${encodeURIComponent(targetId)}/refresh`, { method: 'POST' }),
      apiFetch('/api/servers')
    ]);
    if (!dataRes.ok || !srvRes.ok) throw new Error('探测请求失败');
    const data = await dataRes.json();
    servers = await srvRes.json();
    cache[targetId] = data;
    renderTabs();
    if (targetId === current) {
      renderDashboard(data);
      document.getElementById('lastUpdate').textContent = data.timestamp || '--:--:--';
      pulseRefreshDot();
    } else if (current === OVERVIEW_ID) {
      renderFleetOverview();
    }
    setConnectionError(false);
  } catch (e) {
    console.error(e);
    setConnectionError(true);
  } finally {
    if (current !== OVERVIEW_ID) loadHistory(true);
    probing.delete(targetId);
    setRefreshBtnState(probing.has(current));
    const ob = document.getElementById(`probeBtn-${targetId}`);
    if (ob) {
      ob.disabled = false;
      ob.textContent = '↻ 重新探测连接';
    }
  }
}

function switchServer(id) {
  if (id === current) return;
  abortRangeRequest('history');
  abortRangeRequest('gpuUsage');
  current = id;
  switchEpoch++;
  lastViewSig = '';
  setRefreshBtnState(probing.has(current));
  renderTabs();

  const dash = document.getElementById('dashboard');
  dash.style.opacity = '0';
  const wasOffline = id !== OVERVIEW_ID && ((servers[id] && servers[id].status === 'offline') || (cache[id] && cache[id].status === 'offline'));
  const reqEpoch = switchEpoch;
  setTimeout(() => {
    if (reqEpoch !== switchEpoch || current !== id) return;
    if (id === OVERVIEW_ID) {
      renderFleetOverview();
    } else if (cache[id]) {
      renderDashboard(cache[id]);
    } else {
      dash.innerHTML = loadingHTML();
    }
    dash.style.opacity = '1';
    if (wasOffline) manualRefresh(id);
    else fetchAll();
  }, 130);
}

function tabBadgeInfo(s) {
  if (s.status === 'offline') return { cls: 'off', text: '离线' };
  if (s.status !== 'online') return { cls: '', text: '...' };
  if (!s.gpu_total) return { cls: '', text: '无GPU' };
  if (s.gpu_free > 0) return { cls: 'has-free', text: `${s.gpu_free}/${s.gpu_total} 空闲` };
  return { cls: 'full', text: `0/${s.gpu_total} 满载` };
}

function renderTabs() {
  const container = document.getElementById('tabs');
  const entries = Object.entries(servers);
  const showOverview = entries.length > 1;
  const keysSig = (showOverview ? 'OV|' : '') + entries.map(([id, s]) => `${id}:${s.name}`).join('|');

  if (keysSig !== lastTabsKeys) {
    lastTabsKeys = keysSig;
    const indicatorHTML = '<div class="tab-indicator" id="tabIndicator"></div>';
    const ovHTML = showOverview
      ? `<button class="server-tab ripple-btn ${current === OVERVIEW_ID ? 'active' : ''}" data-sid="${OVERVIEW_ID}" data-switch-server="${OVERVIEW_ID}">
          <span>集群总览</span>
          <span class="tab-gpu-badge" id="tab-badge-overview">--</span>
        </button>`
      : '';
    const buttonsHTML = entries.map(([id, s]) => {
      const st = s.status === 'online' ? 'online' : s.status === 'loading' ? 'loading' : 'offline';
      const bi = tabBadgeInfo(s);
      return `<button class="server-tab ripple-btn ${id === current ? 'active' : ''}" data-sid="${esc(id)}" data-switch-server="${esc(id)}">
        <span class="status-dot ${st}" id="tab-dot-${esc(id)}"></span>
        <span>${esc(s.name)}</span>
        <span class="tab-gpu-badge ${bi.cls}" id="tab-badge-${esc(id)}">${esc(bi.text)}</span>
      </button>`;
    }).join('');
    container.innerHTML = indicatorHTML + ovHTML + buttonsHTML;
  } else {
    if (showOverview) {
      const ovBtn = container.querySelector(`.server-tab[data-sid="${OVERVIEW_ID}"]`);
      if (ovBtn) ovBtn.classList.toggle('active', current === OVERVIEW_ID);
      const ovBadge = document.getElementById('tab-badge-overview');
      if (ovBadge) {
        const totalFree = entries.reduce((acc, [, s]) => acc + (s.status === 'online' ? (s.gpu_free || 0) : 0), 0);
        const totalGpus = entries.reduce((acc, [, s]) => acc + (s.status === 'online' ? (s.gpu_total || 0) : 0), 0);
        ovBadge.className = `tab-gpu-badge ${totalFree > 0 ? 'has-free' : totalGpus > 0 ? 'full' : ''}`;
        ovBadge.textContent = totalGpus > 0 ? `${totalFree}/${totalGpus} 卡闲` : `${entries.length} 节点`;
      }
    }
    entries.forEach(([id, s]) => {
      const btn = container.querySelector(`.server-tab[data-sid="${CSS.escape(id)}"]`);
      const dot = document.getElementById(`tab-dot-${id}`);
      const badge = document.getElementById(`tab-badge-${id}`);
      if (btn) btn.classList.toggle('active', id === current);
      if (dot) {
        const st = s.status === 'online' ? 'online' : s.status === 'loading' ? 'loading' : 'offline';
        dot.className = `status-dot ${st}`;
      }
      if (badge) {
        const bi = tabBadgeInfo(s);
        badge.className = `tab-gpu-badge ${bi.cls}`;
        badge.textContent = bi.text;
      }
    });
  }
  requestAnimationFrame(updateTabIndicator);
}

function updateTabIndicator() {
  const container = document.getElementById('tabs');
  const indicator = document.getElementById('tabIndicator');
  if (!container || !indicator) return;
  const active = container.querySelector('.server-tab.active');
  if (!active) {
    indicator.style.opacity = '0';
    return;
  }
  indicator.style.opacity = '1';
  indicator.style.width = active.offsetWidth + 'px';
  indicator.style.transform = `translateX(${active.offsetLeft}px)`;
}

/* === FLEET OVERVIEW RENDER === */
function freeBarColor(freePct) {
  return freePct > 40 ? 'var(--grad-s)' : freePct > 0 ? 'var(--grad-w)' : 'var(--grad-d)';
}

function freeGpuIds(gpus) {
  return (gpus || []).filter(g => g.free).map(g => g.index);
}

function freeGpuButtonHTML(gpus, compact = false) {
  const ids = freeGpuIds(gpus);
  if (!ids.length) return '';
  const val = ids.join(',');
  const envStr = `CUDA_VISIBLE_DEVICES=${val}`;
  const label = compact ? `空闲卡: ${val}` : `复制 CUDA_VISIBLE_DEVICES=${val}`;
  return `<button class="cuda-copy-btn" data-copy="${esc(envStr)}" data-copy-label="${esc(envStr)}" title="点击复制 ${esc(envStr)}">${esc(label)}</button>`;
}


const OVERVIEW_HOT_TEMP = 80;

function fmtEventClock(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts));
  return isNaN(d.getTime()) ? '' : d.toLocaleTimeString('zh-CN', { hour12: false });
}

function fleetAggregates(entries) {
  const result = {
    memUsed: 0, memTotal: 0, gpuMemUsed: 0, gpuMemTotal: 0,
    rx: 0, tx: 0, hot: 0, hotNames: [], freeCards: [], users: {},
  };
  entries.forEach(([id, s]) => {
    if (!s || s.status !== 'online') return;
    result.memUsed += Number(s.mem_used) || 0;
    result.memTotal += Number(s.mem_total) || 0;
    result.rx += Number(s.net_rx_bps) || 0;
    result.tx += Number(s.net_tx_bps) || 0;
    (s.gpus_brief || []).forEach(g => {
      result.gpuMemUsed += Number(g.memory_used) || 0;
      result.gpuMemTotal += Number(g.memory_total) || 0;
      if (g.temperature !== null && g.temperature !== undefined
          && Number(g.temperature) > OVERVIEW_HOT_TEMP) {
        result.hot += 1;
        result.hotNames.push(`${id} GPU${g.index}`);
      }
      if (g.free) {
        result.freeCards.push({
          id: id, index: g.index, name: g.name || '',
          mem: Number(g.memory_used) || 0, total: Number(g.memory_total) || 0,
        });
      }
      (g.proc_users || []).forEach(raw => {
        const u = String(raw || '').trim();
        if (!u) return;
        if (!result.users[u]) result.users[u] = { name: u, cards: 0, mem: 0 };
        result.users[u].cards += 1;
        result.users[u].mem += Number(g.memory_used) || 0;
      });
    });
  });
  result.memPct = result.memTotal ? Math.round(result.memUsed / result.memTotal * 100) : 0;
  result.gpuMemPct = result.gpuMemTotal ? Math.round(result.gpuMemUsed / result.gpuMemTotal * 100) : 0;
  result.rank = Object.values(result.users).sort(
    (a, b) => b.mem - a.mem || b.cards - a.cards || a.name.localeCompare(b.name)
  );
  return result;
}

function freeGpuPoolHTML(cards) {
  if (!cards.length) {
    return emptyStateHTML('暂无空闲 GPU', '所有在线显卡当前都有计算任务或显存占用');
  }
  const byNode = new Map();
  cards.forEach(c => {
    if (!byNode.has(c.id)) byNode.set(c.id, []);
    byNode.get(c.id).push(c);
  });
  const rows = [...byNode.entries()].map(([id, list]) => {
    const envStr = 'CUDA_VISIBLE_DEVICES=' + list.map(c => c.index).join(',');
    const used = list.reduce((a, c) => a + c.mem, 0);
    const total = list.reduce((a, c) => a + c.total, 0);
    const memPct = total > 0 ? Math.round(used / total * 100) : 0;
    const names = list.map(c => String(c.name || '').replace('NVIDIA ', '').replace('GeForce ', ''))
      .filter(Boolean);
    const label = names.length ? names[0] : 'GPU';
    return `<div class="fleet-insight-row">
      <span><i class="status-dot online"></i><span class="mono">${esc(id)}</span> · GPU ${list.map(c => c.index).join(',')} · ${esc(label)}</span>
      <span class="mono">${memPct}% 显存</span>
      <button class="cuda-copy-btn fleet-pool-copy" data-copy="${esc(envStr)}" data-copy-label="${esc(id + ' · ' + envStr)}" title="${esc('在节点 ' + id + ' 使用，点击复制 ' + envStr)}">复制 ${esc(envStr)}</button>
    </div>`;
  }).join('');
  return `<div class="fleet-insight-list">${rows}</div>`;
}

function userOccupancyHTML(rank) {
  if (!rank.length) {
    return emptyStateHTML('暂无 GPU 占用', '在线节点当前没有 GPU 计算进程');
  }
  const max = rank[0].mem || 1;
  return `<div class="fleet-insight-list">${rank.slice(0, 6).map(u => {
    const pct = max > 0 ? Math.max(4, Math.round(u.mem / max * 100)) : 4;
    return `<div class="fleet-insight-row">
      <span>${esc(u.name)} <span class="fleet-user-cards">${u.cards} 卡</span></span>
      <span class="mono">${fmtMiB(u.mem)}</span>
      <div class="fleet-user-bar"><i style="width:${pct}%;background:var(--grad-gpu)"></i></div>
    </div>`;
  }).join('')}</div>`;
}

function renderOverviewEvents(payload) {
  const box = document.getElementById('fl-events-wrap');
  if (!box) return;
  const events = (payload && payload.events) || [];
  if (!events.length) {
    setHTMLIfChanged('fl-events-wrap', emptyStateHTML('暂无异常事件', '节点与温度状态正常时不会记录事件'));
    return;
  }
  const rows = events.map(e =>
    `<div class="fleet-event-row ${e.level === 'warning' ? 'warn' : ''}">` +
    `<span class="mono">${esc(fmtEventClock(e.ts_ms))}</span>` +
    `<span>${esc(e.message || '')}</span>` +
    `<span class="mono">${esc(e.server_id || '')}</span></div>`
  ).join('');
  setHTMLIfChanged('fl-events-wrap', `<div class="fleet-event-list">${rows}</div>`);
}

function renderFleetOverview() {
  const el = document.getElementById('dashboard');
  el.style.transition = 'opacity .18s ease';
  const entries = Object.entries(servers);
  if (!entries.length) {
    el.innerHTML = loadingHTML();
    return;
  }

  const sig = 'fleet|' + entries.map(([id, s]) =>
    `${id}:${s.status}:${(s.gpus_brief || []).map(g => g.index).join(',')}:${s.error || ''}:${probing.has(id) ? 1 : 0}`
  ).join('|');
  const onlineEntries = entries.filter(([, s]) => s.status === 'online');
  const totalFree = onlineEntries.reduce((a, [, s]) => a + (s.gpu_free || 0), 0);
  const totalGpus = onlineEntries.reduce((a, [, s]) => a + (s.gpu_total || 0), 0);
  const totalUsers = onlineEntries.reduce((a, [, s]) => a + (s.users_count || 0), 0);
  const avgCpu = onlineEntries.length
    ? (onlineEntries.reduce((a, [, s]) => a + (s.cpu_usage || 0), 0) / onlineEntries.length).toFixed(1)
    : '0.0';
  const freePct = totalGpus ? Math.round(totalFree / totalGpus * 100) : 0;
  const agg = fleetAggregates(entries);

  if (lastViewSig !== sig) {
    lastViewSig = sig;
    el.innerHTML = `
      <div class="metrics-grid">
        <div class="card metric-card theme-gpu anim-enter" style="--stagger:0">
          <div class="metric-top"><span class="metric-label">集群空闲 GPU</span><span class="metric-icon-box ic-amber">${ICONS.gpu}</span></div>
          <div class="metric-value num"><span id="fl-gpu-free">${totalFree}</span> <span style="font-size:.95rem;font-weight:600;color:var(--text2)">/ <span id="fl-gpu-total">${totalGpus}</span> 张可用</span></div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-gpu-bar" style="width:${freePct}%;background:${freeBarColor(freePct)}"></div></div>
          <div class="metric-sub">全网实时可分配计算卡 (${freePct}% 空闲)</div>
        </div>
        <div class="card metric-card theme-cpu anim-enter" style="--stagger:1">
          <div class="metric-top"><span class="metric-label">在线节点</span><span class="metric-icon-box ic-indigo">${ICONS.host}</span></div>
          <div class="metric-value num"><span id="fl-online-cnt">${onlineEntries.length}</span> <span style="font-size:.95rem;font-weight:600;color:var(--text2)">/ ${entries.length} 台</span></div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-online-bar" style="width:${Math.round(onlineEntries.length / entries.length * 100)}%;background:var(--grad-cpu)"></div></div>
          <div class="metric-sub">集群节点在线连通状态</div>
        </div>
        <div class="card metric-card theme-mem anim-enter" style="--stagger:2">
          <div class="metric-top"><span class="metric-label">节点平均 CPU</span><span class="metric-icon-box ic-emerald">${ICONS.cpu}</span></div>
          <div class="metric-value num" id="fl-avg-cpu">${avgCpu}%</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-cpu-bar" style="width:${clampPct(avgCpu)}%;background:var(--grad-mem)"></div></div>
          <div class="metric-sub">所有在线节点瞬时均值</div>
        </div>
        <div class="card metric-card theme-load anim-enter" style="--stagger:3">
          <div class="metric-top"><span class="metric-label">活跃终端会话</span><span class="metric-icon-box ic-sky">${ICONS.users}</span></div>
          <div class="metric-value num" id="fl-users-cnt">${totalUsers}</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-users-bar" style="width:${Math.min(100, totalUsers * 10)}%;background:var(--grad-load)"></div></div>
          <div class="metric-sub">集群当前登录会话总数</div>
        </div>
      </div>
      <div class="metrics-grid metrics-grid-sub anim-enter" style="--stagger:4">
        <div class="card metric-card theme-gpu anim-enter" style="--stagger:4">
          <div class="metric-top"><span class="metric-label">集群显存水位</span><span class="metric-icon-box ic-amber">${ICONS.mem}</span></div>
          <div class="metric-value num" id="fl-vram-val">${agg.gpuMemPct}%</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-vram-bar" style="width:${agg.gpuMemPct}%;background:${grad(agg.gpuMemPct)}"></div></div>
          <div class="metric-sub num" id="fl-vram-sub">${fmtMiB(agg.gpuMemUsed)} / ${fmtMiB(agg.gpuMemTotal)} · 内存 ${agg.memPct}%</div>
        </div>
        <div class="card metric-card theme-load anim-enter" style="--stagger:5">
          <div class="metric-top"><span class="metric-label">集群网络吞吐</span><span class="metric-icon-box ic-sky">${ICONS.link}</span></div>
          <div class="metric-value num" id="fl-band-val" style="font-size:1.15rem">↓${fmtRate(agg.rx)} ↑${fmtRate(agg.tx)}</div>
          <div class="metric-sub">全部在线节点合计 · 下行 / 上行</div>
        </div>
        <div class="card metric-card theme-cpu anim-enter" style="--stagger:6">
          <div class="metric-top"><span class="metric-label">高温 GPU</span><span class="metric-icon-box ic-amber">${ICONS.temp}</span></div>
          <div class="metric-value num" id="fl-hot-val">${agg.hot}</div>
          <div class="metric-sub" id="fl-hot-sub">${agg.hot ? esc(agg.hotNames.join(' · ')) + ` · ≥${OVERVIEW_HOT_TEMP}°C` : `当前无 ≥${OVERVIEW_HOT_TEMP}°C 显卡`}</div>
        </div>
      </div>
      <div class="section anim-enter" style="--stagger:7">
        <div class="section-head">
          <h2 class="section-title"><span class="section-icon">${ICONS.host}</span>各服务器卡位与健康状态</h2>
          <span class="count-pill num">${entries.length} 台服务器</span>
          <span class="section-line"></span>
        </div>
        <div class="fleet-grid" id="fleet-cards-wrap">${entries.map(([id, s], i) => fleetCardHTML(id, s, i)).join('')}</div>
      </div>
      <div class="section anim-enter" style="--stagger:8">
        <div class="section-head">
          <h2 class="section-title"><span class="section-icon">${ICONS.gpu}</span>资源分配速览</h2>
          <span class="count-pill num" id="fl-free-count">${agg.freeCards.length} 张空闲</span>
          <span class="section-line"></span>
        </div>
        <div class="fleet-insight-grid">
          <div class="card fleet-insight-card">
            <div class="fleet-insight-head"><span class="fleet-insight-title">空闲卡池 · 可直接抢占</span></div>
            <div id="fl-free-pool">${freeGpuPoolHTML(agg.freeCards)}</div>
          </div>
          <div class="card fleet-insight-card">
            <div class="fleet-insight-head"><span class="fleet-insight-title">用户占用排行</span><span class="count-pill">按显存估算</span></div>
            <div id="fl-user-rank">${userOccupancyHTML(agg.rank)}</div>
          </div>
        </div>
      </div>
      <div class="section anim-enter" style="--stagger:9">
        <div class="section-head">
          <h2 class="section-title"><span class="section-icon">${ICONS.offline}</span>警告</h2>
          <span class="section-line"></span>
        </div>
        <div class="card fleet-events"><div id="fl-events-wrap"><div class="state-desc">正在加载最近事件...</div></div></div>
      </div>
    `;
    refreshEvents();
  } else {
    setText('fl-gpu-free', totalFree);
    setText('fl-gpu-total', totalGpus);
    setBar('fl-gpu-bar', freePct, freeBarColor(freePct));
    setText('fl-online-cnt', onlineEntries.length);
    setBar('fl-online-bar', Math.round(onlineEntries.length / entries.length * 100), 'var(--grad-cpu)');
    setText('fl-avg-cpu', avgCpu + '%');
    setBar('fl-cpu-bar', clampPct(avgCpu), 'var(--grad-mem)');
    setText('fl-users-cnt', totalUsers);
    setBar('fl-users-bar', Math.min(100, totalUsers * 10), 'var(--grad-load)');
    setText('fl-vram-val', agg.gpuMemPct + '%');
    setBar('fl-vram-bar', agg.gpuMemPct, grad(agg.gpuMemPct));
    setText('fl-vram-sub', `${fmtMiB(agg.gpuMemUsed)} / ${fmtMiB(agg.gpuMemTotal)} · 内存 ${agg.memPct}%`);
    setText('fl-band-val', `↓${fmtRate(agg.rx)} ↑${fmtRate(agg.tx)}`);
    setText('fl-hot-val', agg.hot);
    setText('fl-hot-sub', agg.hot ? agg.hotNames.join(' · ') + ` · ≥${OVERVIEW_HOT_TEMP}°C` : `当前无 ≥${OVERVIEW_HOT_TEMP}°C 显卡`);
    setText('fl-free-count', `${agg.freeCards.length} 张空闲`);
    setHTMLIfChanged('fl-free-pool', freeGpuPoolHTML(agg.freeCards));
    setHTMLIfChanged('fl-user-rank', userOccupancyHTML(agg.rank));
    patchFleetOverview(entries);
  }
}

function patchFleetOverview(entries) {
  entries.forEach(([id, s]) => {
    if (s.status === 'offline') {
      setText(`fl-ts-${id}`, `最近检测 ${s.timestamp || '--:--:--'}`);
      return;
    }
    if (s.status !== 'online') return;
    setText(`fl-cpu-${id}`, `${s.cpu_usage}%`, true);
    setText(`fl-mem-${id}`, `${s.mem_percent}%`, true);
    setText(`fl-net-${id}`, `↓${fmtRate(s.net_rx_bps)} ↑${fmtRate(s.net_tx_bps)}`);
    setText(`fl-foot-info-${id}`, `空闲卡 ${s.gpu_free}/${s.gpu_total} · 在线会话 ${s.users_count}`);
    setText(`fl-ts-${id}`, `采集于 ${s.timestamp}`);
    setHTMLIfChanged(`fl-cuda-wrap-${id}`, freeGpuButtonHTML(s.gpus_brief || [], true));

    (s.gpus_brief || []).forEach(g => {
      const mp = g.memory_total > 0 ? clampPct(Math.round(g.memory_used / g.memory_total * 100)) : 0;
      const usersTxt = (g.proc_users || []).length ? g.proc_users.join(', ') : (g.free ? '空闲可抢占' : '低载占用');
      const pillCls = g.temperature !== null && g.temperature > 80 ? 'hot' : g.free ? 'idle' : 'busy';
      const pillTxt = g.free ? '空闲' : `${g.utilization}%`;
      const pillEl = document.getElementById(`fl-gpu-pill-${id}-${g.index}`);
      if (pillEl) {
        pillEl.className = `gpu-status-pill ${pillCls}`;
        if (pillEl.textContent !== pillTxt) pillEl.textContent = pillTxt;
      }
      setBar(`fl-gpu-bar-${id}-${g.index}`, mp, grad(mp));
      setText(`fl-gpu-mem-${id}-${g.index}`, `${g.memory_used} / ${g.memory_total} MiB (${mp}%)`);
      setText(`fl-gpu-meta-${id}-${g.index}`, `${g.temperature === null ? 'N/A' : g.temperature + '°C'} · ${usersTxt}`);
    });
  });
}

function fleetCardHTML(id, s, idx, animate = true) {
  const animCls = animate ? ' anim-enter' : '';
  const animStyle = animate ? ` style="--stagger:${5 + idx}"` : '';
  if (s.status === 'loading') {
    return `<div class="card fleet-card${animCls}" id="fl-card-${esc(id)}"${animStyle}>
      <div class="fleet-head">
        <div class="fleet-head-left"><span class="status-dot loading"></span><span class="fleet-head-title">${esc(s.name)}</span></div>
        <span class="mono text-muted" style="font-size:.75rem">${esc(s.host)}</span>
      </div>
      <div style="padding:2.2rem 1.3rem;text-align:center;color:var(--text3);font-size:.84rem">正在连接采集监控数据...</div>
    </div>`;
  }
  if (s.status === 'offline') {
    const isP = probing.has(id);
    return `<div class="card fleet-card${animCls}" id="fl-card-${esc(id)}"${animStyle}>
      <div class="fleet-head">
        <div class="fleet-head-left"><span class="status-dot offline"></span><span class="fleet-head-title">${esc(s.name)}</span></div>
        <button class="fleet-open-btn" data-probe-server="${esc(id)}" ${isP ? 'disabled' : ''}>${isP ? '探测中...' : '↻ 重新探测'}</button>
      </div>
      <div style="padding:1.4rem 1.3rem;display:flex;flex-direction:column;gap:.55rem">
        <div style="font-size:.82rem;color:var(--text2)">节点 <span class="mono copyable" data-copy="${esc(s.host)}" data-copy-label="IP">${esc(s.host)}</span> 当前离线</div>
        ${s.error ? `<div class="state-err-box mono">${esc(s.error)}</div>` : ''}
      </div>
      <div class="fleet-foot"><span>每 ${OFFLINE_RETRY_SEC}s 自动重试</span><span id="fl-ts-${esc(id)}">最近检测 ${esc(s.timestamp || '--:--:--')}</span></div>
    </div>`;
  }

  const gpus = s.gpus_brief || [];
  const gpusHtml = gpus.length
    ? gpus.map(g => {
        const mp = g.memory_total > 0 ? clampPct(Math.round(g.memory_used / g.memory_total * 100)) : 0;
        const usersTxt = (g.proc_users || []).length ? g.proc_users.join(', ') : (g.free ? '空闲可抢占' : '低载占用');
        const pillCls = g.temperature !== null && g.temperature > 80 ? 'hot' : g.free ? 'idle' : 'busy';
        const pillTxt = g.free ? '空闲' : `${g.utilization}%`;
        return `<div class="fleet-gpu-row">
          <div class="fleet-gpu-top">
            <span class="fleet-gpu-name">
              <span class="gpu-tag">GPU ${g.index}</span>
              <span>${esc(g.name.replace('NVIDIA ', '').replace('GeForce ', ''))}</span>
            </span>
            <span class="gpu-status-pill ${pillCls}" id="fl-gpu-pill-${esc(id)}-${g.index}">${pillTxt}</span>
          </div>
          <div class="pbar" style="height:6px"><div class="pbar-fill" id="fl-gpu-bar-${esc(id)}-${g.index}" style="width:${mp}%;background:${grad(mp)}"></div></div>
          <div class="fleet-gpu-top" style="font-size:.72rem;color:var(--text2)">
            <span class="mono" id="fl-gpu-mem-${esc(id)}-${g.index}">${g.memory_used} / ${g.memory_total} MiB (${mp}%)</span>
            <span id="fl-gpu-meta-${esc(id)}-${g.index}">${g.temperature === null ? 'N/A' : g.temperature + '°C'} · ${esc(usersTxt)}</span>
          </div>
        </div>`;
      }).join('')
    : emptyStateHTML('未检测到 NVIDIA GPU', '该节点没有可用的 NVIDIA 显卡或驱动未就绪');

  return `<div class="card fleet-card${animCls}" id="fl-card-${esc(id)}"${animStyle}>
    <div class="fleet-head">
      <div class="fleet-head-left">
        <span class="status-dot online"></span>
        <span class="fleet-head-title">${esc(s.name)}</span>
        <span class="mono copyable" style="font-size:.73rem;color:var(--text3)" data-copy="${esc(s.host)}" data-copy-label="IP">${esc(s.host)}</span>
      </div>
      <div style="display:flex;align-items:center;gap:.4rem">
        <span id="fl-cuda-wrap-${esc(id)}">${freeGpuButtonHTML(gpus, true)}</span>
        <button class="fleet-open-btn" data-switch-server="${esc(id)}">详情 →</button>
      </div>
    </div>
    <div class="fleet-stats-row">
      <div class="fleet-mini-stat"><div class="lbl">CPU</div><div class="val num" id="fl-cpu-${esc(id)}">${s.cpu_usage}%</div></div>
      <div class="fleet-mini-stat"><div class="lbl">内存</div><div class="val num" id="fl-mem-${esc(id)}">${s.mem_percent}%</div></div>
      <div class="fleet-mini-stat"><div class="lbl">网络 I/O</div><div class="val num" id="fl-net-${esc(id)}" style="font-size:.72rem">↓${fmtRate(s.net_rx_bps)} ↑${fmtRate(s.net_tx_bps)}</div></div>
    </div>
    <div class="fleet-gpus">${gpusHtml}</div>
    <div class="fleet-foot">
      <span id="fl-foot-info-${esc(id)}">空闲卡 ${s.gpu_free}/${s.gpu_total} · 在线会话 ${s.users_count}</span>
      <span class="mono" id="fl-ts-${esc(id)}">采集于 ${esc(s.timestamp)}</span>
    </div>
  </div>`;
}

/* === SINGLE SERVER DASHBOARD === */
function renderDashboard(d) {
  const el = document.getElementById('dashboard');
  el.style.transition = 'opacity .18s ease';

  if (d.status === 'loading') {
    const sig = `loading|${d.server_id || current}`;
    if (lastViewSig !== sig) {
      lastViewSig = sig;
      el.innerHTML = loadingHTML();
    }
    return;
  }
  if (d.status === 'offline') {
    const sig = `offline|${d.server_id}|${d.error || ''}`;
    if (lastViewSig !== sig) {
      lastViewSig = sig;
      el.innerHTML = offlineHTML(d);
    }
    return;
  }

  const disks = getFilteredDisks(d);
  const viewSig = `online|${d.server_id}|gpus:${(d.gpus || []).map(g => g.index).join(',')}|disks:${disks.map(dk => dk.mount).join(',')}`;

  if (lastViewSig !== viewSig) {
    lastViewSig = viewSig;
    lastUsersStructSig = '';
    lastProcSigs = {};
    const historyBlock = historySectionHTML(d);
    const gpuUsageBlock = historyBlock + gpuUsageSectionHTML(d);
    el.innerHTML =
      serverInfoHTML(d) +
      overviewHTML(d) +
      gpuSectionHTML(d) +
      detailGroupHTML('gpu-usage', 'GPU 历史趋势与明细', '', gpuUsageBlock) +
      detailGroupHTML('users', '在线用户', `${(d.users || []).length} 会话`, `<div id="users-wrap">${usersHTML(d, true)}</div>`) +
      detailGroupHTML('sys-disk', '系统资源与磁盘', `${disks.length} 分区`, sysAndDiskHTML(d, disks));
    lastUsersStructSig = computeUsersStructSig(d);
    (d.gpus || []).forEach(g => { lastProcSigs[g.index] = computeProcsSig(g.processes); });
    loadHistory();
    loadGpuUsage();
  } else {
    patchDashboard(d, disks);
  }
}

function detailGroupHTML(key, title, count, inner) {
  const open = !collapsedDetailGroups.has(key);
  return `<details class="detail-group" data-detail-group="${esc(key)}"${open ? ' open' : ''}>
    <summary class="detail-summary" data-detail-toggle="${esc(key)}">
      <span class="detail-summary-title">${title}</span>
      <span class="detail-summary-tail">
        ${count !== '' ? `<span class="detail-summary-count" id="detail-count-${esc(key)}">${esc(count)}</span>` : ''}
        <span class="detail-summary-hint">收起</span>
        <span class="detail-summary-hint closed">展开</span>
      </span>
    </summary>
    <div class="detail-body">${inner}</div>
  </details>`;
}

function getFilteredDisks(d) {
  return (d.disks || []).filter(dk => !dk.mount.startsWith('/snap') && !dk.mount.startsWith('/boot'));
}

function patchDashboard(d, disks) {
  const history = d.history || [];

  setText('info-hostname', d.hostname);
  setText('info-os', d.os);
  setText('info-kernel', d.kernel);
  setText('info-host', d.host);
  setText('info-uptime', formatUptime(d.uptime));
  setText('info-ts', d.timestamp || '--:--:--');

  // Overview
  const cpuPct = clampPct(d.cpu.usage);
  setTextPulse('ov-cpu-val', cpuPct + '%');
  setBar('ov-cpu-bar', cpuPct, 'var(--grad-cpu)');
  setText('ov-cpu-sub', `${d.cpu.cores} 核 · ${(d.cpu.model || '').split('@')[0].trim()}`);
  updateSparkline('ov-cpu-spark', history.map(h => h.cpu), '#6366f1', 100);

  const memPct = clampPct(d.memory.percent);
  setTextPulse('ov-mem-val', memPct + '%');
  setBar('ov-mem-bar', memPct, 'var(--grad-mem)');
  setText('ov-mem-sub', `${fmtB(d.memory.used)} / ${fmtB(d.memory.total)}`);
  updateSparkline('ov-mem-spark', history.map(h => h.mem), '#10b981', 100);

  const gpus = d.gpus || [];
  const gpuNames = gpus.map(g => g.name.replace('NVIDIA ', '').replace('GeForce ', '')).join(' + ');
  const avgGpu = gpus.length ? clampPct(Math.round(gpus.reduce((s, g) => s + g.utilization, 0) / gpus.length)) : 0;
  setText('ov-gpu-count', gpus.length);
  setTextPulse('ov-gpu-avg', `张 · 均载 ${avgGpu}%`);
  setBar('ov-gpu-bar', avgGpu, 'var(--grad-gpu)');
  setText('ov-gpu-sub', gpuNames || '未检测到 GPU');

  const loadStr = d.cpu.load_avg.map(v => Number(v).toFixed(2)).join(' / ');
  setTextPulse('ov-load-val', loadStr);
  const loadPct = d.cpu.cores > 0 ? clampPct(Math.round(d.cpu.load_avg[0] / d.cpu.cores * 100)) : 0;
  setBar('ov-load-bar', loadPct, 'var(--grad-load)');

  // GPU Cards
  gpus.forEach(g => {
    const idx = g.index;
    const util = clampPct(g.utilization);
    const mp = g.memory_total > 0 ? clampPct(Math.round(g.memory_used / g.memory_total * 100)) : 0;

    const arc = document.getElementById(`gpu-gauge-arc-${idx}`);
    if (arc) {
      const r = 126 / 2 - 13, c = 2 * Math.PI * r;
      arc.setAttribute('stroke-dashoffset', c * (1 - util / 100));
      arc.setAttribute('stroke', gaugeStroke(util));
    }
    setText(`gpu-gauge-pct-${idx}`, `${util}%`, true);

    const pill = document.getElementById(`gpu-status-${idx}`);
    if (pill) {
      const st = gpuStatusInfo(g);
      pill.className = `gpu-status-pill ${st.cls}`;
      pill.textContent = st.label;
    }

    const tempEl = document.getElementById(`gpu-temp-${idx}`);
    if (g.temperature === null || g.temperature === undefined) {
      if (tempEl) { tempEl.textContent = 'N/A'; tempEl.style.color = 'var(--text3)'; }
      setBar(`gpu-temp-bar-${idx}`, 0, 'var(--text3)');
    } else {
      const tc = g.temperature > 80 ? 'var(--danger)' : g.temperature > 65 ? 'var(--warn)' : 'var(--success)';
      if (tempEl) { tempEl.textContent = `${g.temperature}°C`; tempEl.style.color = tc; }
      setBar(`gpu-temp-bar-${idx}`, clampPct(Math.round(g.temperature / 95 * 100)), tc);
    }

    if (g.fan_speed === null || g.fan_speed === undefined) {
      setText(`gpu-fan-${idx}`, 'N/A');
      setBar(`gpu-fan-bar-${idx}`, 0, 'var(--text3)');
    } else {
      setText(`gpu-fan-${idx}`, `${g.fan_speed}%`);
      setBar(`gpu-fan-bar-${idx}`, clampPct(g.fan_speed), 'linear-gradient(90deg,#38bdf8,#0284c7)');
    }

    if (g.power_draw === null || g.power_draw === undefined) {
      setText(`gpu-power-${idx}`, 'N/A');
      setBar(`gpu-power-bar-${idx}`, 0, 'var(--text3)');
    } else {
      const drawStr = Math.round(g.power_draw);
      const limitStr = g.power_limit ? Math.round(g.power_limit) + 'W' : 'N/A';
      setText(`gpu-power-${idx}`, `${drawStr}W / ${limitStr}`);
      const pwrPct = g.power_limit > 0 ? clampPct(Math.round(g.power_draw / g.power_limit * 100)) : 0;
      setBar(`gpu-power-bar-${idx}`, pwrPct, grad(pwrPct));
    }

    setText(`gpu-mem-text-${idx}`, `${g.memory_used} / ${g.memory_total} MiB (${mp}%)`, true);
    setBar(`gpu-mem-bar-${idx}`, mp, grad(mp));

    const gpuHist = history.map(h => {
      const found = (h.gpus || []).find(item => item.index === idx);
      return found ? found.util : 0;
    });
    const gpuTimes = history.map(h => h.ts || h.t || '');
    setText(`gpu-spark-count-${idx}`, Math.max(1, gpuHist.length));
    const sparkBox = document.getElementById(`gpu-spark-box-${idx}`);
    if (sparkBox) sparkBox.innerHTML = gpuTrendChartSVG(idx, gpuHist, gpuTimes);

    const pSig = computeProcsSig(g.processes);
    if (lastProcSigs[idx] !== pSig) {
      lastProcSigs[idx] = pSig;
      setText(`gpu-proc-count-${idx}`, g.processes.length);
      const tbody = document.getElementById(`gpu-proc-tbody-${idx}`);
      if (tbody) tbody.innerHTML = gpuProcRowsHTML(g.processes, idx);
    } else {
      g.processes.forEach((p, rowIdx) => {
        setText(`gpu-proc-cpu-${idx}-${p.pid}-${rowIdx}`, `CPU ${Number(p.cpu_percent || 0).toFixed(0)}%`);
      });
    }
  });
  setHTMLIfChanged('gpu-cuda-copy-wrap', freeGpuButtonHTML(gpus));

  // Collapsible group summary counts
  setText('detail-count-sys-disk', `${disks.length} 分区`);
  setText('detail-count-users', `${(d.users || []).length} 会话`);

  // System Resources & Network
  setText('sys-cpu-detail', cpuPct.toFixed(1) + '%');
  setBar('sys-cpu-bar', cpuPct, grad(cpuPct));

  setText('sys-mem-detail', fmtB(d.memory.used) + ' / ' + fmtB(d.memory.total));
  setBar('sys-mem-bar', memPct, grad(memPct));

  const swapPct = clampPct(d.swap.percent);
  setText('sys-swap-detail', fmtB(d.swap.used) + ' / ' + fmtB(d.swap.total));
  setBar('sys-swap-bar', swapPct, grad(swapPct));

  setText('sys-load-1', Number(d.cpu.load_avg[0]).toFixed(2));
  setText('sys-load-5', Number(d.cpu.load_avg[1]).toFixed(2));
  setText('sys-load-15', Number(d.cpu.load_avg[2]).toFixed(2));

  const net = d.network || { rx_bps: 0, tx_bps: 0 };
  const netSeries = history.map(h => (h.rx_bps || 0) + (h.tx_bps || 0));
  const netPeak = netSeries.length ? Math.max(...netSeries) : (net.rx_bps + net.tx_bps);
  setText('sys-net-rx', fmtRate(net.rx_bps));
  setText('sys-net-tx', fmtRate(net.tx_bps));
  setText('sys-net-peak', `峰值 ${fmtRate(netPeak)}`);
  updateSparkline('sys-net-spark', netSeries, '#059669', null);

  // Disks
  disks.forEach((dk, i) => {
    const dp = clampPct(dk.percent);
    setBar(`disk-bar-${i}`, dp, grad(dp));
    const detail = document.getElementById(`disk-detail-${i}`);
    if (detail) {
      detail.innerHTML = `<span>已用 ${fmtB(dk.used)} / ${fmtB(dk.total)}</span><span>可用 ${fmtB(dk.free)} (${dp}%)</span>`;
    }
  });

  // Online Users
  const list = d.users || [];
  const uStructSig = computeUsersStructSig(d);
  const tbody = document.getElementById('users-tbody');
  if (uStructSig === lastUsersStructSig && list.length > 0 && tbody) {
    list.forEach((u, i) => {
      setText(`user-idle-${i}`, u.idle || '-');
      const whatEl = document.getElementById(`user-what-${i}`);
      if (whatEl) {
        const nextText = u.what || '-';
        if (whatEl.textContent !== nextText) whatEl.textContent = nextText;
        const nextTitle = u.what || '';
        if (whatEl.getAttribute('title') !== nextTitle) whatEl.setAttribute('title', nextTitle);
      }
    });
  } else {
    lastUsersStructSig = uStructSig;
    if (list.length > 0 && tbody) {
      setText('users-count', `${list.length} 个会话`);
      tbody.innerHTML = userRowsHTML(list);
    } else {
      const wrap = document.getElementById('users-wrap');
      if (wrap) wrap.innerHTML = usersHTML(d, false);
    }
  }
}

/* === HELPERS & SPARKLINE === */
function clampPct(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(100, n));
}

function setText(id, val, flash) {
  const el = document.getElementById(id);
  if (!el) return;
  const next = String(val);
  if (el.textContent === next) return;
  el.textContent = next;
  if (flash) {
    el.classList.remove('value-flash');
    void el.offsetWidth;
    el.classList.add('value-flash');
  }
}

function setHTMLIfChanged(id, html) {
  const el = document.getElementById(id);
  if (el && el.innerHTML !== html) el.innerHTML = html;
}

function setTextPulse(id, val) {
  const el = document.getElementById(id);
  if (!el) return;
  const s = String(val);
  if (el.textContent !== s) {
    el.textContent = s;
    el.classList.remove('val-changed');
    void el.offsetWidth;
    el.classList.add('val-changed');
  }
}

function setBar(id, pct, bg) {
  const el = document.getElementById(id);
  if (!el) return;
  el.style.width = clampPct(pct) + '%';
  if (bg) el.style.background = bg;
}

function sparklineSVG(id, values, color, fixedMax = 100, w = 88, h = 28) {
  const { pts, area } = buildSparkPoints(values, fixedMax, w, h);
  const gradId = `sg-${id}`;
  return `<svg id="${esc(id)}" viewBox="0 0 ${w} ${h}" width="100%" height="100%" preserveAspectRatio="none">
    <defs>
      <linearGradient id="${esc(gradId)}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${color}" stop-opacity="0.28"/>
        <stop offset="100%" stop-color="${color}" stop-opacity="0.02"/>
      </linearGradient>
    </defs>
    <polygon id="${esc(id)}-area" points="${area}" fill="url(#${esc(gradId)})"/>
    <polyline id="${esc(id)}-line" points="${pts}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
  </svg>`;
}

function buildSparkPoints(values, fixedMax, w, h) {
  const arr = (values && values.length >= 2) ? values : [0, ...(values || [0])];
  const maxVal = fixedMax !== null ? fixedMax : Math.max(1, ...arr);
  const pad = 2;
  const usableH = h - pad * 2;
  const coords = arr.map((v, i) => {
    const x = (i / (arr.length - 1)) * w;
    const ratio = Math.max(0, Math.min(1, (Number(v) || 0) / maxVal));
    const y = h - pad - ratio * usableH;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  const pts = coords.join(' ');
  const area = `0,${h} ${pts} ${w},${h}`;
  return { pts, area };
}


const GPU_TREND_GEOM = { W: 480, H: 140, l: 46, r: 14, t: 10, b: 34 };

function trendTickLabel(v) {
  if (v === null || v === undefined || v === '') return '';
  const n = Number(v);
  if (Number.isFinite(n) && n > 1e12) {
    const d = new Date(n);
    if (!isNaN(d.getTime())) {
      return String(d.getHours()).padStart(2, '0') + ':' +
             String(d.getMinutes()).padStart(2, '0') + ':' +
             String(d.getSeconds()).padStart(2, '0');
    }
  }
  return String(v).slice(0, 8);
}

function gpuTrendChartSVG(idx, values, times) {
  const g = GPU_TREND_GEOM;
  const color = 'var(--series-temp)';
  const pw = g.W - g.l - g.r;
  const ph = g.H - g.t - g.b;
  const arr = (values && values.length >= 2) ? values : [0, ...(values || [0])];
  const xAt = i => g.l + (i / (arr.length - 1)) * pw;
  const yAt = v => g.t + ph - (Math.max(0, Math.min(100, Number(v) || 0)) / 100) * ph;
  const pts = arr.map((v, i) => `${xAt(i).toFixed(1)},${yAt(v).toFixed(1)}`).join(' ');
  const area = `${g.l},${g.t + ph} ${pts} ${g.l + pw},${g.t + ph}`;
  const gradId = `gpu-trend-grad-${idx}`;
  const yTicks = [0, 50, 100];
  const hGrid = yTicks.map(v => `
    <line x1="${g.l}" y1="${yAt(v)}" x2="${g.l + pw}" y2="${yAt(v)}" style="stroke:var(--grid-line)" stroke-width="1"/>
    <text x="${g.l - 8}" y="${yAt(v) + 4}" text-anchor="end" class="hist-axis-text">${v}%</text>`).join('');
  const labels = times || [];
  const xTicks = [...new Set([0, Math.round((arr.length - 1) / 3), Math.round((arr.length - 1) * 2 / 3), arr.length - 1])];
  const vGrid = [];
  const xLabels = [];
  xTicks.forEach((pos, i) => {
    const idx2 = Math.max(0, Math.min(arr.length - 1, pos));
    const x = xAt(idx2);
    vGrid.push(`<line x1="${x}" y1="${g.t}" x2="${x}" y2="${g.t + ph}" style="stroke:var(--grid-line)" stroke-width="1" stroke-dasharray="4 4"/>`);
    const anchor = i === 0 ? 'start' : (i === xTicks.length - 1 ? 'end' : 'middle');
    xLabels.push(`<text x="${x}" y="${g.t + ph + 16}" text-anchor="${anchor}" class="hist-axis-text">${esc(trendTickLabel(labels[idx2]))}</text>`);
  });
  return `<svg viewBox="0 0 ${g.W} ${g.H}" width="100%" height="${g.H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="GPU 算力利用率趋势，横坐标为采样时间，纵坐标为利用率百分比">
    <defs>
      <linearGradient id="${gradId}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" style="stop-color:${color}" stop-opacity="0.30"/>
        <stop offset="100%" style="stop-color:${color}" stop-opacity="0.02"/>
      </linearGradient>
    </defs>
    <rect x="${g.l}" y="${g.t}" width="${pw}" height="${ph}" style="fill:var(--bg-subtle)"/>
    ${hGrid}${vGrid.join('')}
    <line x1="${g.l}" y1="${g.t + ph}" x2="${g.l + pw}" y2="${g.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    <line x1="${g.l}" y1="${g.t}" x2="${g.l}" y2="${g.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    <polygon points="${area}" fill="url(#${gradId})"/>
    <polyline points="${pts}" fill="none" style="stroke:${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
    ${xLabels.join('')}
    <text x="12" y="${g.t + ph / 2}" transform="rotate(-90 12 ${g.t + ph / 2})" text-anchor="middle" class="hist-axis-title">利用率 (%)</text>
    <text x="${g.l + pw / 2}" y="${g.H - 4}" text-anchor="middle" class="hist-axis-title">采样时间</text>
  </svg>`;
}

function updateSparkline(id, values, color, fixedMax) {
  const svg = document.getElementById(id);
  if (!svg) return;
  const vb = (svg.getAttribute('viewBox') || '0 0 88 28').split(' ').map(Number);
  const { pts, area } = buildSparkPoints(values, fixedMax, vb[2] || 88, vb[3] || 28);
  const line = document.getElementById(`${id}-line`);
  const poly = document.getElementById(`${id}-area`);
  if (line) line.setAttribute('points', pts);
  if (poly) poly.setAttribute('points', area);
}

function formatUptime(raw) {
  return (raw || '').replace(/.*up\s*/, 'up ').split(',').slice(0, 2).join(',').trim();
}

function shortCwd(cwd) {
  if (!cwd) return '';
  const clean = cwd.replace(/\/+$/, '');
  const segs = clean.split('/').filter(Boolean);
  if (segs.length <= 2) return clean || '/';
  return '.../' + segs.slice(-2).join('/');
}

/* === HTML TEMPLATES === */
function serverInfoHTML(d) {
  const up = formatUptime(d.uptime);
  return `<div class="server-info anim-enter" style="--stagger:0">
    <div class="server-info-left">
      <span class="info-chip"><span class="info-chip-icon">${ICONS.host}</span>主机 <strong id="info-hostname">${esc(d.hostname)}</strong></span>
      <span class="info-chip"><span class="info-chip-icon">${ICONS.os}</span><strong id="info-os">${esc(d.os)}</strong></span>
      <span class="info-chip"><span class="info-chip-icon">${ICONS.kernel}</span><span class="mono" id="info-kernel">${esc(d.kernel)}</span></span>
      <span class="info-chip"><span class="info-chip-icon">${ICONS.link}</span><span class="mono copyable" id="info-host" title="点击复制 IP" data-copy="${esc(d.host)}" data-copy-label="IP ${esc(d.host)}">${esc(d.host)}</span></span>
      <span class="info-chip mobile-only-ts">🕒 <strong class="mono" id="info-ts">${esc(d.timestamp || '--:--:--')}</strong></span>
    </div>
    <span class="info-uptime-badge">⏱ 运行时间 <span id="info-uptime">${esc(up)}</span></span>
  </div>`;
}

function overviewHTML(d) {
  const gpus = d.gpus || [];
  const history = d.history || [];
  const gpuNames = gpus.map(g => g.name.replace('NVIDIA ', '').replace('GeForce ', '')).join(' + ');
  const avgGpu = gpus.length ? clampPct(Math.round(gpus.reduce((s, g) => s + g.utilization, 0) / gpus.length)) : 0;
  const loadPct = d.cpu.cores > 0 ? clampPct(Math.round(d.cpu.load_avg[0] / d.cpu.cores * 100)) : 0;
  const cpuPct = clampPct(d.cpu.usage);
  const memPct = clampPct(d.memory.percent);

  return `<div class="metrics-grid">
    <div class="card metric-card theme-cpu anim-enter" style="--stagger:1">
      <div class="metric-top"><span class="metric-label">CPU 使用率</span><span class="metric-icon-box ic-indigo">${ICONS.cpu}</span></div>
      <div class="metric-val-row">
        <div class="metric-value num" id="ov-cpu-val">${cpuPct}%</div>
        <div class="sparkline-box">${sparklineSVG('ov-cpu-spark', history.map(h => h.cpu), '#6366f1', 100)}</div>
      </div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-cpu-bar" style="width:${cpuPct}%;background:var(--grad-cpu)"></div></div>
      <div class="metric-sub" id="ov-cpu-sub">${d.cpu.cores} 核 · ${esc((d.cpu.model || '').split('@')[0].trim())}</div>
    </div>
    <div class="card metric-card theme-mem anim-enter" style="--stagger:2">
      <div class="metric-top"><span class="metric-label">内存使用</span><span class="metric-icon-box ic-emerald">${ICONS.mem}</span></div>
      <div class="metric-val-row">
        <div class="metric-value num" id="ov-mem-val">${memPct}%</div>
        <div class="sparkline-box">${sparklineSVG('ov-mem-spark', history.map(h => h.mem), '#10b981', 100)}</div>
      </div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-mem-bar" style="width:${memPct}%;background:var(--grad-mem)"></div></div>
      <div class="metric-sub num" id="ov-mem-sub">${fmtB(d.memory.used)} / ${fmtB(d.memory.total)}</div>
    </div>
    <div class="card metric-card theme-gpu anim-enter" style="--stagger:3">
      <div class="metric-top"><span class="metric-label">GPU 设备</span><span class="metric-icon-box ic-amber">${ICONS.gpu}</span></div>
      <div class="metric-value num"><span id="ov-gpu-count">${gpus.length}</span> <span id="ov-gpu-avg" style="font-size:.9rem;font-weight:600;color:var(--text2)">张 · 均载 ${avgGpu}%</span></div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-gpu-bar" style="width:${avgGpu}%;background:var(--grad-gpu)"></div></div>
      <div class="metric-sub" id="ov-gpu-sub">${esc(gpuNames || '未检测到 GPU')}</div>
    </div>
    <div class="card metric-card theme-load anim-enter" style="--stagger:4">
      <div class="metric-top"><span class="metric-label">系统负载均值</span><span class="metric-icon-box ic-sky">${ICONS.load}</span></div>
      <div class="metric-value-sm mono" id="ov-load-val">${d.cpu.load_avg.map(v => Number(v).toFixed(2)).join(' / ')}</div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-load-bar" style="width:${loadPct}%;background:var(--grad-load)"></div></div>
      <div class="metric-sub" id="ov-load-sub">1 / 5 / 15 分钟平均负载</div>
    </div>
  </div>`;
}

function gpuStatusInfo(g) {
  if (g.temperature !== null && g.temperature > 80) return { cls: 'hot', label: '高温警戒' };
  if (g.utilization > 10 || (g.processes && g.processes.length > 0)) return { cls: 'busy', label: '计算运行中' };
  return { cls: 'idle', label: '空闲待命' };
}

function gpuSectionHTML(d) {
  if (!d.gpus || d.gpus.length === 0) {
    return `<div class="section anim-enter" style="--stagger:5">
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.gpu}</span>GPU 使用情况</h2><span class="section-line"></span></div>
      <div class="card">${emptyStateHTML('未检测到 NVIDIA GPU', '该节点没有可用的 NVIDIA 显卡或驱动未就绪')}</div>
    </div>`;
  }
  const history = d.history || [];
  return `<div class="section">
    <div class="section-head anim-enter" style="--stagger:5">
      <h2 class="section-title"><span class="section-icon">${ICONS.gpu}</span>GPU 使用情况</h2>
      <span class="count-pill num">${d.gpus.length} 张</span>
      <span id="gpu-cuda-copy-wrap">${freeGpuButtonHTML(d.gpus)}</span>
      <span class="section-line"></span>
    </div>
    <div class="gpu-grid">${d.gpus.map((g, i) => gpuCardHTML(g, i, history)).join('')}</div>
  </div>`;
}

function procTypeBadgeHTML(type) {
  if (!type || type === 'compute') return '';
  const text = type === 'graphics' ? '图形' : '计算+图形';
  return `<span class="proc-type-pill gfx">${text}</span>`;
}

function gpuProcRowsHTML(procs, gpuIdx) {
  if (!procs || procs.length === 0) {
    return `<tr><td colspan="4">${emptyStateHTML('暂无 GPU 进程', '该卡当前没有运行中的计算或图形任务')}</td></tr>`;
  }
  return procs.map((p, rowIdx) => {
    const cmdKey = `gpu-${gpuIdx}-${p.pid}`;
    const expCls = expandedCmdKeys.has(cmdKey) ? ' expanded' : '';
    const cwdHtml = p.cwd
      ? `<span class="cwd-pill mono" title="点击复制完整目录: ${esc(p.cwd)}" data-copy="${esc(p.cwd)}" data-copy-label="工作目录">📁 ${esc(shortCwd(p.cwd))}</span>`
      : '';
    const typeHtml = procTypeBadgeHTML(p.type);
    const metaRow = (cwdHtml || typeHtml) ? `<div class="cmd-meta-row">${typeHtml}${cwdHtml}</div>` : '';
    return `<tr>
      <td><span class="user-badge ${userColorClass(p.user)}">${esc(p.user)}</span></td>
      <td class="mono"><span class="copyable" title="点击复制 PID" data-copy="${p.pid}" data-copy-label="PID ${p.pid}">${p.pid}</span></td>
      <td class="mono" style="font-weight:600;color:var(--text);white-space:nowrap">${p.gpu_memory} MiB<div id="gpu-proc-cpu-${gpuIdx}-${p.pid}-${rowIdx}" style="font-size:.67rem;color:var(--text3);font-weight:500">CPU ${Number(p.cpu_percent || 0).toFixed(0)}%</div></td>
      <td><div class="cmd-wrap">${metaRow}<div class="cmd-cell mono${expCls}" data-cmd-key="${esc(cmdKey)}" title="${esc(p.command)}">${esc(shortCmd(p.command))}</div></div></td>
    </tr>`;
  }).join('');
}

function gpuCardHTML(g, arrIdx, history = []) {
  const util = clampPct(g.utilization);
  const mp = g.memory_total > 0 ? clampPct(Math.round(g.memory_used / g.memory_total * 100)) : 0;
  const st = gpuStatusInfo(g);

  const hasTemp = g.temperature !== null && g.temperature !== undefined;
  const tc = !hasTemp ? 'var(--text3)' : g.temperature > 80 ? 'var(--danger)' : g.temperature > 65 ? 'var(--warn)' : 'var(--success)';
  const tempText = hasTemp ? `${g.temperature}°C` : 'N/A';
  const tempPct = hasTemp ? clampPct(Math.round(g.temperature / 95 * 100)) : 0;

  const hasFan = g.fan_speed !== null && g.fan_speed !== undefined;
  const fanText = hasFan ? `${g.fan_speed}%` : 'N/A';
  const fanPct = hasFan ? clampPct(g.fan_speed) : 0;

  const hasPwr = g.power_draw !== null && g.power_draw !== undefined;
  const pwrText = hasPwr ? `${Math.round(g.power_draw)}W / ${g.power_limit ? Math.round(g.power_limit) + 'W' : 'N/A'}` : 'N/A';
  const pwrPct = hasPwr && g.power_limit > 0 ? clampPct(Math.round(g.power_draw / g.power_limit * 100)) : 0;

  const gpuHist = history.map(h => {
    const found = (h.gpus || []).find(item => item.index === g.index);
    return found ? found.util : 0;
  });

  return `<div class="card gpu-card anim-enter" style="--stagger:${6 + arrIdx}">
    <div class="gpu-card-head">
      <div class="gpu-head-left">
        <h3>${esc(g.name.replace('NVIDIA ', ''))}</h3>
        <span class="gpu-status-pill ${st.cls}" id="gpu-status-${g.index}">${st.label}</span>
      </div>
      <span class="gpu-idx">GPU ${g.index}</span>
    </div>
    <div class="gpu-body">
      <div class="gpu-gauge">${gaugeHTML(util, 126, g.index)}</div>
      <div class="gpu-stats">
        <div class="gpu-stat">
          <div class="gpu-stat-top">
            <span class="gpu-stat-left">${ICONS.temp}核心温度</span>
            <span class="s-val mono" id="gpu-temp-${g.index}" style="color:${tc}">${tempText}</span>
          </div>
          <div class="stat-mini-bar"><div class="stat-mini-fill" id="gpu-temp-bar-${g.index}" style="width:${tempPct}%;background:${tc}"></div></div>
        </div>
        <div class="gpu-stat">
          <div class="gpu-stat-top">
            <span class="gpu-stat-left">${ICONS.fan}风扇转速</span>
            <span class="s-val mono" id="gpu-fan-${g.index}">${fanText}</span>
          </div>
          <div class="stat-mini-bar"><div class="stat-mini-fill" id="gpu-fan-bar-${g.index}" style="width:${fanPct}%;background:${hasFan ? 'linear-gradient(90deg,#38bdf8,#0284c7)' : 'var(--text3)'}"></div></div>
        </div>
        <div class="gpu-stat">
          <div class="gpu-stat-top">
            <span class="gpu-stat-left">${ICONS.power}实时功耗</span>
            <span class="s-val mono" id="gpu-power-${g.index}">${pwrText}</span>
          </div>
          <div class="stat-mini-bar"><div class="stat-mini-fill" id="gpu-power-bar-${g.index}" style="width:${pwrPct}%;background:${hasPwr ? grad(pwrPct) : 'var(--text3)'}"></div></div>
        </div>
      </div>
    </div>
    <div class="gpu-mem">
      <div class="gpu-mem-header"><span class="l">显存占用</span><span class="r mono" id="gpu-mem-text-${g.index}">${g.memory_used} / ${g.memory_total} MiB (${mp}%)</span></div>
      <div class="pbar"><div class="pbar-fill" id="gpu-mem-bar-${g.index}" style="width:${mp}%;background:${grad(mp)}"></div></div>
    </div>
    <div class="gpu-spark-wrap">
      <div class="gpu-spark-head"><span>算力利用率趋势 (最近 <span id="gpu-spark-count-${g.index}">${Math.max(1, gpuHist.length)}</span> 次采样)</span><span class="gpu-trend-axis-note">横轴：采样时间　·　纵轴：利用率 %</span></div>
      <div class="gpu-spark-box" id="gpu-spark-box-${g.index}">${gpuTrendChartSVG(g.index, gpuHist, history.map(h => h.ts || h.t || ''))}</div>
    </div>
    <div class="gpu-procs">
      <h4><span>运行中的 GPU 进程 (<span id="gpu-proc-count-${g.index}">${g.processes.length}</span>)</span><span style="font-weight:500;text-transform:none;letter-spacing:0">点击目录可复制 · 点击命令展开</span></h4>
      <div class="table-scroll">
        <table class="proc-table"><thead><tr><th>用户</th><th>PID</th><th>显存 / CPU</th><th>任务命令与目录</th></tr></thead>
        <tbody id="gpu-proc-tbody-${g.index}">${gpuProcRowsHTML(g.processes, g.index)}</tbody></table>
      </div>
    </div>
  </div>`;
}

function sysAndDiskHTML(d, disks) {
  const history = d.history || [];
  const net = d.network || { rx_bps: 0, tx_bps: 0 };
  const cpuPct = clampPct(d.cpu.usage);
  const memPct = clampPct(d.memory.percent);
  const swapPct = clampPct(d.swap.percent);

  const diskHtml = disks.length
    ? disks.map((dk, i) => {
        const dp = clampPct(dk.percent);
        return `<div class="disk-item">
          <div class="disk-header">
            <span class="disk-device mono">${esc(dk.device.replace('/dev/', ''))}</span>
            <span class="disk-mount mono" title="${esc(dk.mount)}">${esc(dk.mount)}</span>
          </div>
          <div class="pbar"><div class="pbar-fill" id="disk-bar-${i}" style="width:${dp}%;background:${grad(dp)}"></div></div>
          <div class="disk-detail num" id="disk-detail-${i}"><span>已用 ${fmtB(dk.used)} / ${fmtB(dk.total)}</span><span>可用 ${fmtB(dk.free)} (${dp}%)</span></div>
        </div>`;
      }).join('')
    : emptyStateHTML('暂无磁盘数据', '该节点未返回可用的挂载点信息');

  return `<div class="sys-disk-grid">
    <div class="section anim-enter" style="margin-bottom:0;--stagger:8">
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.cpu}</span>系统资源与网络</h2><span class="section-line"></span></div>
      <div class="card">
        ${pbarHTML('CPU 使用率', cpuPct, cpuPct.toFixed(1) + '%', 'sys-cpu')}
        ${pbarHTML('物理内存', memPct, fmtB(d.memory.used) + ' / ' + fmtB(d.memory.total), 'sys-mem')}
        ${pbarHTML('Swap 交换分区', swapPct, fmtB(d.swap.used) + ' / ' + fmtB(d.swap.total), 'sys-swap')}
        <div class="load-avg">
          <div class="load-item"><div class="load-val mono" id="sys-load-1">${Number(d.cpu.load_avg[0]).toFixed(2)}</div><div class="load-label">1 分钟负载</div></div>
          <div class="load-item"><div class="load-val mono" id="sys-load-5">${Number(d.cpu.load_avg[1]).toFixed(2)}</div><div class="load-label">5 分钟负载</div></div>
          <div class="load-item"><div class="load-val mono" id="sys-load-15">${Number(d.cpu.load_avg[2]).toFixed(2)}</div><div class="load-label">15 分钟负载</div></div>
        </div>
        <div class="net-box">
          <div class="net-rates">
            <div class="net-rate-item"><span class="net-rate-lbl">网络接收 (RX)</span><span class="net-rate-val mono net-rx" id="sys-net-rx">${fmtRate(net.rx_bps)}</span></div>
            <div class="net-rate-item"><span class="net-rate-lbl">网络发送 (TX)</span><span class="net-rate-val mono net-tx" id="sys-net-tx">${fmtRate(net.tx_bps)}</span></div>
          </div>
          <div class="net-spark-wrap">
            <span class="net-peak mono" id="sys-net-peak">峰值 ${fmtRate(history.length ? Math.max(...history.map(h => (h.rx_bps || 0) + (h.tx_bps || 0))) : (net.rx_bps + net.tx_bps))}</span>
            <div class="sparkline-box" style="width:140px;height:32px">${sparklineSVG('sys-net-spark', history.map(h => (h.rx_bps || 0) + (h.tx_bps || 0)), '#059669', null, 140, 32)}</div>
          </div>
        </div>
      </div>
    </div>
    <div class="section anim-enter" style="margin-bottom:0;--stagger:9">
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.disk}</span>磁盘存储</h2><span class="count-pill num">${disks.length} 个分区</span><span class="section-line"></span></div>
      <div class="card"><div class="disk-list">${diskHtml}</div></div>
    </div>
  </div>`;
}

function userRowsHTML(list) {
  return list.map((u, i) => {
    const cmdKey = `user-${u.name}-${u.tty}`;
    const expCls = expandedCmdKeys.has(cmdKey) ? ' expanded' : '';
    return `<tr>
      <td><span class="user-badge ${userColorClass(u.name)}">${esc(u.name)}</span></td>
      <td><span class="tty-pill mono">${esc(u.tty)}</span></td>
      <td class="mono" style="font-size:.76rem">${esc(u.from || '-')}</td>
      <td class="num">${esc(u.login || '-')}</td>
      <td class="mono" id="user-idle-${i}" style="font-size:.76rem">${esc(u.idle || '-')}</td>
      <td class="cmd-cell mono${expCls}" id="user-what-${i}" data-cmd-key="${esc(cmdKey)}" title="${esc(u.what)}" style="max-width:340px">${esc(u.what || '-')}</td>
    </tr>`;
  }).join('');
}

function usersHTML(d, animate = false) {
  const list = d.users || [];
  const animAttr = animate ? ' class="section anim-enter" style="--stagger:10"' : ' class="section"';
  if (list.length === 0) {
    return `<div${animAttr}>
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.users}</span>在线用户</h2><span class="section-line"></span></div>
      <div class="card text-center text-muted" style="padding:1.6rem">当前无在线用户</div>
    </div>`;
  }
  return `<div${animAttr}>
    <div class="section-head">
      <h2 class="section-title"><span class="section-icon">${ICONS.users}</span>在线用户</h2>
      <span class="count-pill num" id="users-count">${list.length} 个会话</span>
      <span class="section-line"></span>
    </div>
    <div class="card users-card"><div class="table-scroll"><table class="users-table">
      <thead><tr><th>用户</th><th>终端</th><th>来源 / 会话</th><th>登录时间</th><th>空闲</th><th>当前任务</th></tr></thead>
      <tbody id="users-tbody">${userRowsHTML(list)}</tbody>
    </table></div></div>
  </div>`;
}

function gaugeStroke(pct) {
  return pct > 80 ? 'url(#gaugeGradDanger)' : pct > 50 ? 'url(#gaugeGradWarn)' : 'url(#gaugeGradSuccess)';
}

function gaugeHTML(pct, size, idx) {
  const clamped = clampPct(pct);
  const r = size / 2 - 13, c = 2 * Math.PI * r;
  const off = c * (1 - clamped / 100);
  const color = gaugeStroke(clamped);
  return `<svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}">
    <circle cx="${size/2}" cy="${size/2}" r="${r + 6}" fill="none" stroke="rgba(148,163,184,0.18)" stroke-width="1" stroke-dasharray="2 4"/>
    <circle cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="#e2e8f0" stroke-width="10"/>
    <circle id="gpu-gauge-arc-${idx}" cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="${color}" stroke-width="10"
      stroke-dasharray="${c}" stroke-dashoffset="${off}" transform="rotate(-90 ${size/2} ${size/2})"
      stroke-linecap="round" style="transition:stroke-dashoffset .75s cubic-bezier(.4,0,.2,1);filter:drop-shadow(0 2px 6px rgba(15,23,42,0.12))"/>
    <text id="gpu-gauge-pct-${idx}" x="${size/2}" y="${size/2 - 3}" text-anchor="middle" fill="#0f172a" font-size="22" font-weight="800">${clamped}%</text>
    <text x="${size/2}" y="${size/2 + 16}" text-anchor="middle" fill="#64748b" font-size="10.5" font-weight="600">GPU 利用率</text>
  </svg>`;
}

function pbarHTML(label, pct, detail, idPrefix) {
  const cp = clampPct(pct);
  return `<div class="pbar-wrap"><div class="pbar-header"><span class="l">${label}</span><span class="r mono" id="${idPrefix}-detail">${detail}</span></div>
    <div class="pbar"><div class="pbar-fill" id="${idPrefix}-bar" style="width:${cp}%;background:${grad(cp)}"></div></div></div>`;
}

function computeProcsSig(procs) {
  return (procs || []).map(p => `${p.pid}:${p.type || 'compute'}:${p.user}:${p.gpu_memory}:${p.cwd || ''}:${p.command}`).join('|');
}
function computeUsersStructSig(d) {
  return (d.users || []).map(u => `${u.name}:${u.tty}:${u.from}:${u.login}`).join('|');
}

function userColorClass(name) {
  let h = 0;
  for (let i = 0; i < (name || '').length; i++) h = (h * 31 + name.charCodeAt(i)) >>> 0;
  return 'ub-' + (h % 6);
}

function grad(p) { return p > 80 ? 'var(--grad-d)' : p > 60 ? 'var(--grad-w)' : 'var(--grad-s)'; }
function fmtB(b) {
  if (!b || b <= 0 || !Number.isFinite(Number(b))) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB'];
  const i = Math.min(u.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
  return (b / Math.pow(1024, i)).toFixed(1) + ' ' + u[i];
}
function fmtRate(bps) {
  if (!bps || bps <= 0 || !Number.isFinite(Number(bps))) return '0 B/s';
  return fmtB(bps) + '/s';
}
function fmtMiB(mib) {
  const n = Number(mib);
  if (!n || n <= 0 || !Number.isFinite(n)) return '0 MiB';
  return fmtB(n * 1024 * 1024);
}
// ============ 单机页底部：历史趋势（坐标轴图表 + 数据表格） ============
const HIST_SERIES = [
  { key: 'cpu', label: 'CPU 使用率', color: 'var(--series-cpu)' },
  { key: 'mem', label: '内存使用率', color: 'var(--series-mem)' },
  { key: 'gpu', label: 'GPU 平均利用率', color: 'var(--series-gpu)' },
];

const HIST_COLS = [
  { key: 'cpu', label: 'CPU %', fmt: v => v.toFixed(1) },
  { key: 'mem', label: '内存 %', fmt: v => v.toFixed(1) },
  { key: 'gpu', label: 'GPU 均值 %', fmt: v => v.toFixed(1) },
  { key: 'temp', label: 'GPU 最高 °C', fmt: v => v === null ? 'N/A' : v.toFixed(0) },
  { key: 'rx', label: '下行', fmt: fmtRate },
  { key: 'tx', label: '上行', fmt: fmtRate },
];

function historySectionHTML(d) {
  const name = esc((d && d.name) || '');
  return `<div class="section anim-enter hist-section" id="hist-section" style="--stagger:9">
    <div class="section-head">
      <h2 class="section-title"><span class="section-icon">${ICONS.load}</span>历史趋势 · ${name}</h2>
      <span class="count-pill num" id="hist-count">--</span>
      <span class="section-line"></span>
    </div>
    <div class="hist-controls">
      <span class="hist-label">时间范围</span>
      <button class="hist-range ${historyHours === 1 ? 'active' : ''}" data-hist-hours="1">1 小时</button>
      <button class="hist-range ${historyHours === 6 ? 'active' : ''}" data-hist-hours="6">6 小时</button>
      <button class="hist-range ${historyHours === 24 ? 'active' : ''}" data-hist-hours="24">24 小时</button>
      <button class="hist-range ${historyHours === 72 ? 'active' : ''}" data-hist-hours="72">近 3 天</button>
      <button class="hist-range ${historyHours === 168 ? 'active' : ''}" data-hist-hours="168">近 7 天</button>
      <button class="hist-range ${historyHours === 360 ? 'active' : ''}" data-hist-hours="360">近 15 天</button>
      <span class="hist-hint">X 轴：采集时间　·　Y 轴：利用率 (%)　·　本地 SQLite，默认保留 15 天</span>
    </div>
    <div class="hist-chart-stage">
      <div class="hist-chart-wrap range-loading-host" id="hist-chart" aria-busy="true">${rangeLoadingHTML('正在加载历史数据...')}</div>
      <div class="hist-crosshair" id="hist-crosshair"></div>
      <div class="hist-tooltip" id="hist-tooltip"></div>
    </div>
  </div>`;
}


const EMPTY_ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="14" rx="2"/><path d="M3 10h18M8 14h3M15 14h2"/></svg>';

function emptyStateHTML(title, hint) {
  return `<div class="empty-state">${EMPTY_ICON}<span class="empty-title">${esc(title)}</span>${hint ? `<span>${esc(hint)}</span>` : ''}</div>`;
}

function fmtHistoryTime(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts));
  return isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', {
    hour12: false, month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit'
  });
}

function formatAxisTime(ts) {
  const d = new Date(Number(ts));
  if (isNaN(d.getTime())) return '';
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  const ss = String(d.getSeconds()).padStart(2, '0');
  return `${hh}:${mm}:${ss}`;
}

function formatAxisDateTime(ts) {
  const d = new Date(Number(ts));
  if (isNaN(d.getTime())) return '';
  const mo = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  const hh = String(d.getHours()).padStart(2, '0');
  const mm = String(d.getMinutes()).padStart(2, '0');
  return `${mo}/${day} ${hh}:${mm}`;
}

function downsamplePoints(points, max) {
  if (!points || points.length <= max) return points || [];
  const step = Math.ceil(points.length / max);
  return points.filter((_, i) => i % step === 0 || i === points.length - 1);
}

function historyRowValues(p) {
  const gs = p.gpus || [];
  const util = gs.length
    ? gs.reduce((a, g) => a + (Number(g.util) || 0), 0) / gs.length : 0;
  const temps = gs.map(g => Number(g.temp)).filter(Number.isFinite);
  return {
    cpu: Number(p.cpu) || 0,
    mem: Number(p.mem) || 0,
    gpu: util,
    temp: temps.length ? Math.max(...temps) : null,
    rx: Number(p.rx_bps) || 0,
    tx: Number(p.tx_bps) || 0,
  };
}

function renderHistoryChart(points) {
  const W = 900, H = 280;
  const m = { l: 62, r: 20, t: 18, b: 50 };
  const pw = W - m.l - m.r;
  const ph = H - m.t - m.b;
  const enriched = points.map(p => ({
    ts: p.ts_ms, cpu: Number(p.cpu) || 0, mem: Number(p.mem) || 0,
    gpu: historyRowValues(p).gpu,
  }));
  const n = enriched.length;
  lastChartPoints = enriched;
  const xAt = i => m.l + (n === 1 ? pw / 2 : (i / (n - 1)) * pw);
  const yAt = v => m.t + ph - (Math.max(0, Math.min(100, v)) / 100) * ph;

  const yTicks = [0, 25, 50, 75, 100];
  const hGrid = yTicks.map(v => `
    <line x1="${m.l}" y1="${yAt(v)}" x2="${m.l + pw}" y2="${yAt(v)}" style="stroke:var(--grid-line)" stroke-width="1"/>
    <text x="${m.l - 10}" y="${yAt(v) + 4}" text-anchor="end" class="hist-axis-text">${v}%</text>`).join('');

  const tickCount = Math.min(6, n);
  const vGrid = [];
  const xLabels = [];
  const axisLabel = historyHours >= 24 ? formatAxisDateTime : formatAxisTime;
  for (let i = 0; i < tickCount; i++) {
    const idx = tickCount === 1 ? 0 : Math.round(i * (n - 1) / (tickCount - 1));
    const x = xAt(idx);
    vGrid.push(`<line x1="${x}" y1="${m.t}" x2="${x}" y2="${m.t + ph}" style="stroke:var(--grid-line)" stroke-width="1" stroke-dasharray="4 4"/>`);
    xLabels.push(`<text x="${x}" y="${m.t + ph + 20}" text-anchor="middle" class="hist-axis-text">${esc(axisLabel(enriched[idx].ts))}</text>`);
  }

  const visibleSeries = HIST_SERIES.filter(s => !hiddenHistorySeries.has(s.key));
  const lines = visibleSeries.map(s => {
    const coords = enriched.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p[s.key]).toFixed(1)}`).join(' ');
    const dots = n <= 60 ? enriched.map((p, i) =>
      `<circle cx="${xAt(i).toFixed(1)}" cy="${yAt(p[s.key]).toFixed(1)}" r="2.4" style="fill:${s.color}"><title>${esc(fmtHistoryTime(p.ts))} · ${esc(s.label)} ${p[s.key].toFixed(1)}%</title></circle>`
    ).join('') : '';
    return `<polyline points="${coords}" fill="none" style="stroke:${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>${dots}`;
  }).join('');

  return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="历史利用率趋势图，横坐标为采集时间，纵坐标为百分比">
    <rect x="${m.l}" y="${m.t}" width="${pw}" height="${ph}" style="fill:var(--bg-subtle)"/>
    ${hGrid}${vGrid.join('')}
    <line x1="${m.l}" y1="${m.t + ph}" x2="${m.l + pw}" y2="${m.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    <line x1="${m.l}" y1="${m.t}" x2="${m.l}" y2="${m.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    ${lines}${xLabels.join('')}
    <text x="16" y="${m.t + ph / 2}" transform="rotate(-90 16 ${m.t + ph / 2})" text-anchor="middle" class="hist-axis-title">纵坐标 · 利用率 (%)</text>
    <text x="${m.l + pw / 2}" y="${H - 8}" text-anchor="middle" class="hist-axis-title">横坐标 · 采集时间</text>
  </svg>`;
}


var lastChartPoints = [];

function bindHistoryHover() {
  const wrap = document.getElementById('hist-chart');
  if (!wrap || wrap.dataset.hoverBound === '1') return;
  wrap.dataset.hoverBound = '1';
  wrap.addEventListener('mousemove', e => {
    const tooltip = document.getElementById('hist-tooltip');
    const cross = document.getElementById('hist-crosshair');
    const stage = wrap.parentElement;
    if (!tooltip || !cross || !stage || !lastChartPoints.length) return;
    const rect = wrap.getBoundingClientRect();
    if (!rect.width) return;
    const ratio = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
    const p = lastChartPoints[Math.round(ratio * (lastChartPoints.length - 1))];
    if (!p) return;
    const stageRect = stage.getBoundingClientRect();
    const x = e.clientX - stageRect.left;
    cross.style.left = x + 'px';
    cross.style.display = 'block';
    const rows = HIST_SERIES.filter(s => !hiddenHistorySeries.has(s.key)).map(s =>
      `<div class="tt-row"><span>${esc(s.label)}</span><b>${Number(p[s.key]).toFixed(1)}%</b></div>`
    ).join('');
    tooltip.innerHTML = `<b>${esc(fmtHistoryTime(p.ts))}</b>${rows}`;
    tooltip.style.display = 'block';
    tooltip.style.left = Math.max(0, Math.min(x + 10, stageRect.width - 180)) + 'px';
    tooltip.style.top = '12px';
  });
  wrap.addEventListener('mouseleave', () => {
    const tooltip = document.getElementById('hist-tooltip');
    const cross = document.getElementById('hist-crosshair');
    if (tooltip) tooltip.style.display = 'none';
    if (cross) cross.style.display = 'none';
  });
}

function historyLegendHTML() {
  const items = HIST_SERIES.map(s => {
    const hidden = hiddenHistorySeries.has(s.key);
    return `<button type="button" class="hist-legend-item${hidden ? ' is-hidden' : ''}" data-hist-series="${s.key}" aria-pressed="${!hidden}" title="点击${hidden ? '显示' : '隐藏'} ${esc(s.label)}">
      <i class="hist-swatch" style="background:${s.color}"></i>${esc(s.label)}<span class="hist-legend-state">${hidden ? '已隐藏' : '显示中'}</span>
    </button>`;
  }).join('');
  return '<div class="hist-legend">' + items + '<span class="hist-legend-hint">点击图例可切换曲线显示</span></div>';
}

function refreshHistoryChart() {
  const chartEl = document.getElementById('hist-chart');
  if (!chartEl || !lastHistoryPoints.length) return;
  chartEl.innerHTML = renderHistoryChart(downsamplePoints(lastHistoryPoints, 120)) + historyLegendHTML();
  bindHistoryHover();
}

function rangeLoadingHTML(message) {
  return `<div class="range-loading" role="status"><span class="spinner" aria-hidden="true"></span><span>${esc(message)}</span></div>`;
}

function clearRangeDisplay(kind) {
  if (kind === 'history') {
    lastHistoryPoints = [];
    lastChartPoints = [];
    setText('hist-count', '--');
    for (const id of ['hist-tooltip', 'hist-crosshair']) {
      const el = document.getElementById(id);
      if (el) {
        el.style.display = 'none';
        el.innerHTML = '';
      }
    }
  } else {
    lastGpuUsageItems = [];
    setText('gpu-usage-count', '--');
    setText('gpu-usage-summary', '');
  }
}

function showRangeLoading(kind) {
  clearRangeDisplay(kind);
  const box = document.getElementById(kind === 'history' ? 'hist-chart' : 'gpu-usage-table');
  if (!box) return;
  if (!box.style.minHeight) box.style.minHeight = Math.max(160, Math.ceil(box.getBoundingClientRect().height)) + 'px';
  box.classList.add('range-loading-host');
  delete box.dataset.rangeKey;
  if (box.getAttribute('aria-busy') !== 'true') {
    box.innerHTML = rangeLoadingHTML(kind === 'history' ? '正在加载历史数据...' : '正在加载 GPU 进程历史...');
  }
  box.setAttribute('aria-busy', 'true');
}

function finishRangeLoading(box, rangeKey) {
  if (!box) return;
  box.classList.remove('range-loading-host');
  box.style.minHeight = '';
  box.setAttribute('aria-busy', 'false');
  if (rangeKey !== undefined) box.dataset.rangeKey = rangeKey;
}

function showRangeError(kind, error) {
  clearRangeDisplay(kind);
  const box = document.getElementById(kind === 'history' ? 'hist-chart' : 'gpu-usage-table');
  if (!box) return;
  finishRangeLoading(box);
  delete box.dataset.rangeKey;
  let reason = '网络连接失败，请检查连接后重试';
  if (error && error.code === 'REQUEST_TIMEOUT') reason = '请求超时，请重试';
  else if (error && error.code === 'HTTP_ERROR') reason = '服务返回 HTTP ' + error.status;
  else if (error && error.code === 'INVALID_JSON') reason = '返回数据格式异常，请重试';
  box.innerHTML = '<div class="empty-state"><span class="empty-title">'
    + (kind === 'history' ? '历史图表读取失败' : 'GPU 进程历史读取失败')
    + '</span><span>' + esc(reason) + '</span><button type="button" class="hist-range" data-range-retry="'
    + kind + '">重试</button></div>';
}

function renderHistorySection(points, total, rangeKey) {
  const countEl = document.getElementById('hist-count');
  const chartEl = document.getElementById('hist-chart');
  clearRangeDisplay('history');
  finishRangeLoading(chartEl, rangeKey);
  if (countEl) countEl.textContent = (Number.isFinite(total) ? total : points.length) + ' 点';
  lastHistoryPoints = points;
  if (!points.length) {
    if (chartEl) chartEl.innerHTML = emptyStateHTML('该时间范围内暂无采样数据', '稍后再试，或切换到更长的时间范围');
    return;
  }
  if (chartEl) chartEl.innerHTML = renderHistoryChart(downsamplePoints(points, 120)) + historyLegendHTML();
  bindHistoryHover();
}

function gpuUsageSectionHTML(d) {
  return `<div class="section anim-enter" style="--stagger:6">
    <div class="section-head">
      <h2 class="section-title"><span class="section-icon">${ICONS.users}</span><span id="gpu-usage-title">近期 GPU 使用明细</span></h2>
      <div class="hist-range-group">
        <button class="hist-range ${gpuUsageHours === 1 ? 'active' : ''}" data-gpu-usage-hours="1">1 小时</button>
        <button class="hist-range ${gpuUsageHours === 6 ? 'active' : ''}" data-gpu-usage-hours="6">6 小时</button>
        <button class="hist-range ${gpuUsageHours === 24 ? 'active' : ''}" data-gpu-usage-hours="24">24 小时</button>
      </div>
      <span class="count-pill num" id="gpu-usage-count">--</span>
      <span class="section-line"></span>
    </div>
    <div class="card">
      <div class="gpu-usage-summary" id="gpu-usage-summary"></div>
      <div id="gpu-usage-table" class="range-loading-host" aria-busy="true">${rangeLoadingHTML('正在加载 GPU 进程历史...')}</div>
    </div>
  </div>`;
}

function fmtDuration(ms) {
  const s = Math.max(0, Math.round(Number(ms || 0) / 1000));
  if (s < 60) return s + ' 秒';
  if (s < 3600) return Math.floor(s / 60) + ' 分 ' + String(s % 60).padStart(2, '0') + ' 秒';
  return Math.floor(s / 3600) + ' 小时 ' + String(Math.floor(s % 3600 / 60)).padStart(2, '0') + ' 分';
}

function gpuUsageTableHTML(items, total, truncated) {
  if (!items.length) {
    return emptyStateHTML(
      `近 ${gpuUsageHours} 小时没有 GPU 进程记录`,
      '有任务运行后会自动按用户、命令与显存聚合'
    );
  }
  const rows = items.slice(0, 200).map(x => {
    const timeRange = esc(fmtEventClock(x.first_seen)) + ' ~ ' + esc(fmtEventClock(x.last_seen));
    const command = esc(x.command || '');
    const cwd = esc(x.cwd || '');
    return `<tr>
      <td class="mono" title="${timeRange}">${timeRange}</td>
      <td class="num">${x.gpu_index}</td>
      <td>${esc(x.user || 'unknown')}</td>
      <td class="mono">${x.pid}</td>
      <td>
        <div class="gpu-usage-cmd mono copyable" data-copy="${command}" data-copy-label="命令" title="${command}">${command || '-'}</div>
        ${cwd ? `<div class="gpu-usage-cwd mono copyable" data-copy="${cwd}" data-copy-label="工作目录" title="${cwd}">${cwd}</div>` : ''}
      </td>
      <td class="num">${fmtMiB(x.peak_gpu_mem)}<span class="gpu-usage-sub"> / ${fmtMiB(x.last_gpu_mem)}</span></td>
      <td class="num">${fmtDuration(x.duration_ms)}</td>
      <td>${esc(x.type || 'compute')}<span class="gpu-usage-sub"> · ${x.samples} 次</span></td>
    </tr>`;
  }).join('');
  const totalCount = Number.isFinite(total) ? Math.max(items.length, total) : items.length;
  const displayed = Math.min(200, items.length);
  const more = truncated || totalCount > displayed
    ? `<div class="gpu-usage-more">仅显示最近 ${displayed} 条，共 ${totalCount} 条${truncated && !Number.isFinite(total) ? '（服务端结果已截断）' : ''}</div>` : '';
  return `<div class="hist-table-scroll"><table class="hist-table gpu-usage-table"><thead><tr>
    <th>时间段</th><th class="num">GPU</th><th>用户</th><th class="num">PID</th>
    <th>命令 / 工作目录</th><th class="num">显存峰值 / 末次</th><th class="num">持续</th><th>类型 / 采样</th>
  </tr></thead><tbody>${rows}</tbody></table></div>${more}`;
}

function renderGpuUsage(items, total, truncated, rangeKey) {
  finishRangeLoading(document.getElementById('gpu-usage-table'), rangeKey);
  lastGpuUsageItems = items || [];
  const totalCount = Number.isFinite(total) ? Math.max(lastGpuUsageItems.length, total) : lastGpuUsageItems.length;
  setText('gpu-usage-title', '近期 GPU 使用明细');
  setText('gpu-usage-count', totalCount + ' 条');
  if (!lastGpuUsageItems.length) {
    setText('gpu-usage-summary', '当前时间范围内没有 GPU 进程记录');
    setHTMLIfChanged('gpu-usage-table', gpuUsageTableHTML([]));
    return;
  }
  const users = new Set(lastGpuUsageItems.map(x => x.user));
  const peak = lastGpuUsageItems.reduce((a, x) => Math.max(a, x.peak_gpu_mem || 0), 0);
  const scope = truncated || totalCount > lastGpuUsageItems.length ? '个已载入任务' : '个任务';
  setText('gpu-usage-summary',
    `${lastGpuUsageItems.length} ${scope} · ${users.size} 位用户 · 峰值显存 ${fmtMiB(peak)}`);
  setHTMLIfChanged('gpu-usage-table', gpuUsageTableHTML(lastGpuUsageItems, total, truncated));
}

async function loadGpuUsage(force) {
  if (current === OVERVIEW_ID) return;
  const box = document.getElementById('gpu-usage-table');
  if (!box) return;
  const node = current, hours = gpuUsageHours, epoch = switchEpoch, version = gpuUsageRangeVersion;
  const key = node + '|' + hours + '|' + epoch + '|' + version;
  const cacheKey = node + '|' + hours;
  if (gpuUsageRequest && gpuUsageRequest.key !== key) abortRangeRequest('gpuUsage');
  if ((gpuUsageRequest && gpuUsageRequest.key === key) || gpuUsageLoading === key) {
    if (box.dataset.rangeKey !== key) showRangeLoading('gpuUsage');
    return;
  }
  const cached = gpuUsageResponseCache.get(cacheKey);
  const cacheFresh = cached && Date.now() - cached.at < 25000;
  if (cacheFresh) {
    renderGpuUsage(cached.payload.items || [], cached.payload.total, cached.payload.truncated, key);
    if (!force) return;
  }
  if (!force && box.dataset.rangeKey === key && key === lastGpuUsageKey && Date.now() - lastGpuUsageAt < 25000) return;
  if (box.dataset.rangeKey !== key) showRangeLoading('gpuUsage');
  const isCurrent = () => current === node && gpuUsageHours === hours
    && switchEpoch === epoch && gpuUsageRangeVersion === version;
  gpuUsageLoading = key;
  lastGpuUsageKey = key;
  lastGpuUsageAt = Date.now();
  const controller = new AbortController();
  const activeRequest = { key, controller };
  gpuUsageRequest = activeRequest;
  try {
    const payload = await apiFetchJson('/api/gpu-usage/' + encodeURIComponent(node) + '?hours=' + hours, {
      signal: controller.signal, timeoutMs: RANGE_REQUEST_TIMEOUT_MS, timeoutToast: false,
    });
    if (!payload || !Array.isArray(payload.items)) throw apiError('返回数据格式异常', 'INVALID_JSON');
    if (!controller.signal.aborted) rememberRangeResponse(gpuUsageResponseCache, cacheKey, payload);
    if (isCurrent()) renderGpuUsage(payload.items || [], payload.total, payload.truncated, key);
  } catch (error) {
    if (!isCurrent()) return;
    showRangeError('gpuUsage', error);
  } finally {
    if (gpuUsageLoading === key) gpuUsageLoading = '';
    if (gpuUsageRequest === activeRequest) gpuUsageRequest = null;
  }
}

async function loadHistory(force) {
  if (current === OVERVIEW_ID) return;
  if (!document.getElementById('hist-section')) return;
  const chart = document.getElementById('hist-chart');
  if (!chart) return;
  const node = current, hours = historyHours, epoch = switchEpoch, version = historyRangeVersion;
  const key = node + '|' + hours + '|' + epoch + '|' + version;
  const cacheKey = node + '|' + hours;
  if (historyRequest && historyRequest.key !== key) abortRangeRequest('history');
  if ((historyRequest && historyRequest.key === key) || historyLoading === key) {
    if (chart.dataset.rangeKey !== key) showRangeLoading('history');
    return;
  }
  const cached = historyResponseCache.get(cacheKey);
  const cacheFresh = cached && Date.now() - cached.at < 25000;
  if (cacheFresh) {
    renderHistorySection(cached.payload.points || [], cached.payload.total, key);
    if (!force) return;
  }
  if (!force && chart.dataset.rangeKey === key && key === lastHistoryKey && Date.now() - lastHistoryAt < 25000) return;
  if (chart.dataset.rangeKey !== key) showRangeLoading('history');
  const isCurrent = () => current === node && historyHours === hours
    && switchEpoch === epoch && historyRangeVersion === version;
  historyLoading = key;
  lastHistoryKey = key;
  lastHistoryAt = Date.now();
  const controller = new AbortController();
  const activeRequest = { key, controller };
  historyRequest = activeRequest;
  try {
    const payload = await apiFetchJson('/api/history/' + encodeURIComponent(node) + '?hours=' + hours, {
      signal: controller.signal, timeoutMs: RANGE_REQUEST_TIMEOUT_MS, timeoutToast: false,
    });
    if (!payload || !Array.isArray(payload.points)) throw apiError('返回数据格式异常', 'INVALID_JSON');
    if (!controller.signal.aborted) rememberRangeResponse(historyResponseCache, cacheKey, payload);
    if (isCurrent()) renderHistorySection(payload.points || [], payload.total, key);
  } catch (error) {
    if (!isCurrent()) return;
    showRangeError('history', error);
  } finally {
    if (historyLoading === key) historyLoading = '';
    if (historyRequest === activeRequest) historyRequest = null;
  }
}

function abortRangeRequest(kind) {
  const active = kind === 'history' ? historyRequest : gpuUsageRequest;
  if (active) active.controller.abort();
  if (kind === 'history') historyRequest = null;
  else gpuUsageRequest = null;
}

function rememberRangeResponse(cache, key, payload) {
  cache.delete(key);
  cache.set(key, { at: Date.now(), payload });
  while (cache.size > 48) cache.delete(cache.keys().next().value);
}

function esc(s) {
  if (s === null || s === undefined) return '';
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
function shortCmd(cmd) {
  if (!cmd) return '';
  const parts = cmd.split(/\s+/);
  const exe = parts[0].split('/').pop();
  return [exe, ...parts.slice(1)].join(' ');
}
function loadingHTML() {
  return `<div class="state-container">
    <div class="state-card">
      <div class="radar-wrap">
        <div class="radar-ring"></div>
        <div class="spinner"></div>
      </div>
      <div class="state-title">正在连接服务器...</div>
      <div class="state-desc">正在通过 SSH 获取实时监控数据</div>
    </div>
  </div>`;
}
function offlineHTML(d) {
  const isProbing = probing.has(d.server_id);
  return `<div class="state-container">
    <div class="state-card">
      <div class="state-icon-box">${ICONS.offline}</div>
      <div class="state-title">${esc(d.name)} 当前离线</div>
      <div class="state-desc">节点 <span class="mono copyable" data-copy="${esc(d.host)}" data-copy-label="IP">${esc(d.host)}</span> 暂时无法连接${d.error ? `<div class="state-err-box mono">${esc(d.error)}</div>` : '<br>请检查服务器电源和网络连接'}</div>
      <button class="probe-btn ripple-btn" id="probeBtn-${esc(d.server_id)}" data-probe-server="${esc(d.server_id)}" ${isProbing ? 'disabled' : ''}>
        ${isProbing ? '正在探测...' : '↻ 重新探测连接'}
      </button>
    </div>
  </div>`;
}
