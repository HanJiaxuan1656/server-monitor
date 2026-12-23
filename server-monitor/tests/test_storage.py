"""SQLite 历史持久化、事件告警与第三批接线回归测试"""
import io
import os
import pathlib
import sqlite3
import sys
import threading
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
    monkeypatch.setattr(storage, '_proc_candidates', {}, raising=False)
    monkeypatch.setattr(storage, '_event_seen', {})
    monkeypatch.setattr(storage, '_latched', set())
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(monitor_app, '_active_health', {})
    monkeypatch.setattr(monitor_app, '_alert_pending', {}, raising=False)
    monkeypatch.setattr(monitor_app, '_recovery_pending', {})
    monkeypatch.setattr(monitor_app, '_storage_maintenance_stop', threading.Event(), raising=False)
    monkeypatch.setattr(monitor_app, '_storage_maintenance_thread', None, raising=False)
    db = tmp_path / 'monitor.db'
    storage.init_storage({
        'storage_path': str(db),
        'storage_interval': 1,
        'history_retention_days': 7,
    }, str(tmp_path))
    try:
        yield db
    finally:
        monitor_app._storage_maintenance_stop.set()
        worker = monitor_app._storage_maintenance_thread
        if worker:
            worker.join(timeout=1)
        storage._initialized = False


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(monitor_app, 'SERVERS', {
        '182': {'name': 'test server', 'host': '127.0.0.1'},
    })
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {})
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


@pytest.fixture
def alert_clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(monitor_app.time, 'monotonic', lambda: clock[0])
    monkeypatch.setitem(monitor_app.CONFIG, 'alert_trigger_minutes', 5)
    return clock


def _sustain_health_warning(clock, server_id, data):
    monitor_app.evaluate_health_events(server_id, data)
    for _ in range(10):
        clock[0] += 30
        monitor_app.evaluate_health_events(server_id, data)


@pytest.mark.parametrize('endpoint', ['history', 'gpu-usage'])
def test_history_read_errors_are_retryable_and_never_cached_as_empty(client, monkeypatch, endpoint):
    url = f'/api/{endpoint}/182'
    with monkeypatch.context() as failure:
        failure.setattr(storage, '_initialized', False)
        response = client.get(url)
        assert response.status_code == 503 and response.get_json()['error']
    with monkeypatch.context() as failure:
        def unavailable():
            raise sqlite3.OperationalError('private database path')
        failure.setattr(storage, '_connect', unavailable)
        response = client.get(url)
        assert response.status_code == 503 and 'private database path' not in response.get_data(as_text=True)
    recovered = client.get(url)
    assert recovered.status_code == 200 and recovered.get_json()['total'] == 0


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


def test_add_event_write_failures_do_not_poison_dedup_state(fresh_storage, monkeypatch):
    real_execute = storage._execute
    key = ('n1', 'ordinary')

    def fail_insert(query, *args, **kwargs):
        if query.startswith('INSERT INTO events'):
            raise sqlite3.OperationalError('disk unavailable')
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, '_execute', fail_insert)
    assert storage.add_event('n1', 'warning', 'ordinary', 'failed') is None
    assert key not in storage._event_seen
    monkeypatch.setattr(storage, '_execute', real_execute)
    assert storage.add_event('n1', 'warning', 'ordinary', 'retry') is True


def test_add_latched_event_select_and_insert_failures_are_retryable(fresh_storage, monkeypatch):
    real_execute = storage._execute
    key = ('n1', 'latched')

    def fail_select(query, *args, **kwargs):
        if query.startswith('SELECT id FROM events'):
            raise sqlite3.OperationalError('database is locked')
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, '_execute', fail_select)
    assert storage.add_event('n1', 'warning', 'latched', 'first', latch=True) is None
    assert key not in storage._latched

    def fail_insert(query, *args, **kwargs):
        if query.startswith('INSERT INTO events'):
            raise sqlite3.OperationalError('disk unavailable')
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, '_execute', fail_insert)
    assert storage.add_event('n1', 'warning', 'latched', 'second', latch=True) is None
    assert key not in storage._latched
    monkeypatch.setattr(storage, '_execute', real_execute)
    assert storage.add_event('n1', 'warning', 'latched', 'retry', latch=True) is True


def test_persistent_event_select_failure_is_retryable(fresh_storage, monkeypatch):
    real_execute = storage._execute

    def fail_select(query, *args, **kwargs):
        if query.startswith('SELECT ts_ms FROM events'):
            raise sqlite3.OperationalError('database unavailable')
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, '_execute', fail_select)
    assert storage.add_event('n1', 'warning', 'persistent', 'test', persistent=True) is None
    assert ('n1', 'persistent') not in storage._event_seen
    monkeypatch.setattr(storage, '_execute', real_execute)
    assert storage.add_event('n1', 'warning', 'persistent', 'retry', persistent=True) is True


def test_disabled_storage_reports_event_write_unavailable(monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    assert storage.add_event('n1', 'warning', 'offline', 'test', latch=True) is None


def test_health_warning_retries_after_storage_recovers(fresh_storage, monkeypatch, alert_clock):
    hot = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 88}], 'disks': []}
    with monkeypatch.context() as unavailable:
        unavailable.setattr(storage, '_initialized', False)
        _sustain_health_warning(alert_clock, 'n1', hot)
    assert 'gpu_temp_0' not in monitor_app._active_health.get('n1', set())
    monitor_app.evaluate_health_events('n1', hot)
    assert [row['kind'] for row in storage.get_events()[0]] == ['gpu_temp_0']


