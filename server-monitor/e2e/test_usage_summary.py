"""GPU statistics with real Flask endpoints, synthetic samples and no live nodes."""
import json
import time

from playwright.sync_api import expect


def seed_usage(storage):
    now = int(time.time() * 1000) - 5000
    storage._execute(
        'INSERT INTO gpu_procs (server_id,ts_ms,gpu_index,pid,user,gpu_mem,run_id) '
        'VALUES (?, ?, 0, ?, ?, ?, 1)',
        [(node, ts, pid, owner, memory)
         for node, pid, owner, memory in [('node-a', 1, 'alice', 0), ('node-a', 2, 'bob', None),
                                          ('node-b', 3, 'alice', 256)]
         for ts in (now - 3_600_000, now)])
    storage._execute(
        'INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
        [('node-a', now, json.dumps([{'index': 0, 'util': 0}, {'index': 1, 'util': None}])),
         ('node-b', now, json.dumps([{'index': 0, 'util': 40}]))])


def test_stats_lazy_load_local_user_filter_and_scope(page, live_server):
    seed_usage(live_server.monitor.storage)
    queries = []
    page.on('request', lambda req: queries.append(req.url) if '/api/usage-summary?' in req.url else None)
    page.goto(live_server.url)
    toggle = page.locator('#usage-summary-slot summary')
    expect(toggle).to_be_visible()
    page.evaluate('fetchAll()')
    assert not queries
    toggle.click()
    users, cards = page.locator('#usage-summary-users'), page.locator('#usage-summary-gpus')
    owner = page.locator('#usage-summary-user')
    expect(users.locator('tbody tr')).to_have_count(2)
    expect(users).to_contain_text('2.000 h')
    expect(cards).to_contain_text('无确认记录')
    expect(cards).not_to_contain_text('1970')
    expect(cards).to_contain_text('0%')
    expect(cards).to_contain_text('未知')
    full = cards.inner_text()
    owner.select_option('bob')
    expect(users.locator('tbody tr')).to_have_count(1)
    expect(users).to_contain_text('未知')
    expect(owner.locator('option')).to_have_count(3)
    owner.select_option('alice')
    expect(users).not_to_contain_text('bob')
    assert cards.inner_text() == full
    page.evaluate('fetchAll()')
    expect(owner).to_have_value('alice')
    assert len(queries) == 1
    page.locator('#usage-summary-server').select_option('node-a')
    expect(users).to_contain_text('bob')
    expect(users).to_contain_text('0 MiB')
    expect(cards).not_to_contain_text('node-b')
    expect(owner).to_have_value('')
    assert 'server_id=node-a' in queries[-1]
    owner.select_option('bob')
    page.locator('[data-usage-summary-hours="360"]').click()
    expect(users.locator('tbody tr')).to_have_count(2)
    expect(owner).to_have_value('')
    assert 'hours=360' in queries[-1]
    toggle.click()
    page.evaluate('window.usageSummary.load(true)')
    assert len(queries) == 3


def test_stats_retry_backoff_and_pause(page, live_server):
    attempts = []

    def fail_once(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            route.fulfill(status=503, json={'error': 'unavailable'})
        else:
            route.continue_()

    page.route('**/api/usage-summary?*', fail_once)
    page.goto(live_server.url)
    page.locator('#usage-summary-slot summary').click()
    status = page.locator('#usage-summary-status')
    expect(status).to_contain_text('503')
    page.evaluate('fetchAll()')
    expect(status).to_contain_text('503')
    assert len(attempts) == 1
    status.get_by_role('button', name='重试').click()
    expect(page.locator('#usage-summary-users')).to_contain_text('暂无已确认进程')
    expect(page.locator('#usage-summary-gpus')).to_contain_text('暂无 GPU 记录')
    page.route('**/api/usage-summary?hours=168*', lambda route: None)
    page.locator('[data-usage-summary-hours="168"]').click()
    expect(status).to_contain_text('正在加载')
    page.locator('#toggleRefreshBtn').click()
    expect(status).to_contain_text('已暂停加载')
    page.unroute('**/api/usage-summary?hours=168*')
    status.get_by_role('button', name='重试').click()
    expect(page.locator('#usage-summary-results')).to_be_visible()
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')


def test_stats_available_in_single_server_mobile_view(page, live_server):
    live_server.monitor.SERVERS.pop('node-b')
    seed_usage(live_server.monitor.storage)
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(live_server.url)
    page.locator('#usage-summary-slot summary').click()
    expect(page.locator('#usage-summary-server')).to_be_hidden()
    expect(page.locator('#usage-summary-users')).to_contain_text('alice')
    expect(page.locator('#usage-summary-gpus')).not_to_contain_text('node-b')
    assert page.locator('#usage-summary-slot, .usage-summary-grid .hist-table-scroll').evaluate_all(
        'boxes => boxes.every(el => el.scrollWidth <= el.clientWidth)')
