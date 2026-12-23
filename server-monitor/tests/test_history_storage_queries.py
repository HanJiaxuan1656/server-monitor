"""历史抽样只读取最终宽行，并保持同一 SQLite 读快照。"""
import json
import sqlite3

import pytest

import monitor_storage as storage


@pytest.fixture
def history_db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    assert storage.init_storage({'storage_path': str(tmp_path / 'history.db')}, str(tmp_path))
    now = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: now / 1000)
    return now


def _insert(rows):
    storage._execute(
        'INSERT INTO samples (server_id, ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json, gpu_util_avg) '
        'VALUES (?, ?, ?, 20, 30, 40, ?, ?)',
        [(*row, storage._legacy_gpu_average(row[-1])) for row in rows],
    )


def _observe_connections(monkeypatch, on_ids=None, variable_limit=None, fail_wide=False):
    opened = []

    class ObservedConnection(sqlite3.Connection):
        closed = False

        def execute(self, sql, parameters=(), /):
            # Connection.setlimit is only available on Python 3.11+. Enforce
            # the same binding cap at this boundary on every supported Python.
            if variable_limit is not None and len(parameters) > variable_limit:
                raise sqlite3.OperationalError('too many SQL variables')
            if fail_wide and 'SELECT' in sql.upper() and 'gpu_json' in sql:
                raise sqlite3.OperationalError('wide-row read failed')
            cursor = super().execute(sql, parameters)
            if on_ids is not None and sql.lstrip().upper().startswith('SELECT ID,TS_MS,CPU,MEM,GPU_UTIL_AVG FROM SAMPLES'):
                on_ids()
            return cursor

        def close(self):
            self.closed = True
            super().close()

    def connect():
        conn = sqlite3.connect(storage._DB_PATH, timeout=5, factory=ObservedConnection)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        opened.append(conn)
        return conn

    monkeypatch.setattr(storage, '_connect', connect)
    return opened


def test_dense_history_decodes_only_the_selected_120_points(history_db, monkeypatch):
    now = history_db
    _insert([('n1', now - 200_000 + i * 10, i % 101, '[{"index":0,"util":42}]')
             for i in range(20_001)])
    _insert([('other', now, -1, '[]'), ('n1', now - 4_000_000, -2, '[]')])
    decoded = []
    loads = json.loads

    def count_decode(value):
        decoded.append(value)
        return loads(value)

    monkeypatch.setattr(storage.json, 'loads', count_decode)
    page = storage.get_history_page('n1', hours=1, limit=30_000)

    assert page['total'] == 20_001
    assert len(page['points']) == 120
    assert len(decoded) == 120
    assert page['points'][0]['cpu'] == 0
    assert page['points'][-1]['cpu'] == 20_000 % 101
    assert max(point['cpu'] for point in page['points']) == 100
    assert page['points'][0]['ts_ms'] == now - 200_000
    assert page['points'][-1]['ts_ms'] == now
    assert all(point['gpus'] == [{'index': 0, 'util': 42}] for point in page['points'])
    assert all('id' not in point and 'gpu_json' not in point for point in page['points'])


@pytest.mark.parametrize('limit,max_points,expected', [
    (10, 10, [2, 4, 1, 3, 5]),
    (10, 3, [2, 1, 5]),
    (3, 2, [1, 5]),
    (3, 10, [1, 3, 5]),
    (10, 1, [5]),
    (10, 0, [5]),
    (1, 10, [5]),
    (0, 10, []),
])
def test_history_sampling_preserves_latest_limit_ties_and_row_order(
        history_db, limit, max_points, expected):
    now = history_db
    _insert([('n1', now - 1000, 1, '[]'), ('n1', now - 3000, 2, '[]'),
             ('n1', now - 1000, 3, '[]'), ('n1', now - 2000, 4, '[]'),
             ('n1', now, 5, '[]')])

    page = storage.get_history_page('n1', hours=1, limit=limit, max_points=max_points)

    assert page['total'] == min(limit, 5)
    assert [point['cpu'] for point in page['points']] == expected
    assert [point['ts_ms'] for point in page['points']] == sorted(
        point['ts_ms'] for point in page['points'])


def test_history_empty_uninitialized_and_bad_json_keep_safe_values(history_db, monkeypatch):
    empty = storage.get_history_page('missing', raise_on_error=True)
    assert empty['points'] == [] and empty['total'] == 0
    assert empty['start_ms'] < empty['end_ms'] == history_db
    _insert([('n1', history_db - 2, 1, 'broken'), ('n1', history_db - 1, 2, ''),
             ('n1', history_db, 3, '[{"util":7}]')])
    page = storage.get_history_page('n1')
    assert [point['gpus'] for point in page['points']] == [[], [], [{'util': 7}]]
    monkeypatch.setattr(storage, '_initialized', False)
    assert storage.get_history_page('n1') == empty
    with pytest.raises(RuntimeError, match='unavailable'):
        storage.get_history_page('n1', raise_on_error=True)