def test_collection_stays_online_and_retries_alert_after_event_select_failure(fresh_storage, monkeypatch, alert_clock):
    for name in ('server_cache', 'static_cache', 'prev_samples', 'history_cache',
                 'last_probe_mono', 'server_locks'):
        monkeypatch.setattr(monitor_app, name, {})
    monkeypatch.setattr(monitor_app, 'SERVERS', {
        'n1': {'name': 'Fake node', 'host': '127.0.0.1'},
    })
    monkeypatch.setitem(monitor_app.CONFIG, 'gpu_temp_threshold', 80)
    closed = []
    data = _sample()
    data.update({
        'status': 'online', 'server_id': 'n1', 'name': 'Fake node',
        'host': '127.0.0.1', 'timestamp': '12:00:00', 'disks': [],
    })
    data['gpus'][0]['temperature'] = 88

    class FakeSSHClient:
        def exec_command(self, command, timeout):
            return None, io.BytesIO(b'fake collected output'), None

    def parse(output, server_id, **kwargs):
        assert output == 'fake collected output'
        assert server_id == 'n1'
        return dict(data), {'hostname': 'fake-node'}, {'cpu_stat': [1, 2, 3]}

    real_execute = storage._execute

    def fail_event_select(query, *args, **kwargs):
        if query.startswith('SELECT id FROM events'):
            raise sqlite3.OperationalError('event storage temporarily locked')
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(monitor_app, 'get_ssh_client', lambda sid: FakeSSHClient())
    monkeypatch.setattr(monitor_app, '_close_ssh_client', lambda sid: closed.append(sid))
    monkeypatch.setattr(monitor_app, 'parse_server_data', parse)
    monkeypatch.setattr(storage, '_execute', fail_event_select)

    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    for _ in range(10):
        alert_clock[0] += 30
        assert monitor_app.collect_server_data('n1')['status'] == 'online'
    assert monitor_app.server_cache['n1']['status'] == 'online'
    assert not closed
    assert storage.get_events()[0] == []

    monkeypatch.setattr(storage, '_execute', real_execute)
    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    assert monitor_app.server_cache['n1']['status'] == 'online'
    assert not closed
    assert [row['kind'] for row in storage.get_events()[0]] == ['gpu_temp_0']


def test_blocked_event_sql_does_not_block_sample_writes(fresh_storage, monkeypatch):
    real_execute = storage._execute
    real_connect = storage._connect
    event_query_started = threading.Event()
    release_event_query = threading.Event()
    sample_query_started = threading.Event()
    results = {}

    def execute(query, *args, **kwargs):
        if query.startswith('SELECT id FROM events'):
            event_query_started.set()
            release_event_query.wait(2)
        return real_execute(query, *args, **kwargs)

    def connect():
        conn = real_connect()
        conn.set_trace_callback(lambda sql: sample_query_started.set()
                                if sql.startswith('INSERT INTO samples') else None)
        return conn

    monkeypatch.setattr(storage, '_execute', execute)
    monkeypatch.setattr(storage, '_connect', connect)
    event_worker = threading.Thread(target=lambda: results.update(event=storage.add_event(
        'n1', 'warning', 'offline', 'test', latch=True,
    )), daemon=True)
    sample_worker = threading.Thread(target=lambda: results.update(sample=storage.record_sample(
        'n2', _sample(), now_mono=100.0,
    )), daemon=True)
    event_worker.start()
    try:
        assert event_query_started.wait(1)
        sample_worker.start()
        assert sample_query_started.wait(5)
    finally:
        release_event_query.set()
        event_worker.join(timeout=3)
        if sample_worker.ident is not None:
            sample_worker.join(timeout=3)
    assert results == {'event': True, 'sample': True}


def test_failed_recovery_preserves_latch_and_retries_next_safe_tick(fresh_storage):
    key = ('n1', 'gpu_temp_0')
    assert storage.add_event('n1', 'warning', key[1], 'hot', latch=True) is True
    assert monitor_app._note_recovery(*key) == 0
    monitor_app._recovery_pending[key] -= monitor_app._alert_recovery_seconds(key[1]) + 1
    since = monitor_app._recovery_pending[key]
    storage._execute(
        "CREATE TRIGGER reject_resolve BEFORE UPDATE ON events "
        "BEGIN SELECT RAISE(ABORT, 'storage unavailable'); END"
    )

    assert monitor_app._note_recovery(*key) is None
    assert key in storage._latched
    assert monitor_app._recovery_pending[key] == since
    storage._execute('DROP TRIGGER reject_resolve')
    assert monitor_app._note_recovery(*key) == 1
    assert key not in storage._latched
    assert key not in monitor_app._recovery_pending
    assert storage._execute('SELECT resolved FROM events', fetch=True) == [{'resolved': 1}]


