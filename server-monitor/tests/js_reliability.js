/* Controlled transport regressions: run the actual browser code without SSH or timers. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const source = ['gpu-analysis.js', 'usage-summary.js', 'gpu-advisor.js', 'monitor.js'].map(name =>
  fs.readFileSync(path.join(__dirname, '../static', name), 'utf8')).join('\n');

function harness() {
  const handlers = {}, timers = new Map(), elements = new Map(), requests = [];
  let nextTimer = 1;
  function element(id) {
    const listeners = {}, attributes = new Map(), classes = new Set();
    return { id, style: {}, dataset: {}, innerHTML: '', textContent: '', disabled: false,
      classList: { add(...names) { names.forEach(name => classes.add(name)); },
        remove(...names) { names.forEach(name => classes.delete(name)); },
        toggle(name, force) { const on = force === undefined ? !classes.has(name) : force;
          if (on) classes.add(name); else classes.delete(name); return on; },
        contains(name) { return classes.has(name); } },
      addEventListener(type, fn) { listeners[type] = fn; }, listeners,
      setAttribute(name, value) { attributes.set(name, String(value)); },
      removeAttribute(name) { attributes.delete(name); },
      getAttribute(name) { return attributes.get(name) ?? null; },
      querySelector() { return null; }, querySelectorAll() { return []; },
      getBoundingClientRect() { return { left: 0, top: 0, width: 900, height: 280 }; } };
  }
  const document = { hidden: false, addEventListener(type, fn) { handlers[type] = fn; },
    querySelector(selector) { return { content: selector.includes('offline-retry') ? '30'
      : selector.includes('gpu-temp-threshold') ? '80' : 'csrf' }; },
    querySelectorAll() { return []; },
    getElementById(id) { if (!elements.has(id)) elements.set(id, element(id)); return elements.get(id); },
    body: element('body'), documentElement: { dataset: {} } };
  const context = { document, console, AbortController, navigator: {}, CSS: { escape: String },
    window: { fetch(url, options) {
      let resolve, reject;
      const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
      requests.push({ url, options, resolve, reject });
      // Deliberately ignore AbortSignal: transports/bodies can settle after cancellation.
      return promise;
    }, addEventListener() {}, location: {}, matchMedia() { return { matches: false }; } },
    setTimeout(fn, ms) { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearTimeout(id) { timers.delete(id); },
    setInterval(fn, ms) { const id = nextTimer++; timers.set(id, { fn, ms }); return id; },
    clearInterval(id) { timers.delete(id); }, requestAnimationFrame() { return 0; } };
  vm.createContext(context);
  vm.runInContext(source, context);
  return { context, document, handlers, timers, requests,
    run(code) { return vm.runInContext(code, context); },
    el(id) { return document.getElementById(id); },
    fire(id) { const timer = timers.get(id); assert(timer, 'expected controlled timer'); timers.delete(id); return timer.fn(); },
    fireDelay(ms) { const entry = [...timers].find(([, timer]) => timer.ms === ms);
      assert(entry, 'expected ' + ms + 'ms timer'); return this.fire(entry[0]); } };
}
const response = (payload, status = 200) => ({ ok: status >= 200 && status < 300, status, async json() { return payload; } });
async function flush() { for (let i = 0; i < 12; i++) await Promise.resolve(); }
const unknownGpu = { index: 0, name: 'NVIDIA Test', utilization: null, utilization_valid: false,
  memory_used: null, memory_total: null, memory_valid: false, allocation_state: 'unknown',
  temperature: null, fan_speed: null, power_draw: null, processes: [], proc_users: [], free: false };
const history = { points: [{ ts_ms: 1000, cpu: 30, mem: 50, gpu_util_avg: null, gpus: [], segments: { cpu: 0, mem: 0 } }], total: 7 };
const usage = { items: [], total: 0, truncated: false };

function testUnknownMetricsAndTimeCoordinates() {
  const { context: c } = harness();
  assert.strictEqual(c.metricValue(null), null);
  assert.strictEqual(c.metricValue(0, true), 0);
  assert.strictEqual(c.metricValue(0, false), null);
  assert.strictEqual(c.gpuStatusInfo(unknownGpu).cls, 'unknown');
  assert.deepStrictEqual(Array.from(c.freeGpuIds([{ ...unknownGpu, free: true }])), []);
  assert.strictEqual(c.historyRowValues({ cpu: null, mem: null, gpu_util_avg: null }).cpu, null);
  assert.strictEqual(c.historyRowValues({ cpu: 0, mem: 0, gpu_util_avg: 0 }).gpu, 0);
  const chart = c.renderHistoryChart([
    { ts_ms: 0, cpu: 0, mem: null, gpu_util_avg: null, segments: { cpu: 0 } },
    { ts_ms: 1000, cpu: 100, mem: null, gpu_util_avg: null, segments: { cpu: 0 } },
    { ts_ms: 3600000, cpu: 0, mem: null, gpu_util_avg: null, segments: { cpu: 1 } }
  ], { start_ms: 0, end_ms: 3600000, sample_interval_ms: 1000 });
  assert(chart.includes('62.2,18.0'), 'one second must occupy 1/3600 of the axis');
  assert(!chart.includes('471.0,18.0'), 'time axis must not use sample index');
  assert.strictEqual((chart.match(/<polyline/g) || []).length, 2, 'source segments must break the CPU line');
  assert(!chart.includes('NaN'));
}

async function testInitialPageRequestsSurviveSchedulerStartup() {
  const h = harness();
  h.handlers.DOMContentLoaded();
  const summary = h.requests.filter(request => request.url === '/api/servers');
  assert.strictEqual(summary.length, 1, 'initial page requests the summary exactly once');
  assert(!summary[0].options.signal.aborted, 'scheduler startup cancelled the initial summary request');
  assert.strictEqual(h.requests.filter(request => request.url.startsWith('/api/events?')).length, 1);
  assert.strictEqual(h.run('autoTimers.size'), 4, 'all four periodic resources must be scheduled');
  summary[0].resolve(response({}));
  h.requests.find(request => request.url.startsWith('/api/events?')).resolve(response({ events: [], unread: 0 }));
  await flush();
  assert.strictEqual(h.run('isFetching'), false, 'initial summary must finish normally');
}

async function testSwitchStartsUncachedNodeFetchWhilePausedFetchIsInFlight() {
  const h = harness();
  h.run("servers = { 'node-a': { status: 'online' }, 'node-b': { status: 'online' } }; current = 'node-a'");
  h.context.toggleAutoRefresh();
  const stale = h.context.fetchAll();
  assert.strictEqual(h.requests.length, 1);

  h.context.switchServer('node-b');
  h.fireDelay(130);
  assert.strictEqual(h.requests.filter(request => request.url === '/api/servers').length, 2,
    'switching to an uncached node must start a fresh summary request while paused');

  h.requests[0].resolve(response({ 'node-a': { status: 'offline' }, 'node-b': { status: 'offline' } }));
  await stale;
  assert.strictEqual(h.run('isFetching'), true, 'a stale completion must not release the active switched request');
  const summary = h.requests[1];
  summary.resolve(response({ 'node-a': { status: 'offline' }, 'node-b': { status: 'offline' } }));
  await flush();
  const detail = h.requests.find(request => request.url === '/api/server/node-b');
  assert(detail, 'the switched node detail request must follow the new summary');
  detail.resolve(response({ status: 'offline', server_id: 'node-b', error: 'recovered-node-b', timestamp: 'node-b-loaded' }));
  await flush();
  assert(h.el('dashboard').innerHTML.includes('recovered-node-b'),
    'the switched node must replace the loading view with its response');
  assert.strictEqual(h.run('isFetching'), false);
}

async function expectAckFailure(outcome, payload, status) {
  const h = harness();
  h.context.renderEvents({events:[{id:5, acknowledged:0}], unread:1});
  const pending = h.context.ackAllEvents();
  const ack = h.requests[0];
  assert.strictEqual(ack.url, '/api/events/ack');
  if (outcome === 'network') ack.reject(new TypeError('Failed to fetch'));
  else ack.resolve(response(payload, status));
  await flush();
  assert.notStrictEqual(h.el('toast').textContent, '已全部标记为已读', outcome + ' was reported as success');
  assert(h.el('toast').textContent.includes('失败'), outcome + ' did not show a failure message');
  assert.strictEqual(h.requests.filter(request => request.url.startsWith('/api/events?')).length, 0,
    outcome + ' should not trigger a success refresh');
  await pending;
}

async function testAckAllEventsReportsHttp500Failure() {
  await expectAckFailure('HTTP 500', { error: 'server error' }, 500);
}
async function testAckAllEventsReportsHttp503Failure() {
  await expectAckFailure('HTTP 503', { error: 'storage unavailable' }, 503);
}
async function testAckAllEventsReportsNetworkFailure() {
  await expectAckFailure('network');
}
async function testAckAllEventsRejectsInvalidSuccessPayload() {
  await expectAckFailure('error payload', { error: 'storage unavailable' }, 200);
}

async function testAckAllEventsRefreshesAfterSuccessfulAcknowledgement() {
  const h = harness();
  h.context.renderEvents({events:[{id:9, acknowledged:0}, {id:8, acknowledged:1},
    {id:4, acknowledged:0}, {id:2, acknowledged:0}], unread:3});
  const pending = h.context.ackAllEvents();
  assert.strictEqual(h.requests[0].url, '/api/events/ack');
  assert.deepStrictEqual(JSON.parse(h.requests[0].options.body), {ids:[9,4,2]});
  h.requests[0].resolve(response({ acknowledged: 3 }));
  await flush();
  const refresh = h.requests.find(request => request.url === '/api/events?limit=2000');
  assert(refresh, 'successful acknowledgement must refresh the event list');
  refresh.resolve(response({ events: [], unread: 0 }));
  await pending;
  assert.strictEqual(h.el('toast').textContent, '已全部标记为已读');
}

async function testUnreadBehindRecentRowsRemainsReachable() {
  const h = harness();
  const read = h.context.refreshEvents();
  h.requests[0].resolve(response({events:[{id:102, message:'recent', acknowledged:1}], unread:1}));
  await flush();
  assert(h.requests[1].url.includes('unread=1'));
  h.requests[1].resolve(response({events:[{id:10, message:'older', acknowledged:0}], unread:1}));
  await read;
  assert(h.el('alertList').innerHTML.includes('older'));
  assert(h.el('fl-events-wrap').innerHTML.includes('recent'));
  const ack = h.context.ackAllEvents();
  assert.deepStrictEqual(JSON.parse(h.requests[2].options.body), {ids:[10]});
  h.requests[2].resolve(response({acknowledged:1})); await flush();
  h.requests[3].resolve(response({events:[{id:103, message:'late', acknowledged:0}], unread:1}));
  await ack;
  assert(h.el('toast').textContent.includes('仍有 1 条未读'));
}

async function testAckDiscardsReadStartedBeforeWrite() {
  const h = harness();
  const old = { events: [{ id:7, message: 'old', acknowledged: 0 }], unread: 1 };
  h.context.renderEvents(old);
  const pending = h.context.refreshEvents();
  const ack = h.context.ackAllEvents();
  h.requests[1].resolve(response({ acknowledged: 1 }));
  await flush();
  assert.strictEqual(h.requests.length, 3, 'ack must issue a read after the write');
  h.requests[2].resolve(response({ events: [{ message: 'new', acknowledged: 1 }], unread: 0 }));
  await ack;
  h.requests[0].resolve(response(old));
  await pending;
  assert.strictEqual(h.el('alertCount').textContent, '0');
  assert(h.el('alertList').innerHTML.includes('new'));
  assert(!h.el('fl-events-wrap').innerHTML.includes('old'));
}

function testRestartAcceptsResetCounterButRejectsLateOldInstance() {
  const h = harness();
  const detail = (instance_id, completed_id) => ({ instance_id, server_id:'node-a',
    status:'offline', refresh: { id:completed_id, completed_id, state:'completed' } });
  assert(h.context.storeServerDetail('node-a', detail('before', 7200)));
  assert(h.context.storeServerDetail('node-a', detail('after', 1)), 'restart must reset task IDs');
  assert(!h.context.storeServerDetail('node-a', detail('before', 7201)), 'retired instance rolled back detail');
  assert(!h.context.storeServerDetail('node-a', detail('after', 0)), 'same instance rolled back detail');
  assert.strictEqual(h.run("cache['node-a'].instance_id"), 'after');
}

async function testRestartDuringProbeDoesNotWaitForOldTask() {
  const h = harness();
  const pending = h.context.requestNodeRefresh('node-a');
  const rejected = assert.rejects(pending, /重启/);
  h.requests[0].resolve(response({ instance_id:'before', refresh:{ id:7200, completed_id:7199 } }, 202));
  await flush();
  h.requests[1].resolve(response({ instance_id:'after', status:'offline', server_id:'node-a',
    refresh:{ id:1, completed_id:1 } }));
  await flush();
  assert(!h.run("probing.has('node-a')"), 'probe is still waiting for a task from the previous service');
  await rejected;
  assert.strictEqual(h.run("cache['node-a'].instance_id"), 'after');
}

async function testCancelledRangeCannotRenderLateResponse() {
  for (const [kind, load, boxId, payload, cacheName] of [
    ['history', 'loadHistory', 'hist-chart', history, 'historyResponseCache'],
    ['gpuUsage', 'loadGpuUsage', 'gpu-usage-table', usage, 'gpuUsageResponseCache'],
  ]) {
    const h = harness();
    h.run("current = 'node-a'");
    const pending = h.context[load](true);
    assert.strictEqual(h.requests.length, 1);
    h.context.abortRangeRequest(kind);
    assert(h.requests[0].options.signal.aborted, kind + ' did not cancel its transport');
    assert(!h.el(boxId).innerHTML.includes('正在加载'));
    assert(h.el(boxId).innerHTML.includes('data-range-retry'));
    h.el(boxId).innerHTML = 'cancelled view sentinel';
    h.requests[0].resolve(response(payload));
    await pending;
    assert.strictEqual(h.el(boxId).innerHTML, 'cancelled view sentinel', kind + ' rendered a cancelled late success');
    assert.strictEqual(h.run(cacheName + '.size'), 0, kind + ' cached a cancelled late success');
    assert.strictEqual(h.el(boxId).getAttribute('aria-busy'), 'false');
  }
}

function testAnalysisRequiresCoverageAndWeightsSamples() {
  const {context: c} = harness();
  const data = {as_of: '03:12:00', expected_slots: [4, 4, 4, 2, ...Array(20).fill(0)]};
  const reading = (valid, mean, free = 0, known = 0) => ({
    valid, util_sum: valid * mean, util_slots: valid, free, known, state_slots: known,
  });
  const cards = [
    {hours: [reading(4, 0), reading(4, 80, 3, 4), reading(1, 0), reading(2, 100)]},
    {hours: [reading(0, 0), reading(2, 20, 0, 2), reading(2, 0), reading(2, 100)]},
  ];
  cards.forEach(card => card.hours.push(...Array(20).fill(reading(0, 0))));
  const {cells, ranked} = c.analysisHours(data, cards, 'util');
  assert.strictEqual(cells[0].value, 0, 'valid zero at 50% coverage');
  assert.strictEqual(cells[1].value, 60, 'six samples, not two card means');
  assert.strictEqual(cells[2].value, null, 'sparse readings cannot establish low load');
  assert.strictEqual(cells[3].value, 100);
  assert.deepStrictEqual(Array.from(ranked, row => row.hour), [0, 1], 'exclude current and missing hours');
  const free = c.analysisHours(data, cards, 'free').cells;
  assert.strictEqual(free[0].value, null, 'zero utilization is not proof of free status');
  assert.strictEqual(free[1].value, 50);
  assert.strictEqual(free[4].value, null);
}

async function testUsageSummaryIgnoresCancelledReadsAndClockRollback() {
  const h = harness();
  const panel = h.el('stats');
  h.el('usage-summary-template').content = {firstElementChild: panel};
  panel.querySelector = selector => h.el(selector.slice(1));
  panel.isConnected = true;
  const server = h.el('usage-summary-server');
  server.value = '';
  const user = h.el('usage-summary-user');
  user.value = '';
  user.replaceChildren = () => {};
  h.run('Date.now = () => 2000000; function Option() {}');
  const stats = h.context.window.usageSummary;
  stats.init();
  await stats.load();
  assert.strictEqual(h.requests.length, 0, 'must not query collapsed panels');
  panel.open = true;
  const initial = stats.load();
  await stats.load();
  assert.strictEqual(h.requests.length, 1, 'must coalesce pending reads');
  server.value = 'node-b';
  const changed = stats.load();
  assert(h.requests[0].options.signal.aborted);
  const summary = name => ({users:[{user:name, task_count:1, gpu_hours:0, last_seen:2000000}],
    gpus:[], range_end:2000000, total_tasks:1, coverage_note:'test'});
  h.requests[1].resolve(response(summary('<alice>')));
  await changed;
  h.requests[0].resolve(response(summary('stale')));
  await initial;
  const rows = h.el('usage-summary-users');
  assert(rows.innerHTML.includes('&lt;alice&gt;') && !rows.innerHTML.includes('stale'));
  await stats.load();
  assert.strictEqual(h.requests.length, 2, 'a polling tick should reuse the selected range');
  h.run('Date.now = () => 1500000');
  const rollback = stats.load();
  assert(h.el('usage-summary-results').hidden && h.requests.length === 3);
  h.context.acceptServiceInstance('original');
  h.context.acceptServiceInstance('restarted');
  assert(h.requests[2].options.signal.aborted);
  h.requests[2].resolve(response(summary('old process')));
  await rollback;
  assert(h.el('usage-summary-results').hidden);
  const retry = stats.load();
  h.requests[3].resolve(response(summary('fresh')));
  await retry;
  assert(rows.innerHTML.includes('fresh'));
  h.run('Date.now = () => 1560000');
  const update = stats.load();
  h.context.switchServer('node-a');
  assert(h.requests[4].options.signal.aborted);
  h.requests[4].resolve(response(summary('late')));
  await update;
  assert(rows.innerHTML.includes('fresh'));
}

async function testPauseCancelsAllAutomaticTasksAndResumeRefreshesOnce() {
  const h = harness();
  h.run("current = 'node-a'");
  h.context.startAutoRefresh();
  const callbacks = Array.from(h.run('Array.from(autoTimers.values())')).map(id => h.timers.get(id).fn);
  for (const id of Array.from(h.run('Array.from(autoTimers.values())'))) h.fire(id);
  assert.strictEqual(h.requests.length, 4, 'each periodic resource starts one request');
  h.context.toggleAutoRefresh();
  assert.strictEqual(h.run('autoTimers.size'), 0, 'pause must clear every scheduler timer');
  assert(h.requests.every(request => request.options.signal.aborted), 'pause must cancel all automatic requests');
  assert.strictEqual(h.el('refreshStatusLabel').textContent, '已暂停');
  const before = h.requests.length;
  for (const callback of callbacks) await callback();
  assert.strictEqual(h.requests.length, before, 'already queued callbacks restarted polling after pause');
  for (const request of h.requests) request.resolve(response(request.url.includes('/history/') ? history
    : request.url.includes('/gpu-usage/') ? usage : request.url.includes('/events?') ? { events: [], unread: 0 } : {}));
  await flush();
  assert.strictEqual(h.el('connAlert').classList.contains('show'), false, 'cancellation must not show a connection failure');
  h.context.toggleAutoRefresh();
  assert.strictEqual(h.requests.length, before + 4, 'resume must refresh each relevant resource once');
  assert(h.requests.slice(before).every(request => !request.options.signal.aborted));
  assert.strictEqual(h.run('autoTimers.size'), 4);
}

async function testManualRequestsRemainAvailableWhilePaused() {
  const h = harness();
  h.run("current = 'node-a'");
  h.context.toggleAutoRefresh();
  const pending = [h.context.refreshEvents(), h.context.loadHistory(true), h.context.loadGpuUsage(true)];
  assert.strictEqual(h.requests.length, 3, 'pause must leave explicit events and range actions available');
  for (const request of h.requests) request.resolve(response(request.url.includes('/history/') ? history
    : request.url.includes('/gpu-usage/') ? usage : { events: [], unread: 0 }));
  await Promise.all(pending);
  assert.strictEqual(h.el('hist-count').textContent, '7 点');
  assert.strictEqual(h.el('gpu-usage-count').textContent, '0 条');
  assert.strictEqual(h.run('autoTimers.size'), 0);
}

async function testVisibilityRestoresEachResourceOnlyOnce() {
  const h = harness();
  h.handlers.DOMContentLoaded();
  for (const request of h.requests) request.resolve(response(request.url.includes('/events?') ? { events: [], unread: 0 } : {}));
  await flush();
  h.run("current = 'node-a'");
  h.document.hidden = true;
  h.handlers.visibilitychange();
  assert.strictEqual(h.run('autoTimers.size'), 0, 'hidden page kept automatic timers');
  h.context.startAutoRefresh();
  assert.strictEqual(h.run('autoTimers.size'), 0, 'hidden page started new automatic timers');
  const before = h.requests.length;
  h.document.hidden = false;
  h.handlers.visibilitychange();
  assert.strictEqual(h.requests.length, before + 4, 'visibility restore must refresh each relevant resource exactly once');
  assert(h.requests.slice(before).every(request => !request.options.signal.aborted), 'restore cancelled its own initial requests');
  h.context.toggleAutoRefresh();
  h.document.hidden = true; h.handlers.visibilitychange();
  h.document.hidden = false; h.handlers.visibilitychange();
  assert.strictEqual(h.requests.length, before + 4, 'visibility change resumed a manually paused page');
}

async function testAcceptedRefreshWaitsForCompletedWatermarkIncludingOffline() {
  const h = harness();
  h.run("current = 'node-a'");
  const pending = h.context.requestNodeRefresh('node-a');
  assert.strictEqual(h.requests[0].url, '/api/server/node-a/refresh');
  assert.strictEqual(h.requests[0].options.method, 'POST');
  h.requests[0].resolve(response({ status: 'loading', refresh: { id: 4, state: 'queued', completed_id: 3 } }, 202));
  await flush();
  assert(h.run("probing.has('node-a')"), '202 must keep the node in its pending state');
  assert.strictEqual(h.el('probeBtn-node-a').disabled, true);
  assert.strictEqual(h.requests[1].url, '/api/server/node-a');
  h.requests[1].resolve(response({ status: 'online', refresh: { id: 5, state: 'running', completed_id: 3 } }));
  await flush();
  assert.strictEqual(h.run("cache['node-a']"), undefined, 'an unrelated running task ended the requested refresh');
  h.fireDelay(500);
  await flush();
  h.requests[2].resolve(response({ status: 'offline', server_id: 'node-a', timestamp: 'completed-offline',
    refresh: { id: 5, state: 'running', completed_id: 4 } }));
  const data = await pending;
  assert.strictEqual(data.status, 'offline', 'offline is a completed refresh result');
  assert.strictEqual(h.run("cache['node-a'].timestamp"), 'completed-offline');
  assert.strictEqual(h.run("probing.has('node-a')"), false);
  assert.strictEqual(h.el('probeBtn-node-a').disabled, false);
  assert.strictEqual(h.requests.filter(request => request.url === '/api/server/node-a').length, 2,
    'completed watermark must finish waiting even if the next collection is running');
}

async function pausedPage() {
  const h = harness();
  h.handlers.DOMContentLoaded();
  for (const request of h.requests) request.resolve(response(request.url.includes('/events?') ? { events: [], unread: 0 } : {}));
  await flush();
  h.context.toggleAutoRefresh();
  return h;
}

async function testHiddenRefreshQueryResumesOriginalTask() {
  const h = await pausedPage();
  h.run("current = 'node-a'");
  const pending = h.context.requestNodeRefresh('node-a');
  h.requests.at(-1).resolve(response({ status: 'loading', refresh: { id: 8, state: 'running', completed_id: 7 } }, 202));
  await flush();
  const query = h.requests.at(-1);
  assert.strictEqual(query.url, '/api/server/node-a');
  h.document.hidden = true;
  h.handlers.visibilitychange();
  assert(query.options.signal.aborted, 'hidden page must cancel an in-flight refresh result query');
  h.el('toast').textContent = 'hidden toast sentinel';
  query.resolve(response({ status: 'offline', server_id: 'node-a', timestamp: 'hidden-late-result',
    refresh: { id: 8, state: 'completed', completed_id: 8 } }));
  await flush();
  assert.strictEqual(h.run("cache['node-a']"), undefined, 'hidden late result must not finish the manual refresh');
  const before = h.requests.length;
  assert.strictEqual(h.el('toast').textContent, 'hidden toast sentinel', 'visibility cancellation must be silent');
  h.document.hidden = false;
  h.handlers.visibilitychange();
  await flush();
  assert.strictEqual(h.requests.length, before + 1, 'visible page must resume only the original task result query');
  const resumed = h.requests.at(-1);
  assert.strictEqual(resumed.url, '/api/server/node-a');
  assert(!resumed.options.signal.aborted);
  resumed.resolve(response({ status: 'offline', server_id: 'node-a', timestamp: 'resumed-result',
    refresh: { id: 9, state: 'running', completed_id: 8 } }));
  await pending;
  assert.strictEqual(h.run("cache['node-a'].timestamp"), 'resumed-result');
  assert.strictEqual(h.requests.filter(request => request.options.method === 'POST').length, 1,
    'visibility restore must never re-submit the accepted refresh');
}

async function testManualRefreshSummaryWaitsForVisiblePage() {
  const h = await pausedPage();
  const before = h.requests.length;
  const pending = h.context.manualRefresh('node-a');
  const post = h.requests.at(-1);
  h.document.hidden = true;
  h.handlers.visibilitychange();
  post.resolve(response({ status: 'offline', server_id: 'node-a' }));
  await flush();
  assert.strictEqual(h.requests.length, before + 1, 'manual refresh issued its summary GET while hidden');
  h.document.hidden = false;
  h.handlers.visibilitychange();
  await flush();
  assert.strictEqual(h.requests.at(-1).url, '/api/servers');
  h.requests.at(-1).resolve(response({}));
  await pending;
  assert.strictEqual(h.run("manualRefreshRequests.size"), 0);
}

function testUnknownBarsAndInitialTemperatureCoverage() {
  const h = harness();
  const card = h.context.gpuCardHTML(unknownGpu, 0);
  assert(!card.includes('width:null%'), 'unknown detail memory emitted invalid CSS');
  assert(/id="gpu-mem-bar-0" style="width:0%;background:var\(--text3\)"/.test(card),
    'unknown detail memory must render a neutral empty bar');
  const node = { status: 'online', name: 'Node A', host: 'example.invalid', cpu_usage: null, cpu_usage_valid: false,
    mem_percent: null, mem_percent_valid: false, gpu_total: 1, gpu_free: 0, users_count: 0, gpus_brief: [unknownGpu] };
  h.context.fixtureServers = { 'node-a': node };
  h.run('servers = fixtureServers');
  h.context.renderFleetOverview();
  let html = h.el('dashboard').innerHTML;
  assert(!html.includes('width:null%'), 'unknown fleet metrics emitted invalid CSS');
  assert(/id="fl-vram-bar" style="width:0%;background:var\(--text3\)"/.test(html),
    'unknown fleet memory must render a neutral empty bar');
  assert(html.includes('0/1 张温度有效'), 'initial fleet view must disclose missing temperature coverage');
  h.context.fixtureServers['node-a'].gpus_brief[0] = { ...unknownGpu, utilization: 0, utilization_valid: true,
    memory_used: 0, memory_total: 24576, memory_valid: true, allocation_state: 'free', free: true, temperature: 90 };
  h.run("lastViewSig = ''");
  h.context.renderFleetOverview();
  html = h.el('dashboard').innerHTML;
  assert(html.includes('1/1 张温度有效') && html.includes('node-a GPU0'), 'initial hot view must disclose valid temperature coverage');
}

async function testDetailResponsesNeverRollBackCompletedRefresh() {
  for (const manualFirst of [true, false]) {
    const h = harness();
    h.run("current = 'node-a'");
    const automatic = h.context.fetchAll({ automatic: true });
    h.requests[0].resolve(response({ 'node-a': { status: 'offline', name: 'A' } }));
    await flush();
    const automaticDetail = h.requests.at(-1);
    const manual = h.context.requestNodeRefresh('node-a');
    h.requests.at(-1).resolve(response({ refresh: { id: 8, state: 'running', completed_id: 7 } }, 202));
    await flush();
    const manualDetail = h.requests.at(-1);
    const payload = (watermark, label) => ({ status: 'offline', server_id: 'node-a', name: 'A', host: 'example.invalid',
      timestamp: label, error: label, refresh: { id: watermark, state: 'completed', completed_id: watermark } });
    if (manualFirst) {
      manualDetail.resolve(response(payload(8, 'new-result'))); await manual;
      automaticDetail.resolve(response(payload(7, 'old-result'))); await automatic;
    } else {
      automaticDetail.resolve(response(payload(9, 'new-result'))); await automatic;
      manualDetail.resolve(response(payload(8, 'old-result'))); await manual;
    }
    assert.strictEqual(h.run("cache['node-a'].timestamp"), 'new-result', 'a late detail response rolled back the cache');
    assert.strictEqual(h.el('lastUpdate').textContent, 'new-result', 'a late detail response rolled back the rendered timestamp');
    assert(!h.el('dashboard').innerHTML.includes('old-result'), 'a late detail response rolled back the dashboard');
  }
}

function testGpuMeanBarUsesOnlyValidReadingsInitiallyAndWhenPatched() {
  const h = harness();
  const d = { cpu: { usage: 10, cores: 1, model: 'CPU', load_avg: [0, 0, 0] }, memory: { percent: 10, total: 10, used: 1 },
    swap: { percent: 0, used: 0, total: 0 }, users: [], network: {}, history: [],
    gpus: [{ ...unknownGpu, name: 'Valid', utilization: 100, utilization_valid: true },
      { ...unknownGpu, index: 1, name: 'Unknown', utilization: 0, utilization_valid: false }] };
  const html = h.context.overviewHTML(d);
  assert(/id="ov-gpu-bar" style="width:100%;/.test(html), 'initial GPU bar averaged an invalid zero with a valid 100%');
  assert(html.includes('张 · 均载 100%'), 'initial GPU mean text disagrees with its valid-only bar');
  h.context.patchDashboard(d, []);
  h.context.applyDetailValidity(d);
  assert.strictEqual(h.el('ov-gpu-bar').style.width, '100%', 'patched GPU bar disagrees with its valid-only mean');
  assert.strictEqual(h.el('ov-gpu-avg').textContent, '张 · 均载 100%');
  d.gpus[0].utilization_valid = false;
  h.context.patchDashboard(d, []); h.context.applyDetailValidity(d);
  assert.strictEqual(h.el('ov-gpu-bar').style.width, '0%');
  assert.strictEqual(h.el('ov-gpu-bar').style.background, 'var(--text3)');
  assert.strictEqual(h.el('ov-gpu-avg').textContent, '张 · 均载 未知');
  d.gpus[0].utilization = 0; d.gpus[0].utilization_valid = true;
  h.context.patchDashboard(d, []); h.context.applyDetailValidity(d);
  assert.strictEqual(h.el('ov-gpu-bar').style.width, '0%');
  assert.strictEqual(h.el('ov-gpu-bar').style.background, 'var(--grad-gpu)', 'measured zero must recover from the unknown style');
  assert.strictEqual(h.el('ov-gpu-avg').textContent, '张 · 均载 0%');
}

async function testOverviewRefreshBatchStaysBusyAndJoinsDuplicate() {
  const h = harness();
  h.run("servers = { a: { name: 'A' }, b: { name: 'B' } }");
  const batch = h.context.manualRefresh();
  assert.strictEqual(h.requests.length, 2);
  const duplicate = h.context.manualRefresh();
  assert.strictEqual(duplicate, batch, 'duplicate overview clicks must join the current batch');
  const joinedNode = h.context.requestNodeRefresh('a');
  assert.strictEqual(h.requests.length, 2, 'duplicate batch/node refresh submitted another POST');
  h.requests[0].resolve(response({ server_id: 'a', status: 'online' }));
  await flush();
  assert.strictEqual(h.run("manualRefreshRequests.size"), 1, 'one completed node released an unfinished overview batch');
  h.requests[1].resolve(response({ server_id: 'b', status: 'offline' }));
  await flush();
  assert.strictEqual(h.run("manualRefreshRequests.size"), 1, 'overview batch ended before its final summary');
  assert.strictEqual(h.requests.at(-1).url, '/api/servers');
  h.requests.at(-1).resolve(response({}));
  await Promise.all([batch, duplicate, joinedNode]);
  assert.strictEqual(h.run("manualRefreshRequests.size"), 0);
  assert(h.el('toast').textContent.includes('1 个节点已完成，1 个节点探测失败'), 'offline node was falsely counted as successful');
}

async function testIndependentManualNodeActionsAreNotDropped() {
  const h = harness();
  const first = h.context.manualRefresh('a');
  const second = h.context.manualRefresh('b');
  assert.strictEqual(h.requests.filter(request => request.options.method === 'POST').length, 2,
    'an active manual request silently dropped an explicit action for a different node');
  for (const request of h.requests) request.resolve(response({ status: 'offline' }));
  await flush();
  for (const request of h.requests.filter(request => request.url === '/api/servers')) request.resolve(response({}));
  await Promise.all([first, second]);
  assert.strictEqual(h.run("manualRefreshRequests.size"), 0);
}

function testSparklinesBreakAtUnknownInsteadOfDrawingZero() {
  const h = harness();
  const html = h.context.sparklineSVG('mixed', [10, null, 20], '#123', 100, 100, 40);
  const line = html.match(/id="mixed-line" d="([^"]*)"/);
  assert(line, 'sparkline must expose a segmented SVG path');
  assert.strictEqual((line[1].match(/M/g) || []).length, 2, 'missing metrics must break the sparkline');
  assert(!line[1].includes('50.0,38.0'), 'unknown midpoint was drawn as a measured zero');
  const missing = h.context.sparklineSVG('missing', [null, null], '#123', 100, 100, 40);
  assert(/id="missing-line" d=""/.test(missing), 'all unknown sparkline fabricated a zero line');
  const zero = h.context.sparklineSVG('zero', [0, 0], '#123', 100, 100, 40);
  assert(/id="zero-line" d="M0.0,38.0 L100.0,38.0"/.test(zero), 'measured zero must remain a real line');
  h.context.updateSparkline('mixed', [10, null, 20], '#123', 100);
  assert.strictEqual((h.el('mixed-line').getAttribute('d').match(/M/g) || []).length, 2, 'live sparkline update rejoined unknown segments');
}

function testAllUnknownHistoryExplainsMissingMeasurements() {
  const h = harness();
  h.context.renderHistorySection([{ ts_ms: 1, cpu: null, mem: null, gpu_util_avg: null, gpus: [] }], 1);
  const html = h.el('hist-chart').innerHTML;
  assert(html.includes('暂无有效采样') && html.includes('指标未知'), 'all-null history displayed unexplained empty axes');
  assert(!html.includes('<polyline'), 'all-null history fabricated a zero series');
}

function testFleetMemoryAndNetworkCoverageInitialAndPatched() {
  const h = harness();
  h.context.fixtureServers = { a: { status: 'online', name: 'A', host: 'example.invalid', gpus_brief: [],
    mem_percent_valid: true, mem_used: 50, mem_total: 100, net_rx_bps: 0, net_tx_bps: 100 },
  b: { status: 'online', name: 'B', host: 'example.invalid', gpus_brief: [], mem_percent_valid: false,
    mem_used: null, mem_total: null, net_rx_bps: null, net_tx_bps: null } };
  h.run('servers = fixtureServers');
  h.context.renderFleetOverview();
  const initial = h.el('dashboard').innerHTML;
  assert(initial.includes('内存 50%（1/2 台有效）'), 'initial memory aggregate did not disclose node coverage');
  assert(initial.includes('下行 1/2 台有效 / 上行 1/2 台有效'), 'initial network aggregate did not disclose valid node coverage');
  assert(initial.includes('class="band-flow"') && initial.includes('band-down') && initial.includes('band-up'),
    'network flow did not use spaced directional arrows');
  Object.assign(h.context.fixtureServers.b, { mem_percent_valid: true, mem_used: 0, mem_total: 100, net_rx_bps: 0, net_tx_bps: 0 });
  h.context.renderFleetOverview();
  assert(h.el('fl-vram-sub').textContent.includes('内存 25%（2/2 台有效）'), 'patched memory aggregate did not refresh coverage');
  assert(h.el('fl-band-sub').textContent.includes('下行 2/2 台有效 / 上行 2/2 台有效'), 'patched network aggregate did not refresh coverage');
  assert(h.el('fl-band-val').innerHTML.includes('band-up'), 'patched network flow lost arrow markup');
}

async function testSummaryResponsesNeverRollBackNewerFleetState() {
  const summary = label => ({ a: { name: 'A', host: 'example.invalid', status: 'offline', timestamp: label },
    b: { name: 'B', host: 'example.invalid', status: 'offline', timestamp: label } });
  for (const olderKind of ['automatic', 'manual', 'independent manual batch']) {
    const h = harness();
    h.context.initialServers = summary('initial');
    h.run('servers = initialServers');
    let older, oldSummary;
    if (olderKind === 'automatic') {
      older = h.context.fetchAll({ automatic: true }); oldSummary = h.requests.at(-1);
    } else {
      older = h.context.manualRefresh('a');
      h.requests.at(-1).resolve(response({ status: 'offline', server_id: 'a' }));
      await flush(); oldSummary = h.requests.at(-1);
    }
    let newer;
    if (olderKind === 'manual') newer = h.context.fetchAll({ automatic: true });
    else {
      newer = h.context.manualRefresh(olderKind === 'automatic' ? 'a' : 'b');
      h.requests.at(-1).resolve(response({ status: 'offline', server_id: 'b' }));
      await flush();
    }
    const newSummary = h.requests.at(-1);
    assert.strictEqual(oldSummary.url, '/api/servers');
    assert.strictEqual(newSummary.url, '/api/servers');
    newSummary.resolve(response(summary('new-fleet-result'))); await newer;
    oldSummary.resolve(response(summary('old-fleet-result'))); await older;
    assert.strictEqual(h.run('servers.a.timestamp'), 'new-fleet-result', olderKind + ' response rolled back summary state');
    assert(!h.el('dashboard').innerHTML.includes('old-fleet-result'), olderKind + ' response rolled back the overview');
    assert(h.el('dashboard').innerHTML.includes('new-fleet-result'));
  }
}

function testTabBadgeDoesNotCallUnknownOrStaleGpuFull() {
  const h = harness();
  const unknown = h.context.tabBadgeInfo({ status: 'online', gpu_total: 1, gpu_free: 0, gpus_brief: [unknownGpu] });
  assert(unknown.text.includes('未知') && unknown.cls !== 'full', 'all-N/A GPU tab falsely advertises a full allocation');
  const stale = h.context.tabBadgeInfo({ status: 'online', stale: true, gpu_total: 1, gpu_free: 0, gpus_brief: [unknownGpu] });
  assert(stale.text.includes('过期') && stale.cls !== 'full', 'stale GPU tab falsely advertises a full allocation');
  const valid = { ...unknownGpu, utilization: 100, utilization_valid: true, memory_used: 10, memory_total: 100,
    memory_valid: true, allocation_state: 'busy' };
  assert.strictEqual(h.context.tabBadgeInfo({ status: 'online', gpu_total: 1, gpu_free: 0, gpus_brief: [valid] }).text, '0/1 满载');
}

function testNetworkPeakAndSparklineDoNotFabricateUnknownTotals() {
  const h = harness();
  const d = { cpu: { usage: 10, cores: 1, model: 'CPU', load_avg: [0, 0, 0] }, memory: { percent: 10, total: 10, used: 1 },
    swap: { percent: 0, used: 0, total: 0 }, users: [], gpus: [],
    network: { rx_bps: 0, rx_valid: false, tx_bps: 5, tx_valid: true },
    history: [{ rx_bps: null, tx_bps: 5 }, { rx_bps: 10, tx_bps: null }] };
  let html = h.context.sysAndDiskHTML(d, []);
  assert(html.includes('id="sys-net-peak">峰值 未知'), 'initial network peak fabricated a total from unknown directions');
  assert(/id="sys-net-spark-line" d=""/.test(html), 'initial network sparkline fabricated unknown samples');
  h.context.patchDashboard(d, []);
  assert.strictEqual(h.el('sys-net-peak').textContent, '峰值 未知');
  assert.strictEqual(h.el('sys-net-rx').textContent, '未知');
  assert.strictEqual(h.el('sys-net-tx').textContent, '5.0 B/s', 'one invalid direction hid the other valid reading');
  d.network = { rx_bps: 0, rx_valid: true, tx_bps: 0, tx_valid: true };
  d.history = [{ rx_bps: 0, tx_bps: 0 }, { rx_bps: null, tx_bps: 100 }, { rx_bps: 5, tx_bps: 5 }];
  html = h.context.sysAndDiskHTML(d, []);
  assert(html.includes('id="sys-net-peak">峰值 10.0 B/s'), 'unknown partial sample contaminated the valid network peak');
  h.context.patchDashboard(d, []);
  assert.strictEqual(h.el('sys-net-peak').textContent, '峰值 10.0 B/s');
  assert.strictEqual((h.el('sys-net-spark-line').getAttribute('d').match(/M/g) || []).length, 2);
  d.history = [];
  h.context.patchDashboard(d, []);
  assert.strictEqual(h.el('sys-net-peak').textContent, '峰值 0 B/s', 'measured zero must remain distinct from unknown');
  d.network.rx_valid = false;
  h.context.patchDashboard(d, []);
  assert.strictEqual(h.el('sys-net-peak').textContent, '峰值 未知', 'invalid current direction was converted to zero without history');
}

function testStaleFleetMetricsStayUnknownWhileFreshZeroStaysZero() {
  const allStale = harness();
  const staleGpu = { ...unknownGpu, stale: true, index: 0 };
  allStale.context.fixtureServers = {
    alpha: { status:'online', name:'Alpha', host:'example.invalid', stale:true, gpu_total:1, gpu_free:0,
      users_count:3, gpus_brief:[staleGpu], cpu_usage:50, cpu_usage_valid:true,
      mem_percent:75, mem_percent_valid:true, mem_used:750, mem_total:1000, net_rx_bps:10, net_tx_bps:20 },
    beta: { status:'online', name:'Beta', host:'example.invalid', stale:true, gpu_total:1, gpu_free:0,
      users_count:2, gpus_brief:[{ ...staleGpu, index:1 }], cpu_usage:25, cpu_usage_valid:true,
      mem_percent:50, mem_percent_valid:true, mem_used:500, mem_total:1000, net_rx_bps:30, net_tx_bps:40 },
  };
  allStale.run('servers = fixtureServers');
  allStale.context.renderTabs();
  allStale.context.renderFleetOverview();
  const read = (html, id) => {
    const match = html.match(new RegExp(`id=\"${id}\"[^>]*>([^<]*)`));
    assert(match, 'missing rendered metric ' + id);
    return match[1];
  };
  const allHtml = allStale.el('dashboard').innerHTML;
  for (const id of ['fl-gpu-free', 'fl-gpu-total', 'fl-online-cnt', 'fl-users-cnt', 'fl-hot-val', 'fl-vram-val']) {
    assert.strictEqual(read(allHtml, id), '未知', id + ' must not turn expired data into zero');
  }
  assert(allHtml.includes('id=\"fl-vram-sub\">未知 / 未知'), 'expired VRAM totals must not display 0 MiB');
  assert(read(allHtml, 'fl-free-count').includes('未知'), 'expired cards must not appear as an empty pool');
  assert(allHtml.includes('GPU 占用未知'), 'expired GPU ownership must not claim no tasks');
  assert(allHtml.includes('status-dot stale'), 'expired nodes must not use the green online dot');
  assert(allHtml.includes('数据已过期'), 'expired nodes need a visible freshness label');

  const partial = harness();
  const validZeroGpu = { index:0, name:'NVIDIA Test', utilization:0, utilization_valid:true,
    temperature:40, temperature_valid:true, memory_used:0, memory_total:1000, memory_valid:true,
    allocation_state:'free', free:true, user_memory_mib:{}, proc_users:[] };
  partial.context.fixtureServers = {
    alpha: { status:'online', name:'Alpha', host:'example.invalid', stale:false, gpu_total:1, gpu_free:1,
      users_count:0, gpus_brief:[validZeroGpu], cpu_usage:0, cpu_usage_valid:true,
      mem_percent:0, mem_percent_valid:true, mem_used:0, mem_total:1000, net_rx_bps:0, net_tx_bps:0 },
    beta: { status:'online', name:'Beta', host:'example.invalid', stale:true, gpu_total:1, gpu_free:0,
      users_count:4, gpus_brief:[staleGpu], cpu_usage:90, cpu_usage_valid:true,
      mem_percent:90, mem_percent_valid:true, mem_used:900, mem_total:1000, net_rx_bps:90, net_tx_bps:90 },
  };
  partial.run('servers = fixtureServers');
  partial.context.renderTabs();
  partial.context.renderFleetOverview();
  const partialHtml = partial.el('dashboard').innerHTML;
  for (const [id, expected] of [['fl-gpu-free','1'], ['fl-gpu-total','1'], ['fl-online-cnt','1'],
    ['fl-users-cnt','0'], ['fl-hot-val','0'], ['fl-vram-val','0%']]) {
    assert.strictEqual(read(partialHtml, id), expected, id + ' must preserve measured values from fresh nodes');
  }
  assert(read(partialHtml, 'fl-gpu-summary-sub').includes('1 台'), 'partial GPU totals must disclose excluded expired nodes');
  assert(read(partialHtml, 'fl-users-sub').includes('过期'), 'partial session totals must disclose excluded expired nodes');
  assert(partialHtml.includes('status-dot stale'), 'partially expired nodes need a neutral status dot');
}

async function testDelayedResponsesCannotReopenAnExpiredAllocation() {
  const h = harness();
  let now = 0;
  h.context.performance = {now: () => now};
  const sample = {instance_id:'a', sample_seq:123, last_success_ms:1234, status:'online',
    sample_age_seconds:44, stale_after_seconds:45, stale:false, gpu_free:1, gpu_total:1,
    gpus_brief:[{index:0, name:'GPU', free:true, allocation_state:'free'}]};
  const first = h.context.refreshServerSummary();
  h.requests[0].resolve(response({n:{...sample}})); await first;
  now = 500;
  const late = h.context.refreshServerSummary();
  now = 2100;
  h.context.refreshClientFreshness();
  assert(h.run('servers.n.stale'));
  h.requests[1].resolve(response({n:{...sample, sample_age_seconds:44.5}})); await late;
  assert(h.run('servers.n.stale'), 'delayed repeat revived old sample');
  h.context.storeServerDetail('n', {...sample, sample_age_seconds:0});
  assert(h.run('cache.n.stale'), 'the other API revived the same expired sample');
  h.context.storeServerDetail('n', {...sample, sample_seq:124, sample_age_seconds:0});
  assert(!h.run('cache.n.stale'), 'new sample with equal wall clock must be accepted');
  const delayedFirst = h.context.refreshServerSummary();
  now += 5000;
  h.requests.at(-1).resolve(response({other:{...sample}})); await delayedFirst;
  assert(h.run('servers.other.stale'), 'first delivery must include transport time');
}

async function testDelayedManualDetailIncludesTransportTime() {
  const h = harness();
  let now = 0;
  h.context.performance = {now: () => now};
  const pending = h.context.requestNodeRefresh('n');
  h.requests[0].resolve(response({instance_id:'a',refresh:{id:1}},202)); await flush();
  now = 4000;
  h.requests[1].resolve(response({status:'online',instance_id:'a',sample_seq:1,
    sample_age_seconds:43,stale_after_seconds:45,refresh:{completed_id:1}}));
  await pending;
  assert(h.run('cache.n.stale'));
}

function testMissingGpuInventoryIsNotAnEmptyNode() {
  const h = harness();
  const node = {status:'online',gpu_inventory_valid:false,gpus:[],gpu_total:0,gpus_brief:[]};
  assert(h.context.tabBadgeInfo(node).text.includes('未知'));
  assert(h.context.gpuSectionHTML(node).includes('采集失败'));
  assert(h.context.fleetCardHTML('n',node,0).includes('采集失败'));
  assert(h.context.tabBadgeInfo({...node,gpu_inventory_valid:true}).text.includes('无GPU'));
}

async function testRealtimeExpirySurvivesClockRollback() {
  const h = harness();
  h.run('Date.now = () => 100000; globalThis.performance = { now: () => 5000 }');
  const sample = {status:'online', name:'Alpha', stale:false, sample_age_seconds:2,
    stale_after_seconds:45, gpu_free:1, gpu_total:1, gpus_brief:[]};
  const read = h.context.refreshServerSummary();
  h.requests[0].resolve(response({alpha: {...sample}}));
  await read;
  h.context.storeServerDetail('alpha', {...sample});
  h.run('Date.now = () => 1000; performance.now = () => 49000');
  h.context.refreshClientFreshness();
  assert(h.run('servers.alpha.stale && cache.alpha.stale'), 'wall clock rollback must not defer expiry');
  h.run('Date.now = () => 100001; performance.now = () => 50000');
  h.context.refreshClientFreshness();
  assert(h.run('servers.alpha.stale && cache.alpha.stale'), 'a clock change cannot revive an expired sample');
  h.context.storeServerDetail('alpha', {...sample, stale:true, sample_age_seconds:45});
  h.context.refreshClientFreshness();
  assert(h.run('cache.alpha.stale'), 'respect server-side expiry even if age was rounded down');
  h.context.storeServerDetail('alpha', {...sample});
  assert(h.run('!cache.alpha.stale && servers.alpha.stale'), 'fresh data only replaces its own clock');
}

function testHistoryCountDisclosesAnExplicitRawLimit() {
  const h = harness();
  h.context.renderHistorySection(history.points, 7, 'key', {truncated:true, available_total:100});
  assert.strictEqual(h.el('hist-count').textContent, '7 / 100 点（范围已截断）');
  h.context.renderHistorySection(history.points, 100, 'key', {truncated:false, available_total:100});
  assert.strictEqual(h.el('hist-count').textContent, '100 点');
}

function testDetailCacheFreshnessDoesNotOverrideFleetSummary() {
  const h = harness();
  const summary = { status:'online', name:'Alpha', host:'example.invalid', stale:false,
    sample_age_seconds:0, stale_after_seconds:45, _clientReceivedAt:10000,
    gpu_total:1, gpu_free:1, users_count:0, gpus_brief:[], cpu_usage:0, cpu_usage_valid:true };
  const detail = { status:'online', stale:false, sample_age_seconds:46, stale_after_seconds:45,
    _clientReceivedAt:10000, server_id:'alpha', users:[], gpus:[], cpu:{}, memory:{}, swap:{}, network:{}, disks:[] };
  h.context.fixtureServers = { alpha: summary };
  h.context.fixtureDetails = { alpha: detail };
  h.run('servers = fixtureServers; cache = fixtureDetails; current = OVERVIEW_ID; Date.now = () => 11000');

  h.context.refreshClientFreshness();
  assert.strictEqual(h.run('cache.alpha.stale'), true, 'the expired detail cache should still be marked stale');
  assert.strictEqual(h.run('servers.alpha.stale'), false,
    'an expired detail cache must not overwrite the independently fresh fleet summary');

  h.context.storeServerDetail('alpha', {...detail, stale:false, sample_age_seconds:0});
  h.run("servers.alpha.sample_age_seconds = 46; Date.now = () => 11000");
  h.context.refreshClientFreshness();
  assert.strictEqual(h.run('servers.alpha.stale'), true,
    'a fresh detail cache must not hide an expired fleet summary');
  assert.strictEqual(h.run('cache.alpha.stale'), false,
    'the fleet summary state must not alter the independent detail freshness');
}

function testInitiallyStaleDetailDoesNotExposeCachedUsers() {
  const h = harness();
  const gpu = { ...unknownGpu, stale:true };
  const data = { status:'online', server_id:'alpha', name:'Alpha', host:'example.invalid', stale:true,
    timestamp:'old', cpu:{usage:null,usage_valid:false,cores:8,model:'CPU',load_avg:[null,null,null]},
    memory:{used:null,total:1000,percent:null,percent_valid:false}, swap:{used:null,total:100,percent:null},
    network:{rx_bps:null,tx_bps:null,rx_valid:false,tx_valid:false},
    users:[{name:'cached-user',tty:'pts/9',from:'cached',login:'yesterday',idle:'1h',what:'old task'}],
    gpus:[gpu], disks:[], history:[] };
  h.context.renderDashboard(data, { loadResources:false });
  const html = h.el('dashboard').innerHTML;
  assert(html.includes('id=\"detail-count-users\">数据已过期'), 'initial expired detail must not show a stale session count');
  assert(!html.includes('cached-user'), 'expired user rows must not be shown as current');
  assert(html.includes('在线用户状态未知'), 'expired user list must explain its unknown state');
}

function testGpuUsagePeakDistinguishesMissingReadingsFromZero() {
  const h = harness();
  for (const [values, expected] of [
    [[null, undefined], '未知'],
    [[-1, NaN, Infinity, 'bad'], '未知'],
    [[null, 0], '0 MiB'],
    [[null, 256, 1024, 0, -1, NaN], '1.0 GB'],
  ]) {
    const items = values.map((peak_gpu_mem, pid) => ({pid, gpu_index:0, user:'alice',
      first_seen:1000, last_seen:61000, samples:7, duration_ms:60000, peak_gpu_mem}));
    h.context.renderGpuUsage(items, items.length + 1, true);
    const summary = h.el('gpu-usage-summary').textContent;
    assert(summary.includes('已载入任务') && summary.endsWith('峰值显存 ' + expected), summary);
  }
  h.context.renderGpuUsage([]);
  assert(!h.el('gpu-usage-summary').textContent.includes('峰值显存'));
}

async function testHistoryRefreshesWhenClockMovesBeforeCachedResult() {
  const h = harness();
  h.run("current = 'node-a'; Date.now = () => 2000000");
  const first = h.context.loadHistory(false);
  h.requests[0].resolve(response({points:[{ts_ms:2000000, cpu:80}], total:1}));
  await first;
  assert.strictEqual(h.el('hist-count').textContent, '1 点');
  h.run('Date.now = () => 1500000');
  const refresh = h.context.loadHistory(false);
  assert.strictEqual(h.requests.length, 2, 'trend and GPU usage must both refresh after rollback');
  assert.strictEqual(h.el('hist-count').textContent, '--');
  h.requests[1].resolve(response({points:[], total:0}));
  await refresh;
  assert.strictEqual(h.el('hist-count').textContent, '0 点');
  await h.context.loadHistory(false);
  assert.strictEqual(h.requests.length, 2);
}

async function testGpuUsageRefreshesWhenClockMovesBeforeCachedResult() {
  const h = harness();
  h.run("current = 'node-a'; Date.now = () => 2000000");
  const first = h.context.loadGpuUsage(false);
  h.requests[0].resolve(response({items:[{pid:12, gpu_index:0, user:'alice', command:'later',
    first_seen:1900000, last_seen:2000000, peak_gpu_mem:2048}], total:1}));
  await first;
  assert(h.el('gpu-usage-table').innerHTML.includes('later'));
  h.run('Date.now = () => 1500000');
  const refresh = h.context.loadGpuUsage(false);
  assert.strictEqual(h.requests.length, 2, 'negative cache age must not suppress a new query');
  assert(!h.el('gpu-usage-table').innerHTML.includes('later'));
  h.requests[1].resolve(response(usage));
  await refresh;
  assert.strictEqual(h.el('gpu-usage-count').textContent, '0 条');
  await h.context.loadGpuUsage(false);
  assert.strictEqual(h.requests.length, 2, 'new results should still be cached');
}

function testUnknownProcessCpuAndMeasuredZeroStayDistinct() {
  const h = harness();
  const proc = {pid:12, user:'alice', command:'train', cpu_percent:null, gpu_memory:64};
  const gpu = {...unknownGpu, processes:[proc]};
  const data = {status:'online', server_id:'alpha', name:'Alpha', host:'example.invalid',
    cpu:{cores:8, model:'CPU', load_avg:[0,0,0]}, memory:{}, swap:{}, network:{},
    gpus:[gpu], users:[], disks:[], history:[]};
  h.context.renderDashboard(data, {loadResources:false});
  assert(h.el('dashboard').innerHTML.includes('CPU 未知'));
  proc.cpu_percent = 0;
  h.context.renderDashboard(data);
  assert.strictEqual(h.el('gpu-proc-cpu-0-12-0').textContent, 'CPU 0%');
  proc.cpu_percent = null;
  h.context.renderDashboard(data);
  assert.strictEqual(h.el('gpu-proc-cpu-0-12-0').textContent, 'CPU 未知');
}

function testSharedGpuNeverChargesWholeCardToEachOwner() {
  const h = harness();
  const gpu = { memory_used: 12288, memory_total: 24576, proc_users: ['alice','bob','carol'],
    user_memory_mib: {alice: 4096, bob: 8192, carol: null}, unattributed_mib: 0 };
  const agg = h.context.fleetAggregates([['a',{status:'online',gpus_brief:[gpu]}]]);
  assert.deepStrictEqual(Array.from(agg.rank, u => [u.name,u.cards,u.mem]),
    [['bob',1,8192],['alice',1,4096],['carol',1,null]]);
  const html = h.context.userOccupancyHTML(agg.rank);
  assert(html.includes('未知') && !html.includes('12.0 GB'));
  assert(!h.context.gpuProcRowsHTML([{user:'alice',pid:1,gpu_memory:null,command:'train'}], 0).includes('null MiB'));
}

function testInitiallyStaleCardsRenderOnlyNeutralCurrentMetrics() {
  const h = harness();
  const gpu = {index:0,name:'NVIDIA GPU',memory_used:null,memory_total:null,memory_valid:false,
    utilization:null,utilization_valid:false,allocation_state:'unknown',free:false,temperature:null,
    temperature_valid:false,fan_speed:null,power_draw:null,power_limit:null,processes:[],proc_users:[],stale:true};
  const data = {status:'online',server_id:'alpha',name:'Alpha',host:'example.invalid',stale:true,
    timestamp:'old',cpu:{usage:null,usage_valid:false,cores:8,model:'CPU',load_avg:[null,null,null]},
    memory:{used:null,total:1000,percent:null,percent_valid:false},swap:{used:null,total:100,percent:null},
    network:{rx_bps:null,tx_bps:null,rx_valid:false,tx_valid:false},users:[],gpus:[gpu],disks:[
      {device:'/dev/test',mount:'/',used:null,total:100,free:null,percent:null}],history:[]};
  const card = h.context.fleetCardHTML('alpha', {...data,gpus_brief:[gpu],gpu_free:1,gpu_total:1,
    users_count:2,cpu_usage:98,cpu_usage_valid:true,mem_percent:90,mem_percent_valid:true,
    net_rx_bps:100,net_tx_bps:100},0,false);
  assert(card.includes('fl-foot-info-alpha') && card.includes('data is expired') === false);
  assert(card.includes('未知') && card.includes('状态未知 · 数据已过期'));
  assert(!card.includes('CUDA_VISIBLE_DEVICES=') && !card.includes('98%') && !card.includes('90%'));
  const overview = h.context.overviewHTML(data);
  const system = h.context.sysAndDiskHTML(data, data.disks);
  const gpuSection = h.context.gpuSectionHTML(data);
  const users = h.context.usersHTML(data);
  assert(overview.includes('数据已过期') && overview.includes('未知'));
  assert(system.includes('数据已过期') && !system.includes('0.00'));
  assert(gpuSection.includes('数据已过期') && !gpuSection.includes('95°C'));
  assert(users.includes('在线用户状态未知'));
}

function testPausedClientMarksCachedGpuStaleWithoutIssuingRequests() {
  const h = harness();
  const gpu = {index:0,name:'GPU',memory_used:10,memory_total:100,utilization:0,
    allocation_state:'free',free:true,temperature:35,processes:[],utilization_valid:true,
    memory_valid:true,proc_users:[],user_memory_mib:{}};
  h.context.fixtureServers={alpha:{status:'online',name:'Alpha',host:'example.invalid',timestamp:'fresh',
    stale:false,stale_after_seconds:45,sample_age_seconds:0,_clientReceivedAt:1000,gpu_total:1,gpu_free:1,
    gpus_brief:[gpu],users_count:0,cpu_usage:1,cpu_usage_valid:true,mem_percent:1,mem_percent_valid:true,
    mem_total:100,mem_used:1,net_rx_bps:0,net_tx_bps:0}};
  h.run('servers = fixtureServers; current = OVERVIEW_ID');
  h.run('Date.now = () => 1000');
  h.context.renderTabs(); h.context.renderFleetOverview();
  h.run('Date.now = () => 47001');
  h.context.refreshClientFreshness();
  assert.strictEqual(h.run('servers.alpha.stale'), true);
  assert.strictEqual(h.el('fl-foot-info-alpha').textContent, '数据已过期 · 暂不可分配');
  assert.strictEqual(h.el('fl-cpu-alpha').textContent, '未知');
  assert.strictEqual(h.el('fl-mem-alpha').textContent, '未知');
  assert(h.el('fl-net-alpha').innerHTML.includes('未知'));
  assert.strictEqual(h.el('fl-gpu-mem-alpha-0').textContent, '数据已过期');
  assert.strictEqual(h.el('fl-gpu-meta-alpha-0').textContent, '状态未知 · 数据已过期');
  assert.strictEqual(h.el('fl-cuda-wrap-alpha').innerHTML, '');
  assert(!h.context.freeGpuPoolHTML(h.context.fleetAggregates(Object.entries(h.run('servers'))).freeCards).includes('CUDA_VISIBLE_DEVICES='));
  assert.strictEqual(h.requests.length, 1, 'the stale timer must not issue a refresh request');
}


async function testReadFailureNeverErasesUnreadEvents() {
  const h = harness();
  const read = async (payload, status=200) => {
    const pending = h.context.refreshEvents();
    h.requests.at(-1).resolve(response(payload, status)); await pending;
  };
  await read({},503);
  assert(h.el('alertAvailability').textContent.includes('暂不可用'));
  assert(!h.el('alertList').innerHTML.includes('暂无告警'));
  await read({events:[{message:'event-1', acknowledged:0, level:'warning'}], unread:1});
  for (const [body,status] of [[{},503], [{},200], [{events:[],unread:-1},200]]) {
    await read(body,status);
    assert.strictEqual(h.el('alertCount').textContent, '1');
    assert(h.el('alertList').innerHTML.includes('event-1'));
    assert(h.el('fl-events-wrap').innerHTML.includes('event-1'));
    assert(h.el('alertAckBtn').disabled);
  }
  await read({events:[],unread:0});
  assert.strictEqual(h.el('alertAvailability').textContent, '');
  assert(!h.el('alertAckBtn').disabled);
  assert.strictEqual(h.el('alertCount').textContent, '0');
}

function testGpuAdvisorCooldownAndRearm() {
  const due = harness().context.gpuAlertDue;
  const watch = {nextAllowed: 0};
  assert(due(watch, true, 100));
  assert(!due(watch, true, 300101), 'remaining available must never repeatedly alert');
  assert(!due(watch, false, 300102));
  assert(due(watch, true, 300103));
  assert(!due(watch, false, 300104));
  assert(!due(watch, true, 600102), 'respect cooldown after rearming');
  assert(due(watch, true, 600103), 'cooled and still available');
  assert(!due(watch, false, 600104));
  assert(!due(watch, true, 600105));
  assert(!due(watch, false, 900104), 'no delayed notification for vanished availability');
}

function testGpuAdvisorQualityAndNewerDetail() {
  const h = harness();
  const card = {index: 0, name: 'A100', utilization: 1, temperature: 80, free: true, idle_seconds: 180,
    allocation_state: 'free', recommendation_state: 'ready', memory_total: 24576, memory_used: 512,
    processes_valid: true, utilization_valid: true, temperature_valid: true, memory_valid: true};
  const node = {name: 'a', status: 'online', sample_seq: 10, sample_age_seconds: 0,
    gpu_inventory_valid: true, stale_after_seconds: 45, _clientReceivedAt: 1000, gpus_brief: [card]};
  h.run('Date.now = () => 1000');
  const rule = {count: 1, gib: 23.5, minutes: 3};
  const check = (server, detail) => h.context.gpuMatches({a: server}, rule, {a: detail}).length;
  assert.strictEqual(check(node), 1);
  for (const invalid of [{processes_valid:false}, {utilization_valid:false}, {memory_valid:false},
    {temperature_valid:false}, {temperature:null}, {temperature:81}, {utilization:NaN}, {free:false},
    {index:-1}, {idle_seconds:179}, {recommendation_state:'observing'}, {memory_used:513}]) {
    assert.strictEqual(check({...node, gpus_brief:[{...card, ...invalid}]}), 0, JSON.stringify(invalid));
  }
  for (const invalid of [{status:'offline'}, {stale:true}, {sample_seq:null}, {gpu_inventory_valid:false},
    {sample_age_seconds:46}, {sample_age_seconds:null}, {_clientReceivedAt:undefined}]) {
    assert.strictEqual(check({...node, ...invalid}, {...node, gpus:[card]}), 0, JSON.stringify(invalid));
  }
  const busy = {...node, sample_seq:11, gpus:[{...card, free:false}]};
  assert.strictEqual(check(node, busy), 0, 'newer details revoke earlier recommendations');
  assert.strictEqual(check(node, {...busy, sample_seq:9}), 1, 'old details do not hide a new match');
  assert.strictEqual(check(node, {...busy, sample_seq:10, status:'offline'}), 0);
}

async function main() {
  const failures = [];
  for (const test of [testGpuAdvisorCooldownAndRearm, testGpuAdvisorQualityAndNewerDetail,
    testDelayedResponsesCannotReopenAnExpiredAllocation, testDelayedManualDetailIncludesTransportTime,
    testMissingGpuInventoryIsNotAnEmptyNode, testHistoryCountDisclosesAnExplicitRawLimit, testRealtimeExpirySurvivesClockRollback, testGpuUsagePeakDistinguishesMissingReadingsFromZero,
    testGpuUsageRefreshesWhenClockMovesBeforeCachedResult, testHistoryRefreshesWhenClockMovesBeforeCachedResult,
    testUnknownProcessCpuAndMeasuredZeroStayDistinct, testSharedGpuNeverChargesWholeCardToEachOwner, testInitiallyStaleCardsRenderOnlyNeutralCurrentMetrics, testPausedClientMarksCachedGpuStaleWithoutIssuingRequests, testReadFailureNeverErasesUnreadEvents,
    testUnknownMetricsAndTimeCoordinates, testInitialPageRequestsSurviveSchedulerStartup,
    testSwitchStartsUncachedNodeFetchWhilePausedFetchIsInFlight, testAckAllEventsReportsHttp500Failure,
    testAckAllEventsReportsHttp503Failure, testAckAllEventsReportsNetworkFailure,
    testAckAllEventsRejectsInvalidSuccessPayload, testUnreadBehindRecentRowsRemainsReachable,
    testAckAllEventsRefreshesAfterSuccessfulAcknowledgement, testAckDiscardsReadStartedBeforeWrite,
    testRestartAcceptsResetCounterButRejectsLateOldInstance, testRestartDuringProbeDoesNotWaitForOldTask,
    testAnalysisRequiresCoverageAndWeightsSamples, testUsageSummaryIgnoresCancelledReadsAndClockRollback,
    testCancelledRangeCannotRenderLateResponse, testPauseCancelsAllAutomaticTasksAndResumeRefreshesOnce,
    testManualRequestsRemainAvailableWhilePaused, testVisibilityRestoresEachResourceOnlyOnce,
    testAcceptedRefreshWaitsForCompletedWatermarkIncludingOffline, testHiddenRefreshQueryResumesOriginalTask,
    testManualRefreshSummaryWaitsForVisiblePage, testUnknownBarsAndInitialTemperatureCoverage,
    testDetailResponsesNeverRollBackCompletedRefresh, testGpuMeanBarUsesOnlyValidReadingsInitiallyAndWhenPatched,
    testOverviewRefreshBatchStaysBusyAndJoinsDuplicate, testIndependentManualNodeActionsAreNotDropped,
    testSparklinesBreakAtUnknownInsteadOfDrawingZero,
    testAllUnknownHistoryExplainsMissingMeasurements, testFleetMemoryAndNetworkCoverageInitialAndPatched,
    testSummaryResponsesNeverRollBackNewerFleetState, testTabBadgeDoesNotCallUnknownOrStaleGpuFull,
    testNetworkPeakAndSparklineDoNotFabricateUnknownTotals, testStaleFleetMetricsStayUnknownWhileFreshZeroStaysZero, testDetailCacheFreshnessDoesNotOverrideFleetSummary, testInitiallyStaleDetailDoesNotExposeCachedUsers]) {
    try { await test(); console.log('PASS ' + test.name); }
    catch (error) { failures.push(test.name + ': ' + (error.stack || error)); }
  }
  if (failures.length) throw new Error(failures.join('\n\n'));
  console.log('JS reliability OK');
}
const watchdog = setTimeout(() => {
  console.error('Reliability regressions did not finish their controlled requests');
  process.exitCode = 1;
}, 5000);
main().catch(error => { console.error(error.stack || error); process.exitCode = 1; })
  .finally(() => clearTimeout(watchdog));
