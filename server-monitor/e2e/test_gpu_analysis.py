"""Browser interactions for independent analysis navigation and linked charts."""
from datetime import datetime, timedelta
import json

import pytest
from playwright.sync_api import expect


def seed(live_server, monkeypatch):
    db = live_server.monitor.storage
    monkeypatch.setattr(db, '_SAMPLE_INTERVAL', 900)
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    rows, runs = [], []
    for day in range(1, 7):
        base = midnight - timedelta(days=day)
        for slot in range(96):
            value = (slot // 4 * 5 + day * 7) % 100
            cards = [{'index': 0, 'util': value, 'allocation_state': 'free' if value < 10 else 'busy'},
                     {'index': 1, 'util': 0}]
            rows.append(('node-a', int((base + timedelta(minutes=slot * 15)).timestamp() * 1000), json.dumps(cards)))
        for gpu, owner, start, stop in [(0, 'alice', 2, 6 + day), (0, 'bob', 5, 7), (1, 'alice', 9, 17)]:
            for hour in [start, stop]:
                runs.append(('node-a', int((base + timedelta(hours=hour)).timestamp() * 1000),
                             gpu, 10 if owner == 'alice' else 20, owner, day))
    db._execute('INSERT INTO samples(server_id,ts_ms,gpu_json) VALUES(?,?,?)', rows)
    db._execute('INSERT INTO gpu_procs(server_id,ts_ms,gpu_index,pid,user,run_id) VALUES(?,?,?,?,?,?)', runs)


@pytest.fixture
def analysis_queries(page, live_server, monkeypatch):
    seed(live_server, monkeypatch)
    queries = []
    page.on('request', lambda req: queries.append(req.url) if '/api/gpu-analysis/' in req.url else None)
    page.goto(live_server.url)
    tab = page.locator('[data-gpu-analysis]')
    expect(tab).to_be_visible()
    assert not queries
    tab.click()
    expect(page.locator('#an-results')).to_be_visible()
    expect(page.locator('.an-bars button')).to_have_count(7)
    return queries


def test_heatmap_keyboard_and_linked_chart_filters(page, analysis_queries):
    page.locator('#an-heat [data-an-info]').first.hover()
    expect(page.locator('#an-inspect')).to_contain_text('8 个有效样本')
    page.locator('[data-an-hour="0"]').focus()
    page.keyboard.press('ArrowDown')
    page.keyboard.press('ArrowRight')
    expect(page.locator('[data-an-hour="25"]')).to_be_focused()
    expect(page.locator('#an-inspect')).to_contain_text('01:00–02:00')
    page.keyboard.press('Enter')
    expect(page.locator('#an-date')).to_have_value(page.locator('[data-an-hour="25"]').get_attribute('data-an-date'))
    page.locator('.an-bars button').nth(5).click()
    expect(page.locator('.an-lane')).to_have_count(3)
    page.locator('#an-user').select_option('bob')
    expect(page.locator('.an-lane')).to_have_count(1)
    expect(page.locator('#an-days')).to_contain_text('2.000')
    page.locator('.an-lane button').first.focus()
    expect(page.locator('#an-track-detail')).to_contain_text('05:00:00–07:00:00')
    page.locator('#an-gpu').select_option('1')
    expect(page.locator('#an-user')).to_have_value('')
    expect(page.locator('#an-facts')).to_contain_text('0%')
    page.locator('[data-an-mode="free"]').click()
    expect(page.locator('#an-facts')).to_contain_text('未知')
    expect(page.locator('#an-heat .an-missing').first).to_be_visible()
    page.evaluate('fetchAll()')
    assert len(analysis_queries) == 1


def test_analysis_range_and_node_navigation_load_on_demand(page, analysis_queries):
    page.locator('[data-an-days="15"]').click()
    expect(page.locator('.an-bars button')).to_have_count(15)
    page.locator('#an-server').select_option('node-b')
    expect(page.locator('#an-status')).to_contain_text('暂无 GPU 采样')
    expect(page.locator('#an-results')).to_be_hidden()
    page.locator('#tabs [data-sid="node-a"]').click()
    expect(page.locator('#gpu-status-0')).to_be_visible()
    page.locator('[data-gpu-analysis]').click()
    expect(page.locator('#an-server')).to_have_value('node-a')
    expect(page.locator('#an-results')).to_be_visible()
    assert len(analysis_queries) == 3


def test_analysis_single_server_mobile_pause_and_retry(page, live_server, monkeypatch):
    live_server.monitor.SERVERS.pop('node-b')
    seed(live_server, monkeypatch)
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(live_server.url)
    page.route('**/api/gpu-analysis/**', lambda route: route.fulfill(status=503, json={}))
    page.locator('[data-gpu-analysis]').click()
    expect(page.locator('#an-status')).to_contain_text('503')
    page.unroute('**/api/gpu-analysis/**')
    page.locator('[data-an-retry]').click()
    expect(page.locator('#an-results')).to_be_visible()
    page.locator('.an-bars button').nth(5).click()
    expect(page.locator('.an-lane')).to_have_count(3)
    assert page.locator('.analysis, .an-scroll').evaluate_all(
        'boxes => boxes.every(el => el.scrollWidth <= el.clientWidth)')
    page.route('**/api/gpu-analysis/**', lambda route: None)
    page.locator('[data-an-days="15"]').click()
    expect(page.locator('#an-status')).to_contain_text('正在读取')
    page.locator('#toggleRefreshBtn').click()
    expect(page.locator('#an-status')).to_contain_text('已暂停')
    page.unroute('**/api/gpu-analysis/**')
    page.locator('#an-reload').click()
    expect(page.locator('.an-bars button')).to_have_count(15)
    expect(page.locator('#refreshStatusLabel')).to_have_text('已暂停')
    page.locator('#tabs [data-sid="node-a"]').click()
    expect(page.locator('#gpu-status-0')).to_be_visible()


def test_late_analysis_response_cannot_replace_current_node(page, live_server, monkeypatch):
    seed(live_server, monkeypatch)
    # Consume the first response but deliberately hold it past cancellation.
    page.add_init_script('''
        const originalFetch = window.fetch.bind(window);
        window.fetch = async (url, opts) => {
          if (!String(url).includes('/api/gpu-analysis/node-a?') || window.releaseAnalysis)
            return originalFetch(url, opts);
          const body = await (await originalFetch(url, opts)).json();
          window.analysisSignal = opts.signal;
          await new Promise(resolve => { window.releaseAnalysis = resolve; });
          return new Response(JSON.stringify(body));
        };
    ''')
    page.goto(live_server.url)
    page.locator('[data-gpu-analysis]').click()
    page.wait_for_function('() => !!window.releaseAnalysis')
    page.locator('#an-server').select_option('node-b')
    expect(page.locator('#an-status')).to_contain_text('暂无 GPU 采样')
    assert page.evaluate('window.analysisSignal.aborted')
    page.evaluate('window.releaseAnalysis()')
    page.evaluate('fetchAll()')
    expect(page.locator('#an-results')).to_be_hidden()
    expect(page.locator('#an-server')).to_have_value('node-b')
    with page.expect_request('**/api/gpu-analysis/node-a?days=7'):
        page.locator('#an-server').select_option('node-a')
    expect(page.locator('#an-results')).to_be_visible()


@pytest.fixture
def efficiency_view(page, live_server, monkeypatch):
    db = live_server.monitor.storage
    monkeypatch.setattr(db, '_SAMPLE_INTERVAL', 60)
    base = (datetime.now() - timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
    start = int(base.timestamp() * 1000)
    rows = []
    for minute in range(6 * 60):
        gpus = [{'index': 0, 'util': 2 if minute % 60 <= 36 else 90, 'mem_pct': 86,
                 'mem_used_mib': 21000}, {'index': 1, 'util': 35, 'mem_pct': 55}]
        rows.append(('node-a', start + minute * 60_000, json.dumps(gpus)))
    db._execute('INSERT INTO samples(server_id,ts_ms,gpu_json) VALUES(?,?,?)', rows)
    db._execute('INSERT INTO gpu_procs(server_id,ts_ms,gpu_index,pid,user,run_id,gpu_mem) '
                'VALUES(?,?,?,?,?,?,?)',
                [('node-a', start + ts * 3600000, gpu, pid, name, 1, mem)
                 for gpu, pid, name, mem, hours in [(0, 101, 'alice', 8192, 25),
                                                    (0, 202, 'bob', None, 6),
                                                    (1, 303, 'alice', 256, 1)] for ts in (0, hours)])
    requests = []
    page.on('request', lambda req: requests.append(req.url) if '/api/gpu-analysis/' in req.url else None)
    page.goto(live_server.url)
    page.locator('[data-gpu-analysis]').click()
    expect(page.locator('#an-results')).to_be_visible()
    return base.date().isoformat(), requests


def test_efficiency_rules_paging_and_related_processes(page, efficiency_view):
    _, requests = efficiency_view
    findings = page.locator('#an-findings')
    expect(page.locator('#an-criteria')).to_contain_text('6 个时段')
    expect(page.locator('#an-low-summary')).to_contain_text('去重后 6 个时段')
    expect(page.locator('.an-finding')).to_have_count(5)
    expect(findings).to_contain_text('alice · PID 101')
    expect(findings).to_contain_text('bob · PID 202')
    expect(findings).to_contain_text('86%')
    page.locator('#an-next').click()
    expect(page.locator('.an-finding')).to_have_count(1)
    page.locator('[data-an-rule="low_compute"]').click()
    expect(page.locator('.an-finding')).to_have_count(5)
    expect(findings).to_contain_text('21000 MiB')
    expect(page.locator('#an-criteria')).to_contain_text('1 张卡连续采样不足')
    page.locator('[data-an-rule="high_memory"]').click()
    assert len(requests) == 1


def test_low_load_jump_selects_all_users_and_clears_highlight(page, efficiency_view):
    date, requests = efficiency_view
    page.locator('[data-an-rule="low_compute"]').click()
    page.locator('#an-user').select_option('alice')
    page.locator('[data-an-jump]').first.click()
    expect(page.locator('#an-user')).to_have_value('')
    expect(page.locator('#an-gpu')).to_have_value('0')
    expect(page.locator('#an-date')).to_have_value(date)
    expect(page.locator('.an-lane')).to_have_count(2)
    expect(page.locator('.an-target-lane .an-band')).to_be_visible()
    expect(page.locator('#an-focus-label')).to_contain_text('14:00:00 – 14:36:00')
    page.locator('#an-clear-focus').click()
    expect(page.locator('.an-band')).to_have_count(0)
    assert len(requests) == 1


def test_long_run_selects_user_and_clips_to_start_day(page, efficiency_view):
    page.locator('[data-an-rule="long_runs"]').click()
    expect(page.locator('.an-finding')).to_have_count(1)
    expect(page.locator('#an-findings')).to_contain_text('25 小时')
    expect(page.locator('#an-findings')).not_to_contain_text('bob')
    page.locator('[data-an-jump]').click()
    expect(page.locator('#an-user')).to_have_value('alice')
    expect(page.locator('#an-profile')).to_contain_text('8192 MiB')
    expect(page.locator('#an-focus-label')).to_contain_text('显示起始日')
    expect(page.locator('.an-lane')).to_have_count(1)
    page.locator('#an-gpu').select_option('1')
    expect(page.locator('.an-band')).to_have_count(0)


def test_efficiency_legacy_data_and_mobile_profile(page, efficiency_view):
    _, requests = efficiency_view
    page.locator('#an-gpu').select_option('1')
    page.locator('[data-an-rule="low_compute"]').click()
    expect(page.locator('#an-findings')).to_contain_text('旧记录')
    expect(page.locator('#an-low-summary')).to_contain_text('部分规则采样不足')
    page.locator('[data-an-rule="high_memory"]').click()
    expect(page.locator('#an-findings')).to_contain_text('未发现')
    page.locator('#an-gpu').select_option('')
    page.locator('#an-user').select_option('alice')
    expect(page.locator('#an-profile')).to_contain_text('26.000 h')
    expect(page.locator('#an-profile')).to_contain_text('2 张')
    page.set_viewport_size({'width': 390, 'height': 844})
    assert page.locator('#an-efficiency, #an-low-summary, #an-profile').evaluate_all(
        'boxes => boxes.every(el => el.scrollWidth <= el.clientWidth)')
    assert len(requests) == 1


def test_efficiency_custom_percent_and_cross_card_summary(page, live_server, monkeypatch):
    db = live_server.monitor.storage
    monkeypatch.setitem(live_server.monitor.CONFIG, 'gpu_efficiency', {
        'low_load_minutes': 2, 'high_memory_percent': 90, 'high_memory_util_below': 8,
        'low_compute_memory_mode': 'percent', 'low_compute_memory_percent': 12.5,
        'low_compute_util_below': 7, 'long_run_hours': 9})
    start = int((datetime.now() - timedelta(days=1)).timestamp() * 1000)
    cards = [{'index': 0, 'util': 6, 'mem_pct': 91}, {'index': 1, 'util': 6, 'mem_pct': 20}]
    db._execute('INSERT INTO samples(server_id,ts_ms,gpu_json) VALUES(?,?,?)',
                [('node-a', start + slot * 10_000, json.dumps(cards)) for slot in range(13)])
    page.goto(live_server.url)
    page.locator('[data-gpu-analysis]').click()
    criteria, summary = page.locator('#an-criteria'), page.locator('#an-low-summary')
    expect(criteria).to_contain_text('超过 90%，且整卡利用率低于 8%，持续至少 2 分钟')
    expect(criteria).to_contain_text('本规则 1 个时段')
    expect(summary).to_contain_text('去重后 2 个时段')
    expect(summary).to_contain_text('累计 4 分 00 秒')
    page.locator('[data-an-rule="low_compute"]').click()
    expect(criteria).to_contain_text('超过 12.5%，且整卡利用率低于 7%')
    expect(page.locator('#an-findings')).to_contain_text('20%')
    expect(page.locator('#an-findings')).not_to_contain_text('MiB')
    page.locator('#an-gpu').select_option('1')
    expect(summary).to_contain_text('去重后 1 个时段')
    expect(summary).to_contain_text('累计 2 分 00 秒')
    page.locator('[data-an-rule="long_runs"]').click()
    expect(summary).to_be_hidden()
    expect(page.locator('#an-findings')).to_contain_text('没有观测满 9 小时的进程')


def test_efficiency_highlight_survives_missing_process_tracks(page, live_server, monkeypatch):
    db = live_server.monitor.storage
    monkeypatch.setattr(db, '_SAMPLE_INTERVAL', 60)
    base = (datetime.now() - timedelta(days=2)).replace(hour=23, minute=45, second=0, microsecond=0)
    reading = json.dumps([{'index': 0, 'util': 2, 'mem_pct': 95}])
    db._execute('INSERT INTO samples(server_id,ts_ms,gpu_json) VALUES(?,?,?)',
                [('node-a', int(base.timestamp() * 1000) + minute * 60_000, reading) for minute in range(31)])
    page.set_viewport_size({'width': 390, 'height': 844})
    page.goto(live_server.url)
    page.locator('[data-gpu-analysis]').click()
    expect(page.locator('#an-findings')).to_contain_text('无已确认进程')
    page.locator('[data-an-jump]').click()
    expect(page.locator('#an-date')).to_have_value(base.date().isoformat())
    expect(page.locator('#an-focus-label')).to_contain_text('显示起始日')
    expect(page.locator('.an-axis')).to_be_visible()
    expect(page.locator('.an-target-lane .an-band')).to_be_visible()
    expect(page.locator('#an-tracks')).to_contain_text('暂无已确认进程')
    expect(page.locator('.an-lane')).to_have_count(0)
    assert page.locator('.an-band').evaluate(
        'e => e.getBoundingClientRect().right <= e.parentElement.getBoundingClientRect().right + 1')
    page.locator('#an-clear-focus').click()
    expect(page.locator('.an-target-lane')).to_have_count(0)
    expect(page.locator('#an-tracks .an-empty')).to_be_visible()


def test_insufficient_sampling_uses_configured_duration_and_gap(page, live_server, monkeypatch):
    seed(live_server, monkeypatch)
    monkeypatch.setitem(live_server.monitor.CONFIG, 'gpu_efficiency', {
        'max_gap_seconds': 90, 'low_load_minutes': 15, 'low_compute_memory_mode': 'percent'})
    page.goto(live_server.url)
    page.locator('[data-gpu-analysis]').click()
    page.locator('[data-an-rule="low_compute"]').click()
    expect(page.locator('#an-low-summary')).to_contain_text('暂时无法统计')
    expect(page.locator('#an-low-summary')).not_to_contain_text('0 个时段')
    expect(page.locator('#an-findings')).to_contain_text('没有连续 15 分钟的有效采样')
    expect(page.locator('#an-findings')).to_contain_text('超过允许的 90 秒')
    expect(page.locator('#an-findings')).not_to_contain_text('旧记录')