@pytest.mark.parametrize('kind', ['offline', 'gpu_temp_0'])
def test_unresolved_warning_survives_cleanup_and_restart_until_recovery(fresh_storage, kind):
    assert storage.add_event('n1', 'warning', kind, 'still active', latch=True)
    assert storage.ack_events() == 1
    old = int((time.time() - 16 * 86400) * 1000)
    storage._execute('UPDATE events SET ts_ms = ?', (old,))
    storage.cleanup()
    rows, unread = storage.get_events()
    assert len(rows) == 1 and unread == 0 and rows[0]['ts_ms'] == old
    storage._latched.clear()  # simulate a new process opening the existing file
    assert storage.init_storage({'storage_path': str(fresh_storage), 'history_retention_days': 15},
                                str(fresh_storage.parent))
    assert not storage.add_event('n1', 'warning', kind, 'same fault', latch=True)
    assert storage.resolve_event('n1', kind) == 1
    storage.cleanup()
    assert storage.get_events() == ([], 0)
    assert storage.add_event('n1', 'warning', kind, 'new fault', latch=True)


def test_online_event_insert_failure_retries_entire_recovery(fresh_storage, monkeypatch, alert_clock):
    for name in ('server_cache', 'static_cache', 'prev_samples', 'history_cache', 'server_locks'):
        monkeypatch.setattr(monitor_app, name, {})
    monkeypatch.setattr(monitor_app, 'SERVERS', {'n1': {'name': 'Node 1', 'host': 'example.invalid'}})
    monkeypatch.setitem(monitor_app.CONFIG, 'offline_recovery_minutes', 1)
    monkeypatch.setattr(monitor_app, 'build_collect_cmd', lambda **kw: ('sample', 'test'))

    class FakeClient:
        def exec_command(self, command, timeout):
            output = b'##S:test:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n##S:test:end##\n'
            return None, io.BytesIO(output), None

    monkeypatch.setattr(monitor_app, 'get_ssh_client', lambda sid: FakeClient())
    assert storage.add_event('n1', 'warning', 'offline', 'offline', latch=True)
    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    storage._execute("CREATE TRIGGER fail_online BEFORE INSERT ON events WHEN NEW.kind = 'online' "
                     "BEGIN SELECT RAISE(ABORT, 'temporarily unavailable'); END")
    alert_clock[0] += 30
    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    alert_clock[0] += 30
    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    assert storage._execute('SELECT resolved FROM events', fetch=True) == [{'resolved': 0}]
    assert not storage.add_event('n1', 'warning', 'offline', 'duplicate', latch=True)
    storage._execute('DROP TRIGGER fail_online')
    alert_clock[0] += 1
    assert monitor_app.collect_server_data('n1')['status'] == 'online'
    rows, unread = storage.get_events()
    assert unread == 2 and sorted(row['kind'] for row in rows) == ['offline', 'online']
    assert next(row for row in rows if row['kind'] == 'online')['message'] == 'Node 1 已恢复在线'
    assert storage._execute("SELECT resolved FROM events WHERE kind = 'offline'", fetch=True) == [{'resolved': 1}]
    for _ in range(3):
        alert_clock[0] += 61
        assert monitor_app.collect_server_data('n1')['status'] == 'online'
    assert len(storage.get_events()[0]) == 2


def test_events_retention_uses_configured_15_days(fresh_storage, monkeypatch):
    """告警事件按 15 天保留期清理：14 天前保留，16 天前删除。"""
    now = int(time.time() * 1000)
    keep_ts = now - 14 * 86400 * 1000
    drop_ts = now - 16 * 86400 * 1000
    for ts in (keep_ts, drop_ts):
        storage._execute(
            'INSERT INTO events (ts_ms, server_id, level, kind, message) VALUES (?, ?, ?, ?, ?)',
            (ts, 'n1', 'warning', 'gpu_temp_0', 'test'),
        )
    # 生产配置为 15 天；显式设定以锁定该保留期语义。
    monkeypatch.setattr(storage, '_RETENTION_DAYS', 15)
    storage.cleanup()
    assert storage._execute('SELECT ts_ms FROM events', fetch=True) == [{'ts_ms': keep_ts}]


def test_cleanup_failure_rolls_back_all_retention_deletes(fresh_storage):
    old_ts = int((time.time() - 10 * 86400) * 1000)
    storage._execute(
        'INSERT INTO samples (server_id, ts_ms, cpu, mem) VALUES (?, ?, ?, ?)',
        ('n1', old_ts, 1, 1),
    )
    storage._execute(
        'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid) VALUES (?, ?, ?, ?)',
        ('n1', old_ts, 0, 1),
    )
    conn = sqlite3.connect(str(fresh_storage))
    try:
        conn.execute(
            "CREATE TRIGGER reject_gpu_cleanup BEFORE DELETE ON gpu_procs "
            "BEGIN SELECT RAISE(ABORT, 'cleanup rejected'); END"
        )
        conn.commit()
    finally:
        conn.close()

    storage.cleanup()
    rows = storage._execute('SELECT ts_ms FROM samples WHERE server_id = ?', ('n1',), fetch=True)
    assert rows == [{'ts_ms': old_ts}]


def test_storage_maintenance_runs_cleanup_and_stops_on_shutdown(fresh_storage, monkeypatch):
    cleaned = threading.Event()
    monkeypatch.setattr(monitor_app, '_STORAGE_MAINTENANCE_INTERVAL', 0.001, raising=False)
    monkeypatch.setattr(monitor_app.storage, 'cleanup', cleaned.set)
    monkeypatch.setattr(monitor_app.ssh_manager, 'close_all', lambda: None)

    monitor_app.start_storage_maintenance()
    assert cleaned.wait(1)
    worker = monitor_app._storage_maintenance_thread
    monitor_app.shutdown_resources()
    assert monitor_app._storage_maintenance_stop.is_set()
    assert worker is not None and not worker.is_alive()


