"""Calendar, process attribution, coverage and HTTP contracts for GPU analysis."""
from datetime import datetime
import json

import pytest

import app
import monitor_storage as storage
from monitor_analysis import hour_edges
from monitor_metrics import history_values


END = int(datetime(2026, 12, 15, 12, 30).timestamp() * 1000)
HOUR = 3_600_000
MIDNIGHT = END - 12 * HOUR - HOUR // 2


@pytest.fixture
def db(tmp_path, monkeypatch):
    for key in ('_initialized', '_DB_PATH', '_SAMPLE_INTERVAL', '_POLL_INTERVAL', '_RETENTION_DAYS'):
        monkeypatch.setattr(storage, key, getattr(storage, key))
    for key in ('_last_written', '_proc_candidates', '_event_seen', '_pending_events'):
        monkeypatch.setattr(storage, key, {})
    assert storage.init_storage({'storage_path': str(tmp_path / 'analysis.db'),
                                 'storage_interval': 10}, str(tmp_path))
    return storage


def test_daily_tracks_merge_parallel_visits_and_split_at_midnight(db):
    visits = [('a', 0, 'alice', -2, 1), ('a', 0, 'alice', -1, 2),
              ('a', 0, 'bob', 0, 1), ('a', 1, 'alice', 1, 3),
              ('a', 0, 'unknown', 4, 4), ('b', 0, 'other', 1, 8), ('a', 2, 'later', 13, 14)]
    db._execute('INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, run_id) '
                'VALUES (?, ?, ?, 123, ?, ?)',
                [(server, MIDNIGHT + ts * HOUR, gpu, user, i)
                 for i, (server, gpu, user, start, stop) in enumerate(visits) for ts in (start, stop)])
    analysis = db.get_gpu_analysis('a', end_ms=END)
    assert analysis['dates'][0] == '2026-12-09'
    assert analysis['dates'][-1] == '2026-12-15'
    first, second = analysis['gpus']
    assert first['tracks'][-2] == [{'user': 'alice', 'duration_ms': 2 * HOUR,
                                    'spans': [(22 * HOUR, 24 * HOUR, '22:00:00–24:00:00')]}]
    assert [(r['user'], r['duration_ms']) for r in first['tracks'][-1]] == [
        ('alice', 2 * HOUR), ('bob', HOUR), ('unknown', 0)]
    assert second['tracks'][-1][0]['duration_ms'] == 2 * HOUR
    assert not any(h['valid'] for h in first['hours'])


def test_legacy_and_invalid_state_never_infer_availability(db):
    start = hour_edges(END, 7)[0]
    rows = [('a', start - 1, {'index': 0, 'util': 80}),
            ('a', start, {'index': 0, 'util': 0}),
            ('a', start + 1, {'index': 0, 'util': 50, 'allocation_state': 'unknown'}),
            ('a', start + 10_000, {'index': 0, 'util': None, 'allocation_state': 'bad'}),
            ('a', start + 20_000, {'index': 0, 'util': 99, 'allocation_state': 'busy'}),
            ('a', start + HOUR, {'index': 0, 'utilization': 35}),
            ('b', start, {'index': 0, 'util': 99}),
            ('a', END + 1, {'index': 0, 'util': 11})]
    db._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
                [(sid, ts, json.dumps([gpu])) for sid, ts, gpu in rows])
    data = db.get_gpu_analysis('a', end_ms=END)
    card, = data['gpus']
    assert card['hours'][0] == {'valid': 3, 'util_sum': 149, 'known': 1, 'free': 0,
                                'util_slots': 2, 'state_slots': 1}
    assert card['hours'][1]['util_sum'] == 35
    assert card['hours'][1]['known'] == 0
    assert data['expected_slots'][0] == 360
    assert data['expected_slots'][-12:] == [181] + [0] * 11
    assert sum(row['valid'] for row in card['hours']) == 4


