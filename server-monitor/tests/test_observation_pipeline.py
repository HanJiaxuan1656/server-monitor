"""Regressions for the observation -> event and GPU history pipelines."""
import sqlite3
import threading
import time

import pytest

import app as monitor
import monitor_storage as storage
from monitor_parser import parse_server_data


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    for name in ('_active_health', '_alert_pending', '_recovery_pending',
                 '_last_observation', '_history_cache'):
        monkeypatch.setattr(monitor, name, {})
    monkeypatch.setattr(monitor, 'CONFIG', {
        'poll_interval': 1, 'alert_trigger_minutes': 1,
        'cpu_recovery_minutes': 1, 'offline_recovery_minutes': 1,
    })
    monkeypatch.setattr(monitor, 'SERVERS', {'n': {'name': 'test', 'host': 'example.invalid'}})
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    monkeypatch.setattr(storage, '_initialized', False)
    assert storage.init_storage({'storage_path': str(tmp_path / 'observations.db')}, str(tmp_path))


BASE = 1_700_000_000_000


def observe(t, cpu=5, sid='n'):
    sample = {'status': 'offline' if cpu is None else 'online', 'timestamp_ms': BASE + t * 1000,
              'cpu': {'usage': cpu}, 'error': 'synthetic outage'}
    monitor._persist_observation(sid, (sample, t))


def events():
    return [(r['kind'], r['ts_ms'], r['resolved']) for r in storage._execute(
        'SELECT kind, ts_ms, resolved FROM events ORDER BY id', fetch=True)]


def test_gaps_restart_trigger_and_recovery_without_unlocking_existing_warning():
    observe(0, 95)
    observe(900, 95)
    assert events() == []
    for t in range(901, 961):
        observe(t, 95)
    assert events() == [('cpu_usage', BASE + 960000, 0)]
    observe(961)
    observe(1900)
    assert events()[0][2] == 0
    for t in range(1901, 1961):
        observe(t)
    assert events()[0][2] == 1


def test_recovered_online_must_also_have_continuous_observations():
    observe(0, None)
    observe(1)
    observe(900)
    assert events() == [('offline', BASE, 0)]
    for t in range(901, 961):
        observe(t)
    assert events() == [('offline', BASE, 1), ('online', BASE + 960000, 0)]


def test_transient_database_lock_does_not_erase_a_one_probe_outage(monkeypatch):
    connect = storage._connect

    def nonblocking():
        conn = connect()
        conn.execute('PRAGMA busy_timeout=0')
        return conn

    monkeypatch.setattr(storage, '_connect', nonblocking)
    locker = connect()
    try:
        locker.execute('BEGIN IMMEDIATE')
        observe(0, None)
        assert not storage.stats()['available']
        assert events() == []
    finally:
        locker.rollback()
        locker.close()
    observe(30)
    assert events() == [('offline', BASE, 0)]
    assert storage.stats()['available']
    for t in range(31, 91):
        observe(t)
    assert events() == [('offline', BASE, 1), ('online', BASE + 90000, 0)]


def test_maintenance_retries_without_another_probe_and_restores_health(monkeypatch):
    monkeypatch.setattr(monitor, '_collector_thread', threading.current_thread())
    monkeypatch.setattr(monitor, '_collector_tick_mono', time.monotonic())
    monkeypatch.setattr(monitor, 'server_cache', {'n': {'status': 'offline'}})
    with monkeypatch.context() as fail:
        fail.setattr(storage, 'add_event', lambda *a, **kw: None)
        observe(0, None)
    with monitor.app.test_client() as client:
        assert client.get('/api/health').status_code == 503
        monkeypatch.setattr(monitor, '_EVENT_RETRY_INTERVAL', 0.02)
        worker = monitor.start_storage_maintenance()
        try:
            deadline = time.monotonic() + 2
            while not storage.stats()['available'] and time.monotonic() < deadline:
                time.sleep(0.01)
            assert events() == [('offline', BASE, 0)]
            assert client.get('/api/health').status_code == 200
        finally:
            monitor._storage_maintenance_stop.set()
            worker.join(2)