def test_cleanup_removes_only_expired_rows_from_each_table(fresh_storage):
    now = int(time.time() * 1000)
    old = now - 10 * 86400 * 1000
    for ts in (old, now):
        storage._execute(
            'INSERT INTO samples (server_id, ts_ms) VALUES (?, ?)', ('n1', ts),
        )
        storage._execute(
            'INSERT INTO events (ts_ms, server_id, level, kind, message) VALUES (?, ?, ?, ?, ?)',
            (ts, 'n1', 'info', 'test', 'test'),
        )
        storage._execute(
            'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid) VALUES (?, ?, ?, ?)',
            ('n1', ts, 0, 1),
        )
    storage.cleanup()
    for table in ('samples', 'events', 'gpu_procs'):
        assert storage._execute('SELECT ts_ms FROM ' + table, fetch=True) == [{'ts_ms': now}]


def test_maintenance_survives_cleanup_error(fresh_storage, monkeypatch):
    retried = threading.Event()
    attempts = []

    def cleanup():
        attempts.append(1)
        if len(attempts) == 1:
            raise sqlite3.OperationalError('temporary failure')
        retried.set()

    monkeypatch.setattr(monitor_app, '_STORAGE_MAINTENANCE_INTERVAL', 0.001)
    monkeypatch.setattr(monitor_app.storage, 'cleanup', cleanup)
    monitor_app.start_storage_maintenance()
    assert retried.wait(1)


def test_blocked_cleanup_does_not_block_collector_tick(fresh_storage, monkeypatch):
    cleaning = threading.Event()
    release = threading.Event()
    tick_done = threading.Event()

    def cleanup():
        cleaning.set()
        release.wait(2)

    def tick():
        assert monitor_app.collector_tick(now=100.0) == []
        tick_done.set()

    monkeypatch.setattr(monitor_app, '_STORAGE_MAINTENANCE_INTERVAL', 0.001)
    monkeypatch.setattr(monitor_app.storage, 'cleanup', cleanup)
    monkeypatch.setattr(monitor_app, 'SERVERS', {})
    monkeypatch.setattr(monitor_app, '_inflight', {})
    monitor_app.start_storage_maintenance()
    tick_thread = threading.Thread(target=tick, daemon=True)
    try:
        assert cleaning.wait(1)
        tick_thread.start()
        assert tick_done.wait(1)
    finally:
        release.set()
        if tick_thread.ident is not None:
            tick_thread.join(timeout=1)


