"""Critical browser contracts against actual Jinja/static/Flask endpoints."""
import time
from datetime import datetime, timezone
from pathlib import Path
import os

from playwright.sync_api import expect


def open_node(page, server, node='node-a'):
    page.goto(server.url)
    expect(page.locator('#tabs')).to_be_visible()
    page.wait_for_function('() => Object.keys(servers).length === 2')
    page.evaluate('(node) => switchServer(node)', node)
    expect(page.locator('#gpu-status-0')).to_be_visible()


def open_history(page):
    group = page.locator('[data-detail-group="gpu-usage"]')
    if group.get_attribute('open') is None:
        group.locator('summary').click()
    expect(page.locator('#hist-chart svg')).to_be_visible()


def open_overview_for_state_test(page, live_server):
    console_errors = []
    page.on('console', lambda message: console_errors.append(message.text) if message.type == 'error' else None)
    page.goto(live_server.url)
    expect(page).to_have_title('服务器监控中心 · Lab Telemetry')
    expect(page.locator('#dashboard')).to_be_visible()
    expect(page.locator('.fleet-card')).to_have_count(2)
    assert page.locator('vite-error-overlay, nextjs-portal').count() == 0
    return console_errors


def test_unknown_gpu_and_real_zero_remain_distinct(page, live_server):
    open_node(page, live_server, 'node-b')
    expect(page.locator('#gpu-status-0')).to_contain_text('未知')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    page.evaluate('switchServer("node-a")')
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    expect(page.locator('#gpu-gauge-pct-0')).to_have_text('0%')


def test_login_csrf_and_async_refresh(page, live_server):
    live_server.monitor.AUTH_STATE['enabled'] = True
    page.goto(live_server.url)
    expect(page.locator('#password')).to_be_visible()
    page.locator('#password').fill('browser-pass-123')
    page.get_by_role('button', name='登录', exact=True).click()
    expect(page.locator('#tabs')).to_be_visible()
    assert page.request.post(live_server.url + '/api/server/node-a/refresh').status == 403
    page.wait_for_function('() => Object.keys(servers).length === 2')
    page.evaluate('switchServer("node-a")')
    expect(page.locator('#gpu-status-0')).to_be_visible()
    live_server.release.clear()
    with page.expect_response(lambda response: response.url.endswith('/node-a/refresh')) as accepted:
        page.locator('#probeBtn-node-a').click()
    assert accepted.value.status == 202
    expect(page.locator('#probeBtn-node-a')).to_be_disabled()
    live_server.release.set()
    expect(page.locator('#probeBtn-node-a')).to_be_enabled()
    assert live_server.calls == ['node-a']


def test_pause_stops_every_periodic_resource_but_manual_actions_work(page, live_server):
    requests = []
    page.on('request', lambda request: requests.append(request.url) if '/api/' in request.url else None)
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')
    page.wait_for_timeout(250)
    before = len(requests)
    page.clock.install()
    page.clock.fast_forward(65000)
    page.wait_for_timeout(100)
    assert len(requests) == before
    page.locator('#alertBtn').click()
    expect(page.locator('#alertPanel')).to_have_class('alert-panel show')
    assert len(requests) > before
    page.locator('#toggleRefreshBtn').click()
    expect(page.locator('#refreshStatusLabel')).to_have_text('实时采集')


def test_stale_resource_is_not_available_and_recovers(page, live_server):
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !historyRequest && !gpuUsageRequest && !eventsRequest && !isFetching')
    page.evaluate('''() => {
      cache['node-a']._clientReceivedAt = performance.now() - 61000;
      servers['node-a']._clientReceivedAt = performance.now() - 61000;
      refreshClientFreshness();
    }''')
    expect(page.locator('#sample-freshness')).to_contain_text('数据已过期')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    expect(page.locator('#sys-cpu-detail')).to_have_text('未知')
    expect(page.locator('#sys-mem-detail')).to_have_text('未知')
    expect(page.locator('#sys-swap-detail')).to_contain_text('数据已过期')
    expect(page.locator('#sys-load-1')).to_have_text('未知')
    expect(page.locator('#gpu-temp-0')).to_have_text('数据已过期')
    expect(page.locator('#gpu-proc-count-0')).to_have_text('未知')
    expect(page.locator('#gpu-proc-tbody-0')).to_contain_text('数据已过期')
    page.locator('#probeBtn-node-a').click()
    expect(page.locator('#sample-freshness')).to_have_text('')
    expect(page.locator('.cuda-copy-btn')).to_be_visible()