def test_real_sample_persists_state_separately_from_utilization(db):
    for i, state in enumerate(('free', 'busy', 'unknown', 'free')):
        assert db.record_sample('a', {'timestamp_ms': END - (3 - i) * 10000,
                                     'gpu_inventory_valid': i < 3,
                                     'gpus': [{'index': 0, 'utilization': 0, 'allocation_state': state}]}, i * 10)
    hour = db.get_gpu_analysis('a', end_ms=END)['gpus'][0]['hours'][-12]
    assert (hour['valid'], hour['known'], hour['free']) == (4, 2, 1)
    assert (hour['state_slots'], hour['util_slots']) == (2, 4)


def test_api_scope_cache_and_storage_recovery(db, monkeypatch):
    monkeypatch.setattr(app, 'SERVERS', {'a': {}})
    monkeypatch.setattr(app, '_gpu_usage_cache', {})
    monkeypatch.setitem(app.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(app.time, 'time', lambda: END / 1000)
    with app.app.test_client() as client:
        url = '/api/gpu-analysis/a'
        assert client.get('/api/gpu-analysis/missing').status_code == 404
        for days in ('1', '-7', '8', 'bad', '7.5', '5000'):
            assert client.get(f'{url}?days={days}').status_code == 400
        monkeypatch.setattr(db, '_initialized', False)
        assert client.get(url).status_code == 503
        monkeypatch.setattr(db, '_initialized', True)
        response = client.get(url)
        assert response.status_code == 200
        assert response.json['gpus'] == [] and response.json['days'] == 7
        assert 'cache;desc="hit"' in client.get(url + '?days=7').headers['Server-Timing']
        assert len(client.get(url + '?days=15').json['dates']) == 15
        monkeypatch.setattr(app.time, 'time', lambda: (MIDNIGHT + 24 * HOUR) / 1000)
        assert client.get(url).json['dates'][-1] == '2026-12-16'


def _series(db, values, start=None, step=10_000):
    if start is None:
        start = END - (len(values) - 1) * step
    db._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)',
                [('a', start + i * step, value if isinstance(value, str) else json.dumps([value]))
                 for i, value in enumerate(values)])


def _efficiency(db):
    return db.get_gpu_analysis('a', end_ms=END)['gpus'][0]['efficiency']


def test_low_load_uses_real_memory_and_continuous_elapsed_time(db, monkeypatch):
    monkeypatch.setattr(db, '_SAMPLE_INTERVAL', 60)
    for i in range(31):
        gpu = {'index': 0, 'utilization': 0 if i == 0 else 4,
               'memory_used': 3072 + i, 'memory_total': 8192}
        assert db.record_sample('a', {'timestamp_ms': END - (30 - i) * 60_000,
                                      'gpus': [gpu]}, now_mono=i * 60)
    assert not db.get_gpu_analysis('a', end_ms=END - 1)['gpus'][0]['efficiency']['low_compute']['episodes']
    result = _efficiency(db)
    assert result['high_memory'] == {'sufficient': True, 'episodes': []}
    event, = result['low_compute']['episodes']
    assert event['duration_ms'] == 1_800_000
    assert event['samples'] == 31
    assert event['min_memory'] == 3072
    assert event['avg_utilization'] == 3.87
    assert event['process_count'] == 0


@pytest.mark.parametrize('middle', [
    '[]', 'broken', {'index': 1, 'util': 0, 'mem_pct': 91},
    {'index': 0, 'util': None, 'mem_pct': 99}, {'index': 0, 'util': 0, 'mem_pct': None},
    {'index': 0, 'util': 0, 'mem_pct': 101}, {'index': 0, 'util': 0, 'mem_pct': 93, 'memory_valid': False},
])
def test_missing_or_bad_observation_breaks_low_load_streak(db, middle):
    reading = {'index': 0, 'util': 0, 'mem_pct': 85}
    _series(db, [reading] * 120 + [middle] + [reading] * 120)
    assert _efficiency(db)['high_memory'] == {'sufficient': False, 'episodes': []}


