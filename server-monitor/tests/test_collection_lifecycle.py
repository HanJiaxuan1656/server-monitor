"""Collection submission, cancellation, freshness and health regressions."""
import threading
from concurrent.futures import Future

import pytest
import app as monitor


class PendingPool:
    def __init__(self):
        self.jobs = []

    def submit(self, fn, sid):
        future = Future()
        self.jobs.append((fn, sid, future))
        return future


@pytest.fixture
def state(monkeypatch):
    for name in ('server_cache', 'history_cache', 'prev_samples', 'static_cache',
                 'last_probe_mono', '_inflight', '_inflight_started', '_last_submit',
                 '_collection_tasks', '_last_success_mono'):
        monkeypatch.setattr(monitor, name, {}, raising=False)
    monkeypatch.setattr(monitor, '_stalled_reported', set())
    monkeypatch.setattr(monitor, '_collector_stop', threading.Event(), raising=False)
    monkeypatch.setattr(monitor, '_collector_thread', None, raising=False)
    monkeypatch.setattr(monitor, '_collector_started_mono', 100.0, raising=False)
    monkeypatch.setattr(monitor, '_collector_tick_mono', 100.0, raising=False)
    monkeypatch.setattr(monitor, 'SERVERS', {'n1': {'name': 'N1', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, 'CONFIG', {'poll_interval': 1, 'offline_retry_interval': 30})
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(monitor, '_refresh_limiter', monitor.SlidingWindowLimiter())
    monkeypatch.setattr(monitor.time, 'monotonic', lambda: 100.0)
    pool = PendingPool()
    monkeypatch.setattr(monitor, '_get_collector_pool', lambda: pool)
    return pool


def test_refresh_accepts_without_entering_collection_or_waiting_for_node_lock(state, monkeypatch):
    monkeypatch.setattr(monitor, 'collect_server_data',
                        lambda sid: pytest.fail('HTTP thread must not collect'))
    lock = monitor._get_server_lock('n1')
    with lock, monitor.app.test_client() as client:
        with client.session_transaction() as session:
            session['csrf_token'] = 'fixed'
        response = client.post('/api/server/n1/refresh', headers={'X-CSRF-Token': 'fixed'})
    assert response.status_code == 202
    assert response.get_json()['refresh']['state'] == 'queued'
    assert len(state.jobs) == 1


def test_summary_idle_detail_and_accepted_probe_share_service_instance(state):
    with monitor.app.test_client() as client:
        summary = client.get('/api/servers').get_json()['n1']
        idle = client.get('/api/server/n1').get_json()
        with client.session_transaction() as session:
            session['csrf_token'] = 'fixed'
        accepted = client.post('/api/server/n1/refresh', headers={'X-CSRF-Token': 'fixed'}).get_json()
        queued = client.get('/api/server/n1').get_json()
    assert idle.get('instance_id')
    assert summary['instance_id'] == idle['instance_id'] == accepted['instance_id'] == queued['instance_id']
    assert idle['refresh']['id'] == 0 and queued['refresh']['id'] == 1


def test_background_and_forced_submission_reuse_the_same_task(state):
    assert monitor.collector_tick(100.0) == ['n1']
    first = monitor.submit_collection('n1', force=True)
    again = monitor.submit_collection('n1', force=True)
    assert first['id'] == again['id']
    assert len(state.jobs) == 1


def test_queued_work_is_not_reported_as_running_timeout(state, monkeypatch):
    monitor.collector_tick(100.0)
    closed = []
    monkeypatch.setattr(monitor, '_close_ssh_client', closed.append)
    monitor._drain_inflight(1000.0)
    assert closed == []
    assert monitor._collection_tasks['n1']['state'] == 'queued'


def test_running_timeout_is_visible_once_and_does_not_release_the_slot(state, monkeypatch):
    task = monitor.submit_collection('n1', force=True)
    monitor._inflight_started['n1'] = 100.0
    monitor._collection_tasks['n1']['state'] = 'running'
    closed = []
    monkeypatch.setattr(monitor, '_close_ssh_client', closed.append)
    monkeypatch.setattr(monitor.storage, 'add_event', lambda *a, **kw: None)
    monitor._drain_inflight(146.0)
    monitor._drain_inflight(147.0)
    assert closed == ['n1']
    assert monitor.server_cache['n1']['status'] == 'offline'
    assert monitor._collection_tasks['n1']['state'] == 'timed_out'
    assert monitor.submit_collection('n1', force=True)['id'] == task['id']
    assert len(state.jobs) == 1


def test_completion_watermark_survives_next_submission(state, monkeypatch):
    monkeypatch.setattr(monitor, 'collect_server_data', lambda sid: {'status': 'offline'})
    first = monitor.submit_collection('n1', force=True)
    fn, sid, future = state.jobs[0]
    future.set_result(fn(sid))
    monitor._drain_inflight(101.0)
    following = monitor.submit_collection('n1', force=True, now=102.0)
    assert following['id'] > first['id']
    assert following['completed_id'] >= first['id']


def test_force_refresh_after_finished_work_queues_a_new_task_without_waiting_for_tick(state, monkeypatch):
    monkeypatch.setattr(monitor, 'collect_server_data', lambda sid: {'status': 'online'})
    first = monitor.submit_collection('n1', force=True)
    fn, sid, future = state.jobs[0]
    future.set_result(fn(sid))
    following = monitor.submit_collection('n1', force=True)
    assert following['id'] > first['id']
    assert following['state'] == 'queued'
    assert following['completed_id'] == first['id']


def test_timeout_watermark_waits_until_offline_snapshot_is_published(state, monkeypatch):
    first = monitor.submit_collection('n1', force=True)
    monitor._inflight_started['n1'] = 100.0
    monitor._collection_tasks['n1']['state'] = 'running'
    observed = []
    original = monitor._record_future_failure
    def publish(sid, exc):
        observed.append(monitor._refresh_metadata(sid)['completed_id'])
        original(sid, exc)
    monkeypatch.setattr(monitor, '_record_future_failure', publish)
    monkeypatch.setattr(monitor, '_close_ssh_client', lambda sid: None)
    monkeypatch.setattr(monitor.storage, 'add_event', lambda *a, **kw: None)
    monitor._drain_inflight(146)
    assert observed == [0]
    assert monitor._refresh_metadata('n1')['completed_id'] == first['id']
    assert monitor.server_cache['n1']['status'] == 'offline'


def test_health_reports_dead_collector_and_never_discloses_database_path(state, monkeypatch):
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': True, 'path': 'private.db'})
    with monitor.app.test_client() as client:
        response = client.get('/api/health')
    assert response.status_code == 503
    assert response.get_json()['status'] == 'degraded'
    assert 'private.db' not in response.get_data(as_text=True)


def test_offline_node_does_not_make_a_working_collector_unhealthy(state, monkeypatch):
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(monitor, '_collector_thread', Alive())
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': True})
    monitor.server_cache['n1'] = {'status': 'offline'}
    with monitor.app.test_client() as client:
        response = client.get('/api/health')
    assert response.status_code == 200
    assert response.get_json()['nodes']['offline'] == 1


def test_freshness_uses_monotonic_age_and_blocks_stale_gpu_allocation(state):
    monitor._last_success_mono['n1'] = 50.0
    monitor.server_cache['n1'] = {
        'status': 'online', 'timestamp_ms': 1, 'gpus': [{
            'index': 0, 'name': 'GPU', 'utilization': 0, 'temperature': 40,
            'memory_used': 0, 'memory_total': 100, 'processes': [],
            'utilization_valid': True, 'memory_valid': True, 'free': True,
        }], 'cpu': {}, 'memory': {}, 'network': {},
    }
    with monitor.app.test_client() as client:
        detail = client.get('/api/server/n1').get_json()
        summary = client.get('/api/servers').get_json()['n1']
    assert detail['stale'] is True
    assert detail['sample_age_seconds'] == 50
    assert detail['gpus'][0]['free'] is False
    assert summary['gpu_free'] == 0
    assert summary['gpus_brief'][0]['allocation_state'] == 'unknown'


def test_late_success_cannot_replace_a_timeout_snapshot(state, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    class DelayedOutput:
        def read(self):
            entered.set()
            assert release.wait(2)
            return b'synthetic'
    class Client:
        def exec_command(self, command, timeout):
            return None, DelayedOutput(), None
    monkeypatch.setattr(monitor, 'get_ssh_client', lambda sid: Client())
    monkeypatch.setattr(monitor, 'build_collect_cmd', lambda **kw: ('synthetic', 'nonce'))
    monkeypatch.setattr(monitor, 'parse_server_data', lambda *a, **kw: (
        {'status': 'online', 'timestamp': '00:00:00', 'timestamp_ms': 1000,
         'cpu': {}, 'memory': {}, 'network': {}, 'gpus': []}, {}, {}))
    monkeypatch.setattr(monitor, '_close_ssh_client', lambda sid: None)
    monkeypatch.setattr(monitor.storage, 'add_event', lambda *a, **kw: None)
    recorded = []
    monkeypatch.setattr(monitor.storage, 'record_sample', lambda *a: recorded.append(a))
    monitor.submit_collection('n1', force=True)
    fn, sid, future = state.jobs[0]
    worker = threading.Thread(target=lambda: future.set_result(fn(sid)))
    worker.start()
    try:
        assert entered.wait(2)
        monitor._drain_inflight(146.0)
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert monitor.server_cache['n1']['status'] == 'offline'
    assert recorded == []
    assert monitor.history_cache == {}


def test_cancelled_connection_never_executes_a_command_after_it_opens(state, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    commands = []
    class Client:
        def exec_command(self, *args, **kwargs):
            commands.append(args)
            raise RuntimeError('cancelled connection should not execute')
    def delayed_client(sid):
        entered.set()
        assert release.wait(2)
        return Client()
    monkeypatch.setattr(monitor, 'get_ssh_client', delayed_client)
    monkeypatch.setattr(monitor, 'build_collect_cmd', lambda **kw: ('synthetic', 'nonce'))
    monkeypatch.setattr(monitor, '_close_ssh_client', lambda sid: None)
    monkeypatch.setattr(monitor.storage, 'add_event', lambda *a, **kw: None)
    monitor.submit_collection('n1', force=True)
    fn, sid, future = state.jobs[0]
    worker = threading.Thread(target=lambda: future.set_result(fn(sid)))
    worker.start()
    try:
        assert entered.wait(2)
        monitor._drain_inflight(146)
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert commands == []


@pytest.mark.parametrize('age,stale', [(44.9, False), (45, False), (45.1, True)])
def test_loading_startup_grace_boundary(state, age, stale):
    assert monitor._freshness('n1', None, now=100 + age)['stale'] is stale


def test_transient_tick_failure_does_not_end_collector_loop(state, monkeypatch):
    calls = []
    def tick():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('transient')
        monitor._collector_stop.set()
    monkeypatch.setattr(monitor, 'collector_tick', tick)
    monitor.background_collector()
    assert len(calls) == 2
    assert monitor._collector_tick_mono == 100


def test_starting_collector_twice_returns_same_thread(state, monkeypatch):
    entered = threading.Event()
    def hold():
        entered.set()
        monitor._collector_stop.wait(2)
    monkeypatch.setattr(monitor, 'background_collector', hold)
    first = monitor.start_background_collector()
    try:
        assert entered.wait(2)
        assert monitor.start_background_collector() is first
    finally:
        monitor._collector_stop.set()
        first.join(2)
    assert not first.is_alive()


def test_first_sample_grace_is_45_seconds_even_with_a_long_poll_interval(state):
    monitor.CONFIG['poll_interval'] = 60
    assert monitor._freshness('n1', None, now=146)['stale'] is True


def test_online_cache_without_a_success_clock_cannot_remain_fresh_forever(state):
    assert monitor._freshness('n1', {'status': 'online'}, now=146)['stale'] is True


def test_summary_unknown_gpu_scalars_are_null_and_preserve_temperature_validity(state):
    cached = {
        'status': 'online', 'cpu': {}, 'memory': {}, 'network': {},
        'gpus': [{'index': 0, 'name': 'GPU', 'utilization': 0, 'temperature': 0,
                  'memory_used': 0, 'memory_total': 0, 'utilization_valid': False,
                  'temperature_valid': False, 'memory_valid': False, 'processes': []}],
    }
    summary = monitor.summarize_server('n1', monitor.SERVERS['n1'], cached)
    gpu = summary['gpus_brief'][0]
    assert gpu['temperature_valid'] is False
    assert all(gpu[key] is None for key in ('utilization', 'temperature', 'memory_used', 'memory_total'))
    assert gpu['allocation_state'] == 'unknown'
    assert summary['gpu_free'] == 0


def test_worker_failure_is_published_before_completion_watermark(state, monkeypatch):
    def fail(node):
        raise RuntimeError('unexpected collection failure')
    monkeypatch.setattr(monitor, 'collect_server_data', fail)
    monkeypatch.setattr(monitor.storage, 'add_event', lambda *a, **kw: None)
    accepted = monitor.submit_collection('n1', force=True)
    fn, sid, future = state.jobs[0]
    future.set_result(fn(sid))
    with monitor.app.test_client() as client:
        detail = client.get('/api/server/n1').get_json()
    assert detail['refresh']['completed_id'] == accepted['id']
    assert detail['status'] == 'offline'
    assert 'unexpected collection failure' in detail['error']


def test_detail_never_combines_an_old_snapshot_with_a_new_completion_watermark(state, monkeypatch):
    monitor.server_cache['n1'] = {'status': 'offline', 'error': 'previous failure'}
    def completed_during_read(sid):
        monitor.server_cache[sid] = {'status': 'online', 'timestamp_ms': 8000, 'gpus': []}
        return {'id': 8, 'state': 'completed', 'completed_id': 8}
    monkeypatch.setattr(monitor, '_refresh_metadata', completed_during_read)
    detail = monitor._detail_payload('n1')
    assert detail['refresh']['completed_id'] == 8
    assert detail['status'] == 'online'
    assert detail['timestamp_ms'] == 8000


@pytest.mark.parametrize('heartbeat_age,storage_available', [(5.1, True), (0, False)])
def test_health_degrades_for_old_heartbeat_or_storage_failure(state, monkeypatch, heartbeat_age, storage_available):
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(monitor, '_collector_thread', Alive())
    monkeypatch.setattr(monitor, '_collector_tick_mono', 100 - heartbeat_age)
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': storage_available})
    with monitor.app.test_client() as client:
        response = client.get('/api/health')
    assert response.status_code == 503
    assert response.get_json()['status'] == 'degraded'


def test_shutdown_cancels_queued_work_closes_transports_and_waits_with_a_bound(state, monkeypatch):
    monitor.submit_collection('n1', force=True)
    future = state.jobs[0][2]
    future.set_running_or_notify_cancel()
    actions = []
    class Pool:
        def shutdown(self, **options):
            actions.append(('shutdown', options))
    monkeypatch.setattr(monitor, '_collector_pool', Pool())
    monkeypatch.setattr(monitor.ssh_manager, 'close_all', lambda: actions.append(('close',)))
    monkeypatch.setattr(monitor, 'wait_for_futures',
                        lambda futures, timeout: actions.append(('wait', list(futures), timeout)),
                        raising=False)
    monitor.shutdown_resources()
    assert monitor._collector_stop.is_set()
    assert monitor._collection_tasks['n1']['cancelled']
    assert ('wait', [future], 6) in actions
    assert actions.index(('close',)) < actions.index(('wait', [future], 6))
    assert ('shutdown', {'wait': False, 'cancel_futures': True}) in actions


def test_health_detects_write_unavailability_even_if_storage_is_initialized(state, monkeypatch):
    class Alive:
        def is_alive(self):
            return True
    monkeypatch.setattr(monitor, '_collector_thread', Alive())
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': True, 'available': False})
    with monitor.app.test_client() as client:
        response = client.get('/api/health')
    assert response.status_code == 503
    assert response.get_json()['storage'] == {'enabled': True, 'available': False}


def test_pending_migration_prevents_collection_startup(state, monkeypatch):
    monkeypatch.setattr(monitor.storage, 'init_storage', lambda *a: None)
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': False, 'migration_pending': True})
    monkeypatch.setattr(monitor, 'start_storage_maintenance', lambda: pytest.fail('migration not complete'))
    with pytest.raises(RuntimeError, match='迁移未完成'):
        monitor._start_persistence()


def test_regular_storage_failure_still_allows_live_collection(state, monkeypatch):
    monkeypatch.setattr(monitor.storage, 'init_storage', lambda *a: None)
    monkeypatch.setattr(monitor.storage, 'stats', lambda: {'enabled': False, 'migration_pending': False})
    assert monitor._start_persistence() is None