def test_gpu_usage_peak_follows_selected_window_and_excludes_future_rows(page, live_server):
    now = int(time.time() * 1000)
    rows = [('node-a', now + offset * 60_000 + delta, 0, pid, 'alice', command, memory)
            for offset, pid, command, memory in [
                (-10, 10, 'unknown.py', None), (-120, 20, 'zero.py', 0),
                (-600, 30, 'measured.py', 1024), (30, 40, 'future.py', 8192),
            ] for delta in (0, 60_000)]
    live_server.monitor.storage._execute(
        'INSERT INTO gpu_procs(server_id,ts_ms,gpu_index,pid,user,cmd,gpu_mem) VALUES(?,?,?,?,?,?,?)', rows)
    open_node(page, live_server)
    open_history(page)
    table = page.locator('#gpu-usage-table')
    summary = page.locator('#gpu-usage-summary')
    for hours, count, peak in [(1, 1, '未知'), (6, 2, '0 MiB'), (24, 3, '1.0 GB')]:
        page.locator(f'[data-gpu-usage-hours="{hours}"]').click()
        expect(table.locator('tbody tr')).to_have_count(count)
        expect(table).not_to_contain_text('future.py')
        expect(summary).to_contain_text('峰值显存 ' + peak)
        expect(table.locator('tbody tr').first).to_contain_text('未知')


def test_history_peak_real_coordinates_and_gap_hover(page, live_server):
    open_node(page, live_server)
    open_history(page)
    assert page.evaluate('Math.max(...lastHistoryPoints.map(p => p.cpu ?? -1))') == 100
    page.locator('#toggleRefreshBtn').click()
    page.evaluate('''() => {
      const points = [
        {ts_ms:0,cpu:0,mem:50,gpu_util_avg:0,gpus:[],segments:{cpu:0,mem:0,gpu:0}},
        {ts_ms:1000,cpu:100,mem:50,gpu_util_avg:0,gpus:[],segments:{cpu:0,mem:0,gpu:0}},
        {ts_ms:3600000,cpu:0,mem:50,gpu_util_avg:0,gpus:[],segments:{cpu:1,mem:1,gpu:1}}
      ];
      renderHistorySection(points,3,undefined,{start_ms:0,end_ms:3600000,sample_interval_ms:1000});
    }''')
    lines = page.locator('#hist-chart polyline').evaluate_all('(els) => els.map(e => e.getAttribute("points"))')
    assert any('62.2,' in line for line in lines), lines
    svg = page.locator('#hist-chart svg')
    svg.scroll_into_view_if_needed()
    position = svg.evaluate('''svg => {const p=svg.createSVGPoint();p.x=471;p.y=100;const c=p.matrixTransform(svg.getScreenCTM());return {x:c.x,y:c.y};}''')
    page.mouse.move(position['x'], position['y'])
    expect(page.locator('#hist-tooltip')).to_contain_text('无采样')


def test_desktop_and_narrow_screen_controls_are_reachable(page, live_server):
    open_node(page, live_server)
    for width in (1440, 390):
        page.set_viewport_size({'width': width, 'height': 1000})
        expect(page.locator('#toggleRefreshBtn')).to_be_visible()
        expect(page.locator('#refreshBtn')).to_have_count(0)
        expect(page.locator('#alertBtn')).to_be_visible()
        bounds = page.locator('#alertBtn').bounding_box()
        assert bounds and bounds['x'] >= 0 and bounds['x'] + bounds['width'] <= width + 1
        page.locator('#alertBtn').click()
        panel = page.locator('#alertPanel')
        expect(panel).to_be_visible()
        panel_bounds = panel.bounding_box()
        assert panel_bounds and panel_bounds['x'] >= 0 and panel_bounds['x'] + panel_bounds['width'] <= width + 1
        page.locator('#alertBtn').click()
        output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(Path(output) / ('dashboard-' + str(width) + '.png')), full_page=False, animations='disabled')


