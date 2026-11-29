"""Sustained threshold breaches trigger once after five continuous minutes."""
import copy
import sqlite3
from concurrent.futures import Future

import pytest

from test_resource_alerts import (
    MIB, _events, _reading, _sample, isolated_alerts, monitor_app, storage,
)


TRIGGERS = [
    pytest.param("cpu", "cpu_usage", "97.0%", id="cpu"),
    pytest.param("memory", "memory_usage", "97.0%", id="memory"),
    pytest.param("gpu_util", "gpu_util_0", "97.0%", id="gpu-util"),
    pytest.param("gpu_mem", "gpu_mem_0", "97.0%", id="gpu-memory"),
    pytest.param("rx", "network_rx", "107.0 MiB/s", id="network-rx"),
    pytest.param("tx", "network_tx", "107.0 MiB/s", id="network-tx"),
    pytest.param("temperature", "gpu_temp_0", "87.0°C", id="temperature"),
    pytest.param("disk", "disk_/data", "97.0%", id="disk"),
]


def _hot(metric):
    if metric == "temperature":
        data = _sample()
        data["gpus"][0]["temperature"] = 87
        return data
    if metric == "disk":
        data = _sample()
        data["disks"] = [{"mount": "/data", "percent": 97}]
        return data
    return _reading(metric, 107 if metric in ("rx", "tx") else 97)


def _interruption(metric, state):
    data = _hot(metric)
    if state == "missing":
        return {}
    field, container = {
        "cpu": ("usage", data["cpu"]),
        "memory": ("percent", data["memory"]),
        "gpu_util": ("utilization", data["gpus"][0]),
        "gpu_mem": ("memory_used", data["gpus"][0]),
        "rx": ("rx_bps", data["network"]),
        "tx": ("tx_bps", data["network"]),
        "temperature": ("temperature", data["gpus"][0]),
        "disk": ("percent", (data["disks"] or [{}])[0]),
    }[metric]
    if state == "invalid":
        container[field] = float("nan")
    else:
        # Each reading is below its trigger but above its recovery boundary.
        container[field] = {"cpu": 89, "memory": 89, "gpu_util": 94,
                            "gpu_mem": 89, "rx": 99 * MIB, "tx": 99 * MIB,
                            "temperature": 80, "disk": 89}[metric]
    return data


@pytest.mark.parametrize('metric,kind,value,display', [
    ('cpu', 'cpu_usage', 98.0672, 'CPU 使用率 98.1%'),
    ('memory', 'memory_usage', 98.0672, '内存使用率 98.1%'),
    ('gpu_util', 'gpu_util_0', 98.0672, 'GPU0 利用率 98.1%'),
    ('gpu_mem', 'gpu_mem_0', 98.0672, 'GPU0 显存使用率 98.1%'),
    ('rx', 'network_rx', 123.4567, '网络下行速率 123.5 MiB/s'),
    ('tx', 'network_tx', 123.4567, '网络上行速率 123.5 MiB/s'),
    ('temperature', 'gpu_temp_0', 81.234, 'GPU0 温度 81.2°C'),
    ('disk', 'disk_/data', 92.345, '挂载点 /data 已用 92.3%'),
])
def test_new_warning_messages_store_one_decimal(isolated_alerts, metric, kind, value, display):
    data = _hot(metric)
    if metric == 'temperature':
        data['gpus'][0]['temperature'] = value
    elif metric == 'disk':
        data['disks'][0]['percent'] = value
    else:
        data = _reading(metric, value)
    monitor_app.evaluate_health_events('n1', data)
    isolated_alerts[0] += 300
    monitor_app.evaluate_health_events('n1', data)
    assert _events('n1', kind)[0]['message'] == 'test-node ' + display


