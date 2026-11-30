/* Controlled transport regressions: run the actual browser code without SSH or timers. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const source = fs.readFileSync(path.join(__dirname, '../static/monitor.js'), 'utf8');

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
    querySelector(selector) { return { content: selector.includes('offline-retry') ? '30' : 'csrf' }; },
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
  const pending = h.context.ackAllEvents();
  assert.strictEqual(h.requests[0].url, '/api/events/ack');
  h.requests[0].resolve(response({ acknowledged: 3 }));
  await flush();
  const refresh = h.requests.find(request => request.url === '/api/events?limit=2000');
  assert(refresh, 'successful acknowledgement must refresh the event list');
  refresh.resolve(response({ events: [], unread: 0 }));
  await pending;
  assert.strictEqual(h.el('toast').textContent, '已全部标记为已读');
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
    h.el(boxId).innerHTML = 'cancelled view sentinel';
    h.requests[0].resolve(response(payload));
    await pending;
    assert.strictEqual(h.el(boxId).innerHTML, 'cancelled view sentinel', kind + ' rendered a cancelled late success');
    assert.strictEqual(h.run(cacheName + '.size'), 0, kind + ' cached a cancelled late success');
    assert.strictEqual(h.el(boxId).getAttribute('aria-busy'), 'false');
  }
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

async function main() {
  const failures = [];
  for (const test of [testUnknownMetricsAndTimeCoordinates, testInitialPageRequestsSurviveSchedulerStartup,
    testSwitchStartsUncachedNodeFetchWhilePausedFetchIsInFlight, testAckAllEventsReportsHttp500Failure,
    testAckAllEventsReportsHttp503Failure, testAckAllEventsReportsNetworkFailure,
    testAckAllEventsRejectsInvalidSuccessPayload,
    testAckAllEventsRefreshesAfterSuccessfulAcknowledgement,
    testCancelledRangeCannotRenderLateResponse, testPauseCancelsAllAutomaticTasksAndResumeRefreshesOnce,
    testManualRequestsRemainAvailableWhilePaused, testVisibilityRestoresEachResourceOnlyOnce,
    testAcceptedRefreshWaitsForCompletedWatermarkIncludingOffline, testHiddenRefreshQueryResumesOriginalTask,
    testManualRefreshSummaryWaitsForVisiblePage, testUnknownBarsAndInitialTemperatureCoverage,
    testDetailResponsesNeverRollBackCompletedRefresh, testGpuMeanBarUsesOnlyValidReadingsInitiallyAndWhenPatched,
    testOverviewRefreshBatchStaysBusyAndJoinsDuplicate, testIndependentManualNodeActionsAreNotDropped,
    testSparklinesBreakAtUnknownInsteadOfDrawingZero,
    testAllUnknownHistoryExplainsMissingMeasurements, testFleetMemoryAndNetworkCoverageInitialAndPatched,
    testSummaryResponsesNeverRollBackNewerFleetState, testTabBadgeDoesNotCallUnknownOrStaleGpuFull,
    testNetworkPeakAndSparklineDoNotFabricateUnknownTotals]) {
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
