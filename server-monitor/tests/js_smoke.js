/* Node 侧前端冒烟测试：加载 monitor.js 并验证关键函数与纯函数行为。
   由 tests/test_frontend.py 调用，无需浏览器或第三方依赖。 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const jsPath = path.join(__dirname, '..', 'static', 'monitor.js');
const code = fs.readFileSync(jsPath, 'utf8');

const handlers = {};
const elements = new Map();

function makeEl(id) {
  return {
    id,
    style: {}, dataset: {}, value: '', innerHTML: '', textContent: '',
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    addEventListener() {}, appendChild() {}, remove() {}, setAttribute() {},
    getAttribute() { return null; }, focus() {}, closest() { return null; },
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

const pending = new Promise(() => {});
const windowStub = {
  fetch() { return pending; },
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
  setTimeout() { return 0; }, clearTimeout() {},
  AbortController: class { constructor() { this.signal = {}; } abort() {} },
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
  'renderHistoryTable', 'renderHistorySection', 'historyLegendHTML',
  'loadHistory', 'gpuTrendChartSVG', 'trendTickLabel', 'refreshHistoryChart',
  'emptyStateHTML', 'bindHistoryHover', 'fmtEventClock', 'fleetAggregates',
  'freeGpuPoolHTML', 'userOccupancyHTML', 'renderOverviewEvents',
  'gpuUsageSectionHTML', 'gpuUsageTableHTML', 'renderGpuUsage',
  'loadGpuUsage', 'fmtDuration',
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
const tableHtml = documentStub.getElementById('hist-table').innerHTML;
for (const marker of ['<table', '<tfoot', '区间均值', 'CPU %', '区间峰值']) {
  if (!tableHtml.includes(marker)) {
    console.error('table missing: ' + marker);
    process.exit(1);
  }
}
if (documentStub.getElementById('hist-count').textContent !== '2 点') {
  console.error('history point count not rendered');
  process.exit(1);
}

const sectionHtml = sandbox.historySectionHTML({ name: '182 服务器' });
for (const marker of ['hist-section', 'data-hist-hours', 'hist-chart', 'hist-table', 'X 轴', 'Y 轴']) {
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
if (!secondsPattern.test(gpuTrend) || !secondsPattern.test(chartHtml) || !secondsPattern.test(tableHtml)) {
  console.error('rendered chart or table lacks second-level timestamps');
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
        memory_used: 1000, memory_total: 2000, free: false, proc_users: ['alice'] },
      { index: 1, name: 'NVIDIA RTX 3090', utilization: 0, temperature: 40,
        memory_used: 100, memory_total: 2000, free: true, proc_users: [] },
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

const usageSection = sandbox.gpuUsageSectionHTML({ name: '182 服务器' });
for (const marker of ['gpu-usage-title', 'gpu-usage-table', 'data-gpu-usage-hours="24"']) {
  if (!usageSection.includes(marker)) {
    console.error('GPU usage section missing: ' + marker);
    process.exit(1);
  }
}
if (sandbox.fmtDuration(60000) !== '1 分 00 秒') {
  console.error('fmtDuration() output is broken: ' + sandbox.fmtDuration(60000));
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

console.log('JS smoke OK');