def set_hidden(page, hidden):
    page.evaluate('''hidden => {
      window.testDocumentHidden = hidden;
      Object.defineProperty(document, 'hidden', {configurable:true, get:() => window.testDocumentHidden});
      document.dispatchEvent(new Event('visibilitychange'));
    }''', hidden)


def test_hidden_page_stops_requests_and_resumes_once(page, live_server):
    requests = []
    page.on('request', lambda request: requests.append(request.url) if '/api/' in request.url else None)
    open_node(page, live_server)
    page.clock.install()
    set_hidden(page, True)
    page.wait_for_timeout(100)
    before = len(requests)
    page.clock.fast_forward(65000)
    page.wait_for_timeout(100)
    assert len(requests) == before
    summaries = sum(url.endswith('/api/servers') for url in requests)
    set_hidden(page, False)
    page.wait_for_function('() => mainRequest === null')
    assert sum(url.endswith('/api/servers') for url in requests) == summaries + 1


def test_manual_refresh_waits_while_hidden_and_keeps_original_task(page, live_server):
    requests = []
    page.on('request', lambda request: requests.append((request.method, request.url)) if '/api/' in request.url else None)
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    live_server.release.clear()
    with page.expect_response(lambda response: response.url.endswith('/node-a/refresh')) as accepted:
        page.locator('#probeBtn-node-a').click()
    task_id = accepted.value.json()['refresh']['id']
    assert accepted.value.status == 202
    set_hidden(page, True)
    page.wait_for_timeout(100)
    before = len(requests)
    live_server.release.set()
    page.wait_for_timeout(750)
    assert len(requests) == before
    set_hidden(page, False)
    expect(page.locator('#probeBtn-node-a')).to_be_enabled()
    assert sum(method == 'POST' and url.endswith('/refresh') for method, url in requests) == 1
    assert page.evaluate('cache["node-a"].refresh.completed_id') == task_id
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')


def test_switching_nodes_during_probe_cannot_replace_selected_node(page, live_server):
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    live_server.release.clear()
    with page.expect_response(lambda response: response.url.endswith('/node-a/refresh')):
        page.locator('#probeBtn-node-a').click()
    page.evaluate('switchServer("node-b")')
    expect(page.locator('#gpu-status-0')).to_contain_text('未知')
    live_server.release.set()
    page.wait_for_function('() => probing.size === 0')
    assert page.evaluate('current') == 'node-b'
    expect(page.locator('#gpu-status-0')).to_contain_text('未知')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    assert live_server.calls == ['node-a']


def test_overview_has_no_manual_refresh_button(page, live_server):
    page.goto(live_server.url)
    page.wait_for_function('() => Object.keys(servers).length === 2')
    expect(page.locator('#refreshBtn')).to_have_count(0)
    expect(page.locator('#toggleRefreshBtn')).to_be_visible()


def test_shared_card_attribution_hot_threshold_and_unknown_label(page, live_server):
    monitor = live_server.monitor
    monitor.CONFIG['gpu_temp_threshold'] = 75
    gpu = monitor.server_cache['node-a']['gpus'][0]
    gpu.update(memory_used=12288, temperature=76, utilization=80,
               processes=[{'pid': 1, 'user': 'alice', 'gpu_memory': 4096},
                          {'pid': 2, 'user': 'bob', 'gpu_memory': 8192}])
    page.goto(live_server.url)
    expect(page.locator('#fl-hot-val')).to_have_text('1')
    expect(page.locator('#fl-hot-sub')).to_contain_text('>75°C')
    expect(page.locator('#fl-gpu-meta-node-b-0')).not_to_contain_text('低载占用')
    rows = page.locator('#fl-user-rank .fleet-insight-row')
    expect(rows.nth(0)).to_contain_text('bob')
    expect(rows.nth(0)).to_contain_text('8.0 GB')
    expect(rows.nth(1)).to_contain_text('4.0 GB')
    page.locator('#tabs [data-sid="node-a"]').click()
    expect(page.locator('#gpu-status-0')).to_contain_text('高温')
    gpu['temperature'] = 75
    expect(page.locator('#gpu-status-0')).not_to_contain_text('高温')
    page.locator('#tabs [data-sid="__overview__"]').click()
    expect(page.locator('#fl-hot-val')).to_have_text('0')


