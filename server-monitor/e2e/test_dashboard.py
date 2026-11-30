"""Critical browser contracts against actual Jinja/static/Flask endpoints."""
import time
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
        page.locator('#refreshBtn').click()
    assert accepted.value.status == 202
    expect(page.locator('#refreshBtn')).to_be_disabled()
    live_server.release.set()
    expect(page.locator('#refreshBtn')).to_be_enabled()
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
    live_server.monitor._last_success_mono['node-a'] = time.monotonic() - 60
    open_node(page, live_server)
    expect(page.locator('#sample-freshness')).to_contain_text('数据已过期')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    page.locator('#refreshBtn').click()
    expect(page.locator('#sample-freshness')).to_have_text('')
    expect(page.locator('.cuda-copy-btn')).to_be_visible()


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
        page.locator('#refreshBtn').click()
    task_id = accepted.value.json()['refresh']['id']
    assert accepted.value.status == 202
    set_hidden(page, True)
    page.wait_for_timeout(100)
    before = len(requests)
    live_server.release.set()
    page.wait_for_timeout(750)
    assert len(requests) == before
    set_hidden(page, False)
    expect(page.locator('#refreshBtn')).to_be_enabled()
    assert sum(method == 'POST' and url.endswith('/refresh') for method, url in requests) == 1
    assert page.evaluate('cache["node-a"].refresh.completed_id') == task_id
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')


def test_switching_nodes_during_probe_cannot_replace_selected_node(page, live_server):
    open_node(page, live_server)
    page.locator('#toggleRefreshBtn').click()
    live_server.release.clear()
    with page.expect_response(lambda response: response.url.endswith('/node-a/refresh')):
        page.locator('#refreshBtn').click()
    page.evaluate('switchServer("node-b")')
    expect(page.locator('#gpu-status-0')).to_contain_text('未知')
    live_server.release.set()
    page.wait_for_function('() => probing.size === 0')
    assert page.evaluate('current') == 'node-b'
    expect(page.locator('#gpu-status-0')).to_contain_text('未知')
    expect(page.locator('.cuda-copy-btn')).to_have_count(0)
    assert live_server.calls == ['node-a']


def test_cluster_refresh_reports_partial_failure(page, live_server):
    live_server.failures.add('node-b')
    page.goto(live_server.url)
    page.wait_for_function('() => Object.keys(servers).length === 2')
    page.locator('#toggleRefreshBtn').click()
    page.locator('#refreshBtn').click()
    expect(page.locator('#toast')).to_contain_text('1 个节点探测失败')
    expect(page.locator('#refreshBtn')).to_be_enabled()
    assert sorted(live_server.calls) == ['node-a', 'node-b']