def test_large_response_batches_selected_ids_below_sqlite_variable_limit(history_db, monkeypatch):
    _insert([('n1', history_db - 1500 + i, i, '[]') for i in range(1501)])
    opened = _observe_connections(monkeypatch, variable_limit=999)

    page = storage.get_history_page('n1', limit=2000, max_points=1200, raise_on_error=True)

    assert page['total'] == 1501
    assert len(page['points']) == 1200
    assert (page['points'][0]['cpu'], page['points'][-1]['cpu']) == (0, 1500)
    assert len(opened) == 1
    assert opened[0].closed


def test_history_ids_and_full_rows_share_a_read_snapshot(history_db, monkeypatch):
    _insert([('n1', history_db - 1, 1, '[{"util":1}]'),
             ('n1', history_db, 2, '[{"util":2}]')])

    def replace_rows_after_id_select():
        writer = sqlite3.connect(storage._DB_PATH, timeout=1)
        try:
            writer.execute('DELETE FROM samples WHERE cpu = 1')
            writer.execute('UPDATE samples SET cpu = 99, gpu_json = ?', ('[]',))
            writer.commit()
        finally:
            writer.close()

    opened = _observe_connections(monkeypatch, on_ids=replace_rows_after_id_select)
    page = storage.get_history_page('n1', raise_on_error=True)

    assert page['total'] == 2
    assert [point['cpu'] for point in page['points']] == [1, 2]
    assert [point['gpus'] for point in page['points']] == [[{'util': 1}], [{'util': 2}]]
    assert len(opened) == 1
    assert opened[0].closed


def test_three_day_history_includes_early_peak_at_one_second_storage(history_db, monkeypatch):
    import app as monitor
    now = history_db
    monkeypatch.setattr(storage, '_SAMPLE_INTERVAL', 1)
    monkeypatch.setattr(monitor, 'SERVERS', {'n1': {'name': 'N1', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, 'CONFIG', {'poll_interval': 1, 'storage_interval': 1})
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    storage._execute("""
        WITH RECURSIVE seconds(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM seconds WHERE n<259199)
        INSERT INTO samples(server_id,ts_ms,cpu,mem,gpu_util_avg,gpu_json)
        SELECT 'n1', ? - n*1000, CASE WHEN n=230000 THEN 100 ELSE 1 END,20,30,'[]' FROM seconds
    """, (now,))
    decoded = []
    loads = storage.json.loads
    monkeypatch.setattr(storage.json, 'loads', lambda value, *a, **kw:
        (decoded.append(value), loads(value, *a, **kw))[1])
    with monitor.app.test_client() as client:
        response = client.get('/api/history/n1?hours=72')
        body = response.get_json()
    assert response.status_code == 200
    assert body['total'] == 259200
    assert body['points'][0]['ts_ms'] == now - 259199000
    assert max(p['cpu'] for p in body['points']) == 100
    assert len(body['points']) == 120
    assert body['truncated'] is False
    assert body['available_total'] == 259200
    assert len(decoded) <= 121  # 120 selected GPU payloads plus the HTTP JSON body.


def test_explicit_history_limit_discloses_missing_older_samples(history_db):
    _insert([('n1', history_db - i * 1000, i, '[]') for i in range(10)])
    page = storage.get_history_page('n1', limit=3)
    assert page['total'] == 3
    assert page['available_total'] == 10
    assert page['truncated'] is True
    assert [p['cpu'] for p in page['points']] == [2, 1, 0]


@pytest.mark.parametrize('raise_on_error', [False, True])
def test_history_query_failure_closes_connection_and_can_propagate(
        history_db, monkeypatch, raise_on_error):
    _insert([('n1', history_db, 1, '[]')])
    opened = _observe_connections(monkeypatch, fail_wide=True)
    if raise_on_error:
        with pytest.raises(sqlite3.OperationalError, match='wide-row read failed'):
            storage.get_history_page('n1', raise_on_error=True)
    else:
        empty = storage.get_history_page('n1')
        assert empty['points'] == [] and empty['total'] == 0
        assert empty['start_ms'] < empty['end_ms'] == history_db
    assert len(opened) == 1
    assert opened[0].closed
