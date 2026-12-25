"""Calendar, process attribution, coverage and HTTP contracts for GPU analysis."""
from datetime import datetime
import json

import pytest

import app
import monitor_storage as storage
from monitor_analysis import hour_edges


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
