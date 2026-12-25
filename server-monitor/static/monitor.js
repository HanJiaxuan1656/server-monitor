const nativeFetch = window.fetch.bind(window);
const OFFLINE_RETRY_SEC = Number((document.querySelector('meta[name="offline-retry"]') || {}).content) || 30;
const GPU_TEMP_THRESHOLD = Number((document.querySelector('meta[name="gpu-temp-threshold"]') || {}).content) || 80;
let eventsOpen = false;
let eventsPromise = null;
let lastEventsSnapshot = null;

// Keep missing/invalid readings distinct from a measured zero.
function metricValue(value, valid = true) {
  if (valid === false || value === null || value === undefined || value === '' || typeof value === 'boolean') return null;
  const number = Number(value);
  return Number.isFinite(number) && number >= 0 ? number : null;
}
function percentText(value) {
  const number = metricValue(value);
  return number === null ? '未知' : number + '%';
}
function gpuMemoryPercent(gpu) {
  const used = metricValue(gpu.memory_used, gpu.memory_valid);
  const total = metricValue(gpu.memory_total, gpu.memory_valid);
  return used === null || total === null || total <= 0 || used > total ? null : Math.round(used / total * 100);
}
function gpuMemoryText(gpu) {
  const pct = gpuMemoryPercent(gpu);
  return pct === null ? '未知' : `${gpu.memory_used} / ${gpu.memory_total} MiB (${pct}%)`;
}
function meanMetric(values) {
  const valid = values.map(value => metricValue(value)).filter(value => value !== null);
  return valid.length ? valid.reduce((sum, value) => sum + value, 0) / valid.length : null;
}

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
  const all = payload.panelEvents || payload.events;
  const unreadList = all.filter(e => !Number(e.acknowledged));
  const events = unreadList.length ? unreadList : all.slice(0, 5);
  const unread = Number.isSafeInteger(payload.unread) && payload.unread >= 0
    ? payload.unread : 0;
  const availability = document.getElementById('alertAvailability');
  const ack = document.getElementById('alertAckBtn');
  if (availability) availability.textContent = unread > unreadList.length
    ? `本次仅显示 ${unreadList.length} 条未读，确认后可继续查看其余告警` : '';
  if (ack) ack.disabled = false;
  // Preserve the full response, not just the panel's filtered unread list.
  lastEventsSnapshot = payload;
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

async function refreshEvents(options = {}) {
  if (eventsRequest) {
    if (!options.afterAck) return eventsPromise || false;
    // A read started before the acknowledgement can still contain unread rows.
    eventsRequest.abort();
  }
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) controller.abort();
    else options.signal.addEventListener('abort', cancel, { once: true });
  }
  eventsRequest = controller;
  const operation = (async () => {
  try {
    const payload = await apiFetchJson('/api/events?limit=2000', { signal: controller.signal });
    if (controller.signal.aborted) return false;
    if (!payload || !Array.isArray(payload.events)
        || !Number.isSafeInteger(payload.unread) || payload.unread < 0
        || payload.events.some(event => !event || typeof event !== 'object')) {
      throw apiError('告警数据格式异常', 'INVALID_JSON');
    }
    // Recent acknowledged rows may otherwise permanently hide older unread alerts.
    const shown = payload.events.filter(e => !Number(e.acknowledged)).length;
    if (shown < Math.min(2000, payload.unread)) {
      const panel = await apiFetchJson('/api/events?limit=2000&unread=1', { signal: controller.signal });
      if (controller.signal.aborted) return false;
      if (!panel || !Array.isArray(panel.events) || !Number.isSafeInteger(panel.unread) || panel.unread < 0) {
        throw apiError('告警数据格式异常', 'INVALID_JSON');
      }
      if (panel.events.some(event => !event || typeof event !== 'object')) {
        throw apiError('告警数据格式异常', 'INVALID_JSON');
      }
      if (panel.unread) payload.panelEvents = panel.events;
      payload.unread = panel.unread;
    }
    renderEvents(payload);
    renderOverviewEvents(payload);
    return true;
  } catch (error) {
    if (!controller.signal.aborted && !(error && error.name === 'AbortError')) {
      showEventsUnavailable();
    }
    return false;
  } finally {
    if (options.signal) options.signal.removeEventListener('abort', cancel);
    if (eventsRequest === controller) { eventsRequest = null; eventsPromise = null; }
  }
  })();
  eventsPromise = operation;
  return operation;
}

function showEventsUnavailable() {
  const message = '告警数据暂不可用，正在保留最近一次成功结果';
  const availability = document.getElementById('alertAvailability');
  const ack = document.getElementById('alertAckBtn');
  if (availability) availability.textContent = message;
  if (ack) ack.disabled = true;
  if (!lastEventsSnapshot) {
    const list = document.getElementById('alertList');
    if (list) list.innerHTML = emptyStateHTML('告警数据暂不可用', '恢复连接后将自动重试');
    setHTMLIfChanged('fl-events-wrap', emptyStateHTML('告警数据暂不可用', '恢复连接后将自动重试'));
  }
}

function toggleAlertPanel(force) {
  const panel = document.getElementById('alertPanel');
  if (!panel) return;
  eventsOpen = typeof force === 'boolean' ? force : !eventsOpen;
  panel.classList.toggle('show', eventsOpen);
  if (eventsOpen) refreshEvents();
}

async function ackAllEvents() {
  if (!lastEventsSnapshot) {
    showEventsUnavailable();
    showToast('告警数据暂不可用，未能确认已读状态');
    return;
  }
  try {
    const displayed = lastEventsSnapshot.panelEvents || lastEventsSnapshot.events;
    const ids = displayed.filter(e => !Number(e.acknowledged)).map(e => e.id);
    if (ids.some(id => !Number.isSafeInteger(id) || id <= 0)) throw new Error('告警标识无效，请刷新页面');
    const payload = await apiFetchJson('/api/events/ack', {
      method: 'POST', timeoutToast: false, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids }),
    });
    if (!payload || !Number.isInteger(payload.acknowledged) || payload.acknowledged < 0) {
      throw apiError('返回数据格式异常', 'INVALID_JSON');
    }
    if (!await refreshEvents({ afterAck: true })) throw apiError('告警数据暂不可用，未能确认已读状态', 'STORAGE_UNAVAILABLE');
    showToast(lastEventsSnapshot.unread ? `本次已确认 ${payload.acknowledged} 条，仍有 ${lastEventsSnapshot.unread} 条未读` : '已全部标记为已读');
  } catch (error) {
    showToast('标记已读失败：' + (error.message || '请稍后重试'));
  }
}


const OVERVIEW_ID = '__overview__';
// 分析页不是节点，使用独立标识，避免与配置中的服务器 ID 冲突。
const ANALYSIS_ID = Symbol('gpu-analysis');
function isNodeView() { return current !== OVERVIEW_ID && current !== ANALYSIS_ID; }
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
let gpuUsageSort = 'time';
let gpuUsageLoading = '';
let gpuUsageRangeVersion = 0;
let lastGpuUsageKey = '';
let lastGpuUsageAt = 0;
let gpuUsageRequest = null;
const gpuUsageResponseCache = new Map();
let lastGpuUsageItems = [];
let servers = {};
let summaryRequestVersion = 0;
let summaryAppliedVersion = 0;
let hiddenSummaryUpdated = false;
let cache = {};
const detailResponseVersions = new Map();
let serviceInstance = null;
const retiredInstances = new Set();
let probing = new Set();
const nodeRefreshRequests = new Map();
const manualRefreshRequests = new Map();
const refreshQueryControllers = new Set();
const pageVisibleWaiters = new Set();
let isFetching = false;
let autoRefresh = true;
let pollIntervalMs = 1000;
let autoTimer = null;
const autoTimers = new Map();
const autoControllers = new Map();
let lastHistoryMeta = {};
let mainRequest = null;
let eventsRequest = null;
let pollingEpoch = 0;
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
  offline: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="1" y1="1" x2="23" y2="23"/><path d="M16.72 11.06A10.94 10.94 0 0 1 19 12.55"/><path d="M5 12.55a10.94 10.94 0 0 1 5.17-2.39"/><path d="M10.71 5.05A16 16 0 0 1 22.58 9"/><path d="M1.42 9a15.91 15.91 0 0 1 4.7-2.88"/><path d="M8.53 16.11a6 6 0 0 1 6.95 0"/><line x1="12" y1="20" x2="12.01" y2="20"/></svg>`,
  arrowDown: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="3" x2="12" y2="20"/><polyline points="5 13 12 20 19 13"/></svg>`,
  arrowUp: `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><line x1="12" y1="21" x2="12" y2="4"/><polyline points="5 11 12 4 19 11"/></svg>`
};

function bandFlowHTML(rx, tx, compact = false) {
  const cls = compact ? 'band-flow compact' : 'band-flow';
  return `<div class="${cls}">`
    + `<span class="band-item band-down">${ICONS.arrowDown}<span class="num">${fmtRate(rx)}</span></span>`
    + `<span class="band-divider" aria-hidden="true"></span>`
    + `<span class="band-item band-up">${ICONS.arrowUp}<span class="num">${fmtRate(tx)}</span></span>`
    + `</div>`;
}

