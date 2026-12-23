"""GPU streaks are collector state, never inferred from cached reads or wall time."""
from pathlib import Path
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as monitor


CARD = '0, 00000000:01:00.0, RTX 4090, 40, 20, 50, 250, 0, 24576, 0'
SECOND = CARD.replace('0, 00000000:01:', '1, 00000000:02:')


def sample(now, previous=None, cards=CARD, processes='NONE', gap=45):
    raw = ('##S:cpu_stat##\ncpu 200 0 0 800\n##S:gpu_info##\n' + cards +
           '\n##S:gpu_procs##\n' + processes + '\n##S:end##\n')
    data, _, state = monitor.parse_server_data(raw, 'n', prev_sample=previous,
                                               now_mono=now, max_idle_gap=gap)
    return data, state


def test_idle_streak_is_per_card_survives_inventory_reorder_and_does_not_count_cache_reads():
    data, state = sample(0, cards=CARD + '\n' + SECOND)
    assert [gpu['idle_seconds'] for gpu in data['gpus']] == [0, 0]
    data, state = sample(30.8, state, SECOND + '\n' + CARD, '42, 00000000:01:00.0, 500')
    assert [gpu['idle_seconds'] for gpu in data['gpus']] == [30, None]
    data, state = sample(60, state, CARD + '\n' + SECOND)
    assert [gpu['idle_seconds'] for gpu in data['gpus']] == [0, 60]
    assert monitor._gpu_brief(data['gpus'][0], False)['recommendation_state'] == 'observing'
    assert monitor._gpu_brief(data['gpus'][1], False)['recommendation_state'] == 'ready'
    assert monitor._gpu_brief(data['gpus'][1], True)['idle_seconds'] is None
    assert monitor._gpu_brief(data['gpus'][1], False)['idle_seconds'] == 60


@pytest.mark.parametrize('cards,processes', [
    ('UNAVAILABLE', 'NONE'), ('NO_DEVICES', 'NONE'), (CARD, 'unreadable'),
    (CARD[:-1] + 'N/A', 'NONE'), (CARD[:-1] + '80', 'NONE'),
    (CARD.replace('24576', 'N/A'), 'NONE'), (CARD.replace('01:00', '03:00'), 'NONE'),
    (CARD.replace('4090', '3090'), 'NONE'), (CARD.replace('24576', '16384'), 'NONE'),
])
def test_missing_or_changed_gpu_breaks_continuity(cards, processes):
    _, state = sample(10)
    _, state = sample(40, state, cards, processes)
    data, _ = sample(70, state)
    assert data['gpus'][0]['idle_seconds'] == 0


@pytest.mark.parametrize('elapsed,gap,expected', [(45, 45, 45), (45.01, 45, 0), (-1, 45, 0), (80, 90, 80)])
def test_idle_gap_boundaries(elapsed, gap, expected):
    _, state = sample(100)
    data, _ = sample(100 + elapsed, state, gap=gap)
    assert data['gpus'][0]['idle_seconds'] == expected


@pytest.mark.parametrize('temperature,expected', [(75, 'ready'), (76, 'hot'), (None, 'temperature_unknown'),
                                                   (-1, 'temperature_unknown')])
def test_api_keeps_free_count_but_protects_recommendations(monkeypatch, temperature, expected):
    now = time.monotonic()
    _, state = sample(now - 60)
    _, state = sample(now - 30, state)
    data, _ = sample(now, state)
    data['gpus'][0]['temperature'] = temperature
    monkeypatch.setattr(monitor, 'server_cache', {'n': data})
    monkeypatch.setattr(monitor, 'SERVERS', {'n': {'name': 'n', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, 'CONFIG', {'gpu_temp_threshold': 75})
    monkeypatch.setitem(monitor._last_success_mono, 'n', now)
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    with monitor.app.test_client() as client:
        summary = client.get('/api/servers').get_json()['n']
        assert summary['gpu_free'] == 1
        for gpu in (summary['gpus_brief'][0], client.get('/api/server/n').get_json()['gpus'][0]):
            assert gpu['free'] and gpu['allocation_state'] == 'free'
            assert gpu['recommendation_state'] == expected and gpu['idle_seconds'] == 60
        monitor._last_success_mono['n'] = now - 46
        for gpu in (client.get('/api/servers').get_json()['n']['gpus_brief'][0],
                    client.get('/api/server/n').get_json()['gpus'][0]):
            assert gpu['recommendation_state'] == 'unknown'
            assert not gpu['free'] and gpu['idle_seconds'] is None
