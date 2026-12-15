"""Metric quality, transactional sampling, migration and extrema regressions."""
import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest

import app as monitor
import monitor_parser as parser
import monitor_storage as storage
from monitor_metrics import history_values


@pytest.fixture
def quality_db(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    monkeypatch.setattr(storage, '_last_written', {})
    monkeypatch.setattr(storage, '_proc_candidates', {}, raising=False)
    monkeypatch.setattr(storage, '_pending_writes', set(), raising=False)
    monkeypatch.setattr(storage, '_migration_pending', False, raising=False)
    monkeypatch.setattr(storage, '_failed_sample_nodes', set())
    assert storage.init_storage({'storage_path': str(tmp_path / 'quality.db'),
                                 'storage_interval': 10}, str(tmp_path))
    return tmp_path


def sample(**changes):
    data = {'timestamp_ms': int(time.time() * 1000),
            'cpu': {'usage': 0, 'usage_valid': True},
            'memory': {'percent': 0, 'percent_valid': True},
            'network': {'rx_bps': 0, 'tx_bps': 0, 'rx_valid': True, 'tx_valid': True},
            'gpus': [{'index': 0, 'utilization': 0, 'utilization_valid': True,
                      'memory_used': 0, 'memory_total': 100, 'memory_valid': True,
                      'processes': [{'pid': 123, 'gpu_memory': 1}]}]}
    data.update(changes)
    return data


@pytest.mark.parametrize('field', ['utilization_valid', 'memory_valid'])
def test_invalid_gpu_is_not_allocatable(field):
    gpu = sample()['gpus'][0]
    gpu['processes'] = []
    gpu[field] = False
    assert parser.is_gpu_free(gpu) is False


@pytest.mark.parametrize('field,value', [('memory_total', 0), ('utilization', float('nan')),
                                         ('memory_used', -1), ('utilization', 101)])
def test_invalid_numeric_gpu_is_not_allocatable(field, value):
    gpu = sample()['gpus'][0]
    gpu['processes'] = []
    gpu[field] = value
    assert parser.is_gpu_free(gpu) is False


def test_parsed_unknown_gpu_has_explicit_allocation_state():
    output = ('##S:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 500 kB\n'
              '##S:gpu_info##\n0, PCI, Test GPU, N/A, N/A, N/A, N/A, N/A, N/A, N/A\n'
              '##S:gpu_procs##\nNONE\n##S:end##\n')
    parsed, _, _ = parser.parse_server_data(output, 'n1')
    assert parsed['gpus'][0]['allocation_state'] == 'unknown'
    assert parsed['gpus'][0]['free'] is False


def test_history_normalization_keeps_partial_gpu_coverage_and_valid_zero():
    data = sample()
    invalid = dict(data['gpus'][0], utilization=0, utilization_valid=False)
    data['gpus'].append(invalid)
    values = history_values(data)
    assert values['gpu_util_avg'] == 0
    assert values['gpus'][0]['util'] == 0
    assert values['gpus'][1]['util'] is None
    data['cpu']['usage'] = float('inf')
    assert history_values(data)['cpu'] is None


def test_sample_and_process_insert_rollback_together_and_retry_next_frame(quality_db):
    storage._execute(
        "CREATE TRIGGER fail_proc BEFORE INSERT ON gpu_procs BEGIN SELECT RAISE(ABORT, 'fail'); END")
    # 进程需存活 7 帧（一分钟阈值）才落库；前六帧只写 samples，不触发 gpu_procs 触发器。
    for mono in (100, 111, 122, 133, 144, 155):
        assert storage.record_sample('n1', sample(), now_mono=mono) is True
    assert storage.record_sample('n1', sample(), now_mono=166) is False
    assert storage._execute('SELECT COUNT(*) AS n FROM samples', fetch=True)[0]['n'] == 6
    assert storage._execute('SELECT COUNT(*) AS n FROM gpu_procs', fetch=True)[0]['n'] == 0
    assert storage._last_written['n1'] == 155  # 失败帧不推进节流时间
    assert storage.stats()['enabled'] is True
    assert storage.stats().get('available') is False
    storage._execute('DROP TRIGGER fail_proc')
    assert storage.record_sample('n1', sample(), now_mono=167) is True
    assert storage._last_written['n1'] == 167
    assert storage.stats().get('available') is True


@pytest.mark.parametrize('next_step', ['exit', 'offline', 'shutdown', 'retry', 'same-frame', 'interrupt-during-write'])
def test_failed_confirmation_survives_process_exit_and_retries_once(quality_db, monkeypatch, next_step):
    base = int(time.time() * 1000) - 90000
    for second in range(0, 60, 10):
        assert storage.record_sample('n1', sample(timestamp_ms=base + second * 1000), 100 + second)
    storage._execute("CREATE TRIGGER reject_confirmation BEFORE INSERT ON gpu_procs "
                     "WHEN NEW.ts_ms = %d BEGIN SELECT RAISE(ABORT, 'transient failure'); END" % (base + 60000))
    confirmation = sample(timestamp_ms=base + 60000)
    confirmation['gpus'][0]['processes'][0]['gpu_memory'] = 91
    with monkeypatch.context() as during_write:
        if next_step == 'interrupt-during-write':
            connect = storage._connect
            def interrupt():
                storage.interrupt_gpu_runs('n1')
                return connect()
            during_write.setattr(storage, '_connect', interrupt)
        assert not storage.record_sample('n1', confirmation, 160)
    assert storage.get_gpu_usage('n1') == []
    assert storage.stats()['samples'] == 6
    if next_step == 'offline':
        storage.interrupt_gpu_runs('n1')
    if next_step == 'retry':
        assert not storage.record_sample('n1', sample(timestamp_ms=base + 61000), 161)
    storage._execute('DROP TRIGGER reject_confirmation')
    if next_step == 'same-frame':
        assert storage.record_sample('n1', confirmation, 160)
    elif next_step != 'shutdown':
        assert storage.record_sample('n1', sample(timestamp_ms=base + 62000, gpus=[]), 162)
    storage.flush_gpu_runs()
    storage.flush_gpu_runs()
    item, = storage.get_gpu_usage('n1')
    assert (item['samples'], item['duration_ms'], item['peak_gpu_mem']) == (7, 60000, 91)
    assert storage.stats()['samples'] == (6 if next_step == 'shutdown' else 7)


def test_health_recovers_only_after_failed_node_writes_again(quality_db, monkeypatch):
    monkeypatch.setattr(monitor, '_collector_thread', threading.current_thread())
    monkeypatch.setattr(monitor, '_collector_tick_mono', time.monotonic())
    monkeypatch.setattr(monitor, 'SERVERS', {'a': {}, 'b': {}})
    monkeypatch.setattr(monitor, 'server_cache', {})
    storage._execute("CREATE TRIGGER fail_a BEFORE INSERT ON samples WHEN NEW.server_id = 'a' "
                     "BEGIN SELECT RAISE(ABORT, 'one node fails'); END")
    with monitor.app.test_client() as client:
        assert not storage.record_sample('a', sample(), 100)
        assert client.get('/api/health').status_code == 503
        assert storage.record_sample('b', sample(), 100)
        response = client.get('/api/health')
        assert response.status_code == 503 and not response.get_json()['storage']['available']
        storage._execute('DROP TRIGGER fail_a')
        assert storage.record_sample('a', sample(), 101)
        assert client.get('/api/health').status_code == 200


def test_invalid_values_are_null_but_real_zero_survives(quality_db):
    data = sample()
    data['cpu']['usage_valid'] = False
    data['network']['rx_valid'] = False
    data['gpus'][0]['utilization_valid'] = False
    data['gpus'][0]['memory_valid'] = False
    assert storage.record_sample('n1', data, now_mono=100) is True
    row = storage._execute('SELECT * FROM samples', fetch=True)[0]
    assert (row['cpu'], row['mem'], row['rx_bps'], row['tx_bps']) == (None, 0, None, 0)
    gpu = json.loads(row['gpu_json'])[0]
    assert gpu['util'] is None and gpu['mem_pct'] is None
    assert row['gpu_util_avg'] is None


def test_write_reservation_rejects_duplicate_without_blocking_other_node(quality_db, monkeypatch):
    original_connect = storage._connect
    entered = threading.Event()
    release = threading.Event()
    blocked_ident = []

    def blocked_connect():
        if threading.get_ident() in blocked_ident:
            entered.set()
            assert release.wait(15)
        return original_connect()

    monkeypatch.setattr(storage, '_connect', blocked_connect)
    results = []
    def write():
        blocked_ident.append(threading.get_ident())
        results.append(storage.record_sample('blocked', sample(), now_mono=100))
    worker = threading.Thread(target=write)
    worker.start()
    try:
        assert entered.wait(2)
        assert storage.record_sample('blocked', sample(), now_mono=100) is False
        assert storage.record_sample('other', sample(), now_mono=100) is True
    finally:
        release.set()
        worker.join(3)
    assert results == [True]


def insert_history(rows):
    storage._execute(
        'INSERT INTO samples (server_id,ts_ms,cpu,mem,gpu_util_avg,gpu_json) VALUES (?,?,?,?,?,?)', rows)


def test_history_keeps_short_peaks_of_all_three_series(quality_db):
    now = int(time.time() * 1000)
    rows = [('n1', now - (359-i)*1000, 100 if i == 1 else 0,
             100 if i == 2 else 0, 100 if i == 3 else 0, '[]') for i in range(360)]
    insert_history(rows)
    page = storage.get_history_page('n1', limit=1000)
    assert page['total'] == 360
    assert len(page['points']) <= 120
    assert page['points'][0]['ts_ms'] == rows[0][1]
    assert page['points'][-1]['ts_ms'] == rows[-1][1]
    for field in ('cpu', 'mem', 'gpu_util_avg'):
        assert max(p[field] for p in page['points']) == 100


def test_history_keeps_each_series_extrema_in_unevenly_populated_time_buckets(quality_db, monkeypatch):
    now = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: now / 1000)
    rows = [['n1', now - 3_590_000 + i * 1000, 50, 50, 50, '[]'] for i in range(90)]
    rows += [['n1', now - 1_000_000 + i * 1000, 50, 50, 50, '[]'] for i in range(10)]
    rows.append(['n1', now, 50, 50, 50, '[]'])
    extrema = []
    for offset in (0, 90):
        for series_index, column in enumerate((2, 3, 4)):
            for side, value in enumerate((0, 100)):
                row_index = offset + 1 + series_index * 2 + side
                rows[row_index][column] = value
                extrema.append(rows[row_index][1])
    insert_history(rows)

    page = storage.get_history_page('n1', hours=1, max_points=14)

    assert page['total'] == 101
    assert len(page['points']) == 14
    assert {point['ts_ms'] for point in page['points']} == {rows[0][1], now, *extrema}