def test_paused_detail_expires_without_network_and_probe_recovers(page, live_server):
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !historyRequest && !gpuUsageRequest && !eventsRequest && !isFetching')
    page.clock.install()
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    requests = []
    page.on('request', lambda r: requests.append(r.url) if '/api/' in r.url else None)
    page.clock.fast_forward(61000)
    expect(page.locator('#sample-freshness')).to_contain_text('过期')
    expect(page.locator('#gpu-status-0')).to_contain_text('过期')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    expect(page.locator('#tab-badge-node-a')).to_contain_text('过期')
    assert requests == []
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'paused-detail-stale.png'), full_page=True, animations='disabled')
    page.locator('#probeBtn-node-a').click()
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    expect(page.locator('#sample-freshness')).to_have_text('')
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')


def test_clock_rollback_cannot_revive_an_expired_gpu(page, live_server):
    page.clock.install()
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !isFetching && !eventsRequest && !historyRequest && !gpuUsageRequest')
    received = page.evaluate('Date.now()')
    requests = []
    page.on('request', lambda r: requests.append(r.url) if '/api/' in r.url else None)
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.clock.fast_forward(61000)
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    page.clock.set_system_time(datetime.fromtimestamp(received / 1000 - 10, timezone.utc))
    page.clock.fast_forward(1500)
    expect(page.locator('#gpu-status-0')).to_contain_text('过期')
    expect(page.locator('#tab-badge-node-a')).to_contain_text('过期')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    assert requests == []
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'expired-gpu-after-clock-rollback.png'),
                        full_page=True, animations='disabled')
    page.locator('#probeBtn-node-a').click()
    expect(page.locator('.cuda-copy-btn')).to_be_visible()


def test_offline_summary_hides_cached_free_gpu_during_probe(page, live_server):
    open_node(page, live_server)
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.locator('#tabs [data-sid="node-b"]').click()
    expect(page.locator('#probeBtn-node-b')).to_be_visible()
    page.locator('#toggleRefreshBtn').click()
    live_server.release.clear()
    monitor = live_server.monitor
    with monitor.cache_lock:
        monitor.server_cache['node-a'] = {'status': 'offline', 'server_id': 'node-a',
            'name': 'node-a', 'host': 'example.invalid', 'error': 'connection lost'}
    try:
        page.evaluate('fetchAll()')
        expect(page.locator('#tab-badge-node-a')).to_have_text('离线')
        with page.expect_response(lambda r: r.url.endswith('/node-a/refresh')):
            page.locator('#tabs [data-sid="node-a"]').click()
        expect(page.locator('#probeBtn-node-a')).to_be_disabled()
        assert page.locator('.cuda-copy-btn').count() == 0
        expect(page.locator('#dashboard')).to_contain_text('离线')
        expect(page.locator('#dashboard')).not_to_contain_text('空闲待命')
    finally:
        live_server.release.set()
    expect(page.locator('#gpu-status-0')).to_have_text('空闲待命')
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.wait_for_function('() => !manualRefreshRequests.size')
    assert '立即探测' in page.locator('#probeBtn-node-a').inner_text()


def test_busy_summary_revokes_free_gpu_when_detail_fails(page, live_server):
    open_node(page, live_server)
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !isFetching')
    live_server.monitor.server_cache['node-a']['gpus'][0].update(utilization=97, memory_used=16000)
    page.route('**/api/server/node-a', lambda route: route.fulfill(status=503, json={'error': 'retry'}))
    page.evaluate('fetchAll()')
    expect(page.locator('#tab-badge-node-a')).to_contain_text('满载')
    assert page.locator('.cuda-copy-btn').count() == 0
    expect(page.locator('#dashboard')).not_to_contain_text('空闲待命')
    page.unroute('**/api/server/node-a')
    page.evaluate('fetchAll()')
    expect(page.locator('#gpu-gauge-pct-0')).to_have_text('97%')


def test_nonfinite_power_does_not_freeze_free_gpu(page, live_server):
    open_node(page, live_server)
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.locator('#toggleRefreshBtn').click()
    monitor = live_server.monitor
    output = ('##S:meminfo##\nMemTotal: 1024 kB\nMemAvailable: 512 kB\n'
              '##S:gpu_info##\n0, 0000:01:00.0, Test GPU, 45, 20, NaN, inf, 16000, 24000, 97\n'
              '##S:gpu_procs##\nNONE\n##S:end##\n')
    data, _, _ = monitor.parse_server_data(output, 'node-a', server_meta=monitor.SERVERS['node-a'])
    with monitor.cache_lock:
        monitor.server_cache['node-a'] = data
    page.evaluate('fetchAll()')
    assert page.locator('#gpu-gauge-pct-0').text_content() == '97%'
    expect(page.locator('#gpu-power-0')).to_have_text('N/A')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)


