"""历史阈值事件只精简展示文案，原始 SQLite 记录保留不变。"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import monitor_storage as storage


@pytest.fixture
def event_db(tmp_path, monkeypatch):
    path = tmp_path / 'events.db'
    with sqlite3.connect(path) as conn:
        conn.executescript(storage.SCHEMA)
    monkeypatch.setattr(storage, '_DB_PATH', str(path))
    monkeypatch.setattr(storage, '_initialized', True)
    return path


def _insert_event(path, kind, message, *, ts_ms=1000, acknowledged=0, level='warning'):
    with sqlite3.connect(path) as conn:
        cur = conn.execute(
            'INSERT INTO events '
            '(ts_ms, server_id, level, kind, message, acknowledged, resolved) '
            'VALUES (?, ?, ?, ?, ?, ?, 1)',
            (ts_ms, '182', level, kind, message, acknowledged),
        )
        return cur.lastrowid


@pytest.mark.parametrize(('kind', 'message', 'display'), [
    ('cpu_usage', '182 服务器 CPU 使用率 99% 达到 90%', '182 服务器 CPU 使用率 99.0%'),
    ('memory_usage', '182 服务器 内存使用率 92.5% 达到 90%', '182 服务器 内存使用率 92.5%'),
    ('gpu_util_0', '182 服务器 GPU0 利用率 100% 达到 95%', '182 服务器 GPU0 利用率 100.0%'),
    ('gpu_mem_1', '182 服务器 GPU1 显存使用率 96% 达到 90%', '182 服务器 GPU1 显存使用率 96.0%'),
    ('gpu_temp_0', 'GPU0 温度 81°C 超过 80°C', 'GPU0 温度 81.0°C'),
    ('network_rx', '182 网络下行速率 125 MiB/s 达到 100 MiB/s', '182 网络下行速率 125.0 MiB/s'),
    ('network_tx', '182 网络上行速率 101.5 MiB/s 达到 100 MiB/s', '182 网络上行速率 101.5 MiB/s'),
    ('disk_/data', '182 挂载点 /data 已用 95% 达到 90%', '182 挂载点 /data 已用 95.0%'),
    ('network_rx', '182 网络下行速率 1.2e+06 MiB/s 达到 1e+06 MiB/s', '182 网络下行速率 1200000.0 MiB/s'),
    ('network_tx', '182 网络上行速率 0.001 MiB/s 达到 1e-05 MiB/s', '182 网络上行速率 0.0 MiB/s'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 9.0E+1%', '182 CPU 使用率 99.0%'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 +90.0%', '182 CPU 使用率 99.0%'),
    ('gpu_temp_0', 'GPU0 温度 1°C 超过 -0.5°C', 'GPU0 温度 1.0°C'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 .9%', '182 CPU 使用率 99.0%'),
    ('gpu_mem_0', '182 服务器 GPU0 显存使用率 98.0672%', '182 服务器 GPU0 显存使用率 98.1%'),
    ('cpu_usage', '182 CPU 使用率 99%', '182 CPU 使用率 99.0%'),
    ('gpu_temp_0', 'GPU0 温度 81°C', 'GPU0 温度 81.0°C'),
    ('cpu_usage', '节点 达到 95% CPU 使用率 99%', '节点 达到 95% CPU 使用率 99.0%'),
    ('gpu_temp_0', '超过 80°C 节点 GPU0 温度 81°C', '超过 80°C 节点 GPU0 温度 81.0°C'),
])
def test_get_events_formats_only_final_reading_without_changing_stored_event(event_db, kind, message, display):
    event_id = _insert_event(event_db, kind, message)

    rows, unread = storage.get_events()

    assert unread == 1
    assert rows == [{
        'id': event_id, 'ts_ms': 1000, 'server_id': '182', 'level': 'warning',
        'kind': kind, 'message': display, 'acknowledged': 0,
    }]
    with sqlite3.connect(event_db) as conn:
        assert conn.execute('SELECT message, resolved FROM events').fetchall() == [(message, 1)]


@pytest.mark.parametrize(('kind', 'message'), [
    ('offline', '断线前 GPU0 温度 81°C 超过 80°C'),
    ('online', '上线时 CPU 使用率 99% 达到 95%'),
    ('custom_alert', '自定义说明 CPU 使用率 99% 达到 95%'),
    ('cpu_usage_recovery', 'CPU 使用率 99% 达到 90%'),
    ('network_rx_recovery', '网络下行速率 125 MiB/s 达到 100 MiB/s'),
    ('cpu_usage', '节点 达到 95%'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 nan%'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 9e+%'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 90% 后继续观察'),
    ('cpu_usage', '182 CPU 使用率 99% 达到 90°C'),
    ('gpu_temp_0_recovery', '182 GPU0 温度 79.0672°C'),
    ('cpu_usage', '182 CPU 使用率 1e999%'),
    ('cpu_usage', '182 CPU 使用率 99.234°C 达到 90°C'),
    ('disk_/data', '182 挂载点 /other 已用 95.234% 达到 90%'),
    ('cpu_usage', '节点 99% 达到 90%'),
])
def test_get_events_preserves_other_event_text(event_db, kind, message):
    _insert_event(event_db, kind, message)

    rows, unread = storage.get_events()

    assert unread == 1
    assert rows[0]['message'] == message


def test_get_events_preserves_informational_resource_text(event_db):
    message = '182 GPU0 温度 79.0672°C'
    _insert_event(event_db, 'gpu_temp_0', message, level='info')
    rows, _ = storage.get_events()
    assert rows[0]['message'] == message


def test_get_events_preserves_comparison_text_in_server_and_mount_names(event_db):
    _insert_event(
        event_db, 'disk_/达到90%',
        '超过 80°C 节点 挂载点 /达到90% 已用 95% 达到 90%',
    )

    rows, _ = storage.get_events()

    assert rows[0]['message'] == '超过 80°C 节点 挂载点 /达到90% 已用 95.0%'


def test_get_events_normalizes_acknowledged_history_without_mutating_records(event_db):
    _insert_event(event_db, 'gpu_util_0', '182 GPU0 利用率 100% 达到 95%', ts_ms=1000)
    _insert_event(
        event_db, 'gpu_temp_0', '182 GPU0 温度 81°C 超过 80°C',
        ts_ms=2000, acknowledged=1,
    )
    with sqlite3.connect(event_db) as conn:
        original = conn.execute('SELECT * FROM events ORDER BY id').fetchall()

    latest, unread = storage.get_events(limit=1)
    unread_rows, unread_count = storage.get_events(unread_only=True)
    all_rows, all_unread = storage.get_events()

    assert (unread, unread_count, all_unread) == (1, 1, 1)
    assert [row['message'] for row in latest] == ['182 GPU0 温度 81.0°C']
    assert [row['message'] for row in unread_rows] == ['182 GPU0 利用率 100.0%']
    assert [row['ts_ms'] for row in all_rows] == [2000, 1000]
    with sqlite3.connect(event_db) as conn:
        assert conn.execute('SELECT * FROM events ORDER BY id').fetchall() == original