@pytest.mark.parametrize('budget', [1, 2, 3, 4, 5, 6, 7, 8, 120])
def test_history_budget_endpoints_and_small_budget_peak_priority(quality_db, budget):
    now = int(time.time() * 1000)
    rows = [('n1', now - 99_000 + i*1000, 100 if i == 1 else 10,
             100 if i == 2 else 20, 100 if i == 3 else 30, '[]') for i in range(100)]
    insert_history(rows)
    page = storage.get_history_page('n1', max_points=budget)
    points = page['points']
    assert len(points) <= budget
    assert points[-1]['ts_ms'] == now
    if budget > 1:
        assert points[0]['ts_ms'] == rows[0][1]
    for field, minimum_budget in [('cpu', 3), ('mem', 4), ('gpu_util_avg', 5)]:
        if budget >= minimum_budget:
            assert max(p[field] for p in points) == 100


def test_history_segments_survive_decimation_and_null_readings(quality_db):
    now = int(time.time() * 1000)
    rows = [('n1', now - 150_000 + i*1000, None if i == 20 else 10, 20, 30, '[]')
            for i in range(100)]
    rows += [('n1', now, 10, 20, 30, '[]')]
    insert_history(rows)
    page = storage.get_history_page('n1', limit=1000, max_points=8)
    points = page['points']
    assert page['sample_interval_ms'] == 10_000
    assert page['start_ms'] <= rows[0][1] and page['end_ms'] >= now
    assert points[0]['segments']['cpu'] != points[-2]['segments']['cpu']
    assert points[-2]['segments']['mem'] != points[-1]['segments']['mem']


