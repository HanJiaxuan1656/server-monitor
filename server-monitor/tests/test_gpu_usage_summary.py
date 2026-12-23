"""GPU card-hour aggregation and summary API coverage."""
import json

import pytest

import monitor_storage as storage


@pytest.fixture
def client(monkeypatch):
    import app

    monkeypatch.setitem(app.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(app, 'SERVERS', {'n1': {'name': 'node'}, 'n2': {'name': 'node2'}})
    monkeypatch.setattr(app, '_gpu_usage_cache', {})
    with app.app.test_client() as test_client:
        yield test_client


@pytest.fixture
def fresh_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 1.0)
    for name in ('_proc_candidates', '_last_written', '_event_seen', '_pending_events'):
        monkeypatch.setattr(storage, name, {})
    assert storage.init_storage({'storage_path': str(tmp_path / 'monitor.db'),
                                 'storage_interval': 1}, str(tmp_path))


def _insert_visit(server, gpu, pid, run_id, owner, first, last, memory):
    rows = [(server, first, gpu, pid, owner, memory, 'compute', None, None,
             '', 'task', run_id),
            (server, last, gpu, pid, owner, memory, 'compute', None, None,
             '', 'task', run_id)]
    storage._execute(
        'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
        'type, cpu_percent, mem_percent, cwd, cmd, run_id) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)', rows)


