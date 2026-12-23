"""GPU 聚合查询的兼容语义与查询计划回归。"""
import sqlite3
import time

import pytest

import monitor_storage as storage


@pytest.fixture
def fresh_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 1.0)
    monkeypatch.setattr(storage, '_proc_candidates', {}, raising=False)
    assert storage.init_storage({'storage_path': str(tmp_path / 'monitor.db'),
                                 'storage_interval': 1}, str(tmp_path))


def _insert_gpu_rows(rows):
    storage._execute(
        'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
        'type, cpu_percent, mem_percent, cwd, cmd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        rows,
    )


def test_gpu_history_merges_pid_rows_even_when_command_changes(fresh_storage):
    """同一 PID 即使被采集成 unknown/端口变化，也只出一行且取最新有效命令。"""
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now - 2000, 0, 11, 'alice', 9000, 'graphics', 80, 12, '/job',
         'ollama runner --port 1111'),
        ('n1', now - 1000, 0, 11, 'unknown', 500, 'compute', 1, 1, '', 'unknown'),
        ('n1', now, 0, 11, 'unknown', None, 'compute', None, None, '', 'ollama runner --port 2222'),
    ])

    page = storage.get_gpu_usage_page('n1', hours=1, limit=10)

    assert page['total'] == 1
    assert page['truncated'] is False
    item = page['items'][0]
    assert (item['samples'], item['last_seen'], item['user'], item['cwd']) == (3, now, 'alice', '/job')
    assert (item['type'], item['last_gpu_mem'], item['peak_gpu_mem']) == ('graphics', None, 9000)
    assert item['command'] == 'ollama runner --port 2222'


@pytest.mark.parametrize('sort', ['time', 'duration'])
def test_gpu_window_filters_before_grouping_and_includes_both_endpoints(fresh_storage, monkeypatch, sort):
    end = 2_000_000_000_000
    start = end - 3_600_000
    monkeypatch.setattr(storage.time, 'time', lambda: end / 1000)
    _insert_gpu_rows([
        ('n1', start - 1, 0, 11, 'old', 9000, 'graphics', 90, 90, '/old', 'old'),
        ('n1', start, 0, 11, 'alice', 512, 'compute', 5, 2, '/job', 'start'),
        ('n1', end, 0, 11, 'alice', 0, 'compute', 3, 1, '/job', 'end'),
        ('n1', end + 1, 0, 11, 'future', 8000, 'graphics', 88, 80, '/future', 'future'),
        ('n1', end + 1_800_000, 0, 22, 'future', 6000, 'compute', 50, 50, '', 'future-only'),
    ])
    page = storage.get_gpu_usage_page('n1', hours=1, limit=1, sort=sort, raise_on_error=True)
    assert page['total'] == 1 and not page['truncated']
    item, = page['items']
    assert (item['pid'], item['first_seen'], item['last_seen']) == (11, start, end)
    assert (item['samples'], item['duration_ms'], item['command']) == (2, 3_600_000, 'end')
    assert (item['peak_gpu_mem'], item['last_gpu_mem'], item['peak_cpu']) == (512, 0, 5)
    assert (item['user'], item['type'], item['cwd']) == ('alice', 'compute', '/job')


def test_gpu_history_aggregation_avoids_window_functions(fresh_storage, monkeypatch):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now, 0, 11, 'alice', 1000, 'compute', 10, 5, '/job', 'train'),
    ])
    statements = []
    execute = storage._execute

    def capture_gpu_query(query, params=(), fetch=False):
        if 'gpu_procs' in query.lower():
            statements.append((query, params))
        return execute(query, params, fetch)

    monkeypatch.setattr(storage, '_execute', capture_gpu_query)

    page = storage.get_gpu_usage_page('n1', hours=1, limit=10)

    assert page['total'] == 1
    assert len(statements) == 1
    query, params = statements[0]
    assert 'OVER (' not in query.upper()
    conn = storage._connect()
    try:
        plan = [row['detail'].upper() for row in conn.execute(
            'EXPLAIN QUERY PLAN ' + query, params,
        )]
    finally:
        conn.close()
    assert sum('IDX_GPU_PROCS_SERVER_TS' in step for step in plan) == 1
    assert sum('TEMP B-TREE' in step for step in plan) <= 2