def test_history_gap_threshold_respects_slower_poll_interval(quality_db):
    now = int(time.time() * 1000)
    insert_history([('n1', now - 60_000, 10, 20, 30, '[]'),
                    ('n1', now, 10, 20, 30, '[]')])
    page = storage.get_history_page('n1', poll_interval=30)
    assert page['sample_interval_ms'] == 30_000
    assert page['points'][0]['segments'] == page['points'][1]['segments']


@pytest.mark.parametrize('field,series', [('cpu', 'cpu'), ('mem', 'mem'), ('gpu_util_avg', 'gpu')])
def test_hidden_null_splits_only_its_own_series_at_exact_gap_threshold(quality_db, monkeypatch, field, series):
    now = 2_000_000_000_000
    monkeypatch.setattr(storage.time, 'time', lambda: now / 1000)
    rows = [['n1', now - 60_000 + i * 30_000, 10, 20, 30, '[]'] for i in range(3)]
    rows[1][{'cpu': 2, 'mem': 3, 'gpu_util_avg': 4}[field]] = None
    insert_history(rows)

    points = storage.get_history_page('n1', max_points=2)['points']

    assert [point['ts_ms'] for point in points] == [now - 60_000, now]
    assert points[0]['segments'][series] != points[1]['segments'][series]
    for other in {'cpu', 'mem', 'gpu'} - {series}:
        assert points[0]['segments'][other] == points[1]['segments'][other]