def test_failed_online_event_keeps_first_recovery_time_across_retries():
    observe(0, None)
    storage._execute("CREATE TRIGGER reject_online BEFORE INSERT ON events WHEN NEW.kind = 'online' "
                     "BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
    for t in range(1, 66):
        observe(t)
    assert events() == [('offline', BASE, 0)]
    storage._execute('DROP TRIGGER reject_online')
    observe(66)
    assert events() == [('offline', BASE, 1), ('online', BASE + 61000, 0)]


def test_failed_writes_replay_in_order_including_recovery_and_second_incident():
    storage._execute("CREATE TRIGGER reject_event BEFORE INSERT ON events "
                     "BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
    observe(0, None)
    observe(1, None)
    for t in range(2, 63):
        observe(t)
    observe(63, None)
    assert not storage.stats()['available']
    storage._execute('DROP TRIGGER reject_event')
    storage.retry_pending_events()
    storage.retry_pending_events()
    assert events() == [('offline', BASE, 1), ('online', BASE + 62000, 0),
                        ('offline', BASE + 63000, 0)]
    assert storage.stats()['available']


def test_resource_breach_survives_failed_insert_even_when_next_sample_is_safe(monkeypatch):
    for t in range(60):
        observe(t, 95)
    with monkeypatch.context() as fail:
        fail.setattr(storage, 'add_event', lambda *a, **kw: None)
        observe(60, 95)
        assert not storage.stats()['available']
    observe(61, 10)
    assert events() == [('cpu_usage', BASE + 60000, 0)]


def test_event_id_acknowledgement_does_not_cover_unseen_or_late_rows():
    storage._execute("INSERT INTO events(ts_ms,server_id,level,kind,message) VALUES (?, 'n','warning','test','test')",
                     [(BASE + i,) for i in range(2001)])
    with monitor.app.test_client() as client:
        with client.session_transaction() as session:
            session['csrf_token'] = 'review'
        headers = {'X-CSRF-Token': 'review'}

        def ack(ids):
            return client.post('/api/events/ack', json={'ids': ids}, headers=headers)

        ids = [row['id'] for row in client.get('/api/events?limit=2000').get_json()['events']]
        storage.add_event('n', 'warning', 'offline', 'late')
        assert ack(ids).get_json() == {'acknowledged': 2000}
        assert ack(ids).get_json() == {'acknowledged': 0}
        assert ack([]).get_json() == {'acknowledged': 0}
        for invalid in ([True], [0], [1.5], [2**63], ['1'], None, [1] * 2001):
            assert ack(invalid).status_code == 400
        assert client.post('/api/events/ack', json={}, headers=headers).status_code == 400
        assert client.post('/api/events/ack', headers=headers).status_code == 400
        unread = client.get('/api/events?unread=1').get_json()
        assert unread['unread'] == 2
        assert {row['id'] for row in unread['events']} == {1, 2002}


def test_ack_batches_roll_back_together_if_later_batch_fails():
    storage._execute("INSERT INTO events(ts_ms,server_id,level,kind,message) VALUES (?, 'n','warning','test','test')",
                     [(BASE + i,) for i in range(901)])
    storage._execute("CREATE TRIGGER fail_last BEFORE UPDATE ON events WHEN OLD.id = 901 "
                     "BEGIN SELECT RAISE(ABORT, 'unavailable'); END")
    with pytest.raises(sqlite3.IntegrityError, match='unavailable'):
        storage.ack_events(ids=list(range(1, 902)), raise_on_error=True)
    assert storage.get_events()[1] == 901


CARD = '0, 00000000:01:00.0, NVIDIA Test GPU, 40, 20, 50, 250, 10, 24576, 0'


def parse_card(info, details=''):
    text = ('##S:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n'
            f'##S:gpu_info##\n{info}\n##S:gpu_procs##\n123, 00000000:01:00.0, 10, compute\n'
            f'##S:proc_details##\n{details}\n##S:end##\n')
    return parse_server_data(text, 'n')[0]


@pytest.mark.parametrize('failure', ['NONE', 'UNAVAILABLE', 'broken line', ''])
def test_short_gpu_inventory_failure_preserves_task_but_not_allocation(failure):
    end = int(time.time() * 1000) - 1000
    for t in range(71):
        data = parse_card(failure if t == 35 else CARD)
        data['timestamp_ms'] = end - (70 - t) * 1000
        if t == 35:
            assert not data['gpu_inventory_valid'] and not data['gpus']
            assert monitor.summarize_server('n', monitor.SERVERS['n'], data)['gpu_free'] == 0
        storage.record_sample('n', data, now_mono=t)
    task, = storage.get_gpu_usage('n')
    assert task['duration_ms'] == 70000 and task['samples'] == 8
    assert task['peak_cpu'] is None and task['peak_mem'] is None


def test_explicit_no_devices_and_long_gaps_drop_candidates():
    for marker, t in [('NO_DEVICES', 1), ('UNAVAILABLE', 31)]:
        storage.record_sample('n', parse_card(CARD), now_mono=0)
        missing = parse_card(marker)
        assert missing['gpu_inventory_valid'] is (marker == 'NO_DEVICES')
        storage.record_sample('n', missing, now_mono=t)
        assert not storage._proc_candidates['n'].active


def test_real_zero_and_missing_process_metrics_stay_distinct():
    unknown = parse_card(CARD)
    assert unknown['gpus'][0]['processes'][0]['cpu_percent'] is None
    start = int(time.time() * 1000) - 65000
    for t in range(0, 61, 10):
        data = parse_card(CARD, '123|alice|0|0|/work|train' if t == 20 else '')
        data['timestamp_ms'] = start + t * 1000
        storage.record_sample('n', data, now_mono=t)
    rows = storage._execute('SELECT cpu_percent,mem_percent FROM gpu_procs ORDER BY ts_ms', fetch=True)
    assert [(r['cpu_percent'], r['mem_percent']) for r in rows] == (
        [(None, None)] * 2 + [(0, 0)] + [(None, None)] * 4)
    item, = storage.get_gpu_usage('n')
    assert item['peak_cpu'] == item['peak_mem'] == 0