def _gpu_sample(command='python train.py --x 1', gpu_mem=8000, ts=None):
    return {
        'timestamp_ms': int(time.time() * 1000) if ts is None else ts,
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


def test_gpu_process_history_recorded_and_aggregated(fresh_storage, monkeypatch):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    # 短进程需存活到第七帧（一分钟阈值）才落库；前六帧不应出现在数据库或聚合结果中。
    base = int(time.time() * 1000) - 60_000
    for i in range(6):
        assert storage.record_sample(
            '182', _gpu_sample(ts=base + i * 10000, gpu_mem=8000 + i * 1000),
            now_mono=100.0 + i * 10) is True
    assert storage.get_gpu_usage('182', hours=1) == []
    assert storage.record_sample(
        '182', _gpu_sample(ts=base + 60000, gpu_mem=16000), now_mono=160.0) is True
    items = storage.get_gpu_usage('182', hours=1)
    assert len(items) == 1
    item = items[0]
    assert item['user'] == 'alice'
    assert item['pid'] == 1234
    assert item['command'] == 'python train.py --x 1'
    assert item['cwd'] == '/home/alice/exp'
    assert item['samples'] == 7
    assert item['peak_gpu_mem'] == 16000
    assert item['last_gpu_mem'] == 16000
    assert item['duration_ms'] == 60000


def test_short_lived_gpu_process_is_never_persisted(fresh_storage):
    """不足一分钟阈值的进程被丢弃；其后续 PID 复用也算新进程。"""
    base = int(time.time() * 1000) - 60_000
    for i in range(6):
        assert storage.record_sample(
            '182', _gpu_sample(ts=base + i * 5000), now_mono=100.0 + i) is True
    # 第七帧进程消失，缓存的六帧应被丢弃，数据库里没有任何进程行。
    idle = _gpu_sample(ts=base + 30000)
    idle['gpus'][0]['processes'] = []
    assert storage.record_sample('182', idle, now_mono=106.0) is True
    assert storage._execute('SELECT COUNT(*) AS n FROM gpu_procs', fetch=True)[0]['n'] == 0
    assert storage.get_gpu_usage('182', hours=1) == []

    # PID 复用后重新计时，新任务持续时间仍不足一分钟。
    for i in range(6):
        assert storage.record_sample(
            '182', _gpu_sample(ts=base + 35000 + i * 5000), now_mono=107.0 + i) is True
    assert storage._execute('SELECT COUNT(*) AS n FROM gpu_procs', fetch=True)[0]['n'] == 0


def test_gpu_usage_api_returns_grouped_items(client, fresh_storage, monkeypatch):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    base = int(time.time() * 1000) - 130_000
    frame = 0
    for command, pid in (('python a.py', 1234), ('python b.py', 5678)):
        for _ in range(7):
            data = _gpu_sample(command=command, ts=base + frame * 10000)
            data['gpus'][0]['processes'][0]['pid'] = pid
            storage.record_sample('182', data, now_mono=100.0 + frame * 10)
            frame += 1
    r = client.get('/api/gpu-usage/182?hours=2')
    assert r.status_code == 200
    payload = r.get_json()
    assert payload['hours'] == 2
    assert len(payload['items']) == 2
    assert {x['command'] for x in payload['items']} == {'python a.py', 'python b.py'}
    assert client.get('/api/gpu-usage/nope').status_code == 404


def _insert_gpu_rows(rows):
    storage._execute(
        'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
        'type, cpu_percent, mem_percent, cwd, cmd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        rows,
    )


def test_gpu_api_drops_future_cache_after_clock_rollback(client, monkeypatch):
    clock = [2_000_000_000.0]
    monkeypatch.setattr(storage.time, 'time', lambda: clock[0])
    end = int(clock[0] * 1000)
    _insert_gpu_rows([
        ('182', end - 1_800_000, 0, 11, 'alice', 512, 'compute', 3, 1, '', 'earlier'),
        ('182', end, 0, 11, 'alice', 8000, 'compute', 50, 7, '', 'later'),
    ])
    url = '/api/gpu-usage/182?hours=1'
    assert client.get(url).get_json()['items'][0]['peak_gpu_mem'] == 8000
    assert 'cache;desc="hit"' in client.get(url).headers['Server-Timing']
    clock[0] -= 900
    after = client.get(url)
    assert 'cache;desc="miss"' in after.headers['Server-Timing']
    item, = after.get_json()['items']
    assert (item['samples'], item['command'], item['peak_gpu_mem']) == (1, 'earlier', 512)
    assert 'cache;desc="hit"' in client.get(url).headers['Server-Timing']


def test_history_readers_exclude_future_samples_before_limit(monkeypatch):
    end = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    storage._execute('INSERT INTO samples (server_id,ts_ms,cpu) VALUES (?,?,?)',
                     [('n1', end, 10), ('n1', end + 1, 95)])
    assert [point['cpu'] for point in storage.get_history('n1', limit=1)] == [10]
    assert [point['cpu'] for point in storage.get_history_page('n1', limit=1)['points']] == [10]


def test_gpu_history_limit_applies_after_complete_window_aggregation(fresh_storage):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now - 2000, 0, 11, 'alice', 9000, 'compute', 80, 12, '/early', 'a'),
        ('n1', now - 1000, 0, 22, 'bob', 500, 'compute', 1, 1, '/other', 'b'),
        ('n1', now, 0, 11, 'alice', 1000, 'graphics', 2, 3, '/latest', 'a'),
    ])
    items = storage.get_gpu_usage('n1', hours=1, limit=1)
    assert len(items) == 1
    assert items[0] == {
        'gpu_index': 0, 'pid': 11, 'user': 'alice', 'command': 'a',
        'cwd': '/latest', 'type': 'graphics', 'first_seen': now - 2000,
        'last_seen': now, 'samples': 2, 'peak_gpu_mem': 9000,
        'last_gpu_mem': 1000, 'peak_cpu': 80, 'peak_mem': 12, 'duration_ms': 2000,
    }
    page = storage.get_gpu_usage_page('n1', hours=1, limit=1)
    assert page == {'items': items, 'total': 2, 'truncated': True}


def test_gpu_history_default_limit_covers_more_than_60000_snapshots(fresh_storage):
    now = int(time.time() * 1000)
    first_seen = now - 600010
    rows = [
        ('n1', first_seen + i * 10, 0, 11, 'alice', 1000,
         'compute', 2, 3, '/job', 'long-running')
        for i in range(60000)
    ]
    # 超出旧版快照上限的行包含峰值，随后还有一个刚出现的任务。
    rows.extend([
        ('n1', now - 10, 0, 11, 'alice', 16000, 'compute', 95, 15, '/job', 'long-running'),
        ('n1', now, 0, 22, 'bob', 500, 'compute', 1, 1, '/new', 'recent'),
    ])
    _insert_gpu_rows(rows)

    items = storage.get_gpu_usage('n1', hours=1)
    assert [item['command'] for item in items] == ['recent', 'long-running']
    task = items[1]
    assert task['first_seen'] == first_seen
    assert task['last_seen'] == now - 10
    assert task['samples'] == 60001
    assert task['peak_gpu_mem'] == 16000
    assert task['last_gpu_mem'] == 16000
    assert task['peak_cpu'] == 95
    assert task['peak_mem'] == 15


def test_gpu_history_latest_row_ties_use_insert_order(fresh_storage):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now, 0, 11, 'old', 9000, 'graphics', 80, 12, '/old', 'a'),
        ('n1', now, 0, 11, 'new', 1000, 'compute', 2, 3, '/new', 'a'),
        ('n1', now - 7200 * 1000, 0, 11, 'outside', 99999, 'compute', 99, 99, '/outside', 'a'),
        ('other', now, 0, 11, 'outside', 99999, 'compute', 99, 99, '/outside', 'a'),
    ])
    page = storage.get_gpu_usage_page('n1', hours=1, limit=10)
    assert page['total'] == 1
    assert page['truncated'] is False
    item = page['items'][0]
    assert (item['user'], item['cwd'], item['type'], item['last_gpu_mem']) == ('new', '/new', 'graphics', 1000)
    assert (item['samples'], item['peak_gpu_mem'], item['peak_cpu'], item['peak_mem']) == (2, 9000, 80, 12)


