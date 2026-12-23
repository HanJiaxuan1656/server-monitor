"""Real HTTP/browser fixtures, without production config or SSH connections."""
import atexit
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest
import paramiko
from werkzeug.serving import make_server

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))
_environment = {key: value for key, value in os.environ.items() if key.startswith('SERVER_MONITOR_')}
for _key in _environment:
    os.environ.pop(_key, None)
_bootstrap = tempfile.TemporaryDirectory(prefix='telemetry-browser-bootstrap-')
_root = Path(_bootstrap.name)
(_root / '.env').write_text('', encoding='utf-8')
(_root / 'config.json').write_text(json.dumps({'servers': {}, 'auth': {'enabled': False}}), encoding='utf-8')
os.environ.update({
    'SERVER_MONITOR_CONFIG': str(_root / 'config.json'),
    'SERVER_MONITOR_ENV_FILE': str(_root / '.env'),
    'SERVER_MONITOR_AUTH_FILE': str(_root / 'auth.json'),
    'SERVER_MONITOR_AUTH_ENABLED': 'false',
    'SERVER_MONITOR_SECRET_KEY': 'isolated-browser-test-secret-key',
})
_original_ssh_connect = paramiko.SSHClient.connect
def _forbid_ssh(*args, **kwargs):
    raise AssertionError('Real SSH is forbidden during browser tests')
paramiko.SSHClient.connect = _forbid_ssh
import app as monitor


def _cleanup_environment():
    paramiko.SSHClient.connect = _original_ssh_connect
    for key in list(os.environ):
        if key.startswith('SERVER_MONITOR_'):
            os.environ.pop(key, None)
    os.environ.update(_environment)
    _bootstrap.cleanup()


atexit.register(_cleanup_environment)


def _sample(node, unknown=False):
    gpu = ('0, 00000000:01:00.0, NVIDIA Test GPU, N/A, N/A, N/A, N/A, N/A, N/A, N/A'
           if unknown else '0, 00000000:01:00.0, NVIDIA Test GPU, 40, 20, 50, 250, 0, 24576, 0')
    output = '\n'.join([
        '##S:hostname##', node, '##S:os##', 'Test Linux', '##S:kernel##', '6.0-test',
        '##S:cpu_model##', 'Synthetic CPU', '##S:cpu_cores##', '8',
        '##S:uptime##', '00:00:00 up 1 day, 1 user, load average: 0.1, 0.2, 0.3',
        '##S:cpu_stat_prev##', 'cpu 100 0 0 700 0 0 0 0',
        '##S:cpu_stat##', 'cpu 100 0 0 800 0 0 0 0',
        '##S:meminfo##', 'MemTotal: 1000000 kB', 'MemAvailable: 500000 kB',
        '##S:loadavg##', '0.1 0.2 0.3', '##S:gpu_info##', gpu,
        '##S:gpu_procs##', 'NONE', '##S:end##', '',
    ])
    data, _, _ = monitor.parse_server_data(output, node, server_meta={'name': node, 'host': 'example.invalid'})
    return data