def test_gap_in_timestamps_and_sparse_sampling_are_not_continuous(db):
    reading = {'index': 0, 'util': 0, 'mem_pct': 90, 'mem_used_mib': 3500}
    _series(db, [reading] * 100, start=END - 2_010_000)
    _series(db, [reading] * 100)
    assert not _efficiency(db)['high_memory']['sufficient']
    db._execute('DELETE FROM samples')
    _series(db, [reading] * 7, step=300_000)
    assert not _efficiency(db)['low_compute']['sufficient']


def test_legacy_percentage_and_independent_strict_thresholds(db):
    high = {'index': 0, 'util': 9, 'mem_pct': 81}
    _series(db, [high] * 181)
    result = _efficiency(db)
    assert len(result['high_memory']['episodes']) == 1
    assert result['low_compute'] == {'sufficient': False, 'episodes': []}
    db._execute('DELETE FROM samples')
    _series(db, [dict(high, util=0, mem_pct=80, mem_used_mib=2048)] * 181
            + [dict(high, util=10, mem_used_mib=3072)] * 181
            + [dict(high, util=5, mem_used_mib=3072)] * 181)
    result = _efficiency(db)
    assert result['low_compute'] == {'sufficient': True, 'episodes': []}
    hit, = result['high_memory']['episodes']
    assert hit['first_seen'] == END - 1_800_000


def test_efficiency_keeps_distinct_runs_and_limits_only_related_preview(db):
    reading = {'index': 0, 'util': 0, 'mem_pct': 95, 'mem_used_mib': 7800}
    _series(db, [reading] * 181 + [dict(reading, util=99)] + [reading] * 181)
    runs = [(0, 1, 1, 'alice', -25 * HOUR, 0, None),
            (0, 2, 2, 'bob', -24 * HOUR, 0, 0),
            (0, 3, 3, 'carol', -2 * HOUR, 0, 300),
            (0, 4, 4, 'dave', -1_200_000, 0, 100),
            (0, 1, 5, 'alice', -26 * HOUR, -25 * HOUR - 1, 42),
            (1, 5, 6, 'other-card', -2 * HOUR, 0, 777)]
    db._execute('INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, run_id, gpu_mem) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                [('a', END + ts, index, pid, user, run_id, mem)
                 for index, pid, run_id, user, start, last, mem in runs for ts in (start, last)])
    result = _efficiency(db)
    older, newer = result['low_compute']['episodes']
    assert older['process_count'] == 3
    assert newer['process_count'] == 4 and len(newer['processes']) == 3
    assert {r['user'] for r in newer['processes']} == {'alice', 'bob', 'carol'}
    assert [(r['user'], r['duration_ms']) for r in result['long_runs']] == [
        ('alice', 25 * HOUR), ('bob', 24 * HOUR)]
    assert [r['peak_process_mem'] for r in result['long_runs']] == [None, 0]
    profile = next(r for r in result['profiles'] if r['user'] == 'alice')
    assert (profile['task_count'], profile['peak_process_mem'], profile['longest_ms']) == (2, 42, 25 * HOUR)