def test_extrema_scan_uses_covering_quality_index(quality_db):
    conn = storage._connect()
    try:
        plan = [row['detail'].upper() for row in conn.execute(
            'EXPLAIN QUERY PLAN SELECT id,ts_ms,cpu,mem,gpu_util_avg FROM samples '
            'INDEXED BY idx_samples_quality WHERE server_id = ? AND ts_ms >= ? AND ts_ms <= ? '
            'ORDER BY ts_ms DESC,id DESC LIMIT ?', ('n1', 0, 1000, 100))]
    finally:
        conn.close()
    assert any('COVERING INDEX IDX_SAMPLES_QUALITY' in step for step in plan)
    assert not any('TEMP B-TREE' in step for step in plan)


def test_legacy_migration_backs_up_and_preserves_original_zeros(tmp_path, monkeypatch):
    path = tmp_path / 'legacy.db'
    conn = sqlite3.connect(path)
    conn.executescript('CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT,server_id TEXT NOT NULL,'
                       'ts_ms INTEGER NOT NULL,cpu REAL,mem REAL,rx_bps REAL,tx_bps REAL,gpu_json TEXT);')
    now = int(time.time() * 1000)
    conn.execute('INSERT INTO samples(server_id,ts_ms,cpu,gpu_json) VALUES (?,?,?,?)',
                 ('n1', now, 0, '[{"util":0},{"util":100},{"util":null}]'))
    conn.commit()
    conn.close()
    monkeypatch.setattr(storage, '_initialized', False)
    assert storage.init_storage({'storage_path': str(path)}, str(tmp_path))
    row = storage._execute('SELECT cpu,gpu_util_avg FROM samples', fetch=True)[0]
    assert row == {'cpu': 0, 'gpu_util_avg': 50}
    backups = list(tmp_path.glob('legacy.db.bak-*'))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as original:
        assert 'gpu_util_avg' not in {r[1] for r in original.execute('PRAGMA table_info(samples)')}
        assert original.execute('SELECT cpu FROM samples').fetchone() == (0,)
    assert storage.init_storage({'storage_path': str(path)}, str(tmp_path))
    assert list(tmp_path.glob('legacy.db.bak-*')) == backups


def test_migration_resumes_after_last_committed_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_migration_pending', False, raising=False)
    path = tmp_path / 'resume.db'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE samples (id INTEGER PRIMARY KEY AUTOINCREMENT,server_id TEXT NOT NULL,'
                     'ts_ms INTEGER NOT NULL,cpu REAL,mem REAL,rx_bps REAL,tx_bps REAL,gpu_json TEXT)')
        conn.executemany('INSERT INTO samples(server_id,ts_ms,cpu,gpu_json) VALUES (?,?,?,?)',
                         [('n1', int(time.time()*1000), 0, '[{"util":42}]') for _ in range(5)])
        conn.execute("CREATE TRIGGER fail_backfill BEFORE UPDATE ON samples WHEN NEW.id = 3 "
                     "BEGIN SELECT RAISE(ABORT, 'interrupted'); END")
    monkeypatch.setattr(storage, '_MIGRATION_BATCH_SIZE', 2)
    assert storage.init_storage({'storage_path': str(path)}, str(tmp_path)) is None
    assert storage.stats().get('migration_pending') is True
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM storage_meta WHERE key='gpu_avg_cursor'").fetchone() == ('2',)
        assert conn.execute('SELECT gpu_util_avg FROM samples ORDER BY id').fetchall() == [
            (42,), (42,), (None,), (None,), (None,)]
    def unavailable():
        raise sqlite3.OperationalError('storage temporarily unavailable')

    with monkeypatch.context() as failed_retry:
        failed_retry.setattr(storage, '_connect', unavailable)
        assert storage.init_storage({'storage_path': str(path)}, str(tmp_path)) is None
        assert storage.stats().get('migration_pending') is True
    # A fresh process must also discover a partially backfilled upgraded schema.
    storage._migration_pending = False
    assert storage.init_storage({'storage_path': str(path)}, str(tmp_path)) is None
    assert storage.stats().get('migration_pending') is True
    with sqlite3.connect(path) as conn:
        conn.execute('DROP TRIGGER fail_backfill')
    assert storage.init_storage({'storage_path': str(path)}, str(tmp_path))
    assert storage.stats().get('migration_pending') is False
    assert [row['gpu_util_avg'] for row in storage._execute(
        'SELECT gpu_util_avg FROM samples ORDER BY id', fetch=True)] == [42] * 5
    assert len(list(tmp_path.glob('resume.db.bak-*'))) == 1


