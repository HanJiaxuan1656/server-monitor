"""SQLite 历史持久化、事件告警与第三批接线回归测试"""
import os
import pathlib
import sys
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest
import app as monitor_app
import monitor_parser
import monitor_storage as storage


@pytest.fixture(autouse=True)
def fresh_storage(tmp_path, monkeypatch):
    """每个用例使用独立数据库，避免模块级状态串扰。"""
    monkeypatch.setattr(storage, '_last_written', {})
    monkeypatch.setattr(storage, '_event_seen', {})
    monkeypatch.setattr(storage, '_latched', set())
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(monitor_app, '_active_health', {})
    db = tmp_path / 'monitor.db'
    storage.init_storage({
        'storage_path': str(db),
        'storage_interval': 1,
        'history_retention_days': 7,
    }, str(tmp_path))
    yield db
    storage._initialized = False


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    with monitor_app.app.test_client() as c:
        yield c


def _sample(ts_ms=None):
    return {
        'timestamp_ms': ts_ms or int(time.time() * 1000),
        'cpu': {'usage': 12.5},
        'memory': {'percent': 40.0},
        'network': {'rx_bps': 1024.0, 'tx_bps': 512.0},
        'gpus': [{'index': 0, 'utilization': 55, 'temperature': 60,
                  'memory_used': 8000, 'memory_total': 24576}],
    }


def test_init_storage_creates_schema(fresh_storage):
    assert fresh_storage.exists()
    stats = storage.stats()
    assert stats['enabled'] is True
    assert stats['retention_days'] == 7


def test_record_sample_throttles_and_persists(fresh_storage):
    assert storage.record_sample('n1', _sample(), now_mono=100.0) is True
    assert storage.record_sample('n1', _sample(), now_mono=100.5) is False
    assert storage.record_sample('n1', _sample(), now_mono=102.0) is True
    points = storage.get_history('n1', hours=1)
    assert len(points) == 2
    assert points[0]['ts_ms'] <= points[-1]['ts_ms']
    assert points[0]['cpu'] == 12.5
    assert points[0]['gpus'][0]['index'] == 0


def test_event_dedup_and_ack(fresh_storage):
    assert storage.add_event('n1', 'warning', 'offline', '连接失败') is True
    assert storage.add_event('n1', 'warning', 'offline', '连接失败') is False
    assert storage.add_event('n1', 'info', 'online', '已恢复') is True
    rows, unread = storage.get_events()
    assert unread == 2
    assert storage.ack_events() == 2
    rows, unread = storage.get_events()
    assert unread == 0
    assert all(r['acknowledged'] == 1 for r in rows)
    assert storage.get_events(unread_only=True)[0] == []


def _gpu_sample(command='python train.py --x 1', gpu_mem=8000):
    return {
        'timestamp_ms': int(time.time() * 1000),
        'cpu': {'usage': 12.5},
        'memory': {'percent': 40.0},
        'network': {'rx_bps': 1024.0, 'tx_bps': 512.0},
        'gpus': [{
            'index': 0, 'utilization': 88, 'temperature': 70,
            'memory_used': 8000, 'memory_total': 24576,
            'processes': [{
                'pid': 1234, 'user': 'alice', 'gpu_memory': gpu_mem,
                'type': 'compute', 'cpu_percent': 30.0, 'mem_percent': 5.0,
                'cwd': '/home/alice/exp', 'command': command,
            }],
        }],
    }


def test_gpu_process_history_recorded_and_aggregated(fresh_storage):
    assert storage.record_sample('182', _gpu_sample(), now_mono=100.0) is True
    assert storage.record_sample('182', _gpu_sample(gpu_mem=16000), now_mono=102.0) is True
    items = storage.get_gpu_usage('182', hours=1)
    assert len(items) == 1
    item = items[0]
    assert item['user'] == 'alice'
    assert item['pid'] == 1234
    assert item['command'] == 'python train.py --x 1'
    assert item['cwd'] == '/home/alice/exp'
    assert item['samples'] == 2
    assert item['peak_gpu_mem'] == 16000
    assert item['last_gpu_mem'] == 16000
    assert item['duration_ms'] >= 1000