@pytest.mark.parametrize("metric,kind,measured", TRIGGERS)
def test_first_breach_and_299_seconds_are_silent_then_300_seconds_alerts(
        isolated_alerts, metric, kind, measured):
    clock = isolated_alerts
    monitor_app.evaluate_health_events("n1", _hot(metric))
    assert _events() == []
    clock[0] += 299
    monitor_app.evaluate_health_events("n1", _hot(metric))
    assert _events() == []
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", _hot(metric))
    rows = _events()
    assert len(rows) == 1 and rows[0]["kind"] == kind
    assert measured in rows[0]["message"]
    assert "达到" not in rows[0]["message"] and "超过" not in rows[0]["message"]
    clock[0] += 1800
    monitor_app.evaluate_health_events("n1", _hot(metric))
    assert len(_events()) == 1


@pytest.mark.parametrize("metric,kind,measured", TRIGGERS)
def test_below_threshold_missing_and_invalid_readings_restart_trigger_interval(
        isolated_alerts, metric, kind, measured):
    clock = isolated_alerts
    for interruption in ("middle", "missing", "invalid"):
        sid = interruption
        monitor_app.evaluate_health_events(sid, _hot(metric))
        clock[0] += 299
        monitor_app.evaluate_health_events(sid, _interruption(metric, interruption))
        assert (sid, kind) not in monitor_app._alert_pending
        clock[0] += 1
        monitor_app.evaluate_health_events(sid, _hot(metric))
        clock[0] += 299
        monitor_app.evaluate_health_events(sid, _hot(metric))
        assert _events(sid, kind) == []
        clock[0] += 1
        monitor_app.evaluate_health_events(sid, _hot(metric))
        assert len(_events(sid, kind)) == 1


def test_validity_flag_false_restarts_trigger_even_with_hot_numeric_value(isolated_alerts):
    clock = isolated_alerts
    hot = _hot("cpu")
    monitor_app.evaluate_health_events("n1", hot)
    clock[0] += 299
    invalid = copy.deepcopy(hot)
    invalid["cpu"]["usage_valid"] = False
    monitor_app.evaluate_health_events("n1", invalid)
    assert ("n1", "cpu_usage") not in monitor_app._alert_pending
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", hot)
    clock[0] += 299
    monitor_app.evaluate_health_events("n1", hot)
    assert _events() == []
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", hot)
    assert len(_events()) == 1


def test_trigger_timers_are_independent_per_node_gpu_and_network_direction(isolated_alerts):
    clock = isolated_alerts
    data = _hot("gpu_util")
    data["network"]["rx_bps"] = 107 * MIB
    monitor_app.evaluate_health_events("a", data)
    clock[0] += 100
    later = copy.deepcopy(data)
    later["gpus"].append(dict(data["gpus"][0], index=1))
    later["network"]["tx_bps"] = 107 * MIB
    monitor_app.evaluate_health_events("a", later)
    monitor_app.evaluate_health_events("b", later)
    clock[0] += 200
    monitor_app.evaluate_health_events("a", later)
    monitor_app.evaluate_health_events("b", later)
    assert {(r["server_id"], r["kind"]) for r in _events()} == {
        ("a", "gpu_util_0"), ("a", "network_rx")}
    clock[0] += 100
    monitor_app.evaluate_health_events("a", later)
    monitor_app.evaluate_health_events("b", later)
    assert {(r["server_id"], r["kind"]) for r in _events()} == {
        (sid, kind) for sid in ("a", "b")
        for kind in ("gpu_util_0", "gpu_util_1", "network_rx", "network_tx")}


def test_mature_trigger_survives_failed_event_write_and_retries_next_tick(isolated_alerts, monkeypatch):
    clock = isolated_alerts
    hot = _hot("cpu")
    monitor_app.evaluate_health_events("n1", hot)
    since = monitor_app._alert_pending[("n1", "cpu_usage")]
    clock[0] += 300
    real_execute = storage._execute

    def fail_insert(query, *args, **kwargs):
        if query.startswith("INSERT INTO events"):
            raise sqlite3.OperationalError("temporary write failure")
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, "_execute", fail_insert)
    monitor_app.evaluate_health_events("n1", hot)
    assert _events() == []
    assert monitor_app._alert_pending[("n1", "cpu_usage")] == since
    monkeypatch.setattr(storage, "_execute", real_execute)
    monitor_app.evaluate_health_events("n1", hot)
    assert len(_events()) == 1