@pytest.mark.parametrize('old_pending,new_filename', [(False, 'quality.db'), (True, 'unrelated.db')])
def test_ordinary_storage_failure_is_not_pending_migration(quality_db, monkeypatch, old_pending, new_filename):
    def unavailable():
        raise sqlite3.OperationalError('storage unavailable')

    monkeypatch.setattr(storage, '_connect', unavailable)
    storage._migration_pending = old_pending
    storage._failed_sample_nodes.add('n1')

    assert storage.init_storage({'storage_path': str(quality_db / new_filename)}, str(quality_db)) is None
    assert storage.stats() == {'enabled': False, 'available': False, 'migration_pending': False}
    assert not storage._failed_sample_nodes


def test_stats_reports_actual_read_failure_without_disabling_initialized_storage(quality_db, monkeypatch):
    original_execute = storage._execute

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('read unavailable')

    monkeypatch.setattr(storage, '_execute', unavailable)
    assert storage.stats()['enabled'] is True
    assert storage.stats().get('available') is False
    monkeypatch.setattr(storage, '_execute', original_execute)
    assert storage.stats().get('available') is True


def test_backup_does_not_reuse_an_unrelated_existing_archive(quality_db):
    occupied = Path(storage._DB_PATH + '.bak-gpu-quality-v1')
    occupied.write_text('unrelated archive', encoding='utf-8')
    conn = storage._connect()
    try:
        storage._backup_before_migration(conn)
    finally:
        conn.close()
    assert occupied.read_text(encoding='utf-8') == 'unrelated archive'
    created = [path for path in quality_db.glob('quality.db.bak-*') if path != occupied]
    assert len(created) == 1
    with sqlite3.connect(created[0]) as backup:
        assert backup.execute('SELECT COUNT(*) FROM samples').fetchone() == (0,)


@pytest.mark.parametrize('failure_stage', ['open', 'copy'])
def test_backup_failure_removes_only_new_partial_archive(quality_db, monkeypatch, failure_stage):
    occupied = Path(storage._DB_PATH + '.bak-gpu-quality-v1')
    occupied.write_text('unrelated archive', encoding='utf-8')

    class InterruptedSource:
        def backup(self, target):
            target.execute('CREATE TABLE partial (value TEXT)')
            target.commit()
            raise sqlite3.OperationalError('backup interrupted')

    if failure_stage == 'open':
        def fail_open(path):
            Path(path).write_bytes(b'partial archive')
            raise sqlite3.OperationalError('backup interrupted')
        monkeypatch.setattr(storage.sqlite3, 'connect', fail_open)

    with pytest.raises(sqlite3.OperationalError, match='backup interrupted'):
        storage._backup_before_migration(InterruptedSource())

    assert occupied.read_text(encoding='utf-8') == 'unrelated archive'
    assert list(quality_db.glob('quality.db.bak-*')) == [occupied]


def test_gpu_run_upgrade_rollback_on_backup_error_and_retry(quality_db, monkeypatch):
    path = quality_db / 'old-gpu.db'
    cfg = {'storage_path': str(path)}
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE gpu_procs(id INTEGER PRIMARY KEY,server_id TEXT,ts_ms INTEGER,'
                     'gpu_index INTEGER,pid INTEGER,user TEXT,gpu_mem INTEGER,type TEXT,cpu_percent REAL,'
                     'mem_percent REAL,cwd TEXT,cmd TEXT)')
    def no_space(*args, **kwargs):
        raise OSError('simulated backup failure')
    with monkeypatch.context() as fail:
        fail.setattr(storage, '_backup_before_migration', no_space)
        assert storage.init_storage(cfg, str(quality_db)) is None
        assert storage.stats()['migration_pending']
        with sqlite3.connect(path) as conn:
            assert 'run_id' not in {r[1] for r in conn.execute('PRAGMA table_info(gpu_procs)')}
    assert storage.init_storage(cfg, str(quality_db))
    assert not storage.stats()['migration_pending']