def test_gpu_history_retains_latest_valid_metadata_per_field(fresh_storage):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now - 1000, 0, 11, 'alice', 9000, 'graphics', 80, 12, '/job', 'a'),
        ('n1', now, 0, 11, 'unknown', 1000, 'compute', 2, 3, '', 'a'),
    ])
    item = storage.get_gpu_usage('n1', hours=1)[0]
    assert (item['user'], item['cwd'], item['type']) == ('alice', '/job', 'graphics')
    assert (item['last_seen'], item['last_gpu_mem'], item['samples']) == (now, 1000, 2)


def test_gpu_usage_api_exposes_group_total_and_truncation(client, fresh_storage, monkeypatch):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    base = int(time.time() * 1000) - 130_000
    frame = 0
    for command, pid in (('python a.py', 1234), ('python b.py', 5678)):
        for _ in range(7):
            data = _gpu_sample(command=command, ts=base + frame * 10000)
            data['gpus'][0]['processes'][0]['pid'] = pid
            storage.record_sample('182', data, now_mono=100.0 + frame * 10)
            frame += 1
    payload = client.get('/api/gpu-usage/182?hours=2&limit=1').get_json()
    assert len(payload['items']) == 1
    assert payload['total'] == 2
    assert payload['truncated'] is True


def test_persistent_dedup_survives_memory_reset(fresh_storage):
    kwargs = {'dedup_seconds': 86400, 'persistent': True}
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is True
    storage._event_seen.clear()
    assert storage.add_event('n1', 'warning', 'disk_/', '根分区 95%', **kwargs) is False
    rows, _ = storage.get_events()
    assert len(rows) == 1


def test_health_warning_latches_until_recovery(monkeypatch, alert_clock):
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

    _sustain_health_warning(alert_clock, 'n1', hot)
    monitor_app.evaluate_health_events('n1', hot)
    assert len(added) == 1
    assert added[0][1]['latch'] is True

    # 刚回到安全区时闩锁仍保持，需持续 10 分钟才解锁
    monitor_app.evaluate_health_events('n1', normal)
    assert not resolved
    monitor_app._recovery_pending[('n1', 'gpu_temp_0')] -= monitor_app._alert_recovery_seconds('gpu_temp_0') + 1
    monitor_app.evaluate_health_events('n1', normal)
    assert ('n1', 'gpu_temp_0') in resolved

    _sustain_health_warning(alert_clock, 'n1', hot)
    assert len(added) == 2


def test_temperature_flapping_does_not_spam_alerts(fresh_storage, monkeypatch, alert_clock):
    """温度在阈值附近抖动只告警一次，连续 10 分钟安全才解锁。"""
    resolved = []
    real_resolve = storage.resolve_event
    monkeypatch.setattr(
        monitor_app.storage, 'resolve_event',
        lambda sid, kind: resolved.append((sid, kind)) or real_resolve(sid, kind),
    )

    hot = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 81}], 'disks': []}
    edge = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 80}], 'disks': []}
    safe = {'name': 'n1', 'gpus': [{'index': 0, 'temperature': 76}], 'disks': []}

    _sustain_health_warning(alert_clock, 'n1', hot)
    for payload in (hot, edge, hot, edge, hot):
        monitor_app.evaluate_health_events('n1', payload)
    rows, _ = storage.get_events()
    assert len([r for r in rows if r['kind'] == 'gpu_temp_0']) == 1
    assert not resolved

    # 进入安全线但未满 10 分钟：不解锁
    monitor_app.evaluate_health_events('n1', safe)
    assert not resolved
    # 中途回升：重置计时
    monitor_app.evaluate_health_events('n1', hot)
    monitor_app.evaluate_health_events('n1', safe)
    assert not resolved

    # 连续满 10 分钟：解锁
    monitor_app._recovery_pending[('n1', 'gpu_temp_0')] -= monitor_app._alert_recovery_seconds('gpu_temp_0') + 1
    monitor_app.evaluate_health_events('n1', safe)
    assert ('n1', 'gpu_temp_0') in resolved

    # 解锁后再次超温：重新告警
    _sustain_health_warning(alert_clock, 'n1', hot)
    rows, _ = storage.get_events()
    assert len([r for r in rows if r['kind'] == 'gpu_temp_0']) == 2


def test_health_warnings_are_per_server_and_disk_is_silent(monkeypatch, alert_clock):
    added = []
    monkeypatch.setattr(
        monitor_app.storage, 'add_event',
        lambda *args, **kwargs: added.append((args, kwargs)) or True,
    )
    monkeypatch.setattr(monitor_app.storage, 'resolve_event', lambda sid, kind: 0)

    full = {'name': 'node', 'gpus': [], 'disks': [{'mount': '/', 'percent': 95}]}
    _sustain_health_warning(alert_clock, '47', full)
    _sustain_health_warning(alert_clock, '182', full)

    assert [args[0] for args, _ in added] == ['47', '182']
    assert all(kwargs['latch'] is True and kwargs['log'] is False
               for _, kwargs in added)