def test_recovered_alert_must_accumulate_another_full_trigger_interval(isolated_alerts):
    clock = isolated_alerts
    hot = _hot("cpu")
    monitor_app.evaluate_health_events("n1", hot)
    clock[0] += 300
    monitor_app.evaluate_health_events("n1", hot)
    monitor_app.evaluate_health_events("n1", _sample())
    clock[0] += 600
    monitor_app.evaluate_health_events("n1", _sample())
    assert [row["resolved"] for row in _events()] == [1]
    monitor_app.evaluate_health_events("n1", hot)
    clock[0] += 299
    monitor_app.evaluate_health_events("n1", hot)
    assert len(_events()) == 1
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", hot)
    assert [row["resolved"] for row in _events()] == [1, 0]


def test_offline_is_immediate_and_online_resource_trigger_starts_fresh(isolated_alerts, monkeypatch):
    clock = isolated_alerts
    for name in ("server_cache", "static_cache", "prev_samples", "history_cache", "last_probe_mono"):
        monkeypatch.setattr(monitor_app, name, {})
    monkeypatch.setattr(monitor_app, "_close_ssh_client", lambda sid: None)

    def unavailable(sid):
        raise RuntimeError("simulated connection failure")

    monkeypatch.setattr(monitor_app, "get_ssh_client", unavailable)
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    clock[0] += 299
    assert monitor_app.collect_server_data("n1")["status"] == "offline"
    assert ("n1", "cpu_usage") not in monitor_app._alert_pending
    assert [r["kind"] for r in _events()] == ["offline"]
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    clock[0] += 299
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    assert _events("n1", "cpu_usage") == []
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    assert len(_events("n1", "cpu_usage")) == 1


def test_custom_trigger_minutes_controls_actual_wait(isolated_alerts):
    clock = isolated_alerts
    monitor_app.CONFIG["alert_trigger_minutes"] = 2
    monitor_app.evaluate_health_events("n1", _hot("memory"))
    clock[0] += 119
    monitor_app.evaluate_health_events("n1", _hot("memory"))
    assert _events() == []
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", _hot("memory"))
    assert len(_events()) == 1


def test_failed_collection_future_resets_offline_baselines_and_trigger_interval(
        isolated_alerts, monkeypatch):
    clock = isolated_alerts
    for name in ("_inflight", "_inflight_started", "_last_submit", "server_cache",
                 "static_cache", "prev_samples", "last_probe_mono"):
        monkeypatch.setattr(monitor_app, name, {})
    monkeypatch.setattr(monitor_app, "_stalled_reported", set())
    monkeypatch.setattr(monitor_app, "_close_ssh_client", lambda sid: None)
    monitor_app.prev_samples["n1"] = {"cpu_stat": (1000, 500), "net": (999, 10, 20)}
    monitor_app.static_cache["n1"] = {"hostname": "stale-host"}
    monitor_app.server_cache["n1"] = {"status": "online"}
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    assert monitor_app._alert_pending[("n1", "cpu_usage")] == 1000
    # A pre-existing safe interval must also end when this node goes offline.
    monitor_app._note_recovery("n1", "memory_usage")
    clock[0] = 1299
    failed = Future()
    failed.set_exception(RuntimeError("simulated future failure"))
    monitor_app._inflight["n1"] = failed
    monitor_app._inflight_started["n1"] = 1000
    monitor_app._drain_inflight(clock[0])
    assert monitor_app.server_cache["n1"]["status"] == "offline"
    assert [r["kind"] for r in _events()] == ["offline"]
    assert not any(sid == "n1" for sid, _ in monitor_app._alert_pending)
    assert not any(sid == "n1" for sid, _ in monitor_app._recovery_pending)
    assert "n1" not in monitor_app.prev_samples
    assert "n1" not in monitor_app.static_cache
    assert "n1" not in monitor_app._inflight
    clock[0] = 1300
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    clock[0] = 1599
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    assert _events("n1", "cpu_usage") == []
    clock[0] = 1600
    monitor_app.evaluate_health_events("n1", _hot("cpu"))
    assert len(_events("n1", "cpu_usage")) == 1