def test_restart_replaces_cached_free_gpu_without_reloading_the_page(page, live_server, monkeypatch):
    monitor = live_server.monitor
    monitor._collection_tasks['node-a'] = {'id': 7200, 'state': 'completed', 'completed_id': 7200}
    open_node(page, live_server)
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    page.locator('#toggleRefreshBtn').click()
    monkeypatch.setattr(monitor, 'INSTANCE_ID', 'new-service', raising=False)
    monitor._collection_tasks['node-a'] = {'id': 1, 'state': 'completed', 'completed_id': 1}
    monitor.server_cache['node-a']['gpus'][0].update(utilization=97, memory_used=18000)
    page.locator('#toggleRefreshBtn').click()
    expect(page.locator('#tab-badge-node-a')).to_contain_text('满载')
    expect(page.locator('#gpu-gauge-pct-0')).to_have_text('97%')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)


def test_expiry_keeps_loaded_history_and_usage_without_fetching(page, live_server):
    page.clock.install()
    live_server.monitor.storage._execute(
        'INSERT INTO gpu_procs(server_id,ts_ms,gpu_index,pid,user,cmd) VALUES(?,?,?,?,?,?)',
        ('node-a', int(time.time() * 1000), 0, 55, 'alice', 'train.py'))
    open_node(page, live_server)
    open_history(page)
    expect(page.locator('#gpu-usage-table')).to_contain_text('train.py')
    page.locator('#toggleRefreshBtn').click()
    requests = []
    page.on('request', lambda r: requests.append(r.url) if '/api/' in r.url else None)
    page.clock.fast_forward(65000)
    expect(page.locator('#sample-freshness')).to_contain_text('过期')
    expect(page.locator('#hist-count')).to_have_text('360 点')
    expect(page.locator('#hist-chart svg')).to_be_visible()
    expect(page.locator('#gpu-usage-table')).to_contain_text('train.py')
    expect(page.locator('.range-loading')).to_have_count(0)
    assert requests == []


def test_process_read_failure_is_not_an_empty_gpu_and_recovers(page, live_server):
    gpu = live_server.monitor.server_cache['node-a']['gpus'][0]
    gpu.update(utilization=98, memory_used=20000, processes_valid=False)
    open_overview_for_state_test(page, live_server)
    expect(page.locator('#fl-user-rank')).to_contain_text('未知')
    expect(page.locator('#fl-gpu-meta-node-a-0')).to_contain_text('未知')
    page.locator('#tabs [data-sid="node-a"]').click()
    expect(page.locator('#gpu-gauge-pct-0')).to_have_text('98%')
    expect(page.locator('#gpu-proc-count-0')).to_have_text('未知')
    expect(page.locator('#gpu-proc-tbody-0')).to_contain_text('进程信息采集失败')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    gpu.update(processes_valid=True, utilization=0, memory_used=0)
    expect(page.locator('#gpu-proc-count-0')).to_have_text('0')
    expect(page.locator('#gpu-proc-tbody-0')).to_contain_text('暂无 GPU 进程')
    expect(page.locator('.cuda-copy-btn')).to_be_visible()
    gpu['processes_valid'] = False
    expect(page.locator('#gpu-proc-count-0')).to_have_text('未知')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)


def test_history_storage_failure_offers_retry_and_recovers(page, live_server, monkeypatch):
    with monkeypatch.context() as failure:
        failure.setattr(live_server.monitor.storage, '_initialized', False)
        open_node(page, live_server)
        page.locator('[data-detail-group="gpu-usage"] summary').click()
        for box in ('#hist-chart', '#gpu-usage-table'):
            expect(page.locator(box)).to_contain_text('暂不可用')
            expect(page.locator(box + ' [data-range-retry]')).to_be_visible()
    page.locator('[data-range-retry="history"]').click()
    page.locator('[data-range-retry="gpuUsage"]').click()
    expect(page.locator('#hist-chart svg')).to_be_visible()
    expect(page.locator('#gpu-usage-count')).to_have_text('0 条')


