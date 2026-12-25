"""前端静态资源、CSP、WSGI 选择与 Node 冒烟的集成测试"""
import os
import pathlib
import shutil
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest
import app as monitor_app


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    with monitor_app.app.test_client() as c:
        yield c


def test_static_assets_served(client):
    css = client.get('/static/monitor.css')
    js = client.get('/static/monitor.js')
    assert css.status_code == 200 and js.status_code == 200
    assert 'text/css' in css.headers['Content-Type']
    assert len(css.data) > 10000 and len(js.data) > 30000


def test_index_uses_external_assets(client):
    html = client.get('/').get_data(as_text=True)
    assert '/static/monitor.css?v=' in html
    assert '/static/monitor.js?v=' in html
    assert '/static/gpu-analysis.css?v=' in html
    assert html.index('/static/gpu-analysis.js?v=') < html.index('/static/monitor.js?v=')
    assert html.index('/static/usage-summary.js?v=') < html.index('/static/monitor.js?v=')
    assert html.index('/static/gpu-advisor.js?v=') < html.index('/static/monitor.js?v=')
    assert '<style>' not in html
    assert '<script>' not in html
    assert 'defer' in html
    assert 'data-history' not in html
    assert 'offline-retry' in html
    assert 'id="refreshBtn"' not in html


def test_csp_disallows_inline_scripts(client):
    csp = client.get('/').headers['Content-Security-Policy']
    assert "script-src 'self'" in csp
    assert "script-src 'self' 'unsafe-inline'" not in csp


def test_static_assets_are_cacheable(client):
    cc = client.get('/static/monitor.js').headers.get('Cache-Control', '')
    assert 'max-age' in cc
    assert 'no-store' not in cc


def test_history_ui_consumes_history_api():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    html = pathlib.Path(os.path.join(BASE_DIR, 'templates', 'index.html')).read_text(encoding='utf-8')
    assert '/api/history/' in js
    assert "'?hours=' + hours" in js
    assert 'historySectionHTML(d)' in js
    assert 'renderHistoryChart' in js
    assert 'renderHistoryTable' not in js
    assert '采样明细与区间统计' not in js
    assert 'data-hist-hours' in js
    assert 'historyBtn' not in html
    assert 'data-history' not in html


def test_events_ui_shows_unread_first_and_all_in_overview():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    assert "'/api/events?limit=2000'" in js
    assert 'unreadList.length ? unreadList : all.slice(0, 5)' in js
    assert 'function showEventsUnavailable()' in js
    assert '告警数据暂不可用' in js
    assert 'return false;\n  } finally' in js
    assert 'const rows = events.map(e =>' in js
    assert '警告</h2>' in js


def test_gpu_trend_has_axes_and_series_toggle():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    css = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.css')).read_text(encoding='utf-8')
    assert 'gpuTrendChartSVG' in js
    assert '横轴：采样时间' in js
    assert '利用率 (%)' in js
    assert 'hiddenHistorySeries' in js
    assert 'data-hist-series' in js
    assert '.hist-legend-item.is-hidden' in css


def test_history_chart_has_both_axes():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    assert 'yTicks = [0, 25, 50, 75, 100]' in js
    assert '纵坐标 · 利用率 (%)' in js
    assert '横坐标 · 采集时间' in js
    assert 'historySectionHTML(d);' in js


def test_server_backend_selection(monkeypatch):
    monkeypatch.setitem(monitor_app.CONFIG, 'server', 'dev')
    assert monitor_app.resolve_server_backend() == 'dev'
    monkeypatch.setitem(monitor_app.CONFIG, 'server', 'auto')
    assert monitor_app.resolve_server_backend() == 'waitress'


def test_validate_config_rejects_unknown_server():
    cfg = dict(monitor_app.load_config())
    cfg['server'] = 'nginx'
    with pytest.raises(ValueError, match='server'):
        monitor_app.validate_config(cfg)


