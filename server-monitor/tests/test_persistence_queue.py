"""Slow storage must not stall live collection or fabricate observation continuity."""
import io
import threading

import pytest

import app as monitor
import monitor_storage as storage
from monitor_persistence import PersistenceQueue


def test_blocked_database_cannot_timeout_a_successful_probe(tmp_path, monkeypatch):
    assert storage.init_storage({'storage_path': str(tmp_path / 'blocked.db')}, str(tmp_path))
    monkeypatch.setattr(monitor, 'SERVERS', {'n1': {'name': 'N1', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, 'CONFIG', {'poll_interval': 1})
    for name in ('server_cache', 'static_cache', 'prev_samples', 'history_cache',
                 '_active_health', '_alert_pending', '_recovery_pending'):
        monkeypatch.setattr(monitor, name, {})
    output = (b'##S:test:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n'
              b'##S:test:end##\n')
    monkeypatch.setattr(monitor, 'build_collect_cmd', lambda **kw: ('sample', 'test'))
    monkeypatch.setattr(monitor, 'get_ssh_client', lambda sid: type('Client', (), {
        'exec_command': lambda *a, **kw: (None, io.BytesIO(output), None)})())
    entered, finished = threading.Event(), threading.Event()
    connect = storage._connect
    def observed_connect():
        entered.set()
        return connect()
    monkeypatch.setattr(storage, '_connect', observed_connect)
    locker = connect()
    locker.execute('BEGIN IMMEDIATE')
    writer = monitor.start_persistence_worker()
    errors = []
    def probe():
        try:
            monitor.submit_collection('n1', force=True)
            monitor._inflight['n1'].result(timeout=2)
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished.set()
    thread = threading.Thread(target=probe)
    try:
        thread.start()
        assert entered.wait(2)
        assert finished.wait(1), 'the probe completion must not await SQLite'
        assert not errors
        assert monitor.server_cache['n1']['status'] == 'online'
        assert monitor._refresh_metadata('n1')['state'] == 'completed'
        monitor._drain_inflight(monitor.time.monotonic() + 46)
        assert monitor.server_cache['n1']['status'] == 'online'
        # A second successful SSH sample must publish while the first is blocked.
        monitor.submit_collection('n1', force=True)
        monitor._inflight['n1'].result(timeout=1)
        assert monitor._refresh_metadata('n1')['completed_id'] == 2
    finally:
        locker.rollback()
        locker.close()
        thread.join(3)
        assert writer.close(timeout=5)
    assert storage.stats()['samples'] >= 1


def test_healthy_metric_recovery_does_not_take_a_database_write_lock(tmp_path, monkeypatch):
    assert storage.init_storage({'storage_path': str(tmp_path / 'healthy.db')}, str(tmp_path))
    locker = storage._connect()
    locker.execute('BEGIN IMMEDIATE')
    done = threading.Event()
    result = []
    thread = threading.Thread(target=lambda: (result.append(storage.resolve_event('n1', 'cpu_usage')), done.set()))
    try:
        thread.start()
        assert done.wait(1), 'no unresolved event means no UPDATE and no writer lock'
        assert result == [0]
    finally:
        locker.rollback()
        locker.close()
        thread.join(6)


@pytest.mark.parametrize('blocked_kind', ['sample', 'event'])
def test_timeout_publication_never_waits_for_storage(tmp_path, monkeypatch, blocked_kind):
    from concurrent.futures import Future
    assert storage.init_storage({'storage_path': str(tmp_path / 'timeout.db')}, str(tmp_path))
    monkeypatch.setattr(monitor, 'SERVERS', {'n1': {'name': 'N1', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, '_close_ssh_client', lambda sid: None)
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    def blocked(*args, **kwargs):
        entered.set()
        release.wait(5)
    monkeypatch.setattr(storage, 'record_sample' if blocked_kind == 'sample' else 'add_event', blocked)
    writer = monitor.start_persistence_worker()
    if blocked_kind == 'sample':
        monitor._submit_observation('n1', {'status':'online', 'timestamp':'00:00:00',
            'timestamp_ms':100000, 'cpu':{}, 'memory':{}, 'gpus':[]}, 100)
        assert entered.wait(2)
    future = Future()
    monitor._inflight['n1'] = future
    monitor._inflight_started['n1'] = 100
    monitor._collection_tasks['n1'] = {'id':1, 'state':'running', 'completed_id':0}
    thread = threading.Thread(target=lambda: (monitor._drain_inflight(146), done.set()))
    try:
        thread.start()
        assert done.wait(1), 'the scheduler must not write the offline warning itself'
        assert monitor.server_cache['n1']['status'] == 'offline'
        assert monitor._refresh_metadata('n1')['completed_id'] == 1
    finally:
        release.set()
        thread.join(3)
        future.cancel()
        assert writer.close(timeout=5)


def test_queue_keeps_per_node_order_and_drains_on_close():
    entered, release, other_done = threading.Event(), threading.Event(), threading.Event()
    processed, resets = [], []
    def process(key, value):
        if (key, value) == ('slow', 0):
            entered.set()
            assert release.wait(3)
        processed.append((key, value))
        if key == 'other':
            other_done.set()
    queue = PersistenceQueue(process, resets.append, workers=2)
    try:
        queue.submit('slow', 0)
        assert entered.wait(1)
        for i in range(1, 4):
            assert queue.submit('slow', i)
        assert queue.submit('other', 99)
        assert other_done.wait(1), 'one blocked node cannot block the other worker'
        assert not queue.close(timeout=0.01)
        assert not queue.submit('other', 100)
    finally:
        release.set()
        assert queue.close(timeout=3)
    assert [value for key, value in processed if key == 'slow'] == [0, 1, 2, 3]
    assert resets == []


def test_queue_overflow_resets_continuity_before_the_latest_sample():
    entered, release = threading.Event(), threading.Event()
    processed = []
    def process(key, value):
        if value == 0:
            entered.set()
            assert release.wait(3)
        processed.append(value)
    queue = PersistenceQueue(process, lambda key: processed.append('reset'), workers=1, max_pending=2)
    try:
        queue.submit('n1', 0)
        assert entered.wait(1)
        for value in (1, 2, 3):
            assert queue.submit('n1', value)
    finally:
        release.set()
        assert queue.close(timeout=3)
    assert processed == [0, 'reset', 3]


def test_async_alert_gate_uses_observation_time_instead_of_write_delay(tmp_path, monkeypatch):
    assert storage.init_storage({'storage_path': str(tmp_path / 'clock.db')}, str(tmp_path))
    monkeypatch.setattr(monitor, 'CONFIG', {'alert_trigger_minutes': 1})
    monkeypatch.setattr(monitor, '_active_health', {})
    monkeypatch.setattr(monitor, '_alert_pending', {})
    monkeypatch.setattr(monitor, '_recovery_pending', {})
    entered, release = threading.Event(), threading.Event()
    original = storage.record_sample
    def blocked(*args, **kw):
        entered.set()
        assert release.wait(3)
        return original(*args, **kw)
    monkeypatch.setattr(storage, 'record_sample', blocked)
    writer = monitor.start_persistence_worker()
    hot = {'status':'online', 'timestamp_ms':100000, 'cpu':{'usage':99}}
    monitor._submit_observation('n1', hot, 100)
    assert entered.wait(1)
    monitor._submit_observation('n1', hot, 130)
    monitor._submit_observation('n1', hot, 159)
    release.set()
    assert writer.close(timeout=3)
    assert storage.get_events()[0] == []
    assert monitor._alert_pending[('n1', 'cpu_usage')] == 100
