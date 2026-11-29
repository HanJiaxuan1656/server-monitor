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
    assert storage.init_storage({'storage_path': str(tmp_path / 'monitor.db'),
                                 'storage_interval': 1}, str(tmp_path))


def _insert_gpu_rows(rows):
    storage._execute(
        'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
        'type, cpu_percent, mem_percent, cwd, cmd) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        rows,
    )


def test_gpu_history_keeps_null_and_empty_commands_as_separate_groups(fresh_storage):
    now = int(time.time() * 1000)
    _insert_gpu_rows([
        ('n1', now - 2000, 0, 11, 'alice', 9000, 'graphics', 80, 12, '/null', None),
        ('n1', now - 1000, 0, 11, 'bob', 500, 'compute', 1, 1, '/empty', ''),
        ('n1', now, 0, 11, 'unknown', None, 'compute', None, None, '', None),
    ])

    page = storage.get_gpu_usage_page('n1', hours=1, limit=10)

    assert page['total'] == 2
    assert page['truncated'] is False
    assert [
        (item['samples'], item['last_seen'], item['user'], item['cwd'],
         item['type'], item['last_gpu_mem'], item['peak_gpu_mem'])
        for item in page['items']
    ] == [
        (2, now, 'alice', '/null', 'graphics', 0, 9000),
        (1, now - 1000, 'bob', '/empty', 'compute', 500, 500),
    ]
    assert [item['command'] for item in page['items']] == ['', '']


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
        'samples': 1, 'peak_gpu_mem': 0, 'last_gpu_mem': 0, 'peak_cpu': 0,
        'peak_mem': 0, 'duration_ms': 1000,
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
    assert (item['samples'], item['duration_ms'], item['last_gpu_mem']) == (5, 4000, 0)
    assert (item['peak_gpu_mem'], item['peak_cpu'], item['peak_mem']) == (9000, 80, 12)