def test_node_syntax_check():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js 不可用')
    js = os.path.join(BASE_DIR, 'static', 'monitor.js')
    result = subprocess.run([node, '--check', js], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_node_dom_smoke():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js 不可用')
    script = os.path.join(BASE_DIR, 'tests', 'js_smoke.js')
    result = subprocess.run([node, script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'JS async regression OK' in result.stdout
    assert 'JS smoke OK' in result.stdout


def test_node_reliability_regressions():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js 不可用')
    script = os.path.join(BASE_DIR, 'tests', 'js_reliability.js')
    result = subprocess.run([node, script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'JS reliability OK' in result.stdout


def test_visual_polish_is_applied():
    css = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.css')).read_text(encoding='utf-8')
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    html = pathlib.Path(os.path.join(BASE_DIR, 'templates', 'index.html')).read_text(encoding='utf-8')
    for token in ('--r-pill', '--fw-semibold', '--on-dark-bg', '--series-cpu',
                  '--grid-line', '--shadow-lg'):
        assert token in css
    assert 'border-radius:9px' not in css
    assert 'font-weight:700' not in css
    assert ':focus-visible' in css
    assert 'prefers-reduced-motion' in css
    assert 'html[data-theme="dark"]' not in css
    assert 'html[data-density="compact"]' not in css
    assert 'hist-tooltip' in css and 'value-flash' in css
    assert 'data-theme-toggle' not in html and 'data-density-toggle' not in html
    assert 'applyAppearance' not in js
    assert 'theme-btn' not in css and 'density-btn' not in css
    assert 'prefers-color-scheme' not in js
    assert 'var(--series-cpu)' in js
    assert 'bindHistoryHover' in js
    assert 'emptyStateHTML' in js
    assert 'setText(`gpu-gauge-pct-${idx}`, `${util}%`, true)' in js


def test_axis_timestamps_include_seconds():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    assert "second: '2-digit'" in js
    assert "String(d.getSeconds()).padStart(2, '0')" in js
    assert "String(v).slice(0, 8)" in js
    assert '`${hh}:${mm}:${ss}`' in js


def test_gpu_sample_count_is_live_updated():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    assert 'id="gpu-spark-count-${g.index}"' in js
    assert 'setText(`gpu-spark-count-${idx}`' in js
    assert 'Math.max(1, gpuHist.length)' in js


def test_fleet_overview_insights():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    css = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.css')).read_text(encoding='utf-8')
    for key in ('function fleetAggregates(', 'function freeGpuPoolHTML(',
                'function userOccupancyHTML(', 'function renderOverviewEvents(',
                'fl-free-pool', 'fl-user-rank', 'fl-events-wrap',
                'fl-vram-val', 'fl-band-val', 'fl-hot-val'):
        assert key in js
    assert 'function bandFlowHTML(' in js
    assert 'bandFlowHTML(s.net_rx_bps, s.net_tx_bps, true)' in js
    assert 'setHTMLIfChanged(\'fl-band-val\', bandFlowHTML(agg.rx, agg.tx))' in js
    assert 'function fmtMiB(' in js
    assert 'fmtMiB(agg.gpuMemUsed)' in js
    assert "Number.isFinite(u.mem) ? fmtMiB(u.mem) : '未知'" in js
    assert 'CUDA_VISIBLE_DEVICES=' in js
    for token in ('.metrics-grid-sub', '.fleet-insight-grid',
                  '.fleet-user-bar', '.fleet-event-row',
                  '.band-flow', '.band-item', '.band-divider'):
        assert token in css


def test_gpu_usage_history_section():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    css = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.css')).read_text(encoding='utf-8')
    for key in ('function gpuUsageSectionHTML(', 'function renderGpuUsage(',
                'function loadGpuUsage(', 'function gpuUsageTableHTML(',
                'data-gpu-usage-hours', 'data-gpu-usage-sort', '/api/gpu-usage/',
                'gpuUsageSort', "'duration'",
                'gpu-usage-title', 'gpu-usage-table', 'gpu-usage-summary'):
        assert key in js
    assert 'gpuUsageSectionHTML(d)' in js
    assert 'loadGpuUsage();' in js
    for token in ('.gpu-usage-summary', '.gpu-usage-cmd', '.gpu-usage-cwd',
                  '.gpu-usage-toolbar', '.fleet-events'):
        assert token in css
    # 排序工具条应独立于标题栏，避免与范围按钮挤在一行
    assert 'class="gpu-usage-toolbar"' in js
    sort_idx = js.index('class="gpu-usage-toolbar"')
    head_end = js.index('</div>', js.index('data-gpu-usage-hours="360"'))
    assert sort_idx > head_end
    # 告警卡片必须有高度上限与滚动，避免事件增多时无限撑高页面
    import re
    fleet_css = re.search(r'\.fleet-events\{([^}]*)\}', css).group(1)
    assert 'max-height' in fleet_css and 'overflow-y' in fleet_css


def test_modules_are_separated():
    import monitor_security
    import monitor_ssh
    import monitor_parser
    import monitor_storage
    assert monitor_app.hash_password is monitor_security.hash_password
    assert monitor_app.SlidingWindowLimiter is monitor_security.SlidingWindowLimiter
    assert monitor_app.TofuHostKeyPolicy is monitor_ssh.TofuHostKeyPolicy
    assert monitor_app.build_collect_cmd is monitor_ssh.build_collect_cmd
    assert monitor_app.parse_server_data is monitor_parser.parse_server_data