def test_paused_fleet_expires_without_fetching_or_claiming_all_cards_busy(page, live_server):
    page.goto(live_server.url)
    expect(page.locator('.fleet-pool-copy')).to_be_visible()
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !isFetching && !eventsRequest')
    page.clock.install()
    requests = []
    page.on('request', lambda r: requests.append(r.url) if '/api/' in r.url else None)
    page.clock.fast_forward(61000)
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    expect(page.locator('#fl-ts-node-a')).to_contain_text('过期')
    for metric in ('#fl-gpu-free', '#fl-gpu-total', '#fl-online-cnt', '#fl-users-cnt', '#fl-hot-val', '#fl-vram-val'):
        expect(page.locator(metric)).to_have_text('未知')
    expect(page.locator('#fl-vram-sub')).to_contain_text('未知 / 未知')
    expect(page.locator('#fl-free-count')).to_contain_text('未知')
    expect(page.locator('#fl-user-rank')).to_contain_text('GPU 占用未知')
    expect(page.locator('#fl-card-node-a .status-dot.stale')).to_be_visible()
    expect(page.locator('#tab-dot-node-a')).to_have_class('status-dot stale')
    expect(page.locator('#fl-free-pool')).not_to_contain_text('所有在线显卡当前都有')
    assert requests == []
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'paused-fleet-stale.png'), full_page=True, animations='disabled')



def test_cached_detail_age_cannot_flip_fleet_freshness(page, live_server):
    console_errors = open_overview_for_state_test(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !isFetching && !eventsRequest')

    fresh_summary_state = page.evaluate('''() => {
      const now = performance.now();
      Object.assign(servers['node-a'], {stale:false, sample_age_seconds:0,
        stale_after_seconds:45, _clientReceivedAt:now});
      cache['node-a'] = {status:'online', stale:false, sample_age_seconds:46,
        stale_after_seconds:45, _clientReceivedAt:now};
      refreshClientFreshness();
      return {summary:servers['node-a'].stale, detail:cache['node-a'].stale};
    }''')
    assert fresh_summary_state == {'summary':False, 'detail':True}
    expect(page.locator('#tab-dot-node-a')).to_have_class('status-dot online')
    expect(page.locator('#fl-card-node-a .status-dot.online')).to_be_visible()
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'fresh-summary-old-detail-cache.png'),
                        full_page=True, animations='disabled')

    stale_summary_state = page.evaluate('''() => {
      const now = performance.now();
      Object.assign(servers['node-a'], {stale:false, sample_age_seconds:46,
        stale_after_seconds:45, _clientReceivedAt:now});
      Object.assign(cache['node-a'], {stale:false, sample_age_seconds:0,
        stale_after_seconds:45, _clientReceivedAt:now});
      refreshClientFreshness();
      return {summary:servers['node-a'].stale, detail:cache['node-a'].stale};
    }''')
    assert stale_summary_state == {'summary':True, 'detail':False}
    expect(page.locator('#tab-dot-node-a')).to_have_class('status-dot stale')
    expect(page.locator('#fl-card-node-a .status-dot.stale')).to_be_visible()
    assert console_errors == []

def test_all_expired_fleet_metrics_render_unknown(page, live_server):
    console_errors = open_overview_for_state_test(page, live_server)
    page.evaluate('''() => {
      for (const node of Object.values(servers)) if (node.status === 'online') node.stale = true;
      current = OVERVIEW_ID;
      renderTabs();
      renderFleetOverview();
    }''')
    for metric in ('#fl-gpu-free', '#fl-gpu-total', '#fl-online-cnt', '#fl-users-cnt', '#fl-hot-val', '#fl-vram-val'):
        expect(page.locator(metric)).to_have_text('未知')
    expect(page.locator('#fl-vram-sub')).to_contain_text('未知 / 未知')
    expect(page.locator('#fl-free-count')).to_contain_text('未知')
    expect(page.locator('#fl-user-rank')).to_contain_text('GPU 占用未知')
    expect(page.locator('#fl-card-node-a .status-dot.stale')).to_be_visible()
    expect(page.locator('#fl-card-node-a')).to_contain_text('数据已过期')
    assert console_errors == []
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'fleet-all-stale.png'), full_page=True, animations='disabled')