def test_offline_breaks_pending_gpu_job_even_if_it_returns_quickly(quality_db):
    for now in range(100, 160, 10):
        assert storage.record_sample('n1', sample(), now_mono=now)
    storage.interrupt_gpu_runs('n1')
    assert storage.record_sample('n1', sample(), now_mono=160)
    assert storage.get_gpu_usage('n1') == []


def test_run_confirmed_and_finished_between_writes_is_kept(quality_db):
    base = int(time.time() * 1000) - 90000
    for second in range(71):
        data = sample(timestamp_ms=base + second * 1000)
        if second == 0 or second > 61:
            data['gpus'][0]['processes'] = []
        assert storage.record_sample('n1', data, now_mono=100 + second) is (second % 10 == 0)
    item, = storage.get_gpu_usage('n1')
    assert (item['first_seen'], item['last_seen'], item['duration_ms']) == (base + 1000, base + 61000, 60000)
    assert storage.stats()['samples'] == 8


def _queue_finished_run(server_id, base):
    for second in range(63):
        data = sample(timestamp_ms=base + second * 1000)
        procs = data['gpus'][0]['processes']
        if second == 0 or second > 61:
            procs.clear()
        if second >= 50:
            procs.append({'pid': 456, 'gpu_memory': 7})
        storage.record_sample(server_id, data, now_mono=100 + second)


def test_graceful_shutdown_flushes_only_confirmed_runs_once_across_restart(quality_db, monkeypatch):
    monkeypatch.setattr(monitor.ssh_manager, 'close_all', lambda: None)
    base = int(time.time() * 1000) - 90000
    for node in ('n1', 'n2'):
        _queue_finished_run(node, base)
        assert not storage.get_gpu_usage(node)
    monitor.shutdown_resources()
    monitor.shutdown_resources()  # normal exit also runs the atexit hook
    assert storage.init_storage({'storage_path': storage._DB_PATH}, str(quality_db))
    for node in ('n1', 'n2'):
        item, = storage.get_gpu_usage(node)
        assert (item['pid'], item['samples'], item['duration_ms']) == (123, 8, 60000)
    assert storage.stats()['samples'] == 14


def test_offline_transition_during_commit_does_not_flush_the_same_run_twice(quality_db, monkeypatch):
    base = int(time.time() * 1000) - 90000
    _queue_finished_run('n1', base)
    original_connect = storage._connect

    def interrupt_during_write():
        storage.interrupt_gpu_runs('n1')
        return original_connect()

    with monkeypatch.context() as during_write:
        during_write.setattr(storage, '_connect', interrupt_during_write)
        assert storage.record_sample('n1', sample(timestamp_ms=base + 70000, gpus=[]), now_mono=170)
    storage.flush_gpu_runs()
    item, = storage.get_gpu_usage('n1')
    assert item['samples'] == 8


def test_failed_shutdown_flush_can_retry_without_duplicate_rows(quality_db, monkeypatch):
    monkeypatch.setattr(monitor.ssh_manager, 'close_all', lambda: None)
    _queue_finished_run('n1', int(time.time() * 1000) - 90000)
    storage._execute("CREATE TRIGGER fail_second BEFORE INSERT ON gpu_procs "
                     "WHEN (SELECT COUNT(*) FROM gpu_procs) > 0 BEGIN SELECT RAISE(ABORT, 'fail'); END")
    monitor.shutdown_resources()
    assert not storage.get_gpu_usage('n1')
    storage._execute('DROP TRIGGER fail_second')
    monitor.shutdown_resources()
    item, = storage.get_gpu_usage('n1')
    assert item['samples'] == 8


def test_unknown_process_memory_is_not_a_measured_zero_in_history(quality_db):
    base = int(time.time() * 1000) - 90000
    for second in range(0, 61, 10):
        data = sample(timestamp_ms=base + second * 1000)
        data['gpus'][0]['processes'][0]['gpu_memory'] = None if second == 60 else 0
        assert storage.record_sample('n1', data, now_mono=100 + second)
    item, = storage.get_gpu_usage('n1')
    assert item['peak_gpu_mem'] == 0
    assert item['last_gpu_mem'] is None