@pytest.mark.parametrize('kind,minutes', [('offline', 2), ('gpu_temp_0', 3), ('disk_/', 4)])
def test_startup_config_controls_recovery_after_restart(
        fresh_storage, monkeypatch, alert_clock, kind, minutes):
    config = monitor_app.validate_config(dict(monitor_app.DEFAULT_CONFIG,
        offline_recovery_minutes=2, gpu_temp_recovery_minutes=3, disk_recovery_minutes=4))
    monkeypatch.setattr(monitor_app, 'CONFIG', config)
    assert storage.add_event('n1', 'warning', kind, 'active', latch=True)
    assert storage.init_storage({'storage_path': str(fresh_storage)}, str(fresh_storage.parent))
    assert monitor_app._note_recovery('n1', kind) == 0
    alert_clock[0] += minutes * 60 - 1
    assert monitor_app._note_recovery('n1', kind) == 0
    alert_clock[0] += 1
    assert monitor_app._note_recovery('n1', kind) == 1
    assert storage._execute("SELECT resolved FROM events WHERE level='warning'", fetch=True) == [
        {'resolved': 1}]


def test_each_alert_kind_has_its_own_recovery_gate(monkeypatch):
    monkeypatch.setitem(monitor_app.CONFIG, 'offline_recovery_minutes', 2)
    monkeypatch.setitem(monitor_app.CONFIG, 'gpu_temp_recovery_minutes', 10)
    monkeypatch.setitem(monitor_app.CONFIG, 'disk_recovery_minutes', 30)
    assert monitor_app._alert_recovery_seconds('offline') == 2 * 60
    assert monitor_app._alert_recovery_seconds('gpu_temp_0') == 10 * 60
    assert monitor_app._alert_recovery_seconds('disk_/') == 30 * 60


def test_recovery_gate_is_shared_by_all_alert_kinds(fresh_storage):
    """离线 / GPU / 磁盘告警共用同一恢复闩：未满时长不解锁。"""
    for kind in ('offline', 'gpu_temp_0', 'disk_/'):
        assert storage.add_event('n1', 'warning', kind, 'test', latch=True) is True
        assert monitor_app._note_recovery('n1', kind) == 0
        monitor_app._recovery_pending[('n1', kind)] -= monitor_app._alert_recovery_seconds(kind) + 1
        assert monitor_app._note_recovery('n1', kind) == 1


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