def test_partial_expiry_preserves_fresh_zero_metrics(page, live_server):
    console_errors = open_overview_for_state_test(page, live_server)
    page.evaluate('''() => {
      const fresh = servers['node-a'];
      Object.assign(fresh, {stale:false, gpu_total:1, gpu_free:1, users_count:0, cpu_usage:0,
        cpu_usage_valid:true, mem_percent:0, mem_percent_valid:true, mem_used:0, mem_total:1000,
        net_rx_bps:0, net_tx_bps:0});
      fresh.gpus_brief = [{index:0, name:'NVIDIA Test', utilization:0, utilization_valid:true,
        temperature:40, temperature_valid:true, memory_used:0, memory_total:1000, memory_valid:true,
        allocation_state:'free', free:true, proc_users:[], user_memory_mib:{}}];
      servers['node-b'].stale = true;
      current = OVERVIEW_ID;
      renderTabs();
      renderFleetOverview();
    }''')
    for metric, value in (('#fl-gpu-free', '1'), ('#fl-gpu-total', '1'), ('#fl-online-cnt', '1'),
                          ('#fl-users-cnt', '0'), ('#fl-hot-val', '0'), ('#fl-vram-val', '0%')):
        expect(page.locator(metric)).to_have_text(value)
    expect(page.locator('#fl-gpu-summary-sub')).to_contain_text('1 台')
    expect(page.locator('#fl-users-sub')).to_contain_text('过期')
    expect(page.locator('#fl-card-node-b .status-dot.stale')).to_be_visible()
    assert console_errors == []
    output = os.environ.get('TELEMETRY_E2E_SCREENSHOTS')
    if output:
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / 'fleet-partial-stale.png'), full_page=True, animations='disabled')


def test_initial_expired_detail_hides_cached_user_rows(page, live_server):
    console_errors = open_overview_for_state_test(page, live_server)
    page.evaluate('''() => {
      const stale = {...cache['node-a'], stale:true,
        users:[{name:'cached-user', tty:'pts/9', from:'cached', login:'yesterday', idle:'1h', what:'old task'}]};
      cache['node-a'] = stale;
      servers['node-a'].stale = true;
      renderDashboard(stale, {loadResources:false});
    }''')
    expect(page.locator('#detail-count-users')).to_have_text('数据已过期')
    expect(page.locator('#users-wrap')).to_contain_text('在线用户状态未知')
    expect(page.locator('#users-wrap')).not_to_contain_text('cached-user')
    assert console_errors == []

def test_alert_read_failure_retains_both_views_and_recovers(page, live_server):
    monitor = live_server.monitor
    assert monitor.storage.add_event('node-a', 'warning', 'offline', '测试告警')
    page.goto(live_server.url)
    expect(page.locator('#fl-events-wrap')).to_contain_text('测试告警')
    page.locator('#toggleRefreshBtn').click()
    monitor.storage._initialized = False
    try:
        page.locator('#alertBtn').click()
        expect(page.locator('#alertPanel')).to_contain_text('暂不可用')
        # A failed reread must not replace the already-visible last good overview.
        expect(page.locator('.fleet-events')).to_contain_text('测试告警')
        expect(page.locator('.fleet-events')).not_to_contain_text('暂不可用')
        expect(page.locator('#alertList')).to_contain_text('测试告警')
        expect(page.locator('#alertCount')).to_have_text('1')
        expect(page.locator('#fl-events-wrap')).to_contain_text('测试告警')
        expect(page.locator('#alertAckBtn')).to_be_disabled()
    finally:
        monitor.storage._initialized = True
    page.locator('#alertBtn').click()
    page.locator('#alertBtn').click()
    expect(page.locator('#alertPanel')).not_to_contain_text('暂不可用')
    expect(page.locator('#alertAckBtn')).to_be_enabled()
    expect(page.locator('#alertCount')).to_have_text('1')



