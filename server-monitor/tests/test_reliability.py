"""server-monitor 采集调度、并发、分隔符与配置校验的回归测试"""
import json
import os
import pathlib
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest
import app as monitor_app


class FakeFuture:
    def __init__(self):
        self._done = False
        self._exc = None

    def done(self):
        return self._done

    def cancelled(self):
        return False

    def result(self):
        if self._exc:
            raise self._exc
        return None

    def finish(self, exc=None):
        self._exc = exc
        self._done = True


class FakePool:
    def __init__(self):
        self.submitted = []
        self.futures = {}

    def submit(self, fn, sid):
        self.submitted.append(sid)
        fut = FakeFuture()
        self.futures[sid] = fut
        return fut


@pytest.fixture
def scheduler(monkeypatch):
    """隔离调度器全局状态，用假线程池避免真实 SSH 采集。"""
    monkeypatch.setattr(monitor_app, 'SERVERS', {
        'fast': {'host': '10.0.0.1', 'name': 'F'},
        'slow': {'host': '10.0.0.2', 'name': 'S'},
    })
    monkeypatch.setattr(monitor_app, 'server_cache', {})
    monkeypatch.setattr(monitor_app, 'last_probe_mono', {})
    monkeypatch.setattr(monitor_app, '_inflight', {})
    monkeypatch.setattr(monitor_app, '_inflight_started', {})
    monkeypatch.setattr(monitor_app, '_last_submit', {})
    monkeypatch.setattr(monitor_app, '_stalled_reported', set())
    pool = FakePool()
    monkeypatch.setattr(monitor_app, '_get_collector_pool', lambda: pool)
    monkeypatch.setattr(monitor_app, 'collect_server_data', lambda sid: None)
    return pool


def test_collector_tick_does_not_resubmit_inflight(scheduler):
    assert set(monitor_app.collector_tick(now=100.0)) == {'fast', 'slow'}
    assert monitor_app.collector_tick(now=100.3) == []
    assert scheduler.submitted == ['fast', 'slow']


def test_slow_node_does_not_block_fast_node(scheduler):
    monitor_app.collector_tick(now=100.0)
    scheduler.futures['fast'].finish()
    due = monitor_app.collector_tick(now=101.2)
    assert due == ['fast']
    assert scheduler.submitted == ['fast', 'slow', 'fast']


def test_failed_future_marks_node_offline(scheduler):
    monitor_app.collector_tick(now=100.0)
    scheduler.futures['fast'].finish(RuntimeError('boom'))
    monitor_app.collector_tick(now=101.2)
    assert monitor_app.server_cache['fast']['status'] == 'offline'


def test_stalled_task_forces_disconnect(scheduler, monkeypatch):
    closed = []
    monkeypatch.setattr(monitor_app, '_close_ssh_client', lambda sid: closed.append(sid))
    monkeypatch.setattr(monitor_app, 'STALL_TIMEOUT', 10)
    monitor_app.collector_tick(now=100.0)
    monitor_app._inflight_started.update({'fast': 100.0, 'slow': 100.0})
    monitor_app.collector_tick(now=111.0)
    assert set(closed) == {'fast', 'slow'}
    assert scheduler.submitted == ['fast', 'slow']


def test_parse_sections_nonce_ignores_forged_markers():
    output = (
        '##S:abc123:hostname##\nreal-host\n'
        '##S:forged##\nforged-body\n'
        '##S:abc123:end##\n'
    )
    sec = monitor_app.parse_sections(output, nonce='abc123')
    assert 'hostname' in sec and 'end' in sec
    assert 'forged' not in sec
    assert sec['hostname'] == ['real-host', '##S:forged##', 'forged-body']


def test_parse_sections_legacy_format_still_works():
    sec = monitor_app.parse_sections('##S:hostname##\nhost-a\n##S:end##\n')
    assert sec['hostname'] == ['host-a']


def test_build_collect_cmd_uses_unique_nonce():
    cmd1, n1 = monitor_app.build_collect_cmd()
    cmd2, n2 = monitor_app.build_collect_cmd()
    assert n1 and n2 and n1 != n2
    assert '##S:' + n1 + ':end##' in cmd1
    assert '##S:' + n1 + ':hostname##' in cmd1
    assert '##S:hostname##' not in cmd1


def test_parse_server_data_with_nonce():
    nonce = 'deadbeef'
    out = (
        '##S:deadbeef:hostname##\ngpu-node-01\n'
        '##S:deadbeef:cpu_stat##\ncpu  1000 0 500 8000 0 0 0 0 0 0\n'
        '##S:deadbeef:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n'
        '##S:deadbeef:end##\n'
    )
    data, _, _ = monitor_app.parse_server_data(
        out, 'n1', server_meta={'name': 'N', 'host': '1.2.3.4'},
        now_mono=100.0, nonce=nonce,
    )
    assert data['hostname'] == 'gpu-node-01'
    assert data['memory']['percent'] == 50.0


@pytest.fixture
def valid_server_config():
    """配置校验使用固定节点，避免依赖开发者本地的未跟踪配置。"""
    cfg = json.loads(json.dumps(monitor_app.DEFAULT_CONFIG))
    cfg['servers'] = {'182': {'name': 'test server', 'host': '127.0.0.1'}}
    return cfg


def test_validate_config_accepts_current_config(valid_server_config):
    cfg = valid_server_config
    clean = monitor_app.validate_config(cfg)
    assert set(clean['servers']) == set(cfg['servers'])
    assert clean['servers']['182']['port'] == 22
    assert clean['listen_port'] == 5000


@pytest.mark.parametrize('mutate, keyword', [
    (lambda c: c['servers']['182'].update(host=''), 'host'),
    (lambda c: c.update(listen_port=99999), 'listen_port'),
    (lambda c: c.update(poll_interval=0), 'poll_interval'),
    (lambda c: c.update(ssh_host_key_policy='whatever'), 'ssh_host_key_policy'),
    (lambda c: c['ssh'].update(timeout=0), 'ssh.timeout'),
    (lambda c: c.update(servers='not-a-dict'), 'servers'),
])
def test_validate_config_rejects_invalid(mutate, keyword, valid_server_config):
    cfg = valid_server_config
    mutate(cfg)
    with pytest.raises(ValueError, match=keyword):
        monitor_app.validate_config(cfg)


def test_validate_config_rejects_open_listener_without_auth(monkeypatch):
    cfg = json.loads(json.dumps(monitor_app.load_config()))
    cfg['listen_host'] = '0.0.0.0'
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    with pytest.raises(ValueError, match='auth.enabled'):
        monitor_app.validate_config(cfg)


def test_ssh_connect_locks_are_per_server():
    a1 = monitor_app._get_ssh_connect_lock('lock-a')
    a2 = monitor_app._get_ssh_connect_lock('lock-a')
    b = monitor_app._get_ssh_connect_lock('lock-b')
    assert a1 is a2
    assert a1 is not b


def test_configure_logging_is_idempotent(monkeypatch):
    monkeypatch.delenv('SERVER_MONITOR_LOG_FILE', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_LOG_LEVEL', raising=False)
    monitor_app.configure_logging({})
    count = len(monitor_app.logger.handlers)
    monitor_app.configure_logging({})
    assert len(monitor_app.logger.handlers) == count
    assert monitor_app.logger.level > 0


def test_frontend_request_has_timeout():
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    assert 'AbortController' in js
    assert 'REQUEST_TIMEOUT_MS' in js
    assert 'clearTimeout(timer)' in js