def test_gpu_history_can_distinguish_read_errors_from_empty_pages(fresh_storage, monkeypatch):
    assert storage.get_gpu_usage_page('n1', raise_on_error=True) == {
        'items': [], 'total': 0, 'truncated': False,
    }

    def broken_read(*args, **kwargs):
        raise sqlite3.OperationalError('read failed')

    monkeypatch.setattr(storage, '_execute', broken_read)
    assert storage.get_gpu_usage_page('n1') == {
        'items': [], 'total': 0, 'truncated': False,
    }
    with pytest.raises(sqlite3.OperationalError, match='read failed'):
        storage.get_gpu_usage_page('n1', raise_on_error=True)


def test_gpu_history_selects_latest_negative_timestamp(fresh_storage, monkeypatch):
    monkeypatch.setattr(storage.time, 'time', lambda: 100.0)
    _insert_gpu_rows([
        ('n1', -2000, 0, 11, 'new', 1000, 'graphics', 2, 3, '/new', 'a'),
        ('n1', -3000, 0, 11, 'old', 9000, 'compute', 80, 12, '/old', 'a'),
    ])

    item = storage.get_gpu_usage_page('n1', hours=1)['items'][0]

    assert (item['user'], item['cwd'], item['type']) == ('new', '/new', 'graphics')
    assert (item['first_seen'], item['last_seen'], item['last_gpu_mem']) == (-3000, -2000, 1000)


@pytest.mark.parametrize('metadata', [(None, None, None), ('', '', ''), ('unknown', '', 'compute')])
def test_gpu_history_normalizes_all_invalid_metadata(fresh_storage, metadata):
    now = int(time.time() * 1000)
    user, cwd, kind = metadata
    _insert_gpu_rows([
        ('n1', now, 0, 11, user, None, kind, None, None, cwd, 'a'),
    ])

    assert storage.get_gpu_usage_page('n1')['items'] == [{
        'gpu_index': 0, 'pid': 11, 'command': 'a', 'user': 'unknown',
        'cwd': '', 'type': 'compute', 'first_seen': now, 'last_seen': now,
        'samples': 1, 'peak_gpu_mem': None, 'last_gpu_mem': None, 'peak_cpu': None,
        'peak_mem': None, 'duration_ms': 0,
    }]


def test_gpu_history_selects_valid_metadata_independently(fresh_storage):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now - 4000, 0, 11, 'alice', 9000, 'graphics', 80, 12, '/old', 'a'),
        ('n1', now - 3000, 0, 11, None, 6000, None, None, -2, '/new', 'a'),
        ('n1', now - 2000, 0, 11, 'bob', 5000, None, -1, None, None, 'a'),
        ('n1', now - 1000, 0, 11, 'unknown', 3000, 'video', 20, 2, '', 'a'),
        ('n1', now, 0, 11, '', None, 'compute', None, None, None, 'a'),
    ])

    item = storage.get_gpu_usage_page('n1')['items'][0]

    assert (item['user'], item['cwd'], item['type']) == ('bob', '/new', 'video')
    assert (item['samples'], item['duration_ms'], item['last_gpu_mem']) == (5, 4000, None)
    assert (item['peak_gpu_mem'], item['peak_cpu'], item['peak_mem']) == (9000, 80, 12)


def test_gpu_history_sort_by_duration_descending(fresh_storage):
    """sort=duration 时按持续时长倒序，与默认按结束时间倒序不同。"""
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        # PID 11：最新结束，但只持续 2 秒
        ('n1', now - 2000, 0, 11, 'alice', 1000, 'compute', 10, 5, '/a', 'short'),
        ('n1', now, 0, 11, 'alice', 1000, 'compute', 10, 5, '/a', 'short'),
        # PID 22：结束较早，但持续 10 秒
        ('n1', now - 10000, 0, 22, 'bob', 2000, 'compute', 20, 5, '/b', 'long'),
        ('n1', now, 0, 22, 'bob', 2000, 'compute', 20, 5, '/b', 'long'),
    ])

    by_time = storage.get_gpu_usage_page('n1', sort='time')['items']
    by_duration = storage.get_gpu_usage_page('n1', sort='duration')['items']

    assert {x['pid'] for x in by_time} == {11, 22}
    assert {x['pid'] for x in by_duration} == {11, 22}
    assert [x['pid'] for x in by_duration] == [22, 11]
    assert by_duration[0]['duration_ms'] > by_duration[1]['duration_ms']
    # 非法 sort 回退为时间倒序
    assert {x['pid'] for x in storage.get_gpu_usage_page('n1', sort='bogus')['items']} == {11, 22}