def test_gpu_usage_api_returns_grouped_items(client, fresh_storage):
    storage.record_sample('182', _gpu_sample(command='python a.py'), now_mono=100.0)
    storage.record_sample('182', _gpu_sample(command='python b.py'), now_mono=102.0)
    r = client.get('/api/gpu-usage/182?hours=2')
    assert r.status_code == 200
    payload = r.get_json()
    assert payload['hours'] == 2
    assert len(payload['items']) == 2
    assert {x['command'] for x in payload['items']} == {'python a.py', 'python b.py'}
    assert client.get('/api/gpu-usage/nope').status_code == 404


def test_persistent_dedup_survives_memory_reset(fresh_storage):
    kwargs = {'dedup_seconds': 86400, 'persistent': True}
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is True
    storage._event_seen.clear()
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is False
    rows, _ = storage.get_events()
    assert len(rows) == 1


def test_health_warning_latches_until_recovery(monkeypatch):
    added = []
    resolved = []

    monkeypatch.setattr(
        monitor_app.storage, 'add_event',
        lambda *args, **kwargs: added.append((args, kwargs)) or True,
    )
    monkeypatch.setattr(
        monitor_app.storage, 'resolve_event',
        lambda sid, kind: resolved.append((sid, kind)) or 1,
    )

    hot = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 88}], 'disks': []}
    normal = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 60}], 'disks': []}

    monitor_app.evaluate_health_events('n1', hot)
    monitor_app.evaluate_health_events('n1', hot)
    assert len(added) == 1
    assert added[0][1]['latch'] is True

    monitor_app.evaluate_health_events('n1', normal)
    assert ('n1', 'gpu_temp_0') in resolved

    monitor_app.evaluate_health_events('n1', hot)
    assert len(added) == 2


def test_health_warnings_are_per_server_and_disk_is_silent(monkeypatch):
    added = []
    monkeypatch.setattr(
        monitor_app.storage, 'add_event',
        lambda *args, **kwargs: added.append((args, kwargs)) or True,
    )
    monkeypatch.setattr(monitor_app.storage, 'resolve_event', lambda sid, kind: 0)

    full = {'name': 'node', 'gpus': [], 'disks': [{'mount': '/', 'percent': 95}]}
    monitor_app.evaluate_health_events('47', full)
    monitor_app.evaluate_health_events('182', full)

    assert [args[0] for args, _ in added] == ['47', '182']
    assert all(kwargs['latch'] is True and kwargs['log'] is False
               for _, kwargs in added)


def test_latched_event_survives_until_resolved(fresh_storage):
    kwargs = {'latch': True}
    assert storage.add_event('n1', 'warning', 'offline', '连接失败', **kwargs) is True
    assert storage.add_event('n1', 'warning', 'offline', '连接失败', **kwargs) is False
    assert storage.resolve_event('n1', 'offline') == 1
    assert storage.add_event('n1', 'warning', 'offline', '连接失败', **kwargs) is True


def test_latched_event_survives_memory_reset(fresh_storage):
    kwargs = {'latch': True}
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is True
    storage._latched.clear()
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is False
    assert storage.resolve_event('n1', 'disk_/') == 1
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is True


def test_health_events_triggered_by_thresholds(fresh_storage, monkeypatch):
    monkeypatch.setitem(monitor_app.CONFIG, 'gpu_temp_threshold', 80)
    monkeypatch.setitem(monitor_app.CONFIG, 'disk_warn_percent', 90)
    monitor_app.evaluate_health_events('n1', {
        'name': 'N1',
        'gpus': [{'index': 0, 'temperature': 88}],
        'disks': [{'mount': '/data', 'percent': 95}],
    })
    rows, unread = storage.get_events()
    assert unread == 2
    assert {r['kind'] for r in rows} == {'gpu_temp_0', 'disk_/data'}


