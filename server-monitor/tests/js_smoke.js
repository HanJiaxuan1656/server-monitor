/* Node 侧前端冒烟测试：加载 monitor.js 并验证关键函数与纯函数行为。
   由 tests/test_frontend.py 调用，无需浏览器或第三方依赖。 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const jsPath = path.join(__dirname, '..', 'static', 'monitor.js');
const code = fs.readFileSync(path.join(__dirname, '../static/gpu-advisor.js'), 'utf8') + '\n' + fs.readFileSync(jsPath, 'utf8');

const handlers = {};
const elements = new Map();
const timers = new Map();
let nextTimerId = 1;

function makeEl(id) {
  const classes = new Set();
  const attributes = new Map();
  return {
    id,
    style: {}, dataset: {}, value: '', innerHTML: '', textContent: '',
    classList: {
      add(...names) { names.forEach(name => classes.add(name)); },
      remove(...names) { names.forEach(name => classes.delete(name)); },
      toggle(name, force) {
        const enabled = force === undefined ? !classes.has(name) : Boolean(force);
        if (enabled) classes.add(name); else classes.delete(name);
        return enabled;
      },
      contains(name) { return classes.has(name); },
    },
    addEventListener() {}, appendChild() {}, remove() {},
    setAttribute(name, value) { attributes.set(name, String(value)); },
    getAttribute(name) { return attributes.has(name) ? attributes.get(name) : null; },
    removeAttribute(name) { attributes.delete(name); },
    focus() {}, closest() { return null; },
    querySelector() { return null; }, querySelectorAll() { return []; },
    getBoundingClientRect() { return { width: 0, height: 0, left: 0, top: 0 }; },
  };
}

const documentStub = {
  hidden: false,
  body: makeEl('body'),
  documentElement: { dataset: {} },
  addEventListener(type, fn) { handlers[type] = fn; },
  querySelector(sel) {
    if (sel === 'meta[name="csrf-token"]') return { content: 'test-csrf-token' };
    if (sel === 'meta[name="offline-retry"]') return { content: '30' };
    return null;
  },
  querySelectorAll() { return []; },
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  },
  createElement(tag) { return makeEl(tag); },
};

const fetchCalls = [];
const windowStub = {
  fetch(url, options = {}) {
    let resolve;
    let reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    const call = { url: String(url), options, promise, resolve, reject, settled: false,
      timer: Array.from(timers.values()).slice(-1)[0] };
    call.resolve = value => { call.settled = true; resolve(value); };
    call.reject = error => { call.settled = true; reject(error); };
    fetchCalls.push(call);
    return promise;
  },
  location: { href: '' },
  isSecureContext: false,
  matchMedia() { return { matches: false }; },
  addEventListener() {},
};

const sandbox = {
  document: documentStub,
  window: windowStub,
  console,
  navigator: { clipboard: null },
  CSS: { escape: s => String(s) },
  Date, Number, Math, JSON, String, Array, Object, Set, Map, Promise, Error, RegExp, isNaN,
  setInterval() { return 0; }, clearInterval() {},
  setTimeout(callback, ms) {
    const id = nextTimerId++;
    timers.set(id, { id, callback, ms });
    return id;
  },
  clearTimeout(id) { timers.delete(id); },
  requestAnimationFrame() { return 0; },
  AbortController,
};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: 'monitor.js' });

const required = [
  'apiFetch', 'csrfToken', 'fetchAll', 'manualRefresh', 'switchServer',
  'renderTabs', 'renderDashboard', 'renderFleetOverview', 'refreshEvents',
  'renderEvents', 'toggleAlertPanel', 'ackAllEvents', 'buildSparkPoints',
  'esc', 'fmtRate', 'fmtMiB', 'historySectionHTML', 'historyRowValues',
  'downsamplePoints', 'formatAxisTime', 'formatAxisDateTime', 'renderHistoryChart',
  'renderHistorySection', 'historyLegendHTML',
  'loadHistory', 'gpuTrendChartSVG', 'trendTickLabel', 'refreshHistoryChart',
  'emptyStateHTML', 'bindHistoryHover', 'fmtEventClock', 'fleetAggregates',
  'freeGpuPoolHTML', 'userOccupancyHTML', 'renderOverviewEvents',
  'gpuUsageSectionHTML', 'gpuUsageTableHTML', 'renderGpuUsage',
  'loadGpuUsage', 'fmtDuration', 'fmtUsageRange', 'fmtUsageTimeFull',
];
for (const name of required) {
  if (typeof sandbox[name] !== 'function') {
    console.error('missing function: ' + name);
    process.exit(1);
  }
}

if (typeof handlers.DOMContentLoaded !== 'function') {
  console.error('DOMContentLoaded handler not registered');
  process.exit(1);
}
handlers.DOMContentLoaded();

if (sandbox.esc('<img src=x onerror=1>"') !== '&lt;img src=x onerror=1&gt;&quot;') {
  console.error('esc() escaping is broken');
  process.exit(1);
}
const spark = sandbox.buildSparkPoints([0, 50, 100], 100, 100, 40);
if (!spark.pts || spark.pts.trim().split(/\s+/).length !== 3) {
  console.error('buildSparkPoints() output is broken');
  process.exit(1);
}
if (sandbox.fmtRate(2048) !== '2.0 KB/s') {
  console.error('fmtRate() output is broken: ' + sandbox.fmtRate(2048));
  process.exit(1);
}
if (sandbox.fmtMiB(1024) !== '1.0 GB' || sandbox.fmtMiB(0) !== '0 MiB') {
  console.error('fmtMiB() output is broken: ' + sandbox.fmtMiB(1024));
  process.exit(1);
}

const now = Date.now();
sandbox.renderHistorySection([
  { ts_ms: now - 60000, cpu: 10, mem: 20, rx_bps: 1024, tx_bps: 512,
    gpus: [{ util: 40, temp: 60 }] },
  { ts_ms: now, cpu: 30, mem: 40, rx_bps: 2048, tx_bps: 1024,
    gpus: [{ util: 80, temp: 75 }] },
]);
const chartHtml = documentStub.getElementById('hist-chart').innerHTML;
for (const marker of ['<svg', '<polyline', 'hist-axis-text', '0%', '100%', '纵坐标', '横坐标']) {
  if (!chartHtml.includes(marker)) {
    console.error('chart missing: ' + marker);
    process.exit(1);
  }
}
if (documentStub.getElementById('hist-count').textContent !== '2 点') {
  console.error('history point count not rendered');
  process.exit(1);
}

const sectionHtml = sandbox.historySectionHTML({ name: '182 服务器' });
for (const marker of ['hist-section', 'data-hist-hours', 'hist-chart', 'X 轴', 'Y 轴']) {
  if (!sectionHtml.includes(marker)) {
    console.error('history section missing: ' + marker);
    process.exit(1);
  }
}

const gpuTrend = sandbox.gpuTrendChartSVG(0, [10, 50, 90], [now - 120000, now - 60000, now]);
for (const marker of ['0%', '50%', '100%', 'hist-axis-text', '利用率 (%)', '采样时间']) {
  if (!gpuTrend.includes(marker)) {
    console.error('gpu trend missing: ' + marker);
    process.exit(1);
  }
}

sandbox.hiddenHistorySeries.add('cpu');
sandbox.refreshHistoryChart();
const toggled = documentStub.getElementById('hist-chart').innerHTML;
if (toggled.includes('stroke:var(--series-cpu)') || !toggled.includes('data-hist-series="cpu"')) {
  console.error('series toggle did not hide CPU line');
  process.exit(1);
}
sandbox.hiddenHistorySeries.delete('cpu');
sandbox.refreshHistoryChart();
if (!documentStub.getElementById('hist-chart').innerHTML.includes('stroke:var(--series-cpu)')) {
  console.error('series toggle did not restore CPU line');
  process.exit(1);
}

const minGpu = {
  index: 0, name: 'NVIDIA RTX 3090', utilization: 50,
  memory_used: 8000, memory_total: 24576,
  temperature: 60, fan_speed: 40, power_draw: 200, power_limit: 350,
  processes: [],
};
const hist30 = Array.from({ length: 30 }, (_, i) => ({
  t: '10:00:' + String(i).padStart(2, '0'), ts: now - (30 - i) * 1000,
  cpu: 10, mem: 20, rx_bps: 0, tx_bps: 0,
  gpus: [{ index: 0, util: i, temp: 60, mem_pct: 30 }],
}));
const gpuCard = sandbox.gpuCardHTML(minGpu, 0, hist30);
if (!gpuCard.includes('id="gpu-spark-count-0"') || !gpuCard.includes('>30</span>')) {
  console.error('gpu sample count is not a live-updatable element');
  process.exit(1);
}

const secondsPattern = /\d{1,2}:\d{2}:\d{2}/;
if (!secondsPattern.test(sandbox.trendTickLabel(now))) {
  console.error('GPU tick label lacks seconds');
  process.exit(1);
}
if (sandbox.trendTickLabel('16:09:30') !== '16:09:30') {
  console.error('GPU tick label truncates HH:MM:SS strings');
  process.exit(1);
}
if (!secondsPattern.test(sandbox.formatAxisTime(now))) {
  console.error('history axis label lacks seconds');
  process.exit(1);
}
if (!/^\d{2}\/\d{2} \d{2}:\d{2}$/.test(sandbox.formatAxisDateTime(now))) {
  console.error('long-range axis label lacks month/day hour/minute');
  process.exit(1);
}
if (!secondsPattern.test(sandbox.fmtHistoryTime(now))) {
  console.error('history table time lacks seconds');
  process.exit(1);
}
if (!secondsPattern.test(gpuTrend) || !secondsPattern.test(chartHtml)) {
  console.error('rendered chart lacks second-level timestamps');
  process.exit(1);
}

const shortTrend = sandbox.gpuTrendChartSVG(1, [10, 90], [now - 1000, now]);
const dashCount = (shortTrend.match(/stroke-dasharray="4 4"/g) || []).length;
if (dashCount !== 2) {
  console.error('GPU trend should dedupe X ticks for short series, got ' + dashCount);
  process.exit(1);
}

if (!sandbox.emptyStateHTML('空', '提示').includes('empty-state')) {
  console.error('empty state helper broken');
  process.exit(1);
}

const agg = sandbox.fleetAggregates([
  ['a', {
    status: 'online', mem_used: 1024, mem_total: 2048,
    net_rx_bps: 2048, net_tx_bps: 1024,
    gpus_brief: [
      { index: 0, name: 'NVIDIA RTX 3090', utilization: 50, temperature: 88,
        memory_used: 1000, memory_total: 2000, free: false, proc_users: ['alice'], user_memory_mib: {alice: 1000} },
      { index: 1, name: 'NVIDIA RTX 3090', utilization: 0, temperature: 40,
        memory_used: 100, memory_total: 2000, free: true, proc_users: [], user_memory_mib: {} },
    ],
  }],
  ['b', { status: 'offline' }],
]);
if (agg.freeCards.length !== 1 || agg.hot !== 1 || agg.gpuMemPct !== 28 || agg.memPct !== 50) {
  console.error('fleetAggregates produced unexpected values', JSON.stringify(agg));
  process.exit(1);
}
if (agg.rank.length !== 1 || agg.rank[0].name !== 'alice' || agg.rank[0].mem !== 1000) {
  console.error('fleet user ranking is broken');
  process.exit(1);
}
const poolHtml = sandbox.freeGpuPoolHTML(agg.freeCards);
for (const marker of ['CUDA_VISIBLE_DEVICES=1', 'data-copy', 'GPU 1', 'fleet-insight-row']) {
  if (!poolHtml.includes(marker)) {
    console.error('free GPU pool missing: ' + marker);
    process.exit(1);
  }
}
const perNodePoolHtml = sandbox.freeGpuPoolHTML([
  { id: 'alpha', index: 1, name: 'NVIDIA RTX 3090', free: true, temperature: 40 },
  { id: 'alpha', index: 3, name: 'NVIDIA RTX 3090', free: true, temperature: 42 },
  { id: 'beta', index: 0, name: 'NVIDIA A100', free: true, temperature: 35 },
]);
for (const marker of [
  'data-copy="CUDA_VISIBLE_DEVICES=1,3"',
  'data-copy="CUDA_VISIBLE_DEVICES=0"',
  'alpha', 'beta',
]) {
  if (!perNodePoolHtml.includes(marker)) {
    console.error('per-node free GPU copy missing: ' + marker);
    process.exit(1);
  }
}
if (perNodePoolHtml.includes('CUDA_VISIBLE_DEVICES=1,3,0')) {
  console.error('free GPU copy command combines IDs from different nodes');
  process.exit(1);
}
const poolRows = [...perNodePoolHtml.matchAll(/<div class="fleet-insight-row">([\s\S]*?)<\/div>/g)]
  .map(match => match[1]);
if (poolRows.length !== 2 || !poolRows[0].includes('alpha')
    || !poolRows[0].includes('data-copy="CUDA_VISIBLE_DEVICES=1,3"')
    || !poolRows[1].includes('beta')
    || !poolRows[1].includes('data-copy="CUDA_VISIBLE_DEVICES=0"')
    || (perNodePoolHtml.match(/data-copy=/g) || []).length !== 2) {
  console.error('each free GPU node row must contain its own local-card copy button');
  process.exit(1);
}
const rankHtml = sandbox.userOccupancyHTML(agg.rank);
for (const marker of ['alice', '1 卡', 'fleet-user-bar']) {
  if (!rankHtml.includes(marker)) {
    console.error('user occupancy missing: ' + marker);
    process.exit(1);
  }
}
sandbox.renderOverviewEvents({
  events: [{ ts_ms: now, level: 'warning', message: 'GPU0 88C', server_id: 'a' }],
  unread: 1,
});
const overviewEventsHtml = documentStub.getElementById('fl-events-wrap').innerHTML;
for (const marker of ['fleet-event-row', 'GPU0 88C', '>a<']) {
  if (!overviewEventsHtml.includes(marker)) {
    console.error('overview events missing: ' + marker);
    process.exit(1);
  }
}
// 总览告警时间需含年月日（到LocaleString），而非仅时分秒
const overviewClock = sandbox.fmtEventClock(now);
if (!/\d{4}[/-]\d{1,2}[/-]\d{1,2}/.test(overviewClock)
    || overviewClock === new Date(now).toLocaleTimeString('zh-CN', { hour12: false })) {
  console.error('overview event clock must include the date: ' + overviewClock);
  process.exit(1);
}

const usageSection = sandbox.gpuUsageSectionHTML({ name: '182 服务器' });
for (const marker of ['gpu-usage-title', 'gpu-usage-table', 'data-gpu-usage-hours="24"',
  'data-gpu-usage-hours="72"', 'data-gpu-usage-hours="168"', 'data-gpu-usage-hours="360"',
  'data-gpu-usage-sort="time"', 'data-gpu-usage-sort="duration"']) {
  if (!usageSection.includes(marker)) {
    console.error('GPU usage section missing: ' + marker);
    process.exit(1);
  }
}
if (sandbox.fmtDuration(60000) !== '1 分 00 秒') {
  console.error('fmtDuration() output is broken: ' + sandbox.fmtDuration(60000));
  process.exit(1);
}
// 同一天只显示一次日期；跨天时两端都带日期，避免时长被误读
const dayStart = new Date(2026, 10, 30, 21, 18, 16).getTime();
if (sandbox.fmtUsageRange(dayStart, dayStart + 3600000) !== '11/30 21:18:16 ~ 22:18:16') {
  console.error('same-day usage range is broken: ' + sandbox.fmtUsageRange(dayStart, dayStart + 3600000));
  process.exit(1);
}
if (sandbox.fmtUsageRange(dayStart, dayStart + 22 * 3600000 + 9 * 60000) !==
    '11/30 21:18:16 ~ 12/01 19:27:16') {
  console.error('cross-day usage range is broken: ' + sandbox.fmtUsageRange(dayStart, dayStart + 22 * 3600000 + 9 * 60000));
  process.exit(1);
}
if (!sandbox.fmtUsageTimeFull(dayStart).startsWith('2026-11-30 21:18:16')) {
  console.error('full usage time is broken: ' + sandbox.fmtUsageTimeFull(dayStart));
  process.exit(1);
}
sandbox.renderGpuUsage([{
  gpu_index: 0, pid: 1234, user: 'alice', command: 'python train.py',
  cwd: '/home/alice', type: 'compute',
  first_seen: now - 60000, last_seen: now, duration_ms: 60000, samples: 6,
  peak_gpu_mem: 1024, last_gpu_mem: 512,
}]);
const usageTable = documentStub.getElementById('gpu-usage-table').innerHTML;
for (const marker of ['python train.py', 'alice', '1.0 GB', '512.0 MB', '1 分 00 秒', 'data-copy']) {
  if (!usageTable.includes(marker)) {
    console.error('GPU usage table missing: ' + marker);
    process.exit(1);
  }
}
const usageItem = {
  gpu_index: 0, pid: 1234, user: 'alice', command: 'python train.py',
  first_seen: now - 60000, last_seen: now, duration_ms: 60000, samples: 6,
  peak_gpu_mem: 1024, last_gpu_mem: 512,
};
sandbox.renderGpuUsage([usageItem], 523, true);
if (documentStub.getElementById('gpu-usage-count').textContent !== '523 条'
    || !documentStub.getElementById('gpu-usage-table').innerHTML.includes('服务端仅返回 1 条，共 523 条')) {
  console.error('server-truncated GPU usage must show the true total and returned count');
  process.exit(1);
}
sandbox.renderGpuUsage(Array.from({ length: 201 }, () => usageItem), 350, false);
const allRowsTable = documentStub.getElementById('gpu-usage-table').innerHTML;
if ((allRowsTable.match(/data-copy-label="命令"/g) || []).length !== 201
    || allRowsTable.includes('仅显示最近 200 条')) {
  console.error('GPU usage must render all loaded rows without a 200-row cap');
  process.exit(1);
}
sandbox.renderGpuUsage([usageItem]);
if (documentStub.getElementById('gpu-usage-count').textContent !== '1 条'
    || documentStub.getElementById('gpu-usage-table').innerHTML.includes('gpu-usage-more')) {
  console.error('GPU usage must remain compatible with payloads without total/truncated');
  process.exit(1);
}

function pendingFetch(url) {
  return fetchCalls.filter(call => !call.settled && call.url.includes(url)).slice(-1)[0];
}
function response(payload, ok = true, status = 200) {
  return { ok, status, async json() { return payload; } };
}
async function testStaleHistoryAndUsageResponses() {
  vm.runInContext("current = 'alpha'; historyHours = 1; gpuUsageHours = 24; switchEpoch = 20;", sandbox);

  const oldHistory = sandbox.loadHistory(true);
  const oldHistoryCall = pendingFetch('/api/history/alpha?hours=1');
  if (!oldHistoryCall) throw new Error('first history request was not issued');
  vm.runInContext('historyHours = 6; switchEpoch++;', sandbox);
  const newHistory = sandbox.loadHistory(true);
  const newHistoryCall = pendingFetch('/api/history/alpha?hours=6');
  if (!newHistoryCall) throw new Error('range switch did not issue a new history request while the old one was pending');
  newHistoryCall.resolve(response({ points: [], total: 6 }));
  await newHistory;
  oldHistoryCall.resolve(response({ points: [], total: 1 }));
  await oldHistory;
  if (documentStub.getElementById('hist-count').textContent !== '6 点') {
    throw new Error('stale history response overwrote the selected time range');
  }
  vm.runInContext("current = 'alpha'; gpuUsageHours = 24; switchEpoch++;", sandbox);
  const oldUsage = sandbox.loadGpuUsage(true);
  const oldUsageCall = pendingFetch('/api/gpu-usage/alpha?hours=24');
  if (!oldUsageCall) throw new Error('first GPU usage request was not issued');
  vm.runInContext("current = 'beta'; gpuUsageHours = 6; switchEpoch++;", sandbox);
  const newUsage = sandbox.loadGpuUsage(true);
  const newUsageCall = pendingFetch('/api/gpu-usage/beta?hours=6');
  if (!newUsageCall) throw new Error('node/range switch did not issue a new GPU usage request while the old one was pending');
  newUsageCall.resolve(response({ items: [{
    gpu_index: 2, pid: 222, user: 'beta-user', command: 'new-view',
    first_seen: Date.now() - 1000, last_seen: Date.now(), duration_ms: 1000, samples: 1,
    peak_gpu_mem: 1024, last_gpu_mem: 512,
  }] }));
  await newUsage;
  oldUsageCall.resolve(response({ items: [{
    gpu_index: 0, pid: 111, user: 'alpha-user', command: 'old-view',
    first_seen: Date.now() - 2000, last_seen: Date.now(), duration_ms: 2000, samples: 2,
    peak_gpu_mem: 2048, last_gpu_mem: 1024,
  }] }));
  await oldUsage;
  const usageTableAfterOldSuccess = documentStub.getElementById('gpu-usage-table').innerHTML;
  if (!usageTableAfterOldSuccess.includes('new-view') || usageTableAfterOldSuccess.includes('old-view')) {
    throw new Error('stale GPU usage response overwrote the current node and range');
  }
  vm.runInContext("current = 'alpha'; gpuUsageHours = 1; switchEpoch++;", sandbox);
  const staleUsageError = sandbox.loadGpuUsage(true);
  const staleErrorCall = pendingFetch('/api/gpu-usage/alpha?hours=1');
  if (!staleErrorCall) throw new Error('GPU usage error-case request was not issued');
  vm.runInContext("current = 'beta'; gpuUsageHours = 6; switchEpoch++;", sandbox);
  const currentUsage = sandbox.loadGpuUsage(true);
  const currentUsageCall = pendingFetch('/api/gpu-usage/beta?hours=6');
  if (!currentUsageCall) throw new Error('current GPU usage request was not issued after a view switch');
  currentUsageCall.resolve(response({ items: [{
    gpu_index: 2, pid: 333, user: 'current-user', command: 'current-view',
    first_seen: Date.now() - 1000, last_seen: Date.now(), duration_ms: 1000, samples: 1,
    peak_gpu_mem: 1024, last_gpu_mem: 512,
  }] }));
  await currentUsage;
  staleErrorCall.resolve(response({}, false, 500));
  await staleUsageError;
  const usageTableAfterOldError = documentStub.getElementById('gpu-usage-table').innerHTML;
  if (usageTableAfterOldError.includes('GPU 进程历史读取失败') || !usageTableAfterOldError.includes('current-view')) {
    throw new Error('stale GPU usage error replaced the current view');
  }
}

function selectRange(selector, datasetKey, hours) {
  const target = {
    dataset: { [datasetKey]: String(hours) },
    closest(value) { return value === selector ? this : null; },
  };
  handlers.click({ target, preventDefault() {}, stopPropagation() {} });
}

async function flushRequests() {
  await new Promise(setImmediate);
}

async function testHistoryAndUsageViewTransitions() {
  const configs = [
    {
      name: 'history', load: sandbox.loadHistory, endpoint: '/api/history/',
      hours: 'historyHours', selector: '[data-hist-hours]', datasetKey: 'histHours',
      box: 'hist-chart', payload: { points: [], total: 37 },
      assertCurrent() {
        if (documentStub.getElementById('hist-count').textContent !== '37 点') {
          throw new Error('current history response did not render');
        }
      },
    },
    {
      name: 'GPU usage', load: sandbox.loadGpuUsage, endpoint: '/api/gpu-usage/',
      hours: 'gpuUsageHours', selector: '[data-gpu-usage-hours]', datasetKey: 'gpuUsageHours',
      box: 'gpu-usage-table', payload: { items: [{
        gpu_index: 1, pid: 555, user: 'latest-user', command: 'latest-view',
        first_seen: now - 1000, last_seen: now, duration_ms: 1000, samples: 1,
        peak_gpu_mem: 1024, last_gpu_mem: 512,
      }], total: 101, truncated: true },
      assertCurrent() {
        if (!documentStub.getElementById('gpu-usage-table').innerHTML.includes('latest-view')) {
          throw new Error('current GPU usage response did not render');
        }
        if (documentStub.getElementById('gpu-usage-count').textContent !== '101 条'
            || !documentStub.getElementById('gpu-usage-table').innerHTML.includes('服务端仅返回 1 条，共 101 条')) {
          throw new Error('GPU usage API total/truncated metadata did not reach the rendered view');
        }
      },
    },
  ];
  for (const cfg of configs) {
    for (const transition of ['node', 'range', 'node round trip', 'range round trip', 'overview']) {
      for (const outcome of ['success', 'HTTP error', 'network error', 'JSON error']) {
        vm.runInContext("current = 'alpha'; " + cfg.hours + ' = 1; switchEpoch++;', sandbox);
        const start = fetchCalls.length;
        const oldRun = cfg.load(true);
        const oldCall = pendingFetch(cfg.endpoint + 'alpha?hours=1');
        if (!oldCall) throw new Error(cfg.name + ': first request missing');
        if (transition.startsWith('node')) {
          sandbox.switchServer('beta');
          if (transition === 'node round trip') sandbox.switchServer('alpha');
        } else if (transition.startsWith('range')) {
          selectRange(cfg.selector, cfg.datasetKey, 6);
          if (transition === 'range round trip') selectRange(cfg.selector, cfg.datasetKey, 1);
        } else {
          sandbox.switchServer('__overview__');
        }
        const latestRun = cfg.load(true);
        const calls = fetchCalls.slice(start).filter(call => call.url.startsWith(cfg.endpoint));
        const latestCall = calls[calls.length - 1];
        if (transition !== 'overview' && latestCall === oldCall) {
          throw new Error(cfg.name + ': ' + transition + ' blocked the current-view request');
        }
        const box = documentStub.getElementById(cfg.box);
        box.innerHTML = 'current-view-placeholder';
        if (outcome === 'success') oldCall.resolve(response({ points: [], total: 999, items: [] }));
        else if (outcome === 'HTTP error') oldCall.resolve(response({}, false, 500));
        else if (outcome === 'network error') oldCall.reject(new Error('old network failure'));
        else oldCall.resolve({ ok: true, status: 200, async json() { throw new Error('old JSON failure'); } });
        await oldRun;
        if (box.innerHTML !== 'current-view-placeholder') {
          throw new Error(cfg.name + ': stale ' + outcome + ' rendered after ' + transition);
        }
        if (transition === 'overview') {
          if (calls.length !== 1) throw new Error(cfg.name + ': overview issued a detail request');
          continue;
        }
        const countBeforeDuplicate = fetchCalls.length;
        selectRange(cfg.selector, cfg.datasetKey, vm.runInContext(cfg.hours, sandbox));
        if (fetchCalls.length !== countBeforeDuplicate) {
          throw new Error(cfg.name + ': clicking the selected range duplicated its pending request');
        }
        await cfg.load(true);
        if (fetchCalls.length !== countBeforeDuplicate) {
          throw new Error(cfg.name + ': stale completion released the current request lock');
        }
        latestCall.resolve(response(cfg.payload));
        await latestRun;
        await flushRequests();
        cfg.assertCurrent();
        const currentHtml = box.innerHTML;
        for (const call of calls) {
          if (!call.settled) call.resolve(response({ points: [], total: 999, items: [] }));
        }
        await flushRequests();
        if (box.innerHTML !== currentHtml) throw new Error(cfg.name + ': intermediate range response rendered');
        const countBeforeCached = fetchCalls.length;
        await cfg.load();
        if (fetchCalls.length !== countBeforeCached) {
          throw new Error(cfg.name + ': unchanged view did not retain its refresh throttle');
        }
      }
    }
    vm.runInContext("current = 'alpha'; " + cfg.hours + ' = 1; switchEpoch++;', sandbox);
    const failingRun = cfg.load(true);
    pendingFetch(cfg.endpoint + 'alpha?hours=1').resolve(response({}, false, 500));
    await failingRun;
    if (!documentStub.getElementById(cfg.box).innerHTML.includes('读取失败')) {
      throw new Error(cfg.name + ': current-view error did not render');
    }
    const countBeforeForced = fetchCalls.length;
    const forcedRun = cfg.load(true);
    const forcedCall = pendingFetch(cfg.endpoint + 'alpha?hours=1');
    if (fetchCalls.length !== countBeforeForced + 1 || !forcedCall) {
      throw new Error(cfg.name + ': force refresh did not bypass the completed-view throttle');
    }
    forcedCall.resolve(response(cfg.payload));
    await forcedRun;
    const actualNow = Date.now;
    try {
      const later = actualNow() + 26000;
      Date.now = () => later;
      const countBeforeExpired = fetchCalls.length;
      const expiredRun = cfg.load();
      const expiredCall = pendingFetch(cfg.endpoint + 'alpha?hours=1');
      if (fetchCalls.length !== countBeforeExpired + 1 || !expiredCall) {
        throw new Error(cfg.name + ': refresh throttle did not expire after 25 seconds');
      }
      expiredCall.resolve(response(cfg.payload));
      await expiredRun;
    } finally {
      Date.now = actualNow;
    }
  }
  console.log('JS async regression OK (40 stale-response cases, current errors, and refresh throttle)');
}

async function testHistoryUsageRangeCacheAndAbort() {
  vm.runInContext("current = 'perf-history'; historyHours = 1; historyRangeVersion++; switchEpoch++;", sandbox);
  const historyOne = sandbox.loadHistory(true);
  const historyOneCall = pendingFetch('/api/history/perf-history?hours=1');
  if (!historyOneCall) throw new Error('history range cache setup request missing');
  historyOneCall.resolve(response({ points: [], total: 1 }));
  await historyOne;

  vm.runInContext('historyHours = 6; historyRangeVersion++;', sandbox);
  const historySix = sandbox.loadHistory();
  const historySixCall = pendingFetch('/api/history/perf-history?hours=6');
  if (!historySixCall) throw new Error('history cache miss did not request the new range');
  historySixCall.resolve(response({ points: [], total: 6 }));
  await historySix;

  vm.runInContext('historyHours = 1; historyRangeVersion++;', sandbox);
  const historyCallsBeforeReturn = fetchCalls.length;
  const historyCachedRun = sandbox.loadHistory();
  const unexpectedHistoryCall = fetchCalls.length > historyCallsBeforeReturn
    ? fetchCalls[fetchCalls.length - 1] : null;
  if (unexpectedHistoryCall) {
    unexpectedHistoryCall.resolve(response({ points: [], total: 1 }));
    await historyCachedRun;
    throw new Error('returning to a recently loaded history range issued another request');
  }
  await historyCachedRun;
  if (documentStub.getElementById('hist-count').textContent !== '1 点') {
    throw new Error('returning to a recently loaded history range did not render from cache');
  }

  vm.runInContext("current = 'perf-gpu'; gpuUsageHours = 1; gpuUsageRangeVersion++; switchEpoch++;", sandbox);
  const usageOne = sandbox.loadGpuUsage(true);
  const usageOneCall = pendingFetch('/api/gpu-usage/perf-gpu?hours=1');
  if (!usageOneCall) throw new Error('GPU usage range cache setup request missing');
  usageOneCall.resolve(response({ items: [], total: 1 }));
  await usageOne;

  vm.runInContext('gpuUsageHours = 6; gpuUsageRangeVersion++;', sandbox);
  const usageSix = sandbox.loadGpuUsage();
  const usageSixCall = pendingFetch('/api/gpu-usage/perf-gpu?hours=6');
  if (!usageSixCall) throw new Error('GPU usage cache miss did not request the new range');
  usageSixCall.resolve(response({ items: [], total: 6 }));
  await usageSix;

  vm.runInContext('gpuUsageHours = 1; gpuUsageRangeVersion++;', sandbox);
  const usageCallsBeforeReturn = fetchCalls.length;
  const usageCachedRun = sandbox.loadGpuUsage();
  const unexpectedUsageCall = fetchCalls.length > usageCallsBeforeReturn
    ? fetchCalls[fetchCalls.length - 1] : null;
  if (unexpectedUsageCall) {
    unexpectedUsageCall.resolve(response({ items: [], total: 1 }));
    await usageCachedRun;
    throw new Error('returning to a recently loaded GPU usage range issued another request');
  }
  await usageCachedRun;
  if (documentStub.getElementById('gpu-usage-count').textContent !== '1 条') {
    throw new Error('returning to a recently loaded GPU usage range did not render from cache');
  }

  vm.runInContext("current = 'perf-cancel-history'; historyHours = 1; historyRangeVersion++; switchEpoch++;", sandbox);
  const oldHistory = sandbox.loadHistory(true);
  const oldHistoryCall = pendingFetch('/api/history/perf-cancel-history?hours=1');
  vm.runInContext('historyHours = 72; historyRangeVersion++;', sandbox);
  const newHistory = sandbox.loadHistory(true);
  const newHistoryCall = pendingFetch('/api/history/perf-cancel-history?hours=72');
  if (!oldHistoryCall || !oldHistoryCall.options.signal.aborted || !newHistoryCall) {
    throw new Error('changing history range did not abort the obsolete request');
  }
  oldHistoryCall.resolve(response({ points: [], total: 1 }));
  newHistoryCall.resolve(response({ points: [], total: 72 }));
  await Promise.all([oldHistory, newHistory]);

  vm.runInContext("current = 'perf-cancel-gpu'; gpuUsageHours = 1; gpuUsageRangeVersion++; switchEpoch++;", sandbox);
  const oldUsage = sandbox.loadGpuUsage(true);
  const oldUsageCall = pendingFetch('/api/gpu-usage/perf-cancel-gpu?hours=1');
  vm.runInContext('gpuUsageHours = 24; gpuUsageRangeVersion++;', sandbox);
  const newUsage = sandbox.loadGpuUsage(true);
  const newUsageCall = pendingFetch('/api/gpu-usage/perf-cancel-gpu?hours=24');
  if (!oldUsageCall || !oldUsageCall.options.signal.aborted || !newUsageCall) {
    throw new Error('changing GPU usage range did not abort the obsolete request');
  }
  oldUsageCall.resolve(response({ items: [], total: 1 }));
  newUsageCall.resolve(response({ items: [], total: 24 }));
  await Promise.all([oldUsage, newUsage]);

  const intentionalAbort = new AbortController();
  const abortedRun = sandbox.apiFetch('/api/test-intentional-abort', { signal: intentionalAbort.signal });
  const abortedCall = pendingFetch('/api/test-intentional-abort');
  const toastBeforeAbort = documentStub.getElementById('toast').textContent;
  intentionalAbort.abort();
  const abortError = new Error('cancelled');
  abortError.name = 'AbortError';
  abortedCall.reject(abortError);
  let receivedAbort;
  try { await abortedRun; } catch (error) { receivedAbort = error; }
  if (!abortedCall.options.signal.aborted || !receivedAbort || receivedAbort.name !== 'AbortError'
      || documentStub.getElementById('toast').textContent !== toastBeforeAbort) {
    throw new Error('intentional range cancellation was shown as a timeout');
  }
  console.log('JS cache/cancel regression OK');
}

async function testCacheReadsDoNotDelayRefresh() {
  const actualNow = Date.now;
  let clock = 100000;
  try {
    Date.now = () => clock;
    for (const cfg of [
      { load: sandbox.loadHistory, hours: 'historyHours', endpoint: '/api/history/', payload: { points: [], total: 1 } },
      { load: sandbox.loadGpuUsage, hours: 'gpuUsageHours', endpoint: '/api/gpu-usage/', payload: { items: [], total: 1 } },
    ]) {
      vm.runInContext("current = 'expiry-regression'; " + cfg.hours + ' = 1; switchEpoch++;', sandbox);
      const initial = cfg.load(true);
      pendingFetch(cfg.endpoint + 'expiry-regression?hours=1').resolve(response(cfg.payload));
      await initial;
      const count = fetchCalls.length;
      clock += 24000;
      await cfg.load();
      if (fetchCalls.length !== count) throw new Error('fresh cache read issued a request');
      clock += 2000;
      const refresh = cfg.load();
      const call = pendingFetch(cfg.endpoint + 'expiry-regression?hours=1');
      if (!call || fetchCalls.length !== count + 1) {
        throw new Error(cfg.endpoint + ': reading fresh cache delayed an expired-cache refresh');
      }
      call.resolve(response(cfg.payload));
      await refresh;
    }
  } finally {
    Date.now = actualNow;
  }
  console.log('JS cache expiry regression OK');
}

async function testRangeCancellationDuringResponseBody() {
  for (const cfg of [
    { load: sandbox.loadHistory, hours: 'historyHours', endpoint: '/api/history/', payload: { points: [], total: 6 } },
    { load: sandbox.loadGpuUsage, hours: 'gpuUsageHours', endpoint: '/api/gpu-usage/', payload: { items: [], total: 6 } },
  ]) {
    vm.runInContext("current = 'body-cancellation'; " + cfg.hours + ' = 1; switchEpoch++;', sandbox);
    const oldRun = cfg.load(true);
    const oldCall = pendingFetch(cfg.endpoint + 'body-cancellation?hours=1');
    let bodyStarted = false;
    oldCall.resolve({ ok: true, status: 200, json() {
      bodyStarted = true;
      return new Promise((resolve, reject) => {
        oldCall.options.signal.addEventListener('abort', () => {
          const error = new Error('body cancelled');
          error.name = 'AbortError';
          reject(error);
        }, { once: true });
      });
    } });
    await flushRequests();
    if (!bodyStarted) throw new Error('response body did not start');
    const toast = documentStub.getElementById('toast').textContent;
    vm.runInContext(cfg.hours + ' = 6;', sandbox);
    const newRun = cfg.load(true);
    const newCall = pendingFetch(cfg.endpoint + 'body-cancellation?hours=6');
    if (!oldCall.options.signal.aborted) {
      throw new Error(cfg.endpoint + ': range switch did not cancel the pending response body');
    }
    newCall.resolve(response(cfg.payload));
    await Promise.all([oldRun, newRun]);
    if (documentStub.getElementById('toast').textContent !== toast) {
      throw new Error('response body cancellation was shown as a timeout');
    }
  }
  console.log('JS response-body cancellation regression OK');
}

const rangeLoadingCases = [
  {
    name: 'history', load: sandbox.loadHistory, endpoint: '/api/history/',
    hours: 'historyHours', version: 'historyRangeVersion',
    selector: '[data-hist-hours]', datasetKey: 'histHours',
    box: 'hist-chart', count: 'hist-count', content: '<polyline',
    loadedCount: '9 点', cachedCount: '12 点', emptyCount: '0 点',
    payload: { points: [{
      ts_ms: now, cpu: 17, mem: 29, rx_bps: 1024, tx_bps: 512,
      gpus: [{ util: 40, temp: 60 }],
    }], total: 9 },
    cachedPayload: { points: [{
      ts_ms: now + 1000, cpu: 63, mem: 51, rx_bps: 2048, tx_bps: 1024,
      gpus: [{ util: 70, temp: 65 }],
    }], total: 12 },
    emptyPayload: { points: [], total: 0 },
  },
  {
    name: 'GPU usage', load: sandbox.loadGpuUsage, endpoint: '/api/gpu-usage/',
    hours: 'gpuUsageHours', version: 'gpuUsageRangeVersion',
    selector: '[data-gpu-usage-hours]', datasetKey: 'gpuUsageHours',
    box: 'gpu-usage-table', count: 'gpu-usage-count', content: '<table',
    loadedCount: '9 条', cachedCount: '12 条', emptyCount: '0 条',
    payload: { items: [{
      gpu_index: 0, pid: 7001, user: 'loading-user', command: 'loading-range-one',
      cwd: '/home/loading-user', type: 'compute',
      first_seen: now - 1000, last_seen: now, duration_ms: 1000, samples: 1,
      peak_gpu_mem: 1024, last_gpu_mem: 512,
    }], total: 9, truncated: true },
    cachedPayload: { items: [{
      gpu_index: 1, pid: 7006, user: 'cache-user', command: 'cached-range-six',
      cwd: '/home/cache-user', type: 'compute',
      first_seen: now - 6000, last_seen: now, duration_ms: 6000, samples: 6,
      peak_gpu_mem: 2048, last_gpu_mem: 1024,
    }], total: 12, truncated: true },
    emptyPayload: { items: [], total: 0, truncated: false },
  },
];

function assertRangeNotBusy(cfg, label) {
  const box = documentStub.getElementById(cfg.box);
  if (box.getAttribute('aria-busy') === 'true'
      || /class=["'][^"']*spinner/.test(box.innerHTML)
      || /role=["']status["']/.test(box.innerHTML)) {
    throw new Error(cfg.name + ': ' + label + ' did not leave the loading state');
  }
}

function assertRangePending(cfg, label) {
  const box = documentStub.getElementById(cfg.box);
  if (box.innerHTML.includes(cfg.content)) {
    throw new Error(cfg.name + ': ' + label + ' left the old content visible');
  }
  if (!/class=["'][^"']*spinner/.test(box.innerHTML)
      || !/role=["']status["']/.test(box.innerHTML)
      || box.getAttribute('aria-busy') !== 'true') {
    throw new Error(cfg.name + ': ' + label + ' did not show an accessible spinner');
  }
  if (documentStub.getElementById(cfg.count).textContent !== '--') {
    throw new Error(cfg.name + ': ' + label + ' retained the old result count');
  }
  if (cfg.name === 'GPU usage' && documentStub.getElementById('gpu-usage-summary').textContent !== '') {
    throw new Error('GPU usage: ' + label + ' retained the old result summary');
  }
  if (cfg.name === 'history') {
    if (vm.runInContext('lastHistoryPoints.length + lastChartPoints.length', sandbox) !== 0
        || documentStub.getElementById('hist-tooltip').style.display !== 'none'
        || documentStub.getElementById('hist-crosshair').style.display !== 'none'
        || documentStub.getElementById('hist-tooltip').innerHTML !== '') {
      throw new Error('history: ' + label + ' retained the old hover data or overlays');
    }
    const loadingHtml = box.innerHTML;
    sandbox.refreshHistoryChart();
    if (box.innerHTML !== loadingHtml) {
      throw new Error('history: refreshing the legend revived the old chart while loading');
    }
  }
}

async function prepareRangeLoadingView(cfg, node) {
  vm.runInContext('current = ' + JSON.stringify(node) + '; ' + cfg.hours
    + ' = 1; ' + cfg.version + '++; switchEpoch++;', sandbox);
  const run = cfg.load(true);
  const call = pendingFetch(cfg.endpoint + node + '?hours=1');
  if (!call) throw new Error(cfg.name + ': loading fixture request missing');
  call.resolve(response(cfg.payload));
  await run;
  if (!documentStub.getElementById(cfg.box).innerHTML.includes(cfg.content)
      || documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount) {
    throw new Error(cfg.name + ': loading fixture did not render the initial results');
  }
  assertRangeNotBusy(cfg, 'initial success');
}

function settleRangeCall(call, outcome, payload) {
  if (outcome === 'HTTP error') call.resolve(response({}, false, 500));
  else if (outcome === 'network error') call.reject(new Error('range request failed'));
  else if (outcome === 'JSON error') {
    call.resolve({ ok: true, status: 200, async json() { throw new Error('invalid range JSON'); } });
  } else call.resolve(response(payload));
}

async function testRangeSwitchLoadingState() {
  for (const cfg of rangeLoadingCases) {
    for (const outcome of ['success', 'empty', 'HTTP error', 'network error', 'JSON error']) {
      const node = 'loading-' + cfg.hours + '-' + outcome.replaceAll(' ', '-');
      await prepareRangeLoadingView(cfg, node);
      if (cfg.name === 'history') {
        documentStub.getElementById('hist-tooltip').style.display = 'block';
        documentStub.getElementById('hist-tooltip').innerHTML = 'old hover values';
        documentStub.getElementById('hist-crosshair').style.display = 'block';
        if (!vm.runInContext('lastHistoryPoints.length && lastChartPoints.length', sandbox)) {
          throw new Error('history: loading fixture did not populate hover data');
        }
      }
      selectRange(cfg.selector, cfg.datasetKey, 6);
      const call = pendingFetch(cfg.endpoint + node + '?hours=6');
      if (!call) throw new Error(cfg.name + ': selected range request missing');
      assertRangePending(cfg, 'switching to a pending range');
      const requestCount = fetchCalls.length;
      await cfg.load();
      await cfg.load(true);
      selectRange(cfg.selector, cfg.datasetKey, 6);
      if (fetchCalls.length !== requestCount) {
        throw new Error(cfg.name + ': repeated load duplicated the pending range request');
      }
      assertRangePending(cfg, 'repeating the pending range load');
      settleRangeCall(call, outcome, outcome === 'empty' ? cfg.emptyPayload : cfg.cachedPayload);
      await flushRequests();
      assertRangeNotBusy(cfg, outcome);
      const box = documentStub.getElementById(cfg.box);
      if (outcome === 'success') {
        if (!box.innerHTML.includes(cfg.content)
            || documentStub.getElementById(cfg.count).textContent !== cfg.cachedCount) {
          throw new Error(cfg.name + ': successful selected range did not render');
        }
      } else if (outcome === 'empty') {
        if (!box.innerHTML.includes('empty-state')
            || documentStub.getElementById(cfg.count).textContent !== cfg.emptyCount) {
          throw new Error(cfg.name + ': empty selected range did not render');
        }
      } else if (!box.innerHTML.includes('读取失败')) {
        throw new Error(cfg.name + ': current ' + outcome + ' did not render an error');
      }
    }
  }
  console.log('JS range loading regression OK (pending, repeat, success, empty, and errors)');
}

async function testRangeCacheLoadingAndBackgroundRefresh() {
  const actualNow = Date.now;
  let clock = actualNow();
  try {
    Date.now = () => clock;
    for (const cfg of rangeLoadingCases) {
      const node = 'loading-cache-' + cfg.hours;
      await prepareRangeLoadingView(cfg, node);
      selectRange(cfg.selector, cfg.datasetKey, 6);
      const sixCall = pendingFetch(cfg.endpoint + node + '?hours=6');
      if (!sixCall) throw new Error(cfg.name + ': cache setup request missing');
      sixCall.resolve(response(cfg.cachedPayload));
      await flushRequests();
      const requestCount = fetchCalls.length;
      selectRange(cfg.selector, cfg.datasetKey, 1);
      if (fetchCalls.length !== requestCount
          || documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount
          || !documentStub.getElementById(cfg.box).innerHTML.includes(cfg.content)) {
        throw new Error(cfg.name + ': a fresh cached range did not render immediately');
      }
      assertRangeNotBusy(cfg, 'fresh cache hit');
      selectRange(cfg.selector, cfg.datasetKey, 24);
      const abandonedCall = pendingFetch(cfg.endpoint + node + '?hours=24');
      if (!abandonedCall) throw new Error(cfg.name + ': uncached range request missing');
      assertRangePending(cfg, 'switching away from a fresh cached range');
      const countBeforeCachedReturn = fetchCalls.length;
      selectRange(cfg.selector, cfg.datasetKey, 1);
      if (fetchCalls.length !== countBeforeCachedReturn
          || documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount) {
        throw new Error(cfg.name + ': returning to fresh cache did not immediately replace the spinner');
      }
      assertRangeNotBusy(cfg, 'fresh cache hit while another range is pending');
      abandonedCall.resolve(response(cfg.cachedPayload));
      await flushRequests();
      assertRangeNotBusy(cfg, 'abandoned request after a fresh cache hit');
      if (documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount) {
        throw new Error(cfg.name + ': abandoned response replaced the fresh cached range');
      }
      for (const refreshKind of ['forced', 'expired']) {
        if (refreshKind === 'expired') clock += 26000;
        const box = documentStub.getElementById(cfg.box);
        const html = box.innerHTML;
        const count = documentStub.getElementById(cfg.count).textContent;
        const summary = documentStub.getElementById('gpu-usage-summary').textContent;
        const refresh = cfg.load(refreshKind === 'forced');
        const call = pendingFetch(cfg.endpoint + node + '?hours=1');
        if (!call) throw new Error(cfg.name + ': same-view ' + refreshKind + ' refresh missing');
        if (box.innerHTML !== html || documentStub.getElementById(cfg.count).textContent !== count
            || (cfg.name === 'GPU usage' && documentStub.getElementById('gpu-usage-summary').textContent !== summary)) {
          throw new Error(cfg.name + ': same-view background refresh hid the current results');
        }
        assertRangeNotBusy(cfg, 'same-view background refresh');
        call.resolve(response(cfg.payload));
        await refresh;
        assertRangeNotBusy(cfg, 'same-view refresh success');
      }
      selectRange(cfg.selector, cfg.datasetKey, 6);
      const expiredCall = pendingFetch(cfg.endpoint + node + '?hours=6');
      if (!expiredCall) throw new Error(cfg.name + ': expired target range was not requested');
      assertRangePending(cfg, 'selecting an expired cached range');
      const countBeforeRepeat = fetchCalls.length;
      await cfg.load();
      await cfg.load(true);
      selectRange(cfg.selector, cfg.datasetKey, 6);
      if (fetchCalls.length !== countBeforeRepeat) throw new Error(cfg.name + ': expired pending range was requested twice');
      assertRangePending(cfg, 'reloading an expired cached range');
      expiredCall.resolve(response(cfg.cachedPayload));
      await flushRequests();
      assertRangeNotBusy(cfg, 'expired target refresh success');
    }
  } finally {
    Date.now = actualNow;
  }
  console.log('JS range cache loading regression OK (fresh cache, expired target, and background refresh)');
}

async function testStaleRangeCompletionPreservesNewLoading() {
  for (const cfg of rangeLoadingCases) {
    for (const outcome of ['success', 'HTTP error', 'network error', 'JSON error']) {
      const node = 'rapid-loading-' + cfg.hours + '-' + outcome.replaceAll(' ', '-');
      await prepareRangeLoadingView(cfg, node);
      selectRange(cfg.selector, cfg.datasetKey, 6);
      const oldCall = pendingFetch(cfg.endpoint + node + '?hours=6');
      selectRange(cfg.selector, cfg.datasetKey, 24);
      const currentCall = pendingFetch(cfg.endpoint + node + '?hours=24');
      if (!oldCall || !currentCall) throw new Error(cfg.name + ': rapid range requests missing');
      assertRangePending(cfg, 'the latest rapid range switch');
      settleRangeCall(oldCall, outcome, cfg.payload);
      await flushRequests();
      assertRangePending(cfg, 'stale ' + outcome + ' while the latest request is pending');
      const requestCount = fetchCalls.length;
      await cfg.load(true);
      if (fetchCalls.length !== requestCount) {
        throw new Error(cfg.name + ': stale ' + outcome + ' released the latest pending request');
      }
      currentCall.resolve(response(cfg.cachedPayload));
      await flushRequests();
      assertRangeNotBusy(cfg, 'the latest rapid range response');
      if (documentStub.getElementById(cfg.count).textContent !== cfg.cachedCount) {
        throw new Error(cfg.name + ': latest range did not render after stale ' + outcome);
      }
    }
  }
  console.log('JS rapid range loading regression OK (stale success and errors)');
}

function rebuildRangeElements(cfg) {
  const box = makeEl(cfg.box);
  box.innerHTML = '<div role="status"><span class="spinner"></span>正在加载</div>';
  box.setAttribute('aria-busy', 'true');
  elements.set(cfg.box, box);
  const count = makeEl(cfg.count);
  count.textContent = '--';
  elements.set(cfg.count, count);
  for (const id of cfg.name === 'history'
    ? ['hist-section', 'hist-tooltip', 'hist-crosshair'] : ['gpu-usage-summary']) {
    elements.set(id, makeEl(id));
  }
}

async function testRangeLoadingAfterDomRebuild() {
  for (const cfg of rangeLoadingCases) {
    const pendingNode = 'rebuilt-pending-' + cfg.hours;
    await prepareRangeLoadingView(cfg, pendingNode);
    const refresh = cfg.load(true);
    const originalCall = pendingFetch(cfg.endpoint + pendingNode + '?hours=1');
    if (!originalCall) throw new Error(cfg.name + ': pending DOM rebuild setup missing');
    const requestCount = fetchCalls.length;
    rebuildRangeElements(cfg);
    await cfg.load();
    if (fetchCalls.length !== requestCount) {
      throw new Error(cfg.name + ': rebuilding a pending view duplicated its active request');
    }
    assertRangePending(cfg, 'rebuilding the pending view');
    originalCall.resolve(response(cfg.payload));
    await refresh;
    assertRangeNotBusy(cfg, 'completion after rebuilding the pending view');
    if (documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount
        || !documentStub.getElementById(cfg.box).innerHTML.includes(cfg.content)) {
      throw new Error(cfg.name + ': active response did not populate the rebuilt view');
    }

    const errorNode = 'rebuilt-error-' + cfg.hours;
    await prepareRangeLoadingView(cfg, errorNode);
    selectRange(cfg.selector, cfg.datasetKey, 6);
    const failingCall = pendingFetch(cfg.endpoint + errorNode + '?hours=6');
    if (!failingCall) throw new Error(cfg.name + ': failed DOM rebuild setup missing');
    failingCall.resolve(response({}, false, 500));
    await flushRequests();
    assertRangeNotBusy(cfg, 'error before rebuilding the view');
    rebuildRangeElements(cfg);
    const countBeforeRetry = fetchCalls.length;
    const retry = cfg.load();
    const retryCall = pendingFetch(cfg.endpoint + errorNode + '?hours=6');
    if (!retryCall || fetchCalls.length !== countBeforeRetry + 1) {
      throw new Error(cfg.name + ': completed-view throttle stranded a rebuilt failed view');
    }
    assertRangePending(cfg, 'retrying a rebuilt failed view');
    retryCall.resolve(response(cfg.cachedPayload));
    await retry;
    assertRangeNotBusy(cfg, 'successful retry after rebuilding a failed view');
    if (documentStub.getElementById(cfg.count).textContent !== cfg.cachedCount) {
      throw new Error(cfg.name + ': rebuilt failed view did not render its retry results');
    }
  }
  console.log('JS rebuilt range loading regression OK (pending request reuse and failed-view retry)');
}

function rejectOnAbort(call) {
  call.options.signal.addEventListener('abort', () => {
    const error = new Error('controlled request cancelled');
    error.name = 'AbortError';
    call.reject(error);
  }, { once: true });
}

async function testRequestTimeoutAndErrorDetails() {
  const failures = [];
  const check = (ok, message) => { if (!ok) failures.push(message); };
  const ordinary = sandbox.apiFetch('/api/timeout-default').catch(error => error);
  const ordinaryCall = pendingFetch('/api/timeout-default');
  rejectOnAbort(ordinaryCall);
  check(ordinaryCall.timer.ms === 8000, 'ordinary requests lost their 8-second timeout');
  ordinaryCall.timer.callback();
  const ordinaryError = await ordinary;
  check(ordinaryError.code === 'REQUEST_TIMEOUT' && ordinaryError.status === 0,
    'timeout errors do not expose REQUEST_TIMEOUT / status 0');
  check(documentStub.getElementById('toast').textContent === '请求超时，将在下一轮自动重试',
    'ordinary timeout toast semantics changed');

  const callerOptions = { timeoutMs: 20000, timeoutToast: false };
  const bodyRun = sandbox.apiFetchJson('/api/timeout-body', callerOptions).catch(error => error);
  const bodyCall = pendingFetch('/api/timeout-body');
  check(bodyCall.timer.ms === 20000, 'a custom response-body request still expires after 8 seconds');
  check(!Object.hasOwn(bodyCall.options, 'timeoutMs') && !Object.hasOwn(bodyCall.options, 'timeoutToast'),
    'private timeout settings leaked into native fetch options');
  check(callerOptions.timeoutMs === 20000 && callerOptions.timeoutToast === false,
    'apiFetch mutated the caller timeout options');
  let bodyStarted = false;
  bodyCall.resolve({ ok: true, status: 200, json() {
    bodyStarted = true;
    return new Promise((resolve, reject) => {
      bodyCall.options.signal.addEventListener('abort', () => {
        const error = new Error('controlled body cancelled');
        error.name = 'AbortError';
        reject(error);
      }, { once: true });
    });
  } });
  await flushRequests();
  check(bodyStarted && timers.has(bodyCall.timer.id), 'timeout ended before the response body completed');
  documentStub.getElementById('toast').textContent = 'range-timeout-toast-sentinel';
  bodyCall.timer.callback();
  const bodyError = await bodyRun;
  check(bodyError.code === 'REQUEST_TIMEOUT' && bodyError.timeoutMs === 20000,
    'response-body timeout did not retain its timeout classification and budget');
  check(documentStub.getElementById('toast').textContent === 'range-timeout-toast-sentinel',
    'a range timeout falsely promised an automatic next-round retry');
  check(!timers.has(bodyCall.timer.id), 'completed response-body timeout kept its timer alive');

  for (const outcome of ['HTTP', 'network', 'JSON']) {
    const run = sandbox.apiFetchJson('/api/classified-' + outcome).catch(error => error);
    const call = pendingFetch('/api/classified-' + outcome);
    if (outcome === 'HTTP') call.resolve(response({}, false, 503));
    else if (outcome === 'network') call.reject(new TypeError('Failed to fetch'));
    else call.resolve({ ok: true, status: 200, async json() { throw new SyntaxError('Unexpected token'); } });
    const error = await run;
    const expectedCode = { HTTP: 'HTTP_ERROR', network: 'NETWORK_ERROR', JSON: 'INVALID_JSON' }[outcome];
    check(error.code === expectedCode && error.status === (outcome === 'HTTP' ? 503 : 0),
      outcome + ' failures have no stable classification/status');
  }
  if (failures.length) throw new Error(failures.join('; '));
  console.log('JS request timeout/error regression OK (budgets, body lifetime, private options, and error codes)');
}

function clickRangeRetry(kind) {
  const target = {
    dataset: { rangeRetry: kind },
    closest(selector) { return selector === '[data-range-retry]' ? this : null; },
  };
  handlers.click({ target, preventDefault() {}, stopPropagation() {} });
}

async function testRangeFailureDetailsAndManualRetry() {
  for (const cfg of rangeLoadingCases) {
    const kind = cfg.name === 'history' ? 'history' : 'gpuUsage';
    const hours = cfg.name === 'history' ? 360 : 24;
    for (const outcome of ['timeout', 'HTTP', 'network', 'JSON', 'invalid payload']) {
      const node = 'failure-recovery-' + cfg.hours + '-' + outcome.replaceAll(' ', '-');
      await prepareRangeLoadingView(cfg, node);
      selectRange(cfg.selector, cfg.datasetKey, hours);
      const call = pendingFetch(cfg.endpoint + node + '?hours=' + hours);
      if (!call) throw new Error(cfg.name + ': failure fixture request missing');
      if (call.timer.ms !== 20000) throw new Error(cfg.name + ': long range did not receive a 20-second timeout');
      const toastBefore = documentStub.getElementById('toast').textContent;
      if (outcome === 'timeout') { rejectOnAbort(call); call.timer.callback(); }
      else if (outcome === 'HTTP') call.resolve(response({}, false, 503));
      else if (outcome === 'network') call.reject(new TypeError('Failed to fetch'));
      else if (outcome === 'JSON') {
        call.resolve({ ok: true, status: 200, async json() { throw new SyntaxError('Unexpected token'); } });
      } else call.resolve(response(cfg.name === 'history' ? { points: 'bad data' } : { items: 'bad data' }));
      await flushRequests();
      assertRangeNotBusy(cfg, outcome);
      const html = documentStub.getElementById(cfg.box).innerHTML;
      const reason = { timeout: '请求超时', HTTP: 'HTTP 503', network: '网络连接失败',
        JSON: '数据格式异常', 'invalid payload': '数据格式异常' }[outcome];
      if (!html.includes('读取失败') || !html.includes(reason)) {
        throw new Error(cfg.name + ': ' + outcome + ' lacks a short diagnostic reason');
      }
      const retryMarkup = new RegExp('<button[^>]*type=\"button\"[^>]*data-range-retry=\"' + kind + '\"[^>]*>重试</button>');
      if (!retryMarkup.test(html)) throw new Error(cfg.name + ': failure does not contain a real local retry button');
      if (documentStub.getElementById(cfg.count).textContent !== '--'
          || (kind === 'gpuUsage' && documentStub.getElementById('gpu-usage-summary').textContent !== '')) {
        throw new Error(cfg.name + ': failure retained stale count or summary');
      }
      if (outcome === 'timeout' && documentStub.getElementById('toast').textContent !== toastBefore) {
        throw new Error(cfg.name + ': range timeout promised an automatic retry');
      }
      const countBeforeRetry = fetchCalls.length;
      await flushRequests();
      if (fetchCalls.length !== countBeforeRetry) throw new Error(cfg.name + ': failure automatically retried');
      clickRangeRetry(kind);
      const retryCall = pendingFetch(cfg.endpoint + node + '?hours=' + hours);
      if (!retryCall || fetchCalls.length !== countBeforeRetry + 1
          || vm.runInContext(cfg.hours, sandbox) !== hours || windowStub.location.href !== '') {
        throw new Error(cfg.name + ': retry did not force only its current node/range');
      }
      assertRangePending(cfg, 'manual retry');
      clickRangeRetry(kind);
      if (fetchCalls.length !== countBeforeRetry + 1) throw new Error(cfg.name + ': repeated retry duplicated the active request');
      retryCall.resolve(response(cfg.cachedPayload));
      await flushRequests();
      assertRangeNotBusy(cfg, 'successful manual retry');
      if (documentStub.getElementById(cfg.count).textContent !== cfg.cachedCount) {
        throw new Error(cfg.name + ': retry did not render its recovered results');
      }
      const countBeforeCache = fetchCalls.length;
      selectRange(cfg.selector, cfg.datasetKey, 1);
      if (fetchCalls.length !== countBeforeCache
          || documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount) {
        throw new Error(cfg.name + ': failed range/retry damaged another range cache');
      }
    }
  }
  console.log('JS range failure recovery regression OK (timeout, HTTP, network, malformed JSON/data, local retry, and cache)');
}

async function testRangeErrorRacesAndBackgroundFailure() {
  for (const cfg of rangeLoadingCases) {
    const node = 'error-race-' + cfg.hours;
    await prepareRangeLoadingView(cfg, node);
    const background = cfg.load(true);
    pendingFetch(cfg.endpoint + node + '?hours=1').reject(new TypeError('Failed to fetch'));
    await background;
    assertRangeNotBusy(cfg, 'failed same-view background refresh');
    if (!documentStub.getElementById(cfg.box).innerHTML.includes('网络连接失败')
        || documentStub.getElementById(cfg.count).textContent !== '--'
        || (cfg.name === 'GPU usage' && documentStub.getElementById('gpu-usage-summary').textContent !== '')) {
      throw new Error(cfg.name + ': background failure retained old results or summary');
    }
    const countBeforeCachedReturn = fetchCalls.length;
    await cfg.load();
    if (fetchCalls.length !== countBeforeCachedReturn
        || documentStub.getElementById(cfg.count).textContent !== cfg.loadedCount) {
      throw new Error(cfg.name + ': background failure discarded the last valid cache');
    }
    selectRange(cfg.selector, cfg.datasetKey, 6);
    const oldCall = pendingFetch(cfg.endpoint + node + '?hours=6');
    rejectOnAbort(oldCall);
    const toastBefore = documentStub.getElementById('toast').textContent;
    oldCall.timer.callback();
    selectRange(cfg.selector, cfg.datasetKey, 24);
    const latestCall = pendingFetch(cfg.endpoint + node + '?hours=24');
    await flushRequests();
    assertRangePending(cfg, 'new range after the old range timed out');
    if (documentStub.getElementById('toast').textContent !== toastBefore) {
      throw new Error(cfg.name + ': stale timeout changed the current view toast');
    }
    latestCall.resolve(response(cfg.cachedPayload));
    await flushRequests();
    if (documentStub.getElementById(cfg.count).textContent !== cfg.cachedCount) {
      throw new Error(cfg.name + ': stale timeout prevented the selected range from rendering');
    }
    assertRangeNotBusy(cfg, 'new range success after a stale timeout');
  }
  console.log('JS range error race regression OK (background failure cleanup/cache and stale timeout isolation)');
}

async function testGpuUsageSortSwitch() {
  vm.runInContext("current = 'sort-node'; gpuUsageHours = 24; gpuUsageSort = 'time'; "
    + 'gpuUsageRangeVersion++; switchEpoch++;', sandbox);
  const first = sandbox.loadGpuUsage(true);
  const firstCall = pendingFetch('/api/gpu-usage/sort-node?hours=24&sort=time');
  if (!firstCall) throw new Error('initial time-sorted GPU usage request missing');
  firstCall.resolve(response({ items: [{
    gpu_index: 0, pid: 1, user: 'u', command: 'by-time',
    first_seen: now - 1000, last_seen: now, duration_ms: 1000, samples: 1,
    peak_gpu_mem: 1, last_gpu_mem: 1,
  }], total: 1, truncated: false }));
  await first;

  const sortTarget = {
    dataset: { gpuUsageSort: 'duration' },
    closest(value) { return value === '[data-gpu-usage-sort]' ? this : null; },
  };
  handlers.click({ target: sortTarget, preventDefault() {}, stopPropagation() {} });
  if (vm.runInContext('gpuUsageSort', sandbox) !== 'duration') {
    throw new Error('clicking duration sort did not update gpuUsageSort');
  }
  const sortedCall = pendingFetch('/api/gpu-usage/sort-node?hours=24&sort=duration');
  if (!sortedCall) throw new Error('duration sort did not issue a sorted request');
  sortedCall.resolve(response({ items: [{
    gpu_index: 0, pid: 2, user: 'u', command: 'by-duration',
    first_seen: now - 90000, last_seen: now, duration_ms: 90000, samples: 9,
    peak_gpu_mem: 1, last_gpu_mem: 1,
  }], total: 1, truncated: false }));
  await flushRequests();
  const table = documentStub.getElementById('gpu-usage-table').innerHTML;
  if (!table.includes('by-duration') || table.includes('by-time')) {
    throw new Error('sorted response did not replace the time-sorted view');
  }
  console.log('JS GPU usage sort switch OK');
}

const smokeWatchdog = setTimeout(() => {
  console.error('async smoke did not finish resolving its controlled requests');
  process.exitCode = 1;
}, 5000);
testRangeSwitchLoadingState().then(testRangeCacheLoadingAndBackgroundRefresh)
  .then(testStaleRangeCompletionPreservesNewLoading)
  .then(testRangeLoadingAfterDomRebuild)
  .then(testStaleHistoryAndUsageResponses).then(testHistoryAndUsageViewTransitions)
  .then(testHistoryUsageRangeCacheAndAbort)
  .then(testCacheReadsDoNotDelayRefresh)
  .then(testRangeCancellationDuringResponseBody)
  .then(testRequestTimeoutAndErrorDetails)
  .then(testRangeFailureDetailsAndManualRetry)
  .then(testRangeErrorRacesAndBackgroundFailure)
  .then(testGpuUsageSortSwitch).then(() => {
  console.log('JS smoke OK');
}).catch(error => {
  console.error(error.stack || error);
  process.exitCode = 1;
}).finally(() => {
  clearTimeout(smokeWatchdog);
});