def test_summary_merges_overlapping_visits_per_user_and_gpu(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    start = end - 3_600_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_visit('n1', 0, 101, 1, 'alice', start, start + 1_800_000, 12000)
    _insert_visit('n1', 0, 102, 2, 'alice', start + 900_000, start + 3_000_000, 15000)
    _insert_visit('n1', 0, 103, 3, 'bob', start + 600_000, start + 1_200_000, None)
    _insert_visit('n2', 0, 201, 4, 'alice', start, start + 900_000, 18000)
    storage._execute(
        'INSERT INTO samples (server_id, ts_ms, gpu_json, gpu_util_avg) VALUES (?, ?, ?, ?)',
        [('n1', start + 1000, json.dumps([
            {'index': 0, 'utilization': 60, 'utilization_valid': True}]), 60),
         ('n1', start + 2000, json.dumps([
            {'index': 0, 'utilization': 999, 'utilization_valid': False}]), None)])

    summary = storage.get_usage_summary(('n1',), hours=1, raise_on_error=True)

    users = {item['user']: item for item in summary['users']}
    assert users['alice']['gpu_hours'] == 0.833
    assert users['alice']['task_count'] == 2
    assert users['alice']['peak_process_mem'] == 15000
    assert users['bob']['gpu_hours'] == 0.167
    assert users['bob']['task_count'] == 1
    assert users['bob']['peak_process_mem'] is None
    assert summary['total_tasks'] == 3
    gpu, = summary['gpus']
    assert (gpu['server_id'], gpu['gpu_index']) == ('n1', 0)
    assert gpu['gpu_hours'] == 0.833
    assert gpu['task_count'] == 3
    assert gpu['avg_utilization'] == 60
    assert summary['coverage_note']


def test_summary_uses_real_persisted_metrics_and_confirmation_gate(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    for second in range(61):
        # The same live reading goes through history_values and the real write path.
        data = {'timestamp_ms': end - (60 - second) * 1000, 'gpus': [
            {'index': 0, 'utilization': 0 if second == 0 else 80,
             'utilization_valid': second in (0, 60), 'processes': [
                 {'pid': 101, 'user': 'alice' if second < 60 else 'unknown', 'gpu_memory': 0}]},
            {'index': 1, 'utilization': None, 'processes': [{'pid': 102}] if second else []},
        ]}
        assert storage.record_sample('n1', data, now_mono=second)
    summary = storage.get_usage_summary(('n1',), raise_on_error=True)
    assert summary['total_tasks'] == 1
    assert summary['users'] == [{'user': 'alice', 'task_count': 1, 'gpu_hours': 0.017,
                                 'last_seen': end, 'peak_process_mem': 0}]
    gpu, unconfirmed = summary['gpus']
    assert gpu['avg_utilization'] == 40
    assert gpu['task_count'] == 1
    assert unconfirmed['avg_utilization'] is None
    assert unconfirmed['last_seen'] is None
    assert unconfirmed['task_count'] == 0


def test_summary_skips_invalid_samples_and_respects_explicit_null(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    readings = ['{', 'null', '{}', json.dumps([None, {}, {'index': -1}, {'index': False},
        {'index': 0, 'util': None, 'utilization': 99}, {'index': 0, 'util': 0},
        {'index': 1, 'util': 101}, {'index': 1, 'util': -1}, {'index': 1, 'util': True}])]
    storage._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
                     [('n1', end, reading) for reading in readings])
    summary = storage.get_usage_summary(('n1',), raise_on_error=True)
    assert [gpu['avg_utilization'] for gpu in summary['gpus']] == [0, None]
    assert summary['users'] == []


def test_summary_inclusive_window_keeps_single_observation(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    start = end - 3_600_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_visit('n1', 0, 101, 1, 'alice', start - 60_000, start, 1000)
    _insert_visit('n1', 0, 102, 2, 'unknown', end, end + 60_000, None)
    _insert_visit('n1', 1, 103, 3, 'future', end + 1, end + 90_000, 5000)
    storage._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
                     [('n1', ts, json.dumps([{'index': 0, 'util': value}]))
                      for ts, value in [(start - 1, 0), (start, 90), (end, 70), (end + 1, 0)]])
    summary = storage.get_usage_summary(('n1',), hours=1, raise_on_error=True)
    assert (summary['range_start'], summary['range_end']) == (start, end)
    assert [(row['user'], row['last_seen']) for row in summary['users']] == [
        ('alice', start), ('unknown', end)]
    gpu, = summary['gpus']
    assert gpu['task_count'] == 2 and gpu['gpu_hours'] == 0
    assert gpu['avg_utilization'] == 80


def test_summary_reads_utilization_from_same_snapshot_as_runs(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_visit('n1', 0, 101, 1, 'alice', end - 60_000, end, 1000)
    storage._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
                     ('n1', end, '[{"index": 0, "util": 40}]'))
    read_utilization = storage._usage_utilization

    def concurrent_cleanup(conn, where, params):
        storage._execute('DELETE FROM samples WHERE server_id = ?', ('n1',))
        return read_utilization(conn, where, params)

    monkeypatch.setattr(storage, '_usage_utilization', concurrent_cleanup)
    summary = storage.get_usage_summary(('n1',), raise_on_error=True)
    assert summary['total_tasks'] == 1
    assert summary['gpus'][0]['avg_utilization'] == 40
    assert not storage._execute('SELECT * FROM samples', fetch=True)


def test_summary_counts_pid_reuse_as_distinct_runs(fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    start = end - 3_600_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_visit('n1', 0, 101, 1001, 'alice', start, start + 600_000, 1000)
    _insert_visit('n1', 0, 101, 1002, 'alice', start + 900_000, start + 1_500_000, 2000)

    summary = storage.get_usage_summary(('n1',), hours=1, raise_on_error=True)

    assert summary['users'][0]['task_count'] == 2
    assert summary['users'][0]['gpu_hours'] == 0.333
    assert summary['gpus'][0]['task_count'] == 2


def test_summary_api_scopes_nodes_and_filters_only_ranking(client, fresh_storage, monkeypatch):
    end = 2_000_000_000_000
    start = end - 3_600_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_visit('n1', 0, 101, 1, 'alice', start, start + 900_000, 1000)
    _insert_visit('n1', 0, 102, 2, 'bob', start, start + 1_800_000, 2000)
    _insert_visit('n2', 0, 101, 1, 'alice', start, end, 3000)
    _insert_visit('removed', 1, 101, 1, 'former-user', start, end, 3000)

    url = '/api/usage-summary?hours=1'
    response = client.get(url + '&user=alice')
    assert response.status_code == 200
    summary = response.get_json()
    assert summary['server_id'] is None and summary['user'] == 'alice'
    assert [row['user'] for row in summary['users']] == ['alice']
    assert summary['users'][0]['gpu_hours'] == 1.25
    assert summary['total_tasks'] == 3
    assert [(row['server_id'], row['gpu_hours'], row['task_count']) for row in summary['gpus']] == [
        ('n2', 1, 1), ('n1', 0.5, 2)]
    unfiltered = client.get(url)
    assert 'cache;desc="hit"' in unfiltered.headers['Server-Timing']
    assert len(unfiltered.get_json()['users']) == 2
    assert unfiltered.get_json()['gpus'] == summary['gpus']
    assert client.get(url + '&user=missing').get_json()['users'] == []
    assert client.get(url + '&server_id=n1').get_json()['total_tasks'] == 2
    assert client.get(url + '&server_id=removed').status_code == 404


def test_summary_api_empty_and_unavailable_are_distinct(client, fresh_storage, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    url = '/api/usage-summary?server_id=n1&hours=999'
    assert client.get(url).status_code == 503
    monkeypatch.setattr(storage, '_initialized', True)
    response = client.get(url)
    assert response.status_code == 200
    assert response.json['hours'] == 720
    assert response.json['users'] == response.json['gpus'] == []
    assert client.get('/api/usage-summary?hours=0').json['hours'] == 0.1


def test_summary_api_returns_503_when_storage_fails(client, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('storage unavailable')

    monkeypatch.setattr(storage, 'get_usage_summary', fail)
    assert client.get('/api/usage-summary?server_id=n1').status_code == 503