def test_api_applies_percent_rules_to_legacy_samples_and_reports_effective_gap(db, monkeypatch):
    monkeypatch.setattr(app, 'SERVERS', {'a': {}})
    monkeypatch.setattr(app, '_gpu_usage_cache', {})
    monkeypatch.setitem(app.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(app.time, 'time', lambda: END / 1000)
    rules = {'low_load_minutes': 1, 'high_memory_percent': 10, 'high_memory_util_below': 6,
             'low_compute_memory_mode': 'percent', 'low_compute_memory_percent': 12.5,
             'low_compute_util_below': 7, 'max_gap_seconds': 30, 'long_run_hours': 2}
    monkeypatch.setattr(app, 'CONFIG', {'gpu_efficiency': rules})
    reading = {'index': 0, 'util': 6, 'mem_pct': 13}
    _series(db, [dict(reading, mem_pct=12.5), *[reading] * 7, dict(reading, util=7)])
    db._execute('INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, run_id) '
                "VALUES ('a', ?, 0, 42, 'test', 1)", [(END - 2 * HOUR,), (END,)])
    with app.app.test_client() as client:
        response = client.get('/api/gpu-analysis/a')
    assert response.status_code == 200
    data = response.json
    assert data['efficiency_rules']['effective_gap_ms'] == 20_000
    assert data['efficiency_rules']['low_compute_memory_percent'] == 12.5
    assert 'effective_gap_ms' not in rules
    result = data['gpus'][0]['efficiency']
    assert result['high_memory'] == {'sufficient': True, 'episodes': []}
    hit, = result['low_compute']['episodes']
    assert (hit['duration_ms'], hit['min_memory']) == (60_000, 13)
    assert [run['duration_ms'] for run in result['long_runs']] == [2 * HOUR]
    assert result['low_load_summary'] == {'count': 1, 'duration_ms': 60_000}


def test_custom_mib_threshold_and_max_gap_are_strict(db):
    _series(db, [{'index': 0, 'util': 2, 'mem_used_mib': 4096}] * 7)
    rules = {'low_load_minutes': 1, 'low_compute_memory_mib': 4096, 'max_gap_seconds': 10}

    def result():
        data = db.get_gpu_analysis('a', end_ms=END, efficiency_rules=rules)
        return data['gpus'][0]['efficiency']['low_compute']

    assert result() == {'sufficient': True, 'episodes': []}
    rules['low_compute_memory_mib'] = 4095
    assert len(result()['episodes']) == 1
    rules['max_gap_seconds'] = 9
    assert result() == {'sufficient': False, 'episodes': []}


def test_low_load_summary_merges_overlaps_only_after_qualification_and_per_card(db):
    # GPU 0: [0,90] 与 [40,120] 部分重叠，另有 [140,200] 完全重叠。GPU 1 独立计时。
    rows = []
    for t in range(0, 210, 10):
        cards = [{'index': 0, 'util': 1, 'mem_pct': 90 if t <= 90 or t >= 140 else 0,
                  'mem_used_mib': 3000 if 40 <= t <= 120 or t >= 140 else 0},
                 {'index': 1, 'util': 1, 'mem_pct': 85, 'mem_used_mib': 4000},
                 {'index': 2, 'util': 1, 'mem_pct': 90 if t <= 40 else 0,
                  'mem_used_mib': 3000 if 30 <= t <= 70 else 0}]
        rows.append(('a', END - (200 - t) * 1000, json.dumps(cards)))
    db._execute('INSERT INTO samples (server_id, ts_ms, gpu_json) VALUES (?, ?, ?)', rows)
    result = db.get_gpu_analysis('a', end_ms=END, efficiency_rules={'low_load_minutes': 1})
    assert [g['efficiency']['low_load_summary'] for g in result['gpus']] == [
        {'count': 2, 'duration_ms': 180_000}, {'count': 1, 'duration_ms': 200_000},
        {'count': 0, 'duration_ms': 0}]


def test_single_card_memory_quality_is_independent_of_allocation_and_inventory():
    gpu = {'index': 0, 'memory_used': '3072', 'memory_total': 8192, 'allocation_state': 'free'}
    data = history_values({'gpu_inventory_valid': False, 'gpus': [gpu, dict(gpu, memory_used=0)]})
    first, second = data['gpus']
    assert (first['mem_used_mib'], first['mem_pct'], first['allocation_state']) == (3072, 37.5, 'unknown')
    assert (second['mem_used_mib'], second['mem_pct']) == (0, 0)
    assert not history_values({'gpu_inventory_valid': False, 'gpus': []})['gpus']


@pytest.mark.parametrize('override', [
    {'memory_valid': False}, {'memory_used': float('nan')}, {'memory_used': True},
    {'memory_used': -1}, {'memory_used': 8193}, {'memory_total': 0}, {'memory_total': None},
])
def test_invalid_memory_pair_never_persists_as_valid_mib_or_percent(override):
    gpu = {'index': 0, 'memory_used': 10, 'memory_total': 8192, **override}
    result, = history_values({'gpus': [gpu]})['gpus']
    assert result['mem_used_mib'] is None and result['mem_pct'] is None