@pytest.fixture
def live_server(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Real SSH is forbidden during browser tests')
    monkeypatch.setattr(monitor.paramiko.SSHClient, 'connect', forbidden)
    config = copy.deepcopy(monitor.DEFAULT_CONFIG)
    config.update(storage_path=str(tmp_path / 'browser.db'), storage_interval=10,
                  servers={key: {'name': key, 'host': 'example.invalid'} for key in ('node-a', 'node-b')})
    monkeypatch.setattr(monitor, 'CONFIG', config)
    monkeypatch.setattr(monitor, 'SERVERS', config['servers'])
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    monkeypatch.setitem(monitor.AUTH_STATE, 'username', 'admin')
    monkeypatch.setitem(monitor.AUTH_STATE, 'password_hash', monitor.hash_password('browser-pass-123'))
    monkeypatch.setitem(monitor.app.config, 'TESTING', True)
    for name in ('server_cache', 'history_cache', 'static_cache', 'prev_samples',
                 '_collection_tasks', '_inflight', '_inflight_started', '_last_submit',
                 '_last_success_mono', '_last_success_ms', 'last_probe_mono',
                 '_gpu_usage_cache', '_history_cache', '_last_observation', '_active_health', '_alert_pending', '_recovery_pending'):
        monkeypatch.setattr(monitor, name, {})
    monkeypatch.setattr(monitor, '_stalled_reported', set())
    monkeypatch.setattr(monitor, '_collector_stop', threading.Event())
    monkeypatch.setattr(monitor, '_collector_thread', None)
    monkeypatch.setattr(monitor, '_collector_pool', None)
    monkeypatch.setattr(monitor, '_collector_started_mono', None)
    monkeypatch.setattr(monitor, '_refresh_limiter', monitor.SlidingWindowLimiter())
    monkeypatch.setattr(monitor.storage, '_last_written', {})
    monkeypatch.setattr(monitor.storage, '_latched', set())
    monkeypatch.setattr(monitor.storage, '_event_seen', {})
    assert monitor.storage.init_storage(config, str(tmp_path))
    for node in config['servers']:
        data = _sample(node, unknown=node == 'node-b')
        monitor.server_cache[node] = data
        monitor.history_cache[node] = [monitor._build_history_point(data)]
        monitor._last_success_mono[node] = time.monotonic()
        monitor._last_success_ms[node] = data['timestamp_ms']
    now = int(time.time() * 1000)
    rows = [('node-a', now - 600000 + i * 1000, 100 if i == 1 else 0, 50, 0, 0, '[]', 0) for i in range(360)]
    monitor.storage._execute(
        'INSERT INTO samples(server_id,ts_ms,cpu,mem,rx_bps,tx_bps,gpu_json,gpu_util_avg) VALUES(?,?,?,?,?,?,?,?)', rows)
    calls = []
    failures = set()
    release = threading.Event()
    release.set()
    def fake_collect(node):
        calls.append(node)
        assert release.wait(15)
        data = ({'status': 'offline', 'server_id': node, 'name': node,
                 'host': 'example.invalid', 'error': 'synthetic failure',
                 'timestamp': '00:00:00', 'timestamp_ms': int(time.time() * 1000)}
                if node in failures else _sample(node, unknown=node == 'node-b'))
        with monitor.cache_lock:
            monitor.server_cache[node] = data
            if data['status'] == 'online':
                monitor._last_success_mono[node] = time.monotonic()
                monitor._last_success_ms[node] = data['timestamp_ms']
        return data
    monkeypatch.setattr(monitor, 'collect_server_data', fake_collect)
    server = make_server('127.0.0.1', 0, monitor.app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield SimpleNamespace(url='http://127.0.0.1:' + str(server.server_port), monitor=monitor,
                          calls=calls, failures=failures, release=release, tmp_path=tmp_path)
    release.set()
    server.shutdown()
    server.server_close()
    worker.join(3)
    pool = monitor._collector_pool
    monitor.shutdown_resources()
    if pool:
        pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture(scope='session')
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as runtime:
        instance = runtime.chromium.launch()
        yield instance
        instance.close()


@pytest.fixture
def page(browser, request, tmp_path):
    context = browser.new_context(viewport={'width': 1440, 'height': 1000})
    context.tracing.start(screenshots=True, snapshots=True, sources=True)
    tab = context.new_page()
    errors = []
    tab.on('pageerror', lambda error: errors.append(str(error)))
    yield tab
    report = getattr(request.node, 'rep_call', None)
    if errors or (report and report.failed):
        artifacts = Path(os.environ.get('TELEMETRY_E2E_ARTIFACTS', str(tmp_path / 'artifacts')))
        artifacts.mkdir(parents=True, exist_ok=True)
        name = request.node.name.replace('[', '-').replace(']', '')
        tab.screenshot(path=str(artifacts / (name + '.png')), full_page=True)
        context.tracing.stop(path=str(artifacts / (name + '.zip')))
    else:
        context.tracing.stop()
    context.close()
    assert errors == [], 'Browser runtime errors: ' + repr(errors)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    setattr(item, 'rep_' + outcome.get_result().when, outcome.get_result())