def test_rebuilt_overview_retains_all_events_during_read_failure(page, live_server):
    storage = live_server.monitor.storage
    assert storage.add_event('node-a', 'info', 'online', 'earlier event')
    assert storage.ack_events() == 1
    assert storage.add_event('node-a', 'warning', 'cpu_usage', 'current event')
    page.goto(live_server.url)
    expect(page.locator('#fl-events-wrap')).to_contain_text('current event')
    page.locator('#toggleRefreshBtn').click()
    page.locator('#tabs [data-sid="node-a"]').click()
    expect(page.locator('#gpu-status-0')).to_be_visible()
    storage._initialized = False
    try:
        with page.expect_response(lambda r: '/api/events?' in r.url) as response:
            page.locator('#tabs .server-tab').first.click()
        assert response.value.status == 503
        page.wait_for_function('() => !eventsRequest && !isFetching')
        content = page.locator('#fl-events-wrap').inner_text()
        assert 'earlier event' in content and 'current event' in content
        assert '正在加载' not in content
        expect(page.locator('#alertList')).not_to_contain_text('earlier event')
        expect(page.locator('#alertList')).to_contain_text('current event')
        expect(page.locator('#alertAckBtn')).to_be_disabled()
    finally:
        storage._initialized = True
    assert storage.add_event('node-b', 'info', 'online', 'after recovery')
    page.locator('#alertBtn').click()
    expect(page.locator('#fl-events-wrap')).to_contain_text('after recovery')
    expect(page.locator('#alertAckBtn')).to_be_enabled()


def test_late_summary_cannot_reenable_copy_for_same_expired_sample(page, live_server):
    page.clock.install()
    live_server.monitor._last_success_mono['node-a'] = time.monotonic() - 41
    open_overview_for_state_test(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.wait_for_function('() => !isFetching')
    copy = page.locator('#fl-free-pool .cuda-copy-btn')
    expect(copy).to_have_count(1)
    # Hold a real response across local expiry, then deliver the very same sample.
    def delayed(route):
        result = route.fetch()
        page.clock.fast_forward(6000)  # Cross 45s without hitting the 8s fetch timeout.
        expect(copy).to_have_count(0)
        route.fulfill(response=result)
    page.route('**/api/servers', delayed, times=1)
    page.evaluate('() => fetchAll()')
    assert page.evaluate('() => consecutiveErrors') == 0
    expect(copy).to_have_count(0)
    expect(page.locator('#tab-badge-node-a')).to_contain_text('过期')
    page.evaluate("() => manualRefresh('node-a')")
    expect(copy).to_have_count(1)


def test_ack_confirms_only_alerts_in_open_panel(page, live_server):
    storage = live_server.monitor.storage
    assert storage.add_event('node-a', 'warning', 'offline', 'earlier')
    open_overview_for_state_test(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    page.locator('#alertBtn').click()
    expect(page.locator('#alertList')).to_contain_text('earlier')
    page.wait_for_function('() => !eventsRequest')
    assert storage.add_event('node-b', 'warning', 'offline', 'new arrival')
    page.locator('#alertAckBtn').click()
    expect(page.locator('#alertList')).to_contain_text('new arrival')
    expect(page.locator('#alertList')).not_to_contain_text('earlier')
    expect(page.locator('#alertCount')).to_have_text('1')
    assert storage.get_events(unread_only=True)[0][0]['message'] == 'new arrival'


def test_pause_pending_history_and_gpu_displays_retry_not_spinner(page, live_server):
    open_node(page, live_server)
    open_history(page)
    page.wait_for_function('() => !historyRequest && !gpuUsageRequest')
    # The page's AbortController settles both pending routes when paused.
    page.route('**/api/history/**', lambda route: None)
    page.route('**/api/gpu-usage/**', lambda route: None)
    page.locator('[data-hist-hours="6"]').click()
    page.locator('[data-gpu-usage-hours="6"]').click()
    expect(page.locator('.range-loading')).to_have_count(2)
    page.locator('#toggleRefreshBtn').click()
    expect(page.locator('.range-loading')).to_have_count(0)
    expect(page.locator('[data-range-retry]')).to_have_count(2)
    page.unroute('**/api/history/**')
    page.unroute('**/api/gpu-usage/**')
    page.locator('[data-range-retry="history"]').click()
    page.locator('[data-range-retry="gpuUsage"]').click()
    expect(page.locator('#hist-chart svg')).to_be_visible()
    expect(page.locator('#gpu-usage-table')).to_contain_text('没有 GPU 进程记录')
    expect(page.locator('[data-range-retry]')).to_have_count(0)