def test_health_events_triggered_by_thresholds(fresh_storage, monkeypatch, alert_clock):
    monkeypatch.setitem(monitor_app.CONFIG, 'gpu_temp_threshold', 80)
    monkeypatch.setitem(monitor_app.CONFIG, 'disk_warn_percent', 90)
    _sustain_health_warning(alert_clock, 'n1', {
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

    assert client.post('/api/events/ack').status_code == 403
    with client.session_transaction() as browser_session:
        token = browser_session['csrf_token']
    ack = client.post('/api/events/ack', headers={'X-CSRF-Token': token},
                      json={'ids': [r.get_json()['events'][0]['id']]})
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

    def fake_get_history(server_id, hours=24, limit=2000, max_points=120, raise_on_error=False, poll_interval=1):
        seen.update({'server_id': server_id, 'hours': hours, 'limit': limit})
        return {'points': [], 'total': 0}

    monkeypatch.setattr(monitor_app.storage, 'get_history_page', fake_get_history, raising=False)

    resp = client.get('/api/history/182?hours=24')
    assert resp.status_code == 200
    assert seen['hours'] == 24
    assert seen['limit'] is None  # The entire window precedes response sampling.
    assert resp.get_json()['limit'] == seen['limit']

    client.get('/api/history/182?hours=24&limit=300')
    assert seen['limit'] == 300


def test_history_api_covers_15_days_and_downsamples(client, monkeypatch):
    seen = {}

    def fake_get_history(server_id, hours=24, limit=2000, max_points=120, raise_on_error=False, poll_interval=1):
        seen.update({'hours': hours, 'limit': limit})
        # The storage layer now owns the response budget and peak preservation.
        return {'points': [{'ts_ms': i * 2999 // (max_points - 1)}
                           for i in range(max_points)], 'total': 3000}

    monkeypatch.setattr(monitor_app.storage, 'get_history_page', fake_get_history, raising=False)

    resp = client.get('/api/history/182?hours=360')
    body = resp.get_json()
    assert seen['hours'] == 360
    assert seen['limit'] is None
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


@pytest.mark.parametrize('interval', [1, 10, 30, 60])
def test_minimum_gpu_duration_uses_elapsed_time_not_frame_count(fresh_storage, monkeypatch, interval):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', interval)
    base = int(time.time() * 1000) - 60000
    for offset in range(0, 60, interval):
        assert storage.record_sample('182', _gpu_sample(ts=base + 1000 * offset), now_mono=100 + offset)
    assert storage.get_gpu_usage('182') == []
    assert storage.record_sample('182', _gpu_sample(ts=base + 60000), now_mono=160)
    item, = storage.get_gpu_usage('182')
    assert (item['samples'], item['duration_ms']) == (60 // interval + 1, 60000)


@pytest.mark.parametrize('failure_at,duration', [(50, 100), (75, 150), (60, 100)])
def test_failed_process_poll_does_not_erase_or_split_a_job(monkeypatch, failure_at, duration):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    base = int(time.time() * 1000) - 160000
    for t in range(duration + 1):
        data = _gpu_sample(ts=base + 1000 * t, gpu_mem=9000 if t == 0 else 200)
        gpu = data['gpus'][0]
        gpu['processes'][0]['started_at'] = 'same-start'
        if t == failure_at:
            gpu.update(processes_valid=False, processes=[])
        storage.record_sample('182', data, now_mono=100 + t)
    item, = storage.get_gpu_usage('182')
    assert (item['duration_ms'], item['peak_gpu_mem']) == (duration * 1000, 9000)
    assert not storage._execute('SELECT id FROM gpu_procs WHERE ts_ms=?',
                                (base + failure_at * 1000,), fetch=True)


@pytest.mark.parametrize('boundary', ['owner', 'start', 'long-gap', 'valid-empty', 'offline'])
def test_unreadable_process_list_cannot_bridge_a_real_boundary(monkeypatch, boundary):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    base = int(time.time() * 1000) - 160000
    for t in range(101):
        data = _gpu_sample(ts=base + 1000 * t)
        gpu = data['gpus'][0]
        proc = gpu['processes'][0]
        proc['started_at'] = 'new' if t > 50 and boundary == 'start' else 'original'
        if t > 50 and boundary == 'owner':
            proc['user'] = 'bob'
        if t == 50 or (boundary == 'long-gap' and 35 <= t <= 70):
            gpu.update(processes_valid=False, processes=[])
        if t == 51 and boundary == 'valid-empty':
            gpu.update(processes_valid=True, processes=[])
        if t == 51 and boundary == 'offline':
            storage.interrupt_gpu_runs('182')
        storage.record_sample('182', data, now_mono=100 + t)
    assert not storage.get_gpu_usage('182')


@pytest.mark.parametrize('boundary', ['absent', 'owner', 'start', 'gap', 'throttled-absence'])
def test_gpu_history_splits_reused_pid_and_keeps_each_peak(client, fresh_storage, monkeypatch, boundary):
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 10)
    base = int(time.time() * 1000) - 7300000
    def frame(offset, second=False, idle=False):
        data = _gpu_sample(command='task --port ' + str(offset), ts=base + offset * 1000,
                           gpu_mem=1000 if second else 6000)
        proc = data['gpus'][0]['processes'][0]
        if boundary == 'start':
            proc['started_at'] = 'Dec 15 10:00:00 2026' if second else 'Dec 15 09:00:00 2026'
        if boundary == 'owner' and second:
            proc['user'] = 'bob'
        if idle:
            data['gpus'][0]['processes'] = []
        return storage.record_sample('182', data, now_mono=100 + offset)
    for t in range(0, 61, 10):
        assert frame(t)
    start = 70
    if boundary == 'absent':
        assert frame(70, idle=True)
        start = 80
    if boundary == 'throttled-absence':
        assert not frame(65, idle=True)
    if boundary == 'gap':
        start = 7200
    for t in range(start, start + 61, 10):
        assert frame(t, second=True)
    result = client.get('/api/gpu-usage/182?hours=4&sort=duration').get_json()
    assert result['total'] == 2
    assert [(item['peak_gpu_mem'], item['duration_ms'], item['samples'])
            for item in result['items']] == [(1000, 60000, 7), (6000, 60000, 7)]
    assert result['items'][0]['command'] == 'task --port ' + str(start + 60)
    assert result['items'][0]['user'] == ('bob' if boundary == 'owner' else 'alice')
    top = client.get('/api/gpu-usage/182?hours=4&limit=1').get_json()
    assert top['total'] == 2 and top['truncated'] and len(top['items']) == 1


def test_gpu_run_upgrade_preserves_original_database_and_splits_legacy_gap(tmp_path, monkeypatch):
    path = tmp_path / 'previous.db'
    base = int(time.time() * 1000) - 7300000
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE gpu_procs(id INTEGER PRIMARY KEY AUTOINCREMENT,server_id TEXT,ts_ms INTEGER,'
                     'gpu_index INTEGER,pid INTEGER,user TEXT,gpu_mem INTEGER,type TEXT,cpu_percent REAL,'
                     'mem_percent REAL,cwd TEXT,cmd TEXT)')
        conn.executemany('INSERT INTO gpu_procs(server_id,ts_ms,gpu_index,pid,user,gpu_mem) VALUES (?,?,?,?,?,?)',
                         [('182', base + offset * 1000, 0, 42, owner, mem)
                          for start, owner, mem in [(0, 'alice', 6000), (7200, 'bob', 1000)]
                          for offset in range(start, start + 61, 10)])
    cfg = {'storage_path': str(path), 'storage_interval': 10}
    for _ in range(2):
        assert storage.init_storage(cfg, str(tmp_path))
        items = storage.get_gpu_usage('182')
        assert [(row['user'], row['duration_ms']) for row in items] == [('bob', 60000), ('alice', 60000)]
    backup, = tmp_path.glob('previous.db.bak-*')
    with sqlite3.connect(backup) as conn:
        assert 'run_id' not in {col[1] for col in conn.execute('PRAGMA table_info(gpu_procs)')}
        assert conn.execute('SELECT COUNT(*) FROM gpu_procs').fetchone()[0] == 14