def test_api_events_history_and_health(client, fresh_storage):
    storage.add_event('182', 'warning', 'offline', '连接失败')
    r = client.get('/api/events')
    assert r.status_code == 200
    assert r.get_json()['unread'] == 1

    ack = client.post('/api/events/ack')
    assert ack.status_code == 200
    assert ack.get_json()['acknowledged'] == 1

    storage.record_sample('182', _sample(), now_mono=100.0)
    h = client.get('/api/history/182?hours=1')
    assert h.status_code == 200
    assert len(h.get_json()['points']) == 1

    assert client.get('/api/history/nope').status_code == 404
    assert client.get('/api/health').get_json()['storage']['enabled'] is True


def test_history_api_expands_limit_for_long_range(client, monkeypatch):
    seen = {}

    def fake_get_history(server_id, hours=24, limit=2000):
        seen.update({'server_id': server_id, 'hours': hours, 'limit': limit})
        return []

    monkeypatch.setattr(monitor_app.storage, 'get_history', fake_get_history)

    resp = client.get('/api/history/182?hours=24')
    assert resp.status_code == 200
    assert seen['hours'] == 24
    assert seen['limit'] >= 8600
    assert resp.get_json()['limit'] == seen['limit']

    client.get('/api/history/182?hours=24&limit=300')
    assert seen['limit'] == 300


def test_history_api_covers_15_days_and_downsamples(client, monkeypatch):
    seen = {}

    def fake_get_history(server_id, hours=24, limit=2000):
        seen.update({'hours': hours, 'limit': limit})
        return [{'ts_ms': i} for i in range(3000)]

    monkeypatch.setattr(monitor_app.storage, 'get_history', fake_get_history)

    resp = client.get('/api/history/182?hours=360')
    body = resp.get_json()
    assert seen['hours'] == 360
    assert seen['limit'] >= 129000
    assert body['total'] == 3000
    assert len(body['points']) <= 2000
    assert body['points'][-1]['ts_ms'] == 2999


def test_parser_module_is_shared_with_app():
    assert monitor_app.parse_server_data is monitor_parser.parse_server_data
    assert monitor_app.safe_int is monitor_parser.safe_int
    assert monitor_app.is_gpu_free is monitor_parser.is_gpu_free
    assert hasattr(monitor_parser, 'parse_sections')


def test_gpu_free_thresholds_are_configurable(monkeypatch):
    monitor_parser.set_gpu_free_thresholds(30, 0.20)
    gpu = {'processes': [], 'utilization': 20,
           'memory_used': 1000, 'memory_total': 10000}
    assert monitor_app.is_gpu_free(gpu) is True
    monitor_parser.set_gpu_free_thresholds(10, 0.05)
    assert monitor_app.is_gpu_free(gpu) is False


def test_parse_server_data_exposes_epoch_timestamp():
    out = (
        '##S:hostname##\nnode-a\n'
        '##S:cpu_stat##\ncpu  1000 0 500 8000 0 0 0 0 0 0\n'
        '##S:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n'
        '##S:end##\n'
    )
    data, _, _ = monitor_app.parse_server_data(out, 'n1', now_mono=1.0)
    assert isinstance(data['timestamp_ms'], int)
    assert data['timestamp_ms'] > 1_600_000_000_000
    assert monitor_app._build_history_point(data)['ts'] == data['timestamp_ms']


def test_validate_config_checks_new_thresholds():
    cfg = monitor_app.load_config()
    bad = dict(cfg)
    bad['gpu_temp_threshold'] = 999
    with pytest.raises(ValueError, match='gpu_temp_threshold'):
        monitor_app.validate_config(bad)
    bad = dict(cfg)
    bad['gpu_free_mem_ratio'] = 1.5
    with pytest.raises(ValueError, match='gpu_free_mem_ratio'):
        monitor_app.validate_config(bad)


def test_frontend_has_alert_panel_and_retry_meta():
    html = pathlib.Path(os.path.join(BASE_DIR, 'templates', 'index.html')).read_text(encoding='utf-8')
    js = pathlib.Path(os.path.join(BASE_DIR, 'static', 'monitor.js')).read_text(encoding='utf-8')
    combined = html + js
    for key in ('alertPanel', 'refreshEvents', 'offline-retry', 'alertAckBtn'):
        assert key in combined
    assert 'OFFLINE_RETRY_SEC}s' in js
    assert '每 30s 自动重试' not in js