document.addEventListener('DOMContentLoaded', () => {
  window.gpuAdvisor?.init();
  window.usageSummary?.init();
  initDelegates();
  startAutoRefresh();
  refreshClientFreshness();
  setInterval(refreshClientFreshness, 1000);
  refreshPageResources();
  window.addEventListener('resize', updateTabIndicator);
  document.addEventListener('visibilitychange', () => {
    window.gpuAdvisor?.syncBackground();
    if (document.hidden) {
      refreshQueryControllers.forEach(controller => controller.abort());
      stopAutoRefresh();
    } else {
      pageVisibleWaiters.forEach(resolve => resolve());
      pageVisibleWaiters.clear();
      refreshClientFreshness(hiddenSummaryUpdated);
      hiddenSummaryUpdated = false;
      if (autoRefresh) {
        startAutoRefresh();
        refreshPageResources();
      }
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
    const usageSortEl = e.target.closest('[data-gpu-usage-sort]');
    if (usageSortEl) {
      const sort = usageSortEl.dataset.gpuUsageSort === 'duration' ? 'duration' : 'time';
      if (sort !== gpuUsageSort) gpuUsageRangeVersion++;
      gpuUsageSort = sort;
      document.querySelectorAll('[data-gpu-usage-sort]').forEach(b =>
        b.classList.toggle('active', b.dataset.gpuUsageSort === gpuUsageSort));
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
      if (copyEl.dataset.advisorNode && !window.gpuAdvisor?.canCopy(copyEl)) {
        window.gpuAdvisor?.render();
        showToast('推荐已变化，请重新确认');
        return;
      }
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
    if (e.target.closest('[data-gpu-analysis]')) {
      switchServer(ANALYSIS_ID);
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
  if (!autoRefresh || document.hidden) return;
  const epoch = pollingEpoch;
  const tasks = [
    ['main', () => pollIntervalMs, signal => fetchAll({ signal, automatic: true })],
    ['events', () => 10000, signal => refreshEvents({ signal })],
    ['history', () => 30000, signal => loadHistory(false, { signal })],
    ['gpuUsage', () => 60000, signal => loadGpuUsage(false, { signal })],
  ];
  tasks.forEach(([kind, delay, run]) => {
    const schedule = () => {
      if (epoch !== pollingEpoch || !autoRefresh || document.hidden) return;
      autoTimers.set(kind, setTimeout(async () => {
        autoTimers.delete(kind);
        if (epoch !== pollingEpoch || !autoRefresh || document.hidden) return;
        const controller = new AbortController();
        autoControllers.set(kind, controller);
        try { await run(controller.signal); } finally {
          if (autoControllers.get(kind) === controller) autoControllers.delete(kind);
          schedule();
        }
      }, delay()));
    };
    schedule();
  });
}

function stopAutoRefresh() {
  pollingEpoch++;
  autoTimers.forEach(timer => clearTimeout(timer));
  autoTimers.clear();
  autoControllers.forEach(controller => controller.abort());
  autoControllers.clear();
  if (mainRequest && mainRequest.automatic) { mainRequest.controller.abort(); mainRequest = null; isFetching = false; }
  if (eventsRequest) eventsRequest.abort();
  abortRangeRequest('history');
  abortRangeRequest('gpuUsage');
  window.usageSummary?.cancel();
  window.gpuAnalysis?.cancel();
  autoTimer = null;
}

function refreshPageResources() {
  if (!autoRefresh || document.hidden) return;
  fetchAll({ automatic: true });
  refreshEvents();
  if (isNodeView()) { loadHistory(true); loadGpuUsage(true); }
  if (current === ANALYSIS_ID) window.gpuAnalysis?.load(true);
  window.usageSummary?.load(true);
}

function toggleAutoRefresh() {
  autoRefresh = !autoRefresh;
  window.gpuAdvisor?.updateControls();
  window.gpuAdvisor?.syncBackground();
  const btn = document.getElementById('toggleRefreshBtn');
  const statusBox = document.getElementById('refreshStatus');
  const dot = document.getElementById('refreshDot');
  const label = document.getElementById('refreshStatusLabel');
  if (autoRefresh) {
    startAutoRefresh();
    refreshPageResources();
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

function freshnessClock() {
  return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

function clientDataIsStale(data, now = freshnessClock()) {
  if (!data || data.status !== 'online') return Boolean(data && data.stale);
  // Only an accepted response may replace an expired sample. In particular,
  // rounding at the server's expiry boundary must never revive it locally.
  if (data.stale) return true;
  const threshold = Number(data.stale_after_seconds);
  if (!Number.isFinite(threshold) || threshold <= 0 || !Number.isFinite(data._clientReceivedAt)) {
    return Boolean(data.stale);
  }
  const baseAge = Number(data.sample_age_seconds);
  return (Number.isFinite(baseAge) && baseAge >= 0 ? baseAge : 0)
    + Math.max(0, now - data._clientReceivedAt) / 1000 > threshold;
}

function stampFreshness(id, data, startedAt) {
  // The age was measured on the server. Charge the full round trip rather
  // than granting the sample a new lifetime when the response arrives.
  data._clientReceivedAt = startedAt;
  if (data.status !== 'online') return;
  const now = freshnessClock();
  for (const previous of [servers[id], cache[id]]) {
    if (!previous || previous.instance_id !== data.instance_id) continue;
    const hasSeq = Number.isSafeInteger(data.sample_seq) && Number.isSafeInteger(previous.sample_seq);
    const same = hasSeq ? previous.sample_seq === data.sample_seq
      : data.last_success_ms != null && previous.last_success_ms === data.last_success_ms;
    if ((hasSeq && data.sample_seq < previous.sample_seq) ||
        (same && (previous.status === 'offline' || clientDataIsStale(previous, now)))) {
      data.stale = true;
    }
  }
  data.stale = clientDataIsStale(data, now);
}

// Cached details may predate a confirmed outage or a change in GPU ownership.
// Invalidate the old view without changing either sample's freshness clock.
function cachedDetailForView(id) {
  const detail = cache[id];
  const summary = servers[id];
  if (!summary) return detail;
  if (summary.status === 'offline') return { ...summary, server_id: id };
  if (!detail || detail.status !== 'online' || detail.stale) return detail;
  const allowed = new Set(freeGpuIds(summary.gpus_brief));
  const safe = new Set(copyableGpuIds(summary.gpus_brief));
  if (summary.stale || summary.status !== 'online' || freeGpuIds(detail.gpus).some(idx => !allowed.has(idx))
      || copyableGpuIds(detail.gpus).some(idx => !safe.has(idx))) {
    return { ...detail, stale: true };
  }
  return detail;
}

function refreshClientFreshness(forceRender = false) {
  if (document.hidden) return;
  const now = freshnessClock();
  let changed = forceRender;
  Object.values(servers).forEach(server => {
    if (!server || server.status !== 'online') return;
    const stale = clientDataIsStale(server, now);
    if (Boolean(server.stale) !== stale) { server.stale = stale; changed = true; }
  });
  Object.entries(cache).forEach(([id, detail]) => {
    if (!detail || detail.status !== 'online') return;
    const stale = clientDataIsStale(detail, now);
    if (Boolean(detail.stale) !== stale) { detail.stale = stale; changed = true; }
  });
  if (!changed) return;
  renderTabs();
  if (current === OVERVIEW_ID) renderFleetOverview();
  else if (isNodeView() && cache[current]) renderDashboard(cachedDetailForView(current), { loadResources: false });
}

// A restarted collector issues task numbers from 1 again. Ignore delayed
// responses from retired processes even if their counters are much larger.
function acceptServiceInstance(id) {
  if (!id) return !serviceInstance;
  if (id === serviceInstance) return true;
  if (retiredInstances.has(id)) return false;
  if (serviceInstance) {
    retiredInstances.add(serviceInstance);
    cache = {};
    detailResponseVersions.clear();
    abortRangeRequest('history');
    abortRangeRequest('gpuUsage');
    historyResponseCache.clear();
    gpuUsageResponseCache.clear();
    window.usageSummary?.reset();
    window.gpuAnalysis?.reset();
    // Never leave an old allocation button visible while the new detail loads.
    if (isNodeView()) renderDashboard({ server_id: current, status: 'loading' });
  }
  serviceInstance = id;
  return true;
}

async function refreshServerSummary(options = {}) {
  const version = ++summaryRequestVersion;
  const startedAt = freshnessClock();
  const payload = await apiFetchJson('/api/servers', options);
  if ((options.signal && options.signal.aborted) || version < summaryAppliedVersion) return false;
  const first = Object.values(payload)[0];
  if (first && !acceptServiceInstance(first.instance_id)) return false;
  Object.entries(payload).forEach(([id, server]) => { if (server) stampFreshness(id, server, startedAt); });
  servers = payload;
  summaryAppliedVersion = version;
  if (document.hidden) hiddenSummaryUpdated = true;
  window.gpuAdvisor?.observe(startedAt);
  if (isNodeView() && !document.hidden) window.gpuAdvisor?.render();
  // Revoke conflicting allocations now, even if the next detail read fails.
  if (isNodeView() && cache[current]?.status === 'online') {
    const view = cachedDetailForView(current);
    if (view !== cache[current]) renderDashboard(view, { loadResources: false });
  }
  return true;
}

async function fetchAll(options = {}) {
  if (isFetching) return;
  isFetching = true;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) controller.abort();
    else options.signal.addEventListener('abort', cancel, { once: true });
  }
  const activeRequest = { controller, automatic: Boolean(options.automatic) };
  mainRequest = activeRequest;
  const reqTarget = current;
  const reqEpoch = switchEpoch;
  try {
    if (!await refreshServerSummary({ signal: controller.signal })) return;

    // 若配置的节点只有一个且当前仍是概览，自动切入该单机节点
    if (current === OVERVIEW_ID && Object.keys(servers).length === 1) {
      current = Object.keys(servers)[0];
    } else if (isNodeView() && !servers[current]) {
      current = pickInitialServer();
    }

    renderTabs();

    if (!isNodeView()) {
      if (reqEpoch === switchEpoch && reqTarget === current) {
        if (current === OVERVIEW_ID) renderFleetOverview();
        else if (autoRefresh) window.gpuAnalysis?.load();
        const latestTs = Object.values(servers).map(s => s.timestamp).filter(Boolean).sort().pop() || '--:--:--';
        document.getElementById('lastUpdate').textContent = latestTs;
        pulseRefreshDot();
      }
    } else {
      const targetId = current;
      const detailVersion = detailResponseVersions.get(targetId) || 0;
      const startedAt = freshnessClock();
      const data = await apiFetchJson(`/api/server/${encodeURIComponent(targetId)}`, { signal: controller.signal });
      if (controller.signal.aborted) return;
      if (!storeServerDetail(targetId, data, detailVersion, startedAt)) return;
      if (targetId === current && reqEpoch === switchEpoch) {
        renderDashboard(data);
        document.getElementById('lastUpdate').textContent = data.timestamp || '--:--:--';
        pulseRefreshDot();
      }
    }
    if (autoRefresh) window.usageSummary?.load();
    setConnectionError(false);
  } catch (e) {
    if (controller.signal.aborted || (e && e.name === 'AbortError')) return;
    console.error(e);
    setConnectionError(true);
  } finally {
    if (options.signal) options.signal.removeEventListener('abort', cancel);
    if (mainRequest === activeRequest) { mainRequest = null; isFetching = false; }
  }
}

function storeServerDetail(targetId, data, expectedVersion, startedAt = freshnessClock()) {
  if (expectedVersion !== undefined && expectedVersion !== (detailResponseVersions.get(targetId) || 0)) return false;
  if (!acceptServiceInstance(data.instance_id)) return false;
  const previous = cache[targetId];
  const watermark = data.refresh && data.refresh.completed_id;
  const previousWatermark = previous && previous.refresh && previous.refresh.completed_id;
  if (Number.isInteger(watermark) && Number.isInteger(previousWatermark) && watermark < previousWatermark) return false;
  const version = detailResponseVersions.get(targetId) || 0;
  stampFreshness(targetId, data, startedAt);
  cache[targetId] = data;
  detailResponseVersions.set(targetId, version + 1);
  return true;
}

function pauseDelay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function readVisibleRefreshResult(fetchResult) {
  while (true) {
    if (document.hidden) {
      await new Promise(resolve => pageVisibleWaiters.add(resolve));
      continue;
    }
    const controller = new AbortController();
    refreshQueryControllers.add(controller);
    try {
      const payload = await fetchResult(controller.signal);
      if (!controller.signal.aborted && !document.hidden) return payload;
    } catch (error) {
      if (!controller.signal.aborted) throw error;
    } finally {
      refreshQueryControllers.delete(controller);
    }
  }
}

function requestNodeRefresh(targetId) {
  if (nodeRefreshRequests.has(targetId)) return nodeRefreshRequests.get(targetId);
  const request = performNodeRefresh(targetId).finally(() => {
    nodeRefreshRequests.delete(targetId);
  });
  nodeRefreshRequests.set(targetId, request);
  return request;
}

async function performNodeRefresh(targetId) {
  probing.add(targetId);
  const offBtn = document.getElementById('probeBtn-' + targetId);
  if (offBtn) { offBtn.disabled = true; offBtn.textContent = '正在探测...'; }
  try {
    let startedAt = freshnessClock();
    const accepted = await apiFetch('/api/server/' + encodeURIComponent(targetId) + '/refresh', { method: 'POST' }, async res => {
      if (!res.ok) throw apiError('探测请求失败', 'HTTP_ERROR', res.status);
      return { status: res.status, payload: await res.json() };
    });
    let data = accepted.payload;
    const taskId = data.refresh && data.refresh.id;
    const taskInstance = data.instance_id;
    let interrupted = false;
    if (accepted.status === 202) {
      if (!acceptServiceInstance(taskInstance)) throw apiError('服务已重启，请重新探测', 'SERVICE_RESTARTED');
      showToast('探测已提交');
      if (!Number.isInteger(taskId)) throw apiError('探测任务编号缺失', 'INVALID_JSON');
      const deadline = Date.now() + 60000;
      while (Date.now() < deadline) {
        data = await readVisibleRefreshResult(signal => {
          startedAt = freshnessClock();
          return apiFetchJson('/api/server/' + encodeURIComponent(targetId), { signal });
        });
        if (taskInstance && data.instance_id !== taskInstance) { interrupted = true; break; }
        if (data.refresh && Number(data.refresh.completed_id) >= taskId) break;
        await pauseDelay(500);
      }
      if (!interrupted && (!data.refresh || Number(data.refresh.completed_id) < taskId)) {
        throw apiError('探测仍在进行，请稍后查看', 'REFRESH_PENDING');
      }
    }
    if (storeServerDetail(targetId, data, undefined, startedAt) && targetId === current) {
      renderDashboard(data);
      document.getElementById('lastUpdate').textContent = data.timestamp || '--:--:--';
      pulseRefreshDot();
      loadHistory(true); loadGpuUsage(true);
    }
    if (interrupted) throw apiError('服务已重启，请重新探测', 'SERVICE_RESTARTED');
    return data;
  } finally {
    probing.delete(targetId);
    const button = document.getElementById('probeBtn-' + targetId);
    if (button) {
      button.disabled = false;
      // A successful probe can update the visible detail before the next summary.
      button.textContent = lastViewSig.startsWith('offline|') ? '↻ 重新探测连接' : '↻ 立即探测';
    }
  }
}

function manualRefresh(targetId = current) {
  if (targetId === ANALYSIS_ID) return window.gpuAnalysis?.load(true);
  if (manualRefreshRequests.has(targetId)) return manualRefreshRequests.get(targetId);
  const request = performManualRefresh(targetId).finally(() => {
    if (manualRefreshRequests.get(targetId) === request) manualRefreshRequests.delete(targetId);
  });
  manualRefreshRequests.set(targetId, request);
  return request;
}

async function performManualRefresh(targetId) {
  const ids = targetId === OVERVIEW_ID ? Object.keys(servers) : [targetId];
  if (!ids.length) return;
  const results = await Promise.allSettled(ids.map(requestNodeRefresh));
  try {
    const summaryUpdated = await readVisibleRefreshResult(signal => refreshServerSummary({ signal }));
    if (summaryUpdated) {
      renderTabs();
      if (current === OVERVIEW_ID) renderFleetOverview();
    }
    const failed = results.filter(result => result.status === 'rejected'
      || (result.value && result.value.status === 'offline'));
    if (failed.length) {
      if (ids.length > 1) showToast((ids.length - failed.length) + ' 个节点已完成，' + failed.length + ' 个节点探测失败或仍在进行');
      else showToast(failed[0].reason ? failed[0].reason.message : '节点当前离线');
    } else showToast(ids.length > 1 ? '全部节点探测已完成' : '节点探测已完成');
  } catch (error) {
    showToast(error.message || '无法读取节点摘要，请稍后重试');
  }
}

function switchServer(id) {
  if (id === current) return;
  if (mainRequest) {
    mainRequest.controller.abort();
    mainRequest = null;
    isFetching = false;
  }
  abortRangeRequest('history');
  abortRangeRequest('gpuUsage');
  window.usageSummary?.cancel();
  window.gpuAnalysis?.cancel();
  const previousNode = isNodeView() ? current : null;
  current = id;
  switchEpoch++;
  lastViewSig = '';
  renderTabs();

  const dash = document.getElementById('dashboard');
  dash.style.opacity = '0';
  const wasOffline = isNodeView() && ((servers[id] && servers[id].status === 'offline') || (cache[id] && cache[id].status === 'offline'));
  const reqEpoch = switchEpoch;
  setTimeout(() => {
    if (reqEpoch !== switchEpoch || current !== id) return;
    if (id === ANALYSIS_ID) {
      window.gpuAnalysis.mount(dash, previousNode);
    } else if (id === OVERVIEW_ID) {
      renderFleetOverview();
      window.usageSummary?.load();
    } else if (cache[id] || servers[id]?.status === 'offline') {
      renderDashboard(cachedDetailForView(id));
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
  if (s.stale) return { cls: 'stale', text: '数据过期' };
  if (s.gpu_inventory_valid === false) return { cls: '', text: '状态未知' };
  if (!s.gpu_total) return { cls: '', text: '无GPU' };
  const gpus = s.gpus_brief || [];
  if (gpus.length < s.gpu_total || gpus.some(g => gpuStatusInfo(g).cls === 'unknown')) {
    return { cls: '', text: '状态未知' };
  }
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
      const st = s.status === 'online' ? (s.stale ? 'stale' : 'online') : s.status === 'loading' ? 'loading' : 'offline';
      const bi = tabBadgeInfo(s);
      return `<button class="server-tab ripple-btn ${id === current ? 'active' : ''}" data-sid="${esc(id)}" data-switch-server="${esc(id)}">
        <span class="status-dot ${st}" id="tab-dot-${esc(id)}"></span>
        <span>${esc(s.name)}</span>
        <span class="tab-gpu-badge ${bi.cls}" id="tab-badge-${esc(id)}">${esc(bi.text)}</span>
      </button>`;
    }).join('');
    const analysisHTML = `<button type="button" class="server-tab ripple-btn ${current === ANALYSIS_ID ? 'active' : ''}" data-gpu-analysis>
      <span>资源分析</span></button>`;
    container.innerHTML = indicatorHTML + ovHTML + buttonsHTML + analysisHTML;
  } else {
    const analysisBtn = container.querySelector('[data-gpu-analysis]');
    if (analysisBtn) analysisBtn.classList.toggle('active', current === ANALYSIS_ID);
    if (showOverview) {
      const ovBtn = container.querySelector(`.server-tab[data-sid="${OVERVIEW_ID}"]`);
      if (ovBtn) ovBtn.classList.toggle('active', current === OVERVIEW_ID);
      const ovBadge = document.getElementById('tab-badge-overview');
      if (ovBadge) {
        const currentEntries = entries.filter(([, server]) => server.status === 'online' && !server.stale);
        const staleCount = entries.filter(([, server]) => server.status === 'online' && server.stale).length;
        const totalFree = currentEntries.reduce((acc, [, server]) => acc + (server.gpu_free || 0), 0);
        const totalGpus = currentEntries.reduce((acc, [, server]) => acc + (server.gpu_total || 0), 0);
        ovBadge.className = `tab-gpu-badge ${staleCount ? 'stale' : totalFree > 0 ? 'has-free' : totalGpus > 0 ? 'full' : ''}`;
        ovBadge.textContent = totalGpus > 0 ? `${totalFree}/${totalGpus} 卡闲${staleCount ? ' · 过期' : ''}`
          : staleCount ? '数据过期' : `${entries.length} 节点`;
      }
    }
    entries.forEach(([id, s]) => {
      const btn = container.querySelector(`.server-tab[data-sid="${CSS.escape(id)}"]`);
      const dot = document.getElementById(`tab-dot-${id}`);
      const badge = document.getElementById(`tab-badge-${id}`);
      if (btn) btn.classList.toggle('active', id === current);
      if (dot) {
        const st = s.status === 'online' ? (s.stale ? 'stale' : 'online') : s.status === 'loading' ? 'loading' : 'offline';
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

function gpuOccupancyText(gpu) {
  if (gpu.processes_valid === false) return '进程信息不完整 · 占用用户未知';
  if (gpu.stale || gpu.allocation_state === 'unknown') return '状态未知';
  if (gpu.proc_users && gpu.proc_users.length) return gpu.proc_users.join(', ');
  if (gpu.free || gpu.allocation_state === 'free') return gpuIdleText(gpu);
  return gpu.allocation_state === 'busy' ? '有任务占用' : '占用情况未知';
}

function freeGpuIds(gpus) {
  return (gpus || []).filter(g => g.free && !g.stale && g.allocation_state !== 'unknown'
    && g.processes_valid !== false && g.utilization_valid !== false && g.memory_valid !== false).map(g => g.index);
}

function gpuIdleText(gpu) {
  if (!gpu.free || gpu.stale) return '';
  const state = { hot: '高温空闲', temperature_unknown: '空闲 · 温度未知',
    observing: '空闲观察中', ready: '可推荐' }[gpu.recommendation_state] || '空闲';
  return Number.isFinite(gpu.idle_seconds) ? `${state} · ${fmtDuration(gpu.idle_seconds * 1000)}` : state;
}

function gpuTemperatureSafe(gpu) {
  const temp = metricValue(gpu.temperature, gpu.temperature_valid);
  return temp !== null && temp <= GPU_TEMP_THRESHOLD && gpu.recommendation_state !== 'hot'
    && gpu.recommendation_state !== 'temperature_unknown';
}

function copyableGpuIds(gpus) {
  return freeGpuIds((gpus || []).filter(gpuTemperatureSafe));
}

function freeGpuButtonHTML(gpus, compact = false, poolNode = '') {
  const ids = copyableGpuIds(gpus);
  if (!ids.length) return '';
  const val = ids.join(',');
  const envStr = `CUDA_VISIBLE_DEVICES=${val}`;
  const label = compact ? `空闲卡: ${val}` : `复制 CUDA_VISIBLE_DEVICES=${val}`;
  const copyLabel = poolNode ? `${poolNode} · ${envStr}` : envStr;
  return `<button class="cuda-copy-btn${poolNode ? ' fleet-pool-copy' : ''}" data-copy="${esc(envStr)}" data-copy-label="${esc(copyLabel)}" title="复制温度正常的空闲卡，含观察中卡，不应用选卡筛选条件">${esc(label)}</button>`;
}


const OVERVIEW_HOT_TEMP = GPU_TEMP_THRESHOLD;

function fmtEventClock(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts));
  return isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', { hour12: false });
}

function fleetAggregates(entries) {
  const result = {
    memUsed: 0, memTotal: 0, gpuMemUsed: 0, gpuMemTotal: 0,
    rx: 0, tx: 0, hot: 0, hotNames: [], freeCards: [], users: {}, incompleteOwners: 0,
    memValid: 0, rxValid: 0, txValid: 0, gpuMemValid: 0, tempValid: 0, gpuTotal: 0,
  };
  entries.forEach(([id, s]) => {
    if (!s) return;
    if (s.status === 'online') result.gpuTotal += (s.gpus_brief || []).length;
    if (s.status !== 'online' || s.stale) return;
    if (s.mem_percent_valid !== false && metricValue(s.mem_total) > 0
        && metricValue(s.mem_used) !== null && Number(s.mem_used) <= Number(s.mem_total)) {
      result.memUsed += Number(s.mem_used); result.memTotal += Number(s.mem_total); result.memValid++;
    }
    const rx = metricValue(s.net_rx_bps, s.net_rx_valid), tx = metricValue(s.net_tx_bps, s.net_tx_valid);
    if (rx !== null) { result.rx += rx; result.rxValid++; }
    if (tx !== null) { result.tx += tx; result.txValid++; }
    (s.gpus_brief || []).forEach(g => {
      if (gpuMemoryPercent(g) !== null) {
        result.gpuMemUsed += Number(g.memory_used); result.gpuMemTotal += Number(g.memory_total); result.gpuMemValid++;
      }
      if (metricValue(g.temperature) !== null) result.tempValid++;
      if (metricValue(g.temperature, g.temperature_valid) !== null
          && Number(g.temperature) > OVERVIEW_HOT_TEMP) {
        result.hot += 1;
        result.hotNames.push(`${id} GPU${g.index}`);
      }
      if (s.gpu_inventory_valid !== false && freeGpuIds([g]).length) result.freeCards.push({ ...g, id });
      if (g.processes_valid === false || (g.proc_users || []).includes('unknown')) result.incompleteOwners++;
      const owners = Object.entries(g.user_memory_mib || {});
      owners.forEach(([u, raw]) => {
        if (!u || u === 'unknown') return;
        if (!result.users[u]) result.users[u] = { name: u, cards: 0, mem: 0 };
        result.users[u].cards += 1;
        const memory = metricValue(raw);
        if (memory === null || result.users[u].mem === null) result.users[u].mem = null;
        else result.users[u].mem += memory;
      });
    });
  });
  result.memPct = result.memValid ? Math.round(result.memUsed / result.memTotal * 100) : null;
  result.gpuMemPct = result.gpuMemValid ? Math.round(result.gpuMemUsed / result.gpuMemTotal * 100) : null;
  if (!result.rxValid) result.rx = null;
  if (!result.txValid) result.tx = null;
  result.rank = Object.values(result.users).sort((a, b) => {
    if (a.mem === null || b.mem === null) {
      if (a.mem === null && b.mem !== null) return 1;
      if (b.mem === null && a.mem !== null) return -1;
    }
    return (b.mem || 0) - (a.mem || 0) || b.cards - a.cards || a.name.localeCompare(b.name);
  });
  return result;
}

function freeGpuPoolHTML(cards, stateUnknown = false) {
  if (!cards.length) {
    return stateUnknown
      ? emptyStateHTML('空闲 GPU 状态未知', '没有有效的在线节点采样，暂时无法确认空闲卡')
      : emptyStateHTML('暂无可确认空闲 GPU', '在线节点的显卡已占用，或节点数据已过期，暂时无法安全分配');
  }
  const byNode = new Map();
  cards.forEach(c => {
    if (!byNode.has(c.id)) byNode.set(c.id, []);
    byNode.get(c.id).push(c);
  });
  const rows = [...byNode.entries()].map(([id, list]) => {
    const details = list.map(g => `<span class="pool-gpu ${gpuTemperatureSafe(g) ? '' : 'excluded'}">
      GPU ${g.index} · ${esc((g.name || '').replace(/^NVIDIA /, ''))} · ${esc(gpuIdleText(g))}</span>`).join('');
    return `<div class="fleet-insight-row">
      <strong class="mono">${esc(id)}</strong>${freeGpuButtonHTML(list, false, id)}
      <div class="pool-cards">${details}</div>
    </div>`;
  }).join('');
  return `<div class="fleet-insight-list">${rows}</div>`;
}

function userOccupancyHTML(rank, hasFreshOnline = true, staleOnlineCount = 0, incompleteOwners = 0) {
  if (!rank.length) {
    if (!hasFreshOnline) return emptyStateHTML('GPU 占用未知', '没有有效的在线节点采样，无法确认任务状态');
    if (incompleteOwners) return emptyStateHTML('GPU 占用用户未知', `${incompleteOwners} 张卡的进程信息不完整`);
    if (staleOnlineCount) return emptyStateHTML('有效节点暂无 GPU 占用', `${staleOnlineCount} 台节点数据已过期，任务状态未知`);
    return emptyStateHTML('暂无 GPU 占用', '在线节点当前没有 GPU 计算进程');
  }
  const max = Math.max(1, ...rank.map(user => Number.isFinite(user.mem) ? user.mem : 0));
  return `<div class="fleet-insight-list">${rank.slice(0, 6).map(u => {
    const pct = Number.isFinite(u.mem) ? Math.max(4, Math.round(u.mem / max * 100)) : 4;
    return `<div class="fleet-insight-row">
      <span>${esc(u.name)} <span class="fleet-user-cards">${u.cards} 卡</span></span>
      <span class="mono">${Number.isFinite(u.mem) ? fmtMiB(u.mem) : '未知'}</span>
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
    `${id}:${s.status}:${s.gpu_inventory_valid !== false}:${(s.gpus_brief || []).map(g => g.index).join(',')}:${s.error || ''}:${probing.has(id) ? 1 : 0}`
  ).join('|');
  const onlineEntries = entries.filter(([, s]) => s.status === 'online' && !s.stale);
  const staleOnlineCount = entries.filter(([, s]) => s.status === 'online' && s.stale).length;
  const loadingCount = entries.filter(([, s]) => s.status === 'loading').length;
  const hasFreshOnline = onlineEntries.length > 0;
  const inventoryFailures = onlineEntries.filter(([, s]) => s.gpu_inventory_valid === false).length;
  const unknownNodeCount = staleOnlineCount + loadingCount;
  const unresolvedOnly = !hasFreshOnline && unknownNodeCount > 0;
  const coverageNote = [
    staleOnlineCount ? `${staleOnlineCount} \u53f0\u8fc7\u671f` : '',
    loadingCount ? `${loadingCount} \u53f0\u8fde\u63a5\u4e2d` : '',
  ].filter(Boolean).join('，');
  const coverageSuffix = coverageNote ? ` · ${coverageNote}` : '';
  const totalFree = onlineEntries.reduce((a, [, s]) => a + (s.gpu_free || 0), 0);
  const totalGpus = onlineEntries.reduce((a, [, s]) => a + (s.gpu_total || 0), 0);
  const totalUsers = onlineEntries.reduce((a, [, s]) => a + (s.users_count || 0), 0);
  const gpuUnknown = unresolvedOnly || (inventoryFailures > 0 && !totalGpus);
  const gpuFreeText = gpuUnknown ? '未知' : totalFree;
  const gpuTotalText = gpuUnknown || !hasFreshOnline ? '未知' : totalGpus;
  const gpuCoverage = coverageSuffix + (inventoryFailures ? ` · ${inventoryFailures} 台 GPU 采集失败` : '');
  const onlineCountUnknown = !onlineEntries.length && unknownNodeCount > 0;
  const onlineCountText = onlineCountUnknown ? '未知' : onlineEntries.length;
  const usersUnknown = !hasFreshOnline;
  const usersCountText = usersUnknown ? '未知' : totalUsers;
  const hotCountText = value => value.tempValid ? value.hot : '未知';
  const cpuValues = onlineEntries.map(([, s]) => metricValue(s.cpu_usage, s.cpu_usage_valid));
  const cpuMean = meanMetric(cpuValues);
  const avgCpu = cpuMean === null ? null : Number(cpuMean.toFixed(1));
  const freePct = totalGpus ? Math.round(totalFree / totalGpus * 100) : null;
  const agg = fleetAggregates(entries);
  const temperatureCoverage = agg.tempValid + '/' + agg.gpuTotal + ' 张温度有效 · '
    + (agg.hot ? agg.hotNames.join(' · ') + ' · >' + OVERVIEW_HOT_TEMP + '°C'
      : agg.tempValid ? '已测显卡未超温' : '温度状态未知') + coverageSuffix;
  const gpuMemoryTotals = agg.gpuMemValid ? `${fmtMiB(agg.gpuMemUsed)} / ${fmtMiB(agg.gpuMemTotal)}` : '未知 / 未知';
  const memoryCoverage = '内存 ' + percentText(agg.memPct) + '（' + agg.memValid + '/' + entries.length + ' 台有效）' + coverageSuffix;
  const networkCoverage = '有效在线节点合计 · 下行 ' + agg.rxValid + '/' + entries.length
    + ' 台有效 / 上行 ' + agg.txValid + '/' + entries.length + ' 台有效' + coverageSuffix;
  const cpuValidCount = cpuValues.filter(v => v !== null).length;
  const cpuCoverage = `CPU 有效 ${cpuValidCount}/${entries.length}${coverageSuffix}`;
  const onlineSummary = onlineCountUnknown ? `${coverageNote}，在线状态未知`
    : `已确认在线 ${onlineEntries.length} 台${coverageSuffix}`;
  const gpuSummary = gpuUnknown ? `空闲卡数未知${gpuCoverage}`
    : totalGpus ? `有效节点空闲 ${totalFree}/${totalGpus} 张${gpuCoverage}`
      : hasFreshOnline ? `有效节点 ${onlineEntries.length} 台未检测到 GPU${coverageSuffix}` : '当前没有可确认的在线 GPU';
  const usersSummary = usersUnknown
    ? coverageNote ? `${coverageNote}，会话数未知` : '\u65e0\u6709\u6548\u5728\u7ebf\u8282\u70b9\uff0c\u4f1a\u8bdd\u6570\u672a\u77e5'
    : `有效节点会话 ${totalUsers}${coverageSuffix}`;
  const rankCoverage = [coverageNote, agg.incompleteOwners ? `${agg.incompleteOwners} 张卡进程信息不完整` : '']
    .filter(Boolean).join('，') || (usersUnknown ? '数据未知' : `${onlineEntries.length} 台有效`);
  const rankHTML = !agg.rank.length && inventoryFailures ? emptyStateHTML('GPU 占用未知', `${inventoryFailures} 台 GPU 采集失败`)
    : userOccupancyHTML(agg.rank, hasFreshOnline, staleOnlineCount, agg.incompleteOwners);

  if (lastViewSig !== sig) {
    lastViewSig = sig;
    el.innerHTML = `
      <div class="metrics-grid">
        <div class="card metric-card theme-gpu anim-enter" style="--stagger:0">
          <div class="metric-top"><span class="metric-label">集群空闲 GPU</span><span class="metric-icon-box ic-amber">${ICONS.gpu}</span></div>
          <div class="metric-value num"><span id="fl-gpu-free">${gpuFreeText}</span> <span style="font-size:.95rem;font-weight:600;color:var(--text2)">/ <span id="fl-gpu-total">${gpuTotalText}</span> 张空闲</span></div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-gpu-bar" style="width:${clampPct(freePct)}%;background:${freePct === null ? 'var(--text3)' : freeBarColor(freePct)}"></div></div>
          <div class="metric-sub" id="fl-gpu-summary-sub">${esc(gpuSummary)}</div>
        </div>
        <div class="card metric-card theme-cpu anim-enter" style="--stagger:1">
          <div class="metric-top"><span class="metric-label">在线节点</span><span class="metric-icon-box ic-indigo">${ICONS.host}</span></div>
          <div class="metric-value num"><span id="fl-online-cnt">${onlineCountText}</span> <span style="font-size:.95rem;font-weight:600;color:var(--text2)">/ ${entries.length} 台</span></div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-online-bar" style="width:${Math.round(onlineEntries.length / entries.length * 100)}%;background:${onlineCountUnknown ? 'var(--text3)' : 'var(--grad-cpu)'}"></div></div>
          <div class="metric-sub" id="fl-online-sub">${esc(onlineSummary)}</div>
        </div>
        <div class="card metric-card theme-mem anim-enter" style="--stagger:2">
          <div class="metric-top"><span class="metric-label">节点平均 CPU</span><span class="metric-icon-box ic-emerald">${ICONS.cpu}</span></div>
          <div class="metric-value num" id="fl-avg-cpu">${percentText(avgCpu)}</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-cpu-bar" style="width:${clampPct(avgCpu)}%;background:${avgCpu === null ? 'var(--text3)' : 'var(--grad-mem)'}"></div></div>
          <div class="metric-sub" id="fl-cpu-coverage">${esc(cpuCoverage)}</div>
        </div>
        <div class="card metric-card theme-load anim-enter" style="--stagger:3">
          <div class="metric-top"><span class="metric-label">活跃终端会话</span><span class="metric-icon-box ic-sky">${ICONS.users}</span></div>
          <div class="metric-value num" id="fl-users-cnt">${usersCountText}</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-users-bar" style="width:${usersUnknown ? 0 : Math.min(100, totalUsers * 10)}%;background:${usersUnknown ? 'var(--text3)' : 'var(--grad-load)'}"></div></div>
          <div class="metric-sub" id="fl-users-sub">${esc(usersSummary)}</div>
        </div>
      </div>
      <div class="metrics-grid metrics-grid-sub anim-enter" style="--stagger:4">
        <div class="card metric-card theme-gpu anim-enter" style="--stagger:4">
          <div class="metric-top"><span class="metric-label">集群显存水位</span><span class="metric-icon-box ic-amber">${ICONS.mem}</span></div>
          <div class="metric-value num" id="fl-vram-val">${percentText(agg.gpuMemPct)}</div>
          <div class="metric-mini-bar"><div class="metric-mini-fill" id="fl-vram-bar" style="width:${clampPct(agg.gpuMemPct)}%;background:${agg.gpuMemPct === null ? 'var(--text3)' : grad(agg.gpuMemPct)}"></div></div>
          <div class="metric-sub num" id="fl-vram-sub">${gpuMemoryTotals} · ${agg.gpuMemValid}/${agg.gpuTotal} 张显存有效 · ${memoryCoverage}</div>
        </div>
        <div class="card metric-card theme-load anim-enter" style="--stagger:5">
          <div class="metric-top"><span class="metric-label">集群网络吞吐</span><span class="metric-icon-box ic-sky">${ICONS.link}</span></div>
          <div class="metric-value num" id="fl-band-val">${bandFlowHTML(agg.rx, agg.tx)}</div>
          <div class="metric-sub" id="fl-band-sub">${networkCoverage}</div>
        </div>
        <div class="card metric-card theme-cpu anim-enter" style="--stagger:6">
          <div class="metric-top"><span class="metric-label">高温 GPU</span><span class="metric-icon-box ic-amber">${ICONS.temp}</span></div>
          <div class="metric-value num" id="fl-hot-val">${hotCountText(agg)}</div>
          <div class="metric-sub" id="fl-hot-sub">${esc(temperatureCoverage)}</div>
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
          <span class="count-pill num" id="fl-free-count">${gpuUnknown ? '空闲数未知' : `${agg.freeCards.length} 张空闲${gpuCoverage}`}</span>
          <span class="section-line"></span>
        </div>
        <div id="advisor-slot"></div>
        <div class="fleet-insight-grid">
          <div class="card fleet-insight-card">
            <div class="fleet-insight-head"><span class="fleet-insight-title">全部空闲卡</span><span class="advisor-hint">复制时排除高温和温度未知的卡</span></div>
            <div id="fl-free-pool">${freeGpuPoolHTML(agg.freeCards, gpuUnknown)}</div>
          </div>
          <div class="card fleet-insight-card">
            <div class="fleet-insight-head"><span class="fleet-insight-title">用户占用排行</span><span class="count-pill" id="fl-user-rank-coverage">${esc(rankCoverage)}</span></div>
            <div id="fl-user-rank">${rankHTML}</div>
          </div>
        </div>
      </div>
      <div id="usage-summary-slot"></div>
      <div class="section anim-enter" style="--stagger:9">
        <div class="section-head">
          <h2 class="section-title"><span class="section-icon">${ICONS.offline}</span>警告</h2>
          <span class="section-line"></span>
        </div>
        <div class="card fleet-events"><div id="fl-events-wrap"><div class="state-desc">正在加载最近事件...</div></div></div>
      </div>
    `;
    if (lastEventsSnapshot) renderOverviewEvents(lastEventsSnapshot);
    refreshEvents();
  } else {
    setText('fl-gpu-free', gpuFreeText);
    setText('fl-gpu-total', gpuTotalText);
    setBar('fl-gpu-bar', freePct, freePct === null ? 'var(--text3)' : freeBarColor(freePct));
    setText('fl-gpu-summary-sub', gpuSummary);
    setText('fl-online-cnt', onlineCountText);
    setText('fl-online-sub', onlineSummary);
    setBar('fl-online-bar', onlineCountUnknown ? null : Math.round(onlineEntries.length / entries.length * 100), onlineCountUnknown ? 'var(--text3)' : 'var(--grad-cpu)');
    setText('fl-avg-cpu', percentText(avgCpu));
    setText('fl-cpu-coverage', cpuCoverage);
    setBar('fl-cpu-bar', clampPct(avgCpu), avgCpu === null ? 'var(--text3)' : 'var(--grad-mem)');
    setText('fl-users-cnt', usersCountText);
    setText('fl-users-sub', usersSummary);
    setBar('fl-users-bar', usersUnknown ? null : Math.min(100, totalUsers * 10), usersUnknown ? 'var(--text3)' : 'var(--grad-load)');
    setText('fl-vram-val', percentText(agg.gpuMemPct));
    setBar('fl-vram-bar', agg.gpuMemPct, agg.gpuMemPct === null ? 'var(--text3)' : grad(agg.gpuMemPct));
    setText('fl-vram-sub', `${gpuMemoryTotals} · ${agg.gpuMemValid}/${agg.gpuTotal} 张显存有效 · ${memoryCoverage}`);
    setHTMLIfChanged('fl-band-val', bandFlowHTML(agg.rx, agg.tx));
    setText('fl-band-sub', networkCoverage);
    setText('fl-hot-val', hotCountText(agg));
    setText('fl-hot-sub', temperatureCoverage);
    setText('fl-free-count', gpuUnknown ? '空闲数未知' : `${agg.freeCards.length} 张空闲${gpuCoverage}`);
    setHTMLIfChanged('fl-free-pool', freeGpuPoolHTML(agg.freeCards, gpuUnknown));
    setText('fl-user-rank-coverage', rankCoverage);
    setHTMLIfChanged('fl-user-rank', rankHTML);
    patchFleetOverview(entries);
  }
  window.gpuAdvisor?.mount();
  window.usageSummary?.mount();
}

function patchFleetOverview(entries) {
  entries.forEach(([id, s]) => {
    const dot = document.getElementById(`fl-dot-${id}`);
    if (dot) dot.className = `status-dot ${s.status === 'online' ? (s.stale ? 'stale' : 'online') : s.status === 'loading' ? 'loading' : 'offline'}`;
    if (s.status === 'offline') {
      setText(`fl-ts-${id}`, `最近检测 ${s.timestamp || '--:--:--'}`);
      return;
    }
    if (s.status !== 'online') return;
    if (s.stale) {
      setText(`fl-cpu-${id}`, '未知');
      setText(`fl-mem-${id}`, '未知');
      setHTMLIfChanged(`fl-net-${id}`, bandFlowHTML(null, null, true));
      setText(`fl-foot-info-${id}`, '数据已过期 · 暂不可分配');
      setText(`fl-ts-${id}`, `数据已过期 · 最近采集 ${s.timestamp || '--:--:--'}`);
      setHTMLIfChanged(`fl-cuda-wrap-${id}`, '');
      (s.gpus_brief || []).forEach(g => {
        const pill = document.getElementById(`fl-gpu-pill-${id}-${g.index}`);
        if (pill) { pill.className = 'gpu-status-pill unknown'; pill.textContent = '数据过期'; }
        setText(`fl-gpu-mem-${id}-${g.index}`, '数据已过期');
        setText(`fl-gpu-meta-${id}-${g.index}`, '状态未知 · 数据已过期');
        setBar(`fl-gpu-bar-${id}-${g.index}`, null, 'var(--text3)');
      });
      return;
    }
    setText(`fl-cpu-${id}`, percentText(metricValue(s.cpu_usage, s.cpu_usage_valid)), true);
    setText(`fl-mem-${id}`, percentText(metricValue(s.mem_percent, s.mem_percent_valid)), true);
    setHTMLIfChanged(`fl-net-${id}`, bandFlowHTML(s.net_rx_bps, s.net_tx_bps, true));
    setText(`fl-foot-info-${id}`, fleetFootInfo(s));
    setText(`fl-ts-${id}`, `${s.stale ? '数据已过期 · ' : '采集于 '}${s.timestamp}`);
    setHTMLIfChanged(`fl-cuda-wrap-${id}`, freeGpuButtonHTML((s.gpus_brief || []).map(g => ({...g, stale:s.stale})), true));

    (s.gpus_brief || []).forEach(g => {
      const mp = gpuMemoryPercent(g);
      const usersTxt = gpuOccupancyText({ ...g, stale: s.stale });
      const pillCls = gpuStatusInfo({...g, stale:s.stale}).cls;
      const pillTxt = pillCls === 'unknown' ? '未知' : g.free ? '空闲' : percentText(g.utilization);
      const pillEl = document.getElementById(`fl-gpu-pill-${id}-${g.index}`);
      if (pillEl) {
        pillEl.className = `gpu-status-pill ${pillCls}`;
        if (pillEl.textContent !== pillTxt) pillEl.textContent = pillTxt;
      }
      setBar(`fl-gpu-bar-${id}-${g.index}`, mp, mp === null ? 'var(--text3)' : grad(mp));
      setText(`fl-gpu-mem-${id}-${g.index}`, gpuMemoryText(g));
      setText(`fl-gpu-meta-${id}-${g.index}`, `${g.temperature === null ? 'N/A' : g.temperature + '°C'} · ${usersTxt}`);
    });
  });
}

function fleetFootInfo(s) {
  if (s.stale) return '数据已过期 · 暂不可分配';
  const availability = s.gpu_inventory_valid === false ? '空闲卡未知' : `空闲卡 ${s.gpu_free}/${s.gpu_total}`;
  return `${availability} · 在线会话 ${s.users_count}`;
}

function emptyGpuInventory(data) {
  if (data.stale) return emptyStateHTML('GPU 状态未知', '节点数据已过期，暂时无法确认显卡状态');
  return data.gpu_inventory_valid === false
    ? emptyStateHTML('GPU 信息采集失败', '显卡状态未知，等待下一次采样')
    : emptyStateHTML('未检测到 NVIDIA GPU', '该节点没有可用的 NVIDIA 显卡');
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

  const gpus = (s.gpus_brief || []).map(g => s.stale
    ? ({ ...g, stale: true, free: false, allocation_state: 'unknown', utilization: null,
        utilization_valid: false, memory_used: null, memory_total: null, memory_valid: false, temperature: null })
    : ({ ...g, stale: false }));
  const gpusHtml = gpus.length
    ? gpus.map(g => {
        const mp = gpuMemoryPercent(g);
        const usersTxt = gpuOccupancyText({ ...g, stale: s.stale });
        const pillCls = gpuStatusInfo(g).cls;
        const pillTxt = pillCls === 'unknown' ? '未知' : g.free ? '空闲' : percentText(g.utilization);
        return `<div class="fleet-gpu-row">
          <div class="fleet-gpu-top">
            <span class="fleet-gpu-name">
              <span class="gpu-tag">GPU ${g.index}</span>
              <span>${esc(g.name.replace('NVIDIA ', '').replace('GeForce ', ''))}</span>
            </span>
            <span class="gpu-status-pill ${pillCls}" id="fl-gpu-pill-${esc(id)}-${g.index}">${pillTxt}</span>
          </div>
          <div class="pbar" style="height:6px"><div class="pbar-fill" id="fl-gpu-bar-${esc(id)}-${g.index}" style="width:${clampPct(mp)}%;background:${mp === null ? 'var(--text3)' : grad(mp)}"></div></div>
          <div class="fleet-gpu-top" style="font-size:.72rem;color:var(--text2)">
            <span class="mono" id="fl-gpu-mem-${esc(id)}-${g.index}">${gpuMemoryText(g)}</span>
            <span id="fl-gpu-meta-${esc(id)}-${g.index}">${s.stale ? '状态未知 · 数据已过期' : `${g.temperature === null ? 'N/A' : g.temperature + '°C'} · ${esc(usersTxt)}`}</span>
          </div>
        </div>`;
      }).join('')
    : emptyGpuInventory(s);

  return `<div class="card fleet-card${animCls}" id="fl-card-${esc(id)}"${animStyle}>
    <div class="fleet-head">
      <div class="fleet-head-left">
        <span class="status-dot ${s.stale ? 'stale' : 'online'}" id="fl-dot-${esc(id)}"></span>
        <span class="fleet-head-title">${esc(s.name)}</span>
        <span class="mono copyable" style="font-size:.73rem;color:var(--text3)" data-copy="${esc(s.host)}" data-copy-label="IP">${esc(s.host)}</span>
      </div>
      <div style="display:flex;align-items:center;gap:.4rem">
        <span id="fl-cuda-wrap-${esc(id)}">${freeGpuButtonHTML(gpus, true)}</span>
        <button class="fleet-open-btn" data-switch-server="${esc(id)}">详情 →</button>
      </div>
    </div>
    <div class="fleet-stats-row">
      <div class="fleet-mini-stat"><div class="lbl">CPU</div><div class="val num" id="fl-cpu-${esc(id)}">${s.stale ? '未知' : percentText(metricValue(s.cpu_usage, s.cpu_usage_valid))}</div></div>
      <div class="fleet-mini-stat"><div class="lbl">内存</div><div class="val num" id="fl-mem-${esc(id)}">${s.stale ? '未知' : percentText(metricValue(s.mem_percent, s.mem_percent_valid))}</div></div>
      <div class="fleet-mini-stat"><div class="lbl">网络 I/O</div><div class="val num" id="fl-net-${esc(id)}">${bandFlowHTML(s.stale ? null : s.net_rx_bps, s.stale ? null : s.net_tx_bps, true)}</div></div>
    </div>
    <div class="fleet-gpus">${gpusHtml}</div>
    <div class="fleet-foot">
      <span id="fl-foot-info-${esc(id)}">${esc(fleetFootInfo(s))}</span>
      <span class="mono" id="fl-ts-${esc(id)}">${s.stale ? '数据已过期 · ' : '采集于 '}${esc(s.timestamp)}</span>
    </div>
  </div>`;
}

/* === SINGLE SERVER DASHBOARD === */
function renderDashboard(d, options = {}) {
  const advisorSlot = Object.keys(servers).length === 1 ? '<div id="advisor-slot"></div>' : '';
  const summarySlot = advisorSlot ? '<div id="usage-summary-slot"></div>' : '';
  const dataExpired = Boolean(d.stale);
  if (dataExpired) {
    d = { ...d,
      cpu: { ...d.cpu, usage: null, usage_valid: false, load_avg: [null, null, null] },
      memory: { ...d.memory, used: null, percent: null, percent_valid: false },
      swap: { ...d.swap, used: null, percent: null },
      disks: (d.disks || []).map(disk => ({ ...disk, used: null, free: null, percent: null })),
      network: { ...d.network, rx_bps: null, tx_bps: null, rx_valid: false, tx_valid: false },
      users: [],
      gpus: (d.gpus || []).map(g => ({ ...g, stale: true, free: false,
        allocation_state: 'unknown', utilization: null, utilization_valid: false,
        memory_used: null, memory_total: null, memory_valid: false,
        temperature: null, temperature_valid: false, fan_speed: null,
        power_draw: null, power_limit: null, processes: [] }))
    };
  } else {
    d = { ...d, gpus: (d.gpus || []).map(g => ({ ...g,
      stale: Boolean(g.stale), free: g.stale ? false : g.free,
      allocation_state: g.stale ? 'unknown' : g.allocation_state })) };
  }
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
    const sig = `offline|${d.server_id}|${d.error || ''}|${Boolean(advisorSlot)}`;
    if (lastViewSig !== sig) {
      lastViewSig = sig;
      el.innerHTML = advisorSlot + offlineHTML(d) + summarySlot;
    }
    window.gpuAdvisor?.mount();
    if (summarySlot) window.usageSummary?.mount();
    return;
  }

  const disks = getFilteredDisks(d);
  const viewSig = `online|${d.server_id}|stale:${Boolean(d.stale)}|probe:${probing.has(d.server_id)}|inventory:${d.gpu_inventory_valid !== false}|gpus:${(d.gpus || []).map(g => g.index).join(',')}|disks:${disks.map(dk => dk.mount).join(',')}|advisor:${Boolean(advisorSlot)}`;

  if (lastViewSig !== viewSig) {
    // The freshness clock can rebuild live metrics while polling is paused.
    // Keep this node's range results, controls and hover listeners intact.
    const savedRanges = options.loadResources === false && lastViewSig.startsWith(`online|${d.server_id}|`)
      ? el.querySelector('[data-detail-group="gpu-usage"]') : null;
    lastViewSig = viewSig;
    lastUsersStructSig = '';
    lastProcSigs = {};
    const historyBlock = historySectionHTML(d);
    const gpuUsageBlock = historyBlock + gpuUsageSectionHTML(d);
    el.innerHTML =
      serverInfoHTML(d) +
      overviewHTML(d) +
      advisorSlot +
      gpuSectionHTML(d) +
      summarySlot +
      detailGroupHTML('gpu-usage', 'GPU 历史趋势与明细', '', gpuUsageBlock) +
      detailGroupHTML('users', '在线用户', d.stale ? '数据已过期' : `${(d.users || []).length} 会话`, `<div id="users-wrap">${usersHTML(d, true)}</div>`) +
      detailGroupHTML('sys-disk', '系统资源与磁盘', `${disks.length} 分区`, sysAndDiskHTML(d, disks));
    lastUsersStructSig = computeUsersStructSig(d);
    (d.gpus || []).forEach(g => { lastProcSigs[g.index] = computeProcsSig(g); });
    if (savedRanges) {
      el.querySelector('[data-detail-group="gpu-usage"]').replaceWith(savedRanges);
    } else if (options.loadResources !== false) {
      loadHistory();
      loadGpuUsage();
    }
  } else {
    patchDashboard(d, disks);
  }
  applyDetailValidity(d);
  window.gpuAdvisor?.mount();
  if (summarySlot) window.usageSummary?.mount();
}

function applyDetailValidity(d) {
  const cpu = metricValue(d.cpu.usage, d.cpu.usage_valid);
  const mem = metricValue(d.memory.percent, d.memory.percent_valid);
  setText('ov-cpu-val', percentText(d.stale ? null : cpu));
  setText('ov-mem-val', percentText(d.stale ? null : mem));
  setText('sys-cpu-detail', percentText(d.stale ? null : cpu));
  if (cpu === null) { setBar('ov-cpu-bar', 0, 'var(--text3)'); setBar('sys-cpu-bar', 0, 'var(--text3)'); }
  if (mem === null) {
    setText('ov-mem-sub', '未知'); setText('sys-mem-detail', '未知');
    setBar('ov-mem-bar', 0, 'var(--text3)'); setBar('sys-mem-bar', 0, 'var(--text3)');
  }
  const gpuValues = d.gpus.map(g => metricValue(g.utilization, g.utilization_valid));
  const gpuMean = meanMetric(gpuValues);
  setText('ov-gpu-avg', '张 · 均载 ' + percentText(d.stale || gpuMean === null ? null : Math.round(gpuMean)));
  setText('ov-gpu-sub', d.stale ? '数据已过期 · 等待新的采样'
    : d.gpu_inventory_valid === false ? 'GPU 信息采集失败'
    : gpuValues.filter(v => v !== null).length + '/' + d.gpus.length + ' 张 GPU 指标有效');
  setBar('ov-gpu-bar', gpuMean, gpuMean === null ? 'var(--text3)' : 'var(--grad-gpu)');
  d.gpus.forEach(g => {
    const util = metricValue(g.utilization, g.utilization_valid);
    const memory = gpuMemoryPercent(g);
    setText('gpu-gauge-pct-' + g.index, percentText(d.stale ? null : util));
    const arc = document.getElementById('gpu-gauge-arc-' + g.index);
    if (arc && (d.stale || util === null)) { arc.setAttribute('stroke', 'var(--text3)'); arc.setAttribute('stroke-dashoffset', 2 * Math.PI * (126 / 2 - 13)); }
    setText('gpu-mem-text-' + g.index, d.stale ? '数据已过期' : gpuMemoryText(g));
    if (d.stale || memory === null) setBar('gpu-mem-bar-' + g.index, 0, 'var(--text3)');
  });
  const network = d.network || {};
  setText('sys-net-rx', fmtRate(d.stale ? null : metricValue(network.rx_bps, network.rx_valid)));
  setText('sys-net-tx', fmtRate(d.stale ? null : metricValue(network.tx_bps, network.tx_valid)));
  setText('sample-freshness', d.stale ? '数据已过期 · 等待新的采样' : '');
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
  const cpuPct = d.stale ? null : metricValue(d.cpu.usage, d.cpu.usage_valid);
  setTextPulse('ov-cpu-val', percentText(cpuPct));
  setBar('ov-cpu-bar', cpuPct, cpuPct === null ? 'var(--text3)' : 'var(--grad-cpu)');
  setText('ov-cpu-sub', d.stale ? '数据已过期' : `${d.cpu.cores} 核 · ${(d.cpu.model || '').split('@')[0].trim()}`);
  updateSparkline('ov-cpu-spark', history.map(h => h.cpu), '#6366f1', 100);

  const memPct = d.stale ? null : metricValue(d.memory.percent, d.memory.percent_valid);
  setTextPulse('ov-mem-val', percentText(memPct));
  setBar('ov-mem-bar', memPct, memPct === null ? 'var(--text3)' : 'var(--grad-mem)');
  setText('ov-mem-sub', d.stale ? '数据已过期' : `${fmtB(d.memory.used)} / ${fmtB(d.memory.total)}`);
  updateSparkline('ov-mem-spark', history.map(h => h.mem), '#10b981', 100);

  const gpus = d.gpus || [];
  const gpuNames = gpus.map(g => g.name.replace('NVIDIA ', '').replace('GeForce ', '')).join(' + ');
  const gpuMean = meanMetric(gpus.map(g => metricValue(g.utilization, g.utilization_valid)));
  const avgGpu = gpuMean === null ? null : clampPct(Math.round(gpuMean));
  setText('ov-gpu-count', d.gpu_inventory_valid === false ? '未知' : gpus.length);
  setTextPulse('ov-gpu-avg', '张 · 均载 ' + percentText(avgGpu));
  setBar('ov-gpu-bar', avgGpu, avgGpu === null ? 'var(--text3)' : 'var(--grad-gpu)');
  setText('ov-gpu-sub', d.stale ? '数据已过期 · 等待新的采样' : gpuNames || '未检测到 GPU');

  const loadStr = d.cpu.load_avg.map(formatLoadAvg).join(' / ');
  setTextPulse('ov-load-val', d.stale ? '数据已过期' : loadStr);
  const loadPct = !d.stale && d.cpu.cores > 0 ? clampPct(Math.round(d.cpu.load_avg[0] / d.cpu.cores * 100)) : null;
  setBar('ov-load-bar', loadPct, 'var(--grad-load)');

  // GPU Cards
  gpus.forEach(g => {
    const idx = g.index;
    const utilization = metricValue(g.utilization, g.utilization_valid, 0, 100);
    const util = clampPct(utilization);
    const mp = gpuMemoryPercent(g);

    const arc = document.getElementById(`gpu-gauge-arc-${idx}`);
    if (arc) {
      const r = 126 / 2 - 13, c = 2 * Math.PI * r;
      arc.setAttribute('stroke-dashoffset', c * (1 - util / 100));
      arc.setAttribute('stroke', gaugeStroke(util));
    }
    setText(`gpu-gauge-pct-${idx}`, `${util}%`, true);

    setText(`gpu-idle-${idx}`, gpuIdleText(g));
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
      const tc = g.temperature > GPU_TEMP_THRESHOLD ? 'var(--danger)' : g.temperature > Math.min(65, GPU_TEMP_THRESHOLD) ? 'var(--warn)' : 'var(--success)';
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
      return found ? metricValue(found.util) : null;
    });
    const gpuTimes = history.map(h => h.ts ?? h.t ?? '');
    setText(`gpu-spark-count-${idx}`, Math.max(1, gpuHist.length));
    const sparkBox = document.getElementById(`gpu-spark-box-${idx}`);
    if (sparkBox) sparkBox.innerHTML = gpuTrendChartSVG(idx, gpuHist, gpuTimes, (d.poll_interval || 1) * 1000);

    const pSig = computeProcsSig(g);
    if (lastProcSigs[idx] !== pSig) {
      lastProcSigs[idx] = pSig;
      setText(`gpu-proc-count-${idx}`, gpuProcessCount(g));
      const tbody = document.getElementById(`gpu-proc-tbody-${idx}`);
      if (tbody) tbody.innerHTML = gpuProcRowsHTML(g.processes, idx, g.stale, g.processes_valid);
    } else {
      g.processes.forEach((p, rowIdx) => {
        setText(`gpu-proc-cpu-${idx}-${p.pid}-${rowIdx}`, processCpuText(p.cpu_percent));
      });
    }
  });
  setHTMLIfChanged('gpu-cuda-copy-wrap', freeGpuButtonHTML(gpus));

  // Collapsible group summary counts
  setText('detail-count-sys-disk', `${disks.length} 分区`);
  setText('detail-count-users', d.stale ? '数据已过期' : `${(d.users || []).length} 会话`);

  // System Resources & Network
  setText('sys-cpu-detail', d.stale ? '数据已过期' : percentText(cpuPct));
  setBar('sys-cpu-bar', cpuPct, cpuPct === null ? 'var(--text3)' : grad(cpuPct));

  setText('sys-mem-detail', d.stale ? '数据已过期' : `${fmtB(d.memory.used)} / ${fmtB(d.memory.total)}`);
  setBar('sys-mem-bar', memPct, memPct === null ? 'var(--text3)' : grad(memPct));

  const swapPct = d.stale ? null : metricValue(d.swap.percent);
  setText('sys-swap-detail', d.stale ? '数据已过期' : `${fmtB(d.swap.used)} / ${fmtB(d.swap.total)}`);
  setBar('sys-swap-bar', swapPct, swapPct === null ? 'var(--text3)' : grad(swapPct));

  setText('sys-load-1', formatLoadAvg(d.cpu.load_avg[0]));
  setText('sys-load-5', formatLoadAvg(d.cpu.load_avg[1]));
  setText('sys-load-15', formatLoadAvg(d.cpu.load_avg[2]));

  const net = d.network || {};
  const { series: netSeries, peak: netPeak } = networkHistoryMetrics(history, net);
  setText('sys-net-rx', fmtRate(metricValue(net.rx_bps, net.rx_valid)));
  setText('sys-net-tx', fmtRate(metricValue(net.tx_bps, net.tx_valid)));
  setText('sys-net-peak', `峰值 ${fmtRate(netPeak)}`);
  updateSparkline('sys-net-spark', netSeries, '#059669', null);

  // Disks
  disks.forEach((dk, i) => {
    const dp = d.stale ? null : metricValue(dk.percent);
    setBar(`disk-bar-${i}`, dp, dp === null ? 'var(--text3)' : grad(dp));
    const detail = document.getElementById(`disk-detail-${i}`);
    if (detail) {
      detail.innerHTML = d.stale ? '数据已过期' : `<span>已用 ${fmtB(dk.used)} / ${fmtB(dk.total)}</span><span>可用 ${fmtB(dk.free)} (${dp}%)</span>`;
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
  const { linePath, areaPath, dots } = buildSparkPoints(values, fixedMax, w, h);
  const gradId = `sg-${id}`;
  return `<svg id="${esc(id)}" viewBox="0 0 ${w} ${h}" width="100%" height="100%" preserveAspectRatio="none">
    <defs>
      <linearGradient id="${esc(gradId)}" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="${color}" stop-opacity="0.28"/>
        <stop offset="100%" stop-color="${color}" stop-opacity="0.02"/>
      </linearGradient>
    </defs>
    <path id="${esc(id)}-area" d="${areaPath}" fill="url(#${esc(gradId)})"/>
    <path id="${esc(id)}-line" d="${linePath}" fill="none" stroke="${color}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>
    <g id="${esc(id)}-dots">${dots.map(point => `<circle cx="${point.split(',')[0]}" cy="${point.split(',')[1]}" r="1.8" fill="${color}"/>`).join('')}</g>
  </svg>`;
}

function buildSparkPoints(values, fixedMax, w, h) {
  const arr = (values || []).map(value => metricValue(value));
  const maxVal = fixedMax !== null ? Math.max(1, fixedMax) : Math.max(1, ...arr.filter(value => value !== null));
  const pad = 2;
  const usableH = h - pad * 2;
  const parts = [];
  let part = [];
  arr.forEach((v, i) => {
    if (v === null) {
      if (part.length) parts.push(part);
      part = [];
      return;
    }
    const x = arr.length > 1 ? (i / (arr.length - 1)) * w : w;
    const ratio = Math.max(0, Math.min(1, v / maxVal));
    const y = h - pad - ratio * usableH;
    part.push(`${x.toFixed(1)},${y.toFixed(1)}`);
  });
  if (part.length) parts.push(part);
  const pts = parts.flat().join(' ');
  const linePath = parts.map(coords => 'M' + coords.join(' L')).join(' ');
  const areaPath = parts.filter(coords => coords.length > 1).map(coords =>
    'M' + coords[0].split(',')[0] + ',' + h + ' L' + coords.join(' L') + ' L'
    + coords[coords.length - 1].split(',')[0] + ',' + h + ' Z').join(' ');
  const dots = parts.filter(coords => coords.length === 1).map(coords => coords[0]);
  return { pts, area: areaPath, linePath, areaPath, dots };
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

function gpuTrendChartSVG(idx, values, times, sampleIntervalMs = 1000) {
  const g = GPU_TREND_GEOM, color = 'var(--series-temp)';
  const pw = g.W - g.l - g.r, ph = g.H - g.t - g.b;
  const arr = (values || []).map(value => metricValue(value));
  const labels = times || [];
  const timestamps = arr.map((_, i) => {
    const numeric = metricValue(labels[i]);
    if (numeric !== null) return numeric;
    const parsed = Date.parse('1970-01-01T' + String(labels[i] || '') + 'Z');
    return Number.isFinite(parsed) ? parsed : i * sampleIntervalMs;
  });
  const start = timestamps.length ? timestamps[0] : 0;
  const end = Math.max(start + 1, timestamps.length ? timestamps[timestamps.length - 1] : 1);
  const xAt = i => g.l + (timestamps[i] - start) / (end - start) * pw;
  const yAt = value => g.t + ph - Math.max(0, Math.min(100, value)) / 100 * ph;
  const parts = []; let part = [];
  arr.forEach((value, i) => {
    if (value === null || (i && timestamps[i] - timestamps[i - 1] > 3 * sampleIntervalMs)) {
      if (part.length) parts.push(part); part = [];
    }
    if (value !== null) part.push([xAt(i), yAt(value)]);
  });
  if (part.length) parts.push(part);
  const gradId = 'gpu-trend-grad-' + idx;
  const grid = [0,50,100].map(value => '<line x1="' + g.l + '" y1="' + yAt(value) + '" x2="' + (g.l + pw)
    + '" y2="' + yAt(value) + '" style="stroke:var(--grid-line)"/><text x="' + (g.l - 8) + '" y="' + (yAt(value) + 4)
    + '" text-anchor="end" class="hist-axis-text">' + value + '%</text>').join('');
  const lines = parts.map(coords => {
    const points = coords.map(pair => pair.map(v => v.toFixed(1)).join(',')).join(' ');
    const area = coords[0][0] + ',' + (g.t + ph) + ' ' + points + ' ' + coords[coords.length - 1][0] + ',' + (g.t + ph);
    return '<polygon points="' + area + '" fill="url(#' + gradId + ')"/><polyline points="' + points
      + '" fill="none" style="stroke:' + color + '" stroke-width="2" stroke-linejoin="round"/>';
  }).join('');
  const ticks = timestamps.length ? [0, Math.floor((timestamps.length - 1) / 2), timestamps.length - 1] : [];
  const xLabels = [...new Set(ticks)].map(i => '<line x1="' + xAt(i) + '" y1="' + g.t + '" x2="' + xAt(i) + '" y2="' + (g.t + ph) + '" style="stroke:var(--grid-line)" stroke-dasharray="4 4"/><text x="' + xAt(i) + '" y="' + (g.t + ph + 16)
    + '" text-anchor="middle" class="hist-axis-text">' + esc(trendTickLabel(labels[i])) + '</text>').join('');
  return '<svg viewBox="0 0 ' + g.W + ' ' + g.H + '" width="100%" height="' + g.H
    + '" preserveAspectRatio="xMidYMid meet" role="img" aria-label="GPU 算力利用率趋势，横坐标为采样时间，纵坐标为利用率百分比">'
    + '<defs><linearGradient id="' + gradId + '" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" style="stop-color:'
    + color + '" stop-opacity="0.30"/><stop offset="100%" style="stop-color:' + color + '" stop-opacity="0.02"/></linearGradient></defs>'
    + grid + lines + xLabels + '<text x="12" y="' + (g.t + ph / 2) + '" transform="rotate(-90 12 ' + (g.t + ph / 2)
    + ')" text-anchor="middle" class="hist-axis-title">利用率 (%)</text><text x="' + (g.l + pw / 2) + '" y="' + (g.H - 4)
    + '" text-anchor="middle" class="hist-axis-title">采样时间</text></svg>';
}

function updateSparkline(id, values, color, fixedMax) {
  const svg = document.getElementById(id);
  if (!svg) return;
  const vb = (svg.getAttribute('viewBox') || '0 0 88 28').split(' ').map(Number);
  const { linePath, areaPath, dots } = buildSparkPoints(values, fixedMax, vb[2] || 88, vb[3] || 28);
  const line = document.getElementById(`${id}-line`);
  const poly = document.getElementById(`${id}-area`);
  if (line) line.setAttribute('d', linePath);
  if (poly) poly.setAttribute('d', areaPath);
  const markers = document.getElementById(`${id}-dots`);
  if (markers) markers.innerHTML = dots.map(point => `<circle cx="${point.split(',')[0]}" cy="${point.split(',')[1]}" r="1.8" fill="${color}"/>`).join('');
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
    <span id="sample-freshness" class="sample-freshness" role="status">${d.stale ? '数据已过期 · 等待新的采样' : ''}</span>
    <div class="server-info-actions"><span class="info-uptime-badge">⏱ 运行时间 <span id="info-uptime">${esc(up)}</span></span>
      <button class="probe-btn ripple-btn" id="probeBtn-${esc(d.server_id)}" data-probe-server="${esc(d.server_id)}" ${probing.has(d.server_id) ? 'disabled' : ''}>${probing.has(d.server_id) ? '正在探测...' : '↻ 立即探测'}</button>
    </div>
  </div>`;
}

function overviewHTML(d) {
  const gpus = d.gpus || [];
  const history = d.history || [];
  const gpuNames = gpus.map(g => g.name.replace('NVIDIA ', '').replace('GeForce ', '')).join(' + ');
  const gpuMean = meanMetric(gpus.map(g => metricValue(g.utilization, g.utilization_valid)));
  const avgGpu = gpuMean === null ? null : clampPct(Math.round(gpuMean));
  const loadPct = !d.stale && d.cpu.cores > 0 ? clampPct(Math.round(d.cpu.load_avg[0] / d.cpu.cores * 100)) : null;
  const cpuPct = clampPct(metricValue(d.cpu.usage, d.cpu.usage_valid, 0, 100));
  const memPct = clampPct(metricValue(d.memory.percent, d.memory.percent_valid, 0, 100));

  return `<div class="metrics-grid">
    <div class="card metric-card theme-cpu anim-enter" style="--stagger:1">
      <div class="metric-top"><span class="metric-label">CPU 使用率</span><span class="metric-icon-box ic-indigo">${ICONS.cpu}</span></div>
      <div class="metric-val-row">
        <div class="metric-value num" id="ov-cpu-val">${percentText(d.stale ? null : cpuPct)}</div>
        <div class="sparkline-box">${sparklineSVG('ov-cpu-spark', history.map(h => h.cpu), '#6366f1', 100)}</div>
      </div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-cpu-bar" style="width:${clampPct(cpuPct)}%;background:${d.stale ? 'var(--text3)' : 'var(--grad-cpu)'}"></div></div>
      <div class="metric-sub" id="ov-cpu-sub">${d.stale ? '数据已过期' : `${d.cpu.cores} 核 · ${esc((d.cpu.model || '').split('@')[0].trim())}`}</div>
    </div>
    <div class="card metric-card theme-mem anim-enter" style="--stagger:2">
      <div class="metric-top"><span class="metric-label">内存使用</span><span class="metric-icon-box ic-emerald">${ICONS.mem}</span></div>
      <div class="metric-val-row">
        <div class="metric-value num" id="ov-mem-val">${percentText(d.stale ? null : memPct)}</div>
        <div class="sparkline-box">${sparklineSVG('ov-mem-spark', history.map(h => h.mem), '#10b981', 100)}</div>
      </div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-mem-bar" style="width:${d.stale ? 0 : memPct}%;background:${d.stale ? 'var(--text3)' : 'var(--grad-mem)'}"></div></div>
      <div class="metric-sub num" id="ov-mem-sub">${d.stale ? '数据已过期' : fmtB(d.memory.used) + ' / ' + fmtB(d.memory.total)}</div>
    </div>
    <div class="card metric-card theme-gpu anim-enter" style="--stagger:3">
      <div class="metric-top"><span class="metric-label">GPU 设备</span><span class="metric-icon-box ic-amber">${ICONS.gpu}</span></div>
      <div class="metric-value num"><span id="ov-gpu-count">${d.gpu_inventory_valid === false ? '未知' : gpus.length}</span> <span id="ov-gpu-avg" style="font-size:.9rem;font-weight:600;color:var(--text2)">张 · 均载 ${percentText(d.stale ? null : avgGpu)}</span></div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-gpu-bar" style="width:${d.stale ? 0 : clampPct(avgGpu)}%;background:${d.stale || avgGpu === null ? 'var(--text3)' : 'var(--grad-gpu)'}"></div></div>
      <div class="metric-sub" id="ov-gpu-sub">${esc(gpuNames || '未检测到 GPU')}</div>
    </div>
    <div class="card metric-card theme-load anim-enter" style="--stagger:4">
      <div class="metric-top"><span class="metric-label">系统负载均值</span><span class="metric-icon-box ic-sky">${ICONS.load}</span></div>
      <div class="metric-value-sm mono" id="ov-load-val">${d.stale ? '数据已过期' : d.cpu.load_avg.map(formatLoadAvg).join(' / ')}</div>
      <div class="metric-mini-bar"><div class="metric-mini-fill" id="ov-load-bar" style="width:${d.stale ? 0 : clampPct(loadPct)}%;background:${d.stale || loadPct === null ? 'var(--text3)' : 'var(--grad-load)'}"></div></div>
      <div class="metric-sub" id="ov-load-sub">1 / 5 / 15 分钟平均负载</div>
    </div>
  </div>`;
}

function gpuStatusInfo(g) {
  if (g.stale || g.allocation_state === 'unknown' || g.utilization_valid === false || g.memory_valid === false
      || metricValue(g.utilization) === null || gpuMemoryPercent(g) === null) return { cls: 'unknown', label: g.stale ? '数据已过期' : '状态未知' };
  if (g.temperature !== null && g.temperature > GPU_TEMP_THRESHOLD) return { cls: 'hot', label: '高温警戒' };
  return g.free || g.allocation_state === 'free'
    ? { cls: 'idle', label: '空闲待命' } : { cls: 'busy', label: '计算运行中' };
}

function gpuSectionHTML(d) {
  if (!d.gpus || d.gpus.length === 0) {
    return `<div class="section anim-enter" style="--stagger:5">
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.gpu}</span>GPU 使用情况</h2><span class="section-line"></span></div>
      <div class="card">${emptyGpuInventory(d)}</div>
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
    <div class="gpu-grid">${d.gpus.map((g, i) => gpuCardHTML(g, i, history, d.poll_interval || 1)).join('')}</div>
  </div>`;
}

function procTypeBadgeHTML(type) {
  if (!type || type === 'compute') return '';
  const text = type === 'graphics' ? '图形' : '计算+图形';
  return `<span class="proc-type-pill gfx">${text}</span>`;
}

function processCpuText(value) {
  const cpu = metricValue(value);
  return cpu === null ? 'CPU 未知' : `CPU ${cpu.toFixed(0)}%`;
}

function gpuProcessCount(gpu) {
  return gpu.stale || gpu.processes_valid === false ? '未知' : gpu.processes.length;
}

function gpuProcRowsHTML(procs, gpuIdx, stale = false, valid = true) {
  if (stale) return `<tr><td colspan="4">${emptyStateHTML('数据已过期', 'GPU 进程状态未知，等待新的采样')}</td></tr>`;
  if (!procs || procs.length === 0) {
    const message = valid ? emptyStateHTML('暂无 GPU 进程', '该卡当前没有运行中的计算或图形任务')
      : emptyStateHTML('进程信息采集失败', '占用用户未知，等待下一次采样');
    return `<tr><td colspan="4">${message}</td></tr>`;
  }
  const warning = valid ? '' : '<tr><td colspan="4">进程信息不完整，仅显示已采集到的进程</td></tr>';
  return warning + procs.map((p, rowIdx) => {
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
      <td class="mono" style="font-weight:600;color:var(--text);white-space:nowrap">${metricValue(p.gpu_memory) === null ? '未知' : esc(p.gpu_memory) + ' MiB'}<div id="gpu-proc-cpu-${gpuIdx}-${p.pid}-${rowIdx}" style="font-size:.67rem;color:var(--text3);font-weight:500">${processCpuText(p.cpu_percent)}</div></td>
      <td><div class="cmd-wrap">${metaRow}<div class="cmd-cell mono${expCls}" data-cmd-key="${esc(cmdKey)}" title="${esc(p.command)}">${esc(shortCmd(p.command))}</div></div></td>
    </tr>`;
  }).join('');
}

function gpuCardHTML(g, arrIdx, history = [], pollInterval = 1) {
  const util = metricValue(g.utilization, g.utilization_valid);
  const mp = gpuMemoryPercent(g);
  const st = gpuStatusInfo(g);

  const hasTemp = g.temperature !== null && g.temperature !== undefined;
  const tc = !hasTemp ? 'var(--text3)' : g.temperature > GPU_TEMP_THRESHOLD ? 'var(--danger)' : g.temperature > Math.min(65, GPU_TEMP_THRESHOLD) ? 'var(--warn)' : 'var(--success)';
  const tempText = g.stale ? '数据已过期' : hasTemp ? `${g.temperature}°C` : 'N/A';
  const tempPct = hasTemp ? clampPct(Math.round(g.temperature / 95 * 100)) : 0;

  const hasFan = g.fan_speed !== null && g.fan_speed !== undefined;
  const fanText = g.stale ? '数据已过期' : hasFan ? `${g.fan_speed}%` : 'N/A';
  const fanPct = hasFan ? clampPct(g.fan_speed) : 0;

  const hasPwr = g.power_draw !== null && g.power_draw !== undefined;
  const pwrText = g.stale ? '数据已过期' : hasPwr ? `${Math.round(g.power_draw)}W / ${g.power_limit ? Math.round(g.power_limit) + 'W' : 'N/A'}` : 'N/A';
  const pwrPct = hasPwr && g.power_limit > 0 ? clampPct(Math.round(g.power_draw / g.power_limit * 100)) : 0;

  const gpuHist = history.map(h => {
    const found = (h.gpus || []).find(item => item.index === g.index);
    return found ? metricValue(found.util) : null;
  });

  return `<div class="card gpu-card anim-enter" style="--stagger:${6 + arrIdx}">
    <div class="gpu-card-head">
      <div class="gpu-head-left">
        <h3>${esc(g.name.replace('NVIDIA ', ''))}</h3>
        <span class="gpu-status-pill ${st.cls}" id="gpu-status-${g.index}">${st.label}</span>
      </div>
      <span class="gpu-idx">GPU ${g.index}</span>
    </div>
    <div class="gpu-idle" id="gpu-idle-${g.index}">${esc(gpuIdleText(g))}</div>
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
      <div class="gpu-mem-header"><span class="l">显存占用</span><span class="r mono" id="gpu-mem-text-${g.index}">${gpuMemoryText(g)}</span></div>
      <div class="pbar"><div class="pbar-fill" id="gpu-mem-bar-${g.index}" style="width:${clampPct(mp)}%;background:${mp === null ? 'var(--text3)' : grad(mp)}"></div></div>
    </div>
    <div class="gpu-spark-wrap">
      <div class="gpu-spark-head"><span>算力利用率趋势 (最近 <span id="gpu-spark-count-${g.index}">${Math.max(1, gpuHist.length)}</span> 次采样)</span><span class="gpu-trend-axis-note">横轴：采样时间　·　纵轴：利用率 %</span></div>
      <div class="gpu-spark-box" id="gpu-spark-box-${g.index}">${gpuTrendChartSVG(g.index, gpuHist, history.map(h => h.ts ?? h.t ?? ''), pollInterval * 1000)}</div>
    </div>
    <div class="gpu-procs">
      <h4><span>运行中的 GPU 进程 (<span id="gpu-proc-count-${g.index}">${gpuProcessCount(g)}</span>)</span><span style="font-weight:500;text-transform:none;letter-spacing:0">点击目录可复制 · 点击命令展开</span></h4>
      <div class="table-scroll">
        <table class="proc-table"><thead><tr><th>用户</th><th>PID</th><th>显存 / CPU</th><th>任务命令与目录</th></tr></thead>
        <tbody id="gpu-proc-tbody-${g.index}">${gpuProcRowsHTML(g.processes, g.index, g.stale, g.processes_valid)}</tbody></table>
      </div>
    </div>
  </div>`;
}

function sysAndDiskHTML(d, disks) {
  const history = d.history || [];
  const net = d.network || {};
  const { series: netSeries, peak: netPeak } = networkHistoryMetrics(history, net);
  const cpuPct = d.stale ? null : metricValue(d.cpu.usage, d.cpu.usage_valid);
  const memPct = d.stale ? null : metricValue(d.memory.percent, d.memory.percent_valid);
  const swapPct = d.stale ? null : metricValue(d.swap.percent);

  const diskHtml = disks.length
    ? disks.map((dk, i) => {
        const dp = clampPct(dk.percent);
        return `<div class="disk-item">
          <div class="disk-header">
            <span class="disk-device mono">${esc(dk.device.replace('/dev/', ''))}</span>
            <span class="disk-mount mono" title="${esc(dk.mount)}">${esc(dk.mount)}</span>
          </div>
          <div class="pbar"><div class="pbar-fill" id="disk-bar-${i}" style="width:${d.stale ? 0 : dp}%;background:${d.stale ? 'var(--text3)' : grad(dp)}"></div></div>
          <div class="disk-detail num" id="disk-detail-${i}">${d.stale ? '数据已过期' : `<span>已用 ${fmtB(dk.used)} / ${fmtB(dk.total)}</span><span>可用 ${fmtB(dk.free)} (${dp}%)</span>`}</div>
        </div>`;
      }).join('')
    : emptyStateHTML('暂无磁盘数据', '该节点未返回可用的挂载点信息');

  return `<div class="sys-disk-grid">
    <div class="section anim-enter" style="margin-bottom:0;--stagger:8">
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.cpu}</span>系统资源与网络</h2><span class="section-line"></span></div>
      <div class="card">
        ${pbarHTML('CPU 使用率', cpuPct, d.stale ? '数据已过期' : `${Number(cpuPct).toFixed(1)}%`, 'sys-cpu')}
        ${pbarHTML('物理内存', memPct, d.stale ? '数据已过期' : `${fmtB(d.memory.used)} / ${fmtB(d.memory.total)}`, 'sys-mem')}
        ${pbarHTML('Swap 交换分区', swapPct, d.stale ? '数据已过期' : `${fmtB(d.swap.used)} / ${fmtB(d.swap.total)}`, 'sys-swap')}
        <div class="load-avg">
          <div class="load-item"><div class="load-val mono" id="sys-load-1">${formatLoadAvg(d.cpu.load_avg[0])}</div><div class="load-label">1 分钟负载</div></div>
          <div class="load-item"><div class="load-val mono" id="sys-load-5">${formatLoadAvg(d.cpu.load_avg[1])}</div><div class="load-label">5 分钟负载</div></div>
          <div class="load-item"><div class="load-val mono" id="sys-load-15">${formatLoadAvg(d.cpu.load_avg[2])}</div><div class="load-label">15 分钟负载</div></div>
        </div>
        <div class="net-box">
          <div class="net-rates">
            <div class="net-rate-item"><span class="net-rate-lbl">网络接收 (RX)</span><span class="net-rate-val mono net-rx" id="sys-net-rx">${fmtRate(metricValue(net.rx_bps, net.rx_valid))}</span></div>
            <div class="net-rate-item"><span class="net-rate-lbl">网络发送 (TX)</span><span class="net-rate-val mono net-tx" id="sys-net-tx">${fmtRate(metricValue(net.tx_bps, net.tx_valid))}</span></div>
          </div>
          <div class="net-spark-wrap">
            <span class="net-peak mono" id="sys-net-peak">峰值 ${fmtRate(netPeak)}</span>
            <div class="sparkline-box" style="width:140px;height:32px">${sparklineSVG('sys-net-spark', netSeries, '#059669', null, 140, 32)}</div>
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
  const list = d.stale ? [] : (d.users || []);
  const animAttr = animate ? ' class="section anim-enter" style="--stagger:10"' : ' class="section"';
  if (list.length === 0) {
    return `<div${animAttr}>
      <div class="section-head"><h2 class="section-title"><span class="section-icon">${ICONS.users}</span>在线用户</h2><span class="section-line"></span></div>
      <div class="card text-center text-muted" style="padding:1.6rem">${d.stale ? "数据已过期，在线用户状态未知" : "当前无在线用户"}</div>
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
  const color = metricValue(pct) === null ? 'var(--text3)' : gaugeStroke(clamped);
  return `<svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}">
    <circle cx="${size/2}" cy="${size/2}" r="${r + 6}" fill="none" stroke="rgba(148,163,184,0.18)" stroke-width="1" stroke-dasharray="2 4"/>
    <circle cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="#e2e8f0" stroke-width="10"/>
    <circle id="gpu-gauge-arc-${idx}" cx="${size/2}" cy="${size/2}" r="${r}" fill="none" stroke="${color}" stroke-width="10"
      stroke-dasharray="${c}" stroke-dashoffset="${off}" transform="rotate(-90 ${size/2} ${size/2})"
      stroke-linecap="round" style="transition:stroke-dashoffset .75s cubic-bezier(.4,0,.2,1);filter:drop-shadow(0 2px 6px rgba(15,23,42,0.12))"/>
    <text id="gpu-gauge-pct-${idx}" x="${size/2}" y="${size/2 - 3}" text-anchor="middle" fill="#0f172a" font-size="22" font-weight="800">${percentText(pct)}</text>
    <text x="${size/2}" y="${size/2 + 16}" text-anchor="middle" fill="#64748b" font-size="10.5" font-weight="600">GPU 利用率</text>
  </svg>`;
}

function formatLoadAvg(value) {
  const n = metricValue(value);
  return n === null ? '未知' : n.toFixed(2);
}

function pbarHTML(label, pct, detail, idPrefix) {
  const value = metricValue(pct);
  const cp = value === null ? 0 : clampPct(value);
  const color = value === null ? 'var(--text3)' : grad(cp);
  return `<div class="pbar-wrap"><div class="pbar-header"><span class="l">${label}</span><span class="r mono" id="${idPrefix}-detail">${detail}</span></div>
    <div class="pbar"><div class="pbar-fill" id="${idPrefix}-bar" style="width:${cp}%;background:${color}"></div></div></div>`;
}

function computeProcsSig(gpu) {
  return `${gpu.processes_valid !== false}|` + (gpu.processes || []).map(p =>
    `${p.pid}:${p.type || 'compute'}:${p.user}:${p.gpu_memory}:${p.cwd || ''}:${p.command}`).join('|');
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
function networkReadingTotal(sample = {}) {
  const rx = metricValue(sample.rx_bps, sample.rx_valid);
  const tx = metricValue(sample.tx_bps, sample.tx_valid);
  return rx === null || tx === null ? null : rx + tx;
}

function networkHistoryMetrics(history, network) {
  const series = (history || []).map(sample => networkReadingTotal(sample));
  const measured = series.filter(value => value !== null);
  const peak = series.length ? (measured.length ? Math.max(...measured) : null) : networkReadingTotal(network);
  return { series, peak };
}

function fmtRate(bps) {
  if (metricValue(bps) === null) return '未知';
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
  const util = Object.prototype.hasOwnProperty.call(p, 'gpu_util_avg')
    ? metricValue(p.gpu_util_avg) : meanMetric(gs.map(g => g.util));
  const temps = gs.map(g => metricValue(g.temp)).filter(value => value !== null);
  return {
    cpu: metricValue(p.cpu),
    mem: metricValue(p.mem),
    gpu: util,
    temp: temps.length ? Math.max(...temps) : null,
    rx: metricValue(p.rx_bps),
    tx: metricValue(p.tx_bps),
  };
}

function renderHistoryChart(points, meta = lastHistoryMeta) {
  const W = 900, H = 280;
  const m = { l: 62, r: 20, t: 18, b: 50 };
  const pw = W - m.l - m.r;
  const ph = H - m.t - m.b;
  const enriched = points.filter(p => Number.isFinite(Number(p.ts_ms))).map(p => ({
    ts: Number(p.ts_ms), ...historyRowValues(p), segments: p.segments || {},
  })).sort((a, b) => a.ts - b.ts);
  const n = enriched.length;
  lastChartPoints = enriched;
  const start = metricValue(meta.start_ms) ?? (n ? enriched[0].ts : Date.now());
  const end = Math.max(start + 1, metricValue(meta.end_ms) ?? (n ? enriched[n - 1].ts : start + 1));
  const xTime = ts => m.l + Math.max(0, Math.min(1, (ts - start) / (end - start))) * pw;
  const xAt = i => xTime(enriched[i].ts);
  lastHistoryGeometry = { start, end, m, pw, W, H };
  const yAt = v => m.t + ph - (Math.max(0, Math.min(100, v)) / 100) * ph;

  const yTicks = [0, 25, 50, 75, 100];
  const hGrid = yTicks.map(v => `
    <line x1="${m.l}" y1="${yAt(v)}" x2="${m.l + pw}" y2="${yAt(v)}" style="stroke:var(--grid-line)" stroke-width="1"/>
    <text x="${m.l - 10}" y="${yAt(v) + 4}" text-anchor="end" class="hist-axis-text">${v}%</text>`).join('');

  const tickCount = n ? 6 : 0;
  const vGrid = [];
  const xLabels = [];
  const axisLabel = historyHours >= 24 ? formatAxisDateTime : formatAxisTime;
  for (let i = 0; i < tickCount; i++) {
    const ts = start + i * (end - start) / (tickCount - 1);
    const x = xTime(ts);
    vGrid.push(`<line x1="${x}" y1="${m.t}" x2="${x}" y2="${m.t + ph}" style="stroke:var(--grid-line)" stroke-width="1" stroke-dasharray="4 4"/>`);
    xLabels.push(`<text x="${x}" y="${m.t + ph + 20}" text-anchor="middle" class="hist-axis-text">${esc(axisLabel(ts))}</text>`);
  }

  const visibleSeries = HIST_SERIES.filter(s => !hiddenHistorySeries.has(s.key));
  const hasMeasurements = enriched.some(point => visibleSeries.some(series => point[series.key] !== null));
  const unknownNotice = hasMeasurements ? '' : `<text x="${m.l + pw / 2}" y="${m.t + ph / 2}" text-anchor="middle" class="hist-axis-title">指标未知 · 暂无有效采样</text>`;
  const lines = visibleSeries.map(s => {
    const parts = [];
    let part = [], previous = null;
    enriched.forEach((p, i) => {
      const value = p[s.key], segment = p.segments[s.key];
      const changed = previous && (segment !== undefined && segment !== previous.segments[s.key]);
      const rawGap = previous && segment === undefined && p.ts - previous.ts > 3 * (meta.sample_interval_ms || 10000);
      if (value === null || changed || rawGap) { if (part.length) parts.push(part); part = []; }
      if (value !== null) part.push(`${xAt(i).toFixed(1)},${yAt(value).toFixed(1)}`);
      previous = value === null ? null : p;
    });
    if (part.length) parts.push(part);
    const dots = n <= 60 ? enriched.map((p, i) => p[s.key] === null ? '' :
      `<circle cx="${xAt(i).toFixed(1)}" cy="${yAt(p[s.key]).toFixed(1)}" r="2.4" style="fill:${s.color}"><title>${esc(fmtHistoryTime(p.ts))} · ${esc(s.label)} ${p[s.key].toFixed(1)}%</title></circle>`
    ).join('') : '';
    return parts.map(coords => `<polyline points="${coords.join(' ')}" fill="none" style="stroke:${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`).join('') + dots;
  }).join('');

  return `<svg viewBox="0 0 ${W} ${H}" width="100%" height="${H}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="历史利用率趋势图，横坐标为采集时间，纵坐标为百分比">
    <rect x="${m.l}" y="${m.t}" width="${pw}" height="${ph}" style="fill:var(--bg-subtle)"/>
    ${hGrid}${vGrid.join('')}
    <line x1="${m.l}" y1="${m.t + ph}" x2="${m.l + pw}" y2="${m.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    <line x1="${m.l}" y1="${m.t}" x2="${m.l}" y2="${m.t + ph}" style="stroke:var(--text3)" stroke-width="1.2"/>
    ${lines}${unknownNotice}${xLabels.join('')}
    <text x="16" y="${m.t + ph / 2}" transform="rotate(-90 16 ${m.t + ph / 2})" text-anchor="middle" class="hist-axis-title">纵坐标 · 利用率 (%)</text>
    <text x="${m.l + pw / 2}" y="${H - 8}" text-anchor="middle" class="hist-axis-title">横坐标 · 采集时间</text>
  </svg>`;
}


var lastChartPoints = [];
let lastHistoryGeometry = null;

function historyHoverSample(timestamp) {
  if (!lastChartPoints.length) return null;
  let lo = 0, hi = lastChartPoints.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (lastChartPoints[mid].ts < timestamp) lo = mid + 1; else hi = mid;
  }
  const left = lastChartPoints[Math.max(0, lo - 1)];
  const right = lastChartPoints[Math.min(lastChartPoints.length - 1, lo)];
  const point = Math.abs(timestamp - left.ts) <= Math.abs(right.ts - timestamp) ? left : right;
  const missing = {};
  HIST_SERIES.forEach(series => {
    const key = series.key;
    const outside = timestamp < lastChartPoints[0].ts || timestamp > lastChartPoints[lastChartPoints.length - 1].ts;
    const segmentGap = left !== right && timestamp > left.ts && timestamp < right.ts
      && (left.segments[key] !== right.segments[key] || left[key] === null || right[key] === null);
    const legacyGap = left !== right && left.segments[key] === undefined
      && right.ts - left.ts > 3 * (lastHistoryMeta.sample_interval_ms || 10000);
    missing[key] = outside || segmentGap || legacyGap;
  });
  return { point, missing };
}

function bindHistoryHover() {
  const wrap = document.getElementById('hist-chart');
  if (!wrap || wrap.dataset.hoverBound === '1') return;
  wrap.dataset.hoverBound = '1';
  wrap.addEventListener('mousemove', e => {
    const tooltip = document.getElementById('hist-tooltip');
    const cross = document.getElementById('hist-crosshair');
    const stage = wrap.parentElement;
    const svg = wrap.querySelector('svg');
    const geom = lastHistoryGeometry;
    if (!tooltip || !cross || !stage || !svg || !geom || !lastChartPoints.length) return;
    const rect = svg.getBoundingClientRect();
    if (!rect.width) return;
    let svgX;
    const matrix = svg.getScreenCTM && svg.getScreenCTM();
    if (matrix && svg.createSVGPoint) {
      const cursor = svg.createSVGPoint(); cursor.x = e.clientX; cursor.y = e.clientY;
      svgX = cursor.matrixTransform(matrix.inverse()).x;
    } else {
      const scale = Math.min(rect.width / geom.W, rect.height / geom.H);
      svgX = (e.clientX - rect.left - (rect.width - geom.W * scale) / 2) / scale;
    }
    const ratio = Math.max(0, Math.min(1, (svgX - geom.m.l) / geom.pw));
    const sample = historyHoverSample(geom.start + ratio * (geom.end - geom.start));
    if (!sample) return;
    const p = sample.point;
    const visible = HIST_SERIES.filter(s => !hiddenHistorySeries.has(s.key));
    const noSample = visible.length && visible.every(s => sample.missing[s.key]);
    const stageRect = stage.getBoundingClientRect();
    let x = e.clientX - stageRect.left;
    if (!noSample && matrix && svg.createSVGPoint) {
      const position = svg.createSVGPoint();
      position.x = geom.m.l + (p.ts - geom.start) / (geom.end - geom.start) * geom.pw;
      position.y = geom.m.t;
      x = position.matrixTransform(matrix).x - stageRect.left;
    }
    cross.style.left = x + 'px'; cross.style.display = noSample ? 'none' : 'block';
    const rows = visible.map(s => '<div class="tt-row"><span>' + esc(s.label) + '</span><b>'
      + (sample.missing[s.key] ? '无采样' : percentText(p[s.key])) + '</b></div>').join('');
    tooltip.innerHTML = '<b>' + (noSample ? '无采样' : esc(fmtHistoryTime(p.ts))) + '</b>' + rows;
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
  chartEl.innerHTML = renderHistoryChart(lastHistoryPoints) + historyLegendHTML();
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
  else if (error && error.code === 'HTTP_ERROR' && error.status === 503) reason = '历史数据暂不可用（HTTP 503），请稍后重试';
  else if (error && error.code === 'HTTP_ERROR') reason = '服务返回 HTTP ' + error.status;
  else if (error && error.code === 'INVALID_JSON') reason = '返回数据格式异常，请重试';
  box.innerHTML = '<div class="empty-state"><span class="empty-title">'
    + (kind === 'history' ? '历史图表读取失败' : 'GPU 进程历史读取失败')
    + '</span><span>' + esc(reason) + '</span><button type="button" class="hist-range" data-range-retry="'
    + kind + '">重试</button></div>';
}

function renderHistorySection(points, total, rangeKey, meta = {}) {
  const countEl = document.getElementById('hist-count');
  const chartEl = document.getElementById('hist-chart');
  clearRangeDisplay('history');
  finishRangeLoading(chartEl, rangeKey);
  if (countEl) countEl.textContent = (Number.isFinite(total) ? total : points.length)
    + (meta.truncated ? ' / ' + meta.available_total + ' 点（范围已截断）' : ' 点');
  lastHistoryPoints = points;
  lastHistoryMeta = meta;
  if (!points.length) {
    if (chartEl) chartEl.innerHTML = emptyStateHTML('该时间范围内暂无采样数据', '稍后再试，或切换到更长的时间范围');
    return;
  }
  if (chartEl) chartEl.innerHTML = renderHistoryChart(points, meta) + historyLegendHTML();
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
        <button class="hist-range ${gpuUsageHours === 72 ? 'active' : ''}" data-gpu-usage-hours="72">近 3 天</button>
        <button class="hist-range ${gpuUsageHours === 168 ? 'active' : ''}" data-gpu-usage-hours="168">近 7 天</button>
        <button class="hist-range ${gpuUsageHours === 360 ? 'active' : ''}" data-gpu-usage-hours="360">近 15 天</button>
      </div>
      <span class="count-pill num" id="gpu-usage-count">--</span>
      <span class="section-line"></span>
    </div>
    <div class="gpu-usage-toolbar">
      <span class="hist-label">排序</span>
      <div class="hist-range-group" id="gpu-usage-sort-group">
        <button class="hist-range ${gpuUsageSort === 'time' ? 'active' : ''}" data-gpu-usage-sort="time">时间倒序</button>
        <button class="hist-range ${gpuUsageSort === 'duration' ? 'active' : ''}" data-gpu-usage-sort="duration">时长倒序</button>
      </div>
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

function fmtUsageTimeFull(ts) {
  if (ts === null || ts === undefined || ts === '') return '';
  const d = new Date(Number(ts));
  if (isNaN(d.getTime())) return '';
  const p = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ` +
    `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function fmtUsageRange(firstSeen, lastSeen) {
  const a = new Date(Number(firstSeen));
  const b = new Date(Number(lastSeen));
  if (isNaN(a.getTime()) || isNaN(b.getTime())) return '';
  const p = n => String(n).padStart(2, '0');
  const day = d => `${p(d.getMonth() + 1)}/${p(d.getDate())}`;
  const clock = d => `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  const sameDay = a.getFullYear() === b.getFullYear()
    && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();
  return sameDay
    ? `${day(a)} ${clock(a)} ~ ${clock(b)}`
    : `${day(a)} ${clock(a)} ~ ${day(b)} ${clock(b)}`;
}

function gpuUsageTableHTML(items, total, truncated) {
  if (!items.length) {
    return emptyStateHTML(
      `近 ${gpuUsageHours} 小时没有 GPU 进程记录`,
      '有任务运行后会自动按用户、命令与显存聚合'
    );
  }
  const rows = items.map(x => {
    const timeRange = esc(fmtUsageRange(x.first_seen, x.last_seen));
    const timeTitle = esc(fmtUsageTimeFull(x.first_seen)) + ' ~ ' + esc(fmtUsageTimeFull(x.last_seen));
    const command = esc(x.command || '');
    const cwd = esc(x.cwd || '');
    return `<tr>
      <td class="mono" title="${timeTitle}">${timeRange}</td>
      <td class="num">${x.gpu_index}</td>
      <td>${esc(x.user || 'unknown')}</td>
      <td class="mono">${x.pid}</td>
      <td>
        <div class="gpu-usage-cmd mono copyable" data-copy="${command}" data-copy-label="命令" title="${command}">${command || '-'}</div>
        ${cwd ? `<div class="gpu-usage-cwd mono copyable" data-copy="${cwd}" data-copy-label="工作目录" title="${cwd}">${cwd}</div>` : ''}
      </td>
      <td class="num">${metricValue(x.peak_gpu_mem) === null ? '未知' : fmtMiB(x.peak_gpu_mem)}<span class="gpu-usage-sub"> / ${metricValue(x.last_gpu_mem) === null ? '未知' : fmtMiB(x.last_gpu_mem)}</span></td>
      <td class="num">${fmtDuration(x.duration_ms)}</td>
      <td>${esc(x.type || 'compute')}<span class="gpu-usage-sub"> · ${x.samples} 次</span></td>
    </tr>`;
  }).join('');
  const totalCount = Number.isFinite(total) ? Math.max(items.length, total) : items.length;
  const more = truncated && totalCount > items.length
    ? `<div class="gpu-usage-more">服务端仅返回 ${items.length} 条，共 ${totalCount} 条（可提高上限以显示全部）</div>` : '';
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
  const users = new Set();
  let peak = null;
  for (const item of lastGpuUsageItems) {
    users.add(item.user);
    const value = metricValue(item.peak_gpu_mem);
    if (value !== null && (peak === null || value > peak)) peak = value;
  }
  const scope = truncated || totalCount > lastGpuUsageItems.length ? '个已载入任务' : '个任务';
  setText('gpu-usage-summary',
    `${lastGpuUsageItems.length} ${scope} · ${users.size} 位用户 · 峰值显存 ${peak === null ? '未知' : fmtMiB(peak)}`);
  setHTMLIfChanged('gpu-usage-table', gpuUsageTableHTML(lastGpuUsageItems, total, truncated));
}

function rangeCacheState(cache, cacheKey, lastRequestAt) {
  const now = Date.now();
  const cached = cache.get(cacheKey);
  // After a clock rollback, neither the response nor its refresh timer is current.
  const rolledBack = now < lastRequestAt || (cached !== undefined && now < cached.at);
  if (rolledBack) cache.clear();
  const ttl = 25000;
  return {
    now, rolledBack,
    payload: !rolledBack && cached && now - cached.at < ttl ? cached.payload : null,
    recentRequest: !rolledBack && now - lastRequestAt < ttl,
  };
}

async function loadGpuUsage(force, options = {}) {
  if (!isNodeView()) return;
  const box = document.getElementById('gpu-usage-table');
  if (!box) return;
  const node = current, hours = gpuUsageHours, sort = gpuUsageSort,
    epoch = switchEpoch, version = gpuUsageRangeVersion;
  const key = node + '|' + hours + '|' + sort + '|' + epoch + '|' + version;
  const cacheKey = node + '|' + hours + '|' + sort;
  if (gpuUsageRequest && gpuUsageRequest.key !== key) abortRangeRequest('gpuUsage');
  if ((gpuUsageRequest && gpuUsageRequest.key === key) || gpuUsageLoading === key) {
    if (box.dataset.rangeKey !== key) showRangeLoading('gpuUsage');
    return;
  }
  const state = rangeCacheState(gpuUsageResponseCache, cacheKey, lastGpuUsageAt);
  if (state.payload) {
    const { items, total, truncated } = state.payload;
    renderGpuUsage(items, total, truncated, key);
    if (!force) return;
  }
  if (!force && box.dataset.rangeKey === key && key === lastGpuUsageKey && state.recentRequest) return;
  if (state.rolledBack || box.dataset.rangeKey !== key) showRangeLoading('gpuUsage');
  const isCurrent = () => current === node && gpuUsageHours === hours
    && gpuUsageSort === sort && switchEpoch === epoch && gpuUsageRangeVersion === version;
  gpuUsageLoading = key;
  lastGpuUsageKey = key;
  lastGpuUsageAt = state.now;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) controller.abort();
    else options.signal.addEventListener('abort', cancel, { once: true });
  }
  const activeRequest = { key, controller };
  gpuUsageRequest = activeRequest;
  try {
    const payload = await apiFetchJson(
      '/api/gpu-usage/' + encodeURIComponent(node) + '?hours=' + hours
        + '&sort=' + sort + '&limit=100000',
      { signal: controller.signal, timeoutMs: RANGE_REQUEST_TIMEOUT_MS, timeoutToast: false });
    if (!payload || !Array.isArray(payload.items)) throw apiError('返回数据格式异常', 'INVALID_JSON');
    if (!controller.signal.aborted) rememberRangeResponse(gpuUsageResponseCache, cacheKey, payload);
    if (!controller.signal.aborted && isCurrent()) renderGpuUsage(payload.items || [], payload.total, payload.truncated, key);
  } catch (error) {
    if (controller.signal.aborted || !isCurrent()) return;
    showRangeError('gpuUsage', error);
  } finally {
    if (options.signal) options.signal.removeEventListener('abort', cancel);
    if (controller.signal.aborted && gpuUsageRequest === activeRequest) cancelRangeLoading('gpuUsage');
    if (gpuUsageLoading === key) gpuUsageLoading = '';
    if (gpuUsageRequest === activeRequest) gpuUsageRequest = null;
  }
}

async function loadHistory(force, options = {}) {
  if (!isNodeView()) return;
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
  const state = rangeCacheState(historyResponseCache, cacheKey, lastHistoryAt);
  if (state.payload) {
    renderHistorySection(state.payload.points, state.payload.total, key, state.payload);
    if (!force) return;
  }
  if (!force && chart.dataset.rangeKey === key && key === lastHistoryKey && state.recentRequest) return;
  if (state.rolledBack || chart.dataset.rangeKey !== key) showRangeLoading('history');
  const isCurrent = () => current === node && historyHours === hours
    && switchEpoch === epoch && historyRangeVersion === version;
  historyLoading = key;
  lastHistoryKey = key;
  lastHistoryAt = state.now;
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (options.signal) {
    if (options.signal.aborted) controller.abort();
    else options.signal.addEventListener('abort', cancel, { once: true });
  }
  const activeRequest = { key, controller };
  historyRequest = activeRequest;
  try {
    const payload = await apiFetchJson('/api/history/' + encodeURIComponent(node) + '?hours=' + hours, {
      signal: controller.signal, timeoutMs: RANGE_REQUEST_TIMEOUT_MS, timeoutToast: false,
    });
    if (!payload || !Array.isArray(payload.points)) throw apiError('返回数据格式异常', 'INVALID_JSON');
    if (!controller.signal.aborted) rememberRangeResponse(historyResponseCache, cacheKey, payload);
    if (!controller.signal.aborted && isCurrent()) renderHistorySection(payload.points || [], payload.total, key, payload);
  } catch (error) {
    if (controller.signal.aborted || !isCurrent()) return;
    showRangeError('history', error);
  } finally {
    if (options.signal) options.signal.removeEventListener('abort', cancel);
    if (controller.signal.aborted && historyRequest === activeRequest) cancelRangeLoading('history');
    if (historyLoading === key) historyLoading = '';
    if (historyRequest === activeRequest) historyRequest = null;
  }
}

function cancelRangeLoading(kind) {
  const box = document.getElementById(kind === 'history' ? 'hist-chart' : 'gpu-usage-table');
  // Background refreshes leave existing results in place; only replace a visible spinner.
  if (!box || box.getAttribute('aria-busy') !== 'true') return;
  finishRangeLoading(box);
  box.innerHTML = '<div class="empty-state"><span class="empty-title">已暂停加载</span>'
    + '<button type="button" class="hist-range" data-range-retry="' + kind + '">重新加载</button></div>';
}

function abortRangeRequest(kind) {
  const active = kind === 'history' ? historyRequest : gpuUsageRequest;
  if (active) active.controller.abort();
  if (kind === 'history') { historyRequest = null; historyLoading = ''; }
  else { gpuUsageRequest = null; gpuUsageLoading = ''; }
  if (active) cancelRangeLoading(kind);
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
