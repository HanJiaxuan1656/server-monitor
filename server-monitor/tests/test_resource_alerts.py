"""Resource alert boundaries, durable latches, and continuous safe recovery."""
import os
import sqlite3
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

import pytest
import app as monitor_app
import monitor_storage as storage


MIB = 1024 * 1024
METRICS = [
    pytest.param("cpu", "cpu_usage", 90, "cpu_warn_percent",
                 "cpu_recovery_minutes", id="cpu"),
    pytest.param("memory", "memory_usage", 90, "memory_warn_percent",
                 "memory_recovery_minutes", id="memory"),
    pytest.param("gpu_util", "gpu_util_0", 95, "gpu_util_warn_percent",
                 "gpu_util_recovery_minutes", id="gpu-utilization"),
    pytest.param("gpu_mem", "gpu_mem_0", 90, "gpu_memory_warn_percent",
                 "gpu_memory_recovery_minutes", id="gpu-memory"),
    pytest.param("rx", "network_rx", 100, "network_warn_mib_s",
                 "network_recovery_minutes", id="network-rx"),
    pytest.param("tx", "network_tx", 100, "network_warn_mib_s",
                 "network_recovery_minutes", id="network-tx"),
]


@pytest.fixture(autouse=True)
def isolated_alerts(tmp_path, monkeypatch):
    """Replace app state and storage paths; never start collectors or real SSH."""
    for name in ("_DB_PATH", "_RETENTION_DAYS", "_SAMPLE_INTERVAL", "_initialized"):
        monkeypatch.setattr(storage, name, getattr(storage, name))
    monkeypatch.setattr(storage, "_last_written", {})
    monkeypatch.setattr(storage, "_event_seen", {})
    monkeypatch.setattr(storage, "_latched", set())
    # Boundary tests jump up to 600 seconds between valid observations.
    # Short-poll gap handling is exercised separately in test_observation_pipeline.
    monkeypatch.setattr(monitor_app, "CONFIG", {"poll_interval": 200})
    monkeypatch.setattr(monitor_app, "SERVERS", {})
    monkeypatch.setattr(monitor_app, "_active_health", {})
    monkeypatch.setattr(monitor_app, "_recovery_pending", {})
    monkeypatch.setattr(monitor_app, "_alert_pending", {}, raising=False)
    clock = [1000.0]
    monkeypatch.setattr(monitor_app.time, "monotonic", lambda: clock[0])
    db = tmp_path / "resource-alerts.db"
    assert storage.init_storage({"storage_path": str(db)}, str(tmp_path)) == str(db)
    yield clock


def _sample():
    return {
        "name": "test-node",
        "cpu": {"usage": 5},
        "memory": {"percent": 10},
        "network": {"rx_bps": 0, "tx_bps": 0},
        "gpus": [{"index": 0, "temperature": 40, "utilization": 5,
                  "memory_used": 10, "memory_total": 100}],
        "disks": [],
    }


def _reading(metric, value):
    sample = _sample()
    if metric == "cpu":
        sample["cpu"]["usage"] = value
    elif metric == "memory":
        sample["memory"]["percent"] = value
    elif metric == "gpu_util":
        sample["gpus"][0]["utilization"] = value
    elif metric == "gpu_mem":
        sample["gpus"][0]["memory_used"] = value
    else:
        sample["network"][metric + "_bps"] = value * MIB
    return sample


def _events(sid=None, kind=None):
    rows = storage._execute("SELECT * FROM events ORDER BY id", fetch=True)
    return [row for row in rows
            if (sid is None or row["server_id"] == sid)
            and (kind is None or row["kind"] == kind)]


def _trigger(clock, sid, sample):
    """Keep the real five-minute trigger enabled when setting up recovery cases."""
    monitor_app.evaluate_health_events(sid, sample)
    clock[0] += 300
    monitor_app.evaluate_health_events(sid, sample)


@pytest.mark.parametrize("metric,kind,limit,threshold_key,recovery_key", METRICS)
def test_resource_thresholds_and_continuous_recovery(
        isolated_alerts, metric, kind, limit, threshold_key, recovery_key):
    clock = isolated_alerts
    evaluate = monitor_app.evaluate_health_events

    # Inclusive default thresholds, with no duplicate during a prolonged breach.
    evaluate("default", _reading(metric, limit - 0.01))
    assert _events("default", kind) == []
    evaluate("default", _reading(metric, limit))
    for _ in range(6):
        clock[0] += 600
        evaluate("default", _reading(metric, limit + 1))
    assert len(_events("default", kind)) == 1
    safe = limit * 0.8 if metric in ("rx", "tx") else limit - 5
    evaluate("default", _reading(metric, safe))
    clock[0] += 599
    evaluate("default", _reading(metric, safe))
    assert _events("default", kind)[0]["resolved"] == 0
    clock[0] += 1
    evaluate("default", _reading(metric, safe))
    assert _events("default", kind)[0]["resolved"] == 1

    # Each configurable threshold and recovery duration controls actual behavior.
    custom_limit = limit - 20
    monitor_app.CONFIG.update({threshold_key: custom_limit, recovery_key: 2})
    evaluate("custom", _reading(metric, custom_limit - 0.01))
    assert _events("custom", kind) == []
    _trigger(clock, "custom", _reading(metric, custom_limit))
    assert len(_events("custom", kind)) == 1
    safe = custom_limit * 0.8 if metric in ("rx", "tx") else custom_limit - 5
    evaluate("custom", _reading(metric, safe))
    clock[0] += 119
    # The intermediate band resets an almost-complete recovery interval.
    evaluate("custom", _reading(metric, safe + 0.01))
    clock[0] += 1
    evaluate("custom", _reading(metric, safe))
    clock[0] += 119
    evaluate("custom", _reading(metric, safe))
    assert _events("custom", kind)[0]["resolved"] == 0
    clock[0] += 1
    evaluate("custom", _reading(metric, safe))
    assert _events("custom", kind)[0]["resolved"] == 1
    _trigger(clock, "custom", _reading(metric, custom_limit))
    assert [row["resolved"] for row in _events("custom", kind)] == [1, 0]


def _invalid_samples(metric):
    for value in (None, float("nan"), float("inf"), -1):
        sample = _reading(metric, 0)
        if metric == "cpu":
            sample["cpu"]["usage"] = value
        elif metric == "memory":
            sample["memory"]["percent"] = value
        elif metric == "gpu_util":
            sample["gpus"][0]["utilization"] = value
        elif metric == "gpu_mem":
            sample["gpus"][0]["memory_used"] = value
        else:
            sample["network"][metric + "_bps"] = value
        yield sample
    missing = _sample()
    if metric == "cpu":
        missing.pop("cpu")
    elif metric == "memory":
        missing["memory"].pop("percent")
    elif metric in ("gpu_util", "gpu_mem"):
        missing["gpus"] = []
    else:
        missing["network"].pop(metric + "_bps")
    yield missing
    missing_field = _sample()
    if metric == "cpu":
        missing_field["cpu"].pop("usage")
    elif metric == "memory":
        missing_field.pop("memory")
    elif metric == "gpu_util":
        missing_field["gpus"][0].pop("utilization")
    elif metric == "gpu_mem":
        missing_field["gpus"][0].pop("memory_used")
    else:
        missing_field.pop("network")
    yield missing_field
    if metric == "gpu_mem":
        missing_total = _reading(metric, 99)
        missing_total["gpus"][0].pop("memory_total")
        yield missing_total
        for total in (None, 0, -1, float("nan"), float("inf")):
            sample = _reading(metric, 99)
            sample["gpus"][0]["memory_total"] = total
            yield sample


@pytest.mark.parametrize("metric,kind,limit,threshold_key,recovery_key", METRICS)
def test_invalid_or_missing_readings_reset_recovery_without_alerting(
        isolated_alerts, metric, kind, limit, threshold_key, recovery_key):
    clock = isolated_alerts
    evaluate = monitor_app.evaluate_health_events
    for number, invalid in enumerate(_invalid_samples(metric)):
        sid = "invalid-%s" % number
        evaluate(sid, invalid)
        assert _events(sid, kind) == []
        _trigger(clock, sid, _reading(metric, limit))
        assert len(_events(sid, kind)) == 1
        safe = _reading(metric, 0)
        evaluate(sid, safe)
        clock[0] += 599
        evaluate(sid, invalid)
        assert (sid, kind) not in monitor_app._recovery_pending
        clock[0] += 2
        evaluate(sid, safe)
        assert _events(sid, kind)[0]["resolved"] == 0
        clock[0] += 600
        evaluate(sid, safe)
        assert _events(sid, kind)[0]["resolved"] == 1


def test_gpu_and_node_alert_latches_are_independent(isolated_alerts):
    clock = isolated_alerts
    hot = _reading("gpu_util", 95)
    hot["gpus"][0]["memory_used"] = 90
    hot["gpus"].append(dict(hot["gpus"][0], index=1))
    for sid in ("a", "b"):
        monitor_app.evaluate_health_events(sid, hot)
    clock[0] += 300
    for sid in ("a", "b"):
        monitor_app.evaluate_health_events(sid, hot)
    expected = {"gpu_util_0", "gpu_util_1", "gpu_mem_0", "gpu_mem_1"}
    assert {(r["server_id"], r["kind"]) for r in _events()} == {
        (sid, kind) for sid in ("a", "b") for kind in expected}
    partial = _reading("gpu_util", 90)
    partial["gpus"][0]["memory_used"] = 90
    partial["gpus"].append(dict(hot["gpus"][1]))
    monitor_app.evaluate_health_events("a", partial)
    clock[0] += 600
    monitor_app.evaluate_health_events("a", partial)
    assert {(r["server_id"], r["kind"]) for r in _events() if r["resolved"]} == {
        ("a", "gpu_util_0")}
    _trigger(clock, "a", hot)
    assert len(_events("a", "gpu_util_0")) == 2
    assert len(_events()) == 9


def test_network_rx_and_tx_have_separate_thresholds_and_recovery(isolated_alerts):
    clock = isolated_alerts
    sample = _reading("rx", 100)
    sample["network"]["tx_bps"] = 100 * MIB - 1
    _trigger(clock, "n1", sample)
    assert {r["kind"] for r in _events()} == {"network_rx"}
    sample["network"]["tx_bps"] = 100 * MIB
    _trigger(clock, "n1", sample)
    assert {r["kind"] for r in _events()} == {"network_rx", "network_tx"}
    sample["network"]["rx_bps"] = 80 * MIB
    monitor_app.evaluate_health_events("n1", sample)
    clock[0] += 600
    monitor_app.evaluate_health_events("n1", sample)
    assert _events("n1", "network_rx")[0]["resolved"] == 1
    assert _events("n1", "network_tx")[0]["resolved"] == 0


def test_acknowledgment_and_memory_reset_do_not_resolve_resource_alert(isolated_alerts):
    hot = _reading("cpu", 90)
    _trigger(isolated_alerts, "n1", hot)
    assert storage.ack_events() == 1
    monitor_app._active_health.clear()
    storage._latched.clear()
    _trigger(isolated_alerts, "n1", hot)
    assert len(_events("n1", "cpu_usage")) == 1
    assert _events()[0]["acknowledged"] == 1
    assert _events()[0]["resolved"] == 0
    assert storage.get_events()[1] == 0


def test_resource_alert_write_failure_is_retried(isolated_alerts, monkeypatch):
    real_execute = storage._execute
    hot = _reading("cpu", 90)

    def fail_insert(query, *args, **kwargs):
        if query.startswith("INSERT INTO events"):
            raise sqlite3.OperationalError("temporary write failure")
        return real_execute(query, *args, **kwargs)

    monkeypatch.setattr(storage, "_execute", fail_insert)
    _trigger(isolated_alerts, "n1", hot)
    assert "cpu_usage" not in monitor_app._active_health.get("n1", set())
    assert ("n1", "cpu_usage") not in storage._latched
    monkeypatch.setattr(storage, "_execute", real_execute)
    monitor_app.evaluate_health_events("n1", hot)
    assert len(_events("n1", "cpu_usage")) == 1
    monitor_app.evaluate_health_events("n1", hot)
    assert len(_events("n1", "cpu_usage")) == 1


def test_resource_recovery_write_failure_keeps_timer_for_retry(isolated_alerts, monkeypatch):
    clock = isolated_alerts
    _trigger(clock, "n1", _reading("memory", 90))
    assert len(_events("n1", "memory_usage")) == 1
    safe = _reading("memory", 85)
    monitor_app.evaluate_health_events("n1", safe)
    since = monitor_app._recovery_pending[("n1", "memory_usage")]
    clock[0] += 600
    real_resolve = storage.resolve_event
    monkeypatch.setattr(storage, "resolve_event", lambda *args: None)
    monitor_app.evaluate_health_events("n1", safe)
    assert _events()[0]["resolved"] == 0
    assert monitor_app._recovery_pending[("n1", "memory_usage")] == since
    monkeypatch.setattr(storage, "resolve_event", real_resolve)
    monitor_app.evaluate_health_events("n1", safe)
    assert _events()[0]["resolved"] == 1


def test_existing_temperature_and_disk_boundary_semantics_remain(isolated_alerts):
    sample = _sample()
    sample["gpus"][0]["temperature"] = 80
    sample["disks"] = [{"mount": "/data", "percent": 89.99}]
    monitor_app.evaluate_health_events("n1", sample)
    assert _events() == []
    sample["gpus"][0]["temperature"] = 80.01
    sample["disks"][0]["percent"] = 90
    _trigger(isolated_alerts, "n1", sample)
    assert {r["kind"] for r in _events()} == {"gpu_temp_0", "disk_/data"}


def test_disk_usage_above_100_percent_still_alerts_and_recovers(isolated_alerts):
    clock = isolated_alerts
    sample = _sample()
    sample["disks"] = [{"mount": "/data", "percent": 101}]
    _trigger(clock, "n1", sample)
    assert [(row["kind"], row["resolved"]) for row in _events()] == [("disk_/data", 0)]
    sample["disks"][0]["percent"] = 85
    monitor_app.evaluate_health_events("n1", sample)
    clock[0] += 600
    monitor_app.evaluate_health_events("n1", sample)
    assert _events("n1", "disk_/data")[0]["resolved"] == 1


def test_decimal_gpu_readings_alert_and_do_not_count_intermediate_band_as_safe(isolated_alerts):
    clock = isolated_alerts

    def tick(utilization, used):
        raw = ("##S:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 900 kB\n"
               "##S:gpu_info##\n"
               "0, PCI:0, GPU, 40, 20, 50, 100, %s, 100.0, %s\n"
               "##S:end##\n") % (used, utilization)
        data, _, _ = monitor_app.parse_server_data(raw, "n1", now_mono=clock[0])
        monitor_app.evaluate_health_events("n1", data)

    tick("95.0", "90.0")
    clock[0] += 300
    tick("95.0", "90.0")
    assert {row["kind"] for row in _events()} == {"gpu_util_0", "gpu_mem_0"}
    tick("90.0", "85.0")
    clock[0] += 599
    tick("90.5", "85.5")
    assert ("n1", "gpu_util_0") not in monitor_app._recovery_pending
    assert ("n1", "gpu_mem_0") not in monitor_app._recovery_pending
    clock[0] += 1
    tick("90.0", "85.0")
    clock[0] += 599
    tick("90.0", "85.0")
    assert [row["resolved"] for row in _events()] == [0, 0]
    clock[0] += 1
    tick("90.0", "85.0")
    assert [row["resolved"] for row in _events()] == [1, 1]


def _raw_resource_reading(metric, state, network_totals=None):
    hot = state == "hot"
    busy = 95 if hot and metric == "cpu" else 5
    available = 50 if hot and metric == "memory" else 900
    utilization = 100 if hot and metric == "gpu_util" else 5
    used = 95 if hot and metric == "gpu_mem" else 10
    cpu = "cpu %s 0 0 %s" % (100 + busy, 1000 - busy)
    memory = "MemTotal: 1000 kB\nMemAvailable: %s kB" % available
    # The integration test supplies cumulative counters across hot intervals.
    rx = 200 * MIB if metric == "rx" and state != "baseline" else 0
    tx = 200 * MIB if metric == "tx" and state != "baseline" else 0
    if network_totals is not None:
        rx, tx = network_totals
    network = "eth0: %s 0 0 0 0 0 0 0 %s 0 0 0 0 0 0 0" % (rx, tx)
    if state == "invalid":
        if metric == "cpu":
            cpu = "cpu N/A"
        elif metric == "memory":
            memory = None
        elif metric == "gpu_util":
            utilization = "N/A"
        elif metric == "gpu_mem":
            used = "[Not Supported]"
        else:
            network = None
    gpu = "0, PCI:0, GPU, 40, 20, 50, 100, %s, 100, %s" % (used, utilization)
    sections = [("cpu_stat_prev", "cpu 100 0 0 900"), ("cpu_stat", cpu),
                ("meminfo", memory), ("gpu_info", gpu), ("net_dev", network)]
    return "".join("##S:%s##\n%s\n" % (name, value)
                   for name, value in sections if value is not None) + "##S:end##\n"


@pytest.mark.parametrize("metric,kind,limit,threshold_key,recovery_key", METRICS)
def test_parser_invalid_placeholders_cannot_complete_alert_recovery(
        isolated_alerts, metric, kind, limit, threshold_key, recovery_key):
    clock = isolated_alerts
    previous = None
    counters = [0, 0]
    last_tick = clock[0]

    def tick(state):
        nonlocal previous, last_tick
        if state == "hot" and metric in ("rx", "tx"):
            counters[0 if metric == "rx" else 1] += int((clock[0] - last_tick) * 200 * MIB)
        last_tick = clock[0]
        data, _, previous = monitor_app.parse_server_data(
            _raw_resource_reading(metric, state, counters), "n1",
            prev_sample=previous, now_mono=clock[0])
        monitor_app.evaluate_health_events("n1", data)
        return data

    tick("baseline")
    clock[0] += 1
    tick("hot")
    clock[0] += 300
    tick("hot")
    assert [row["kind"] for row in _events()] == [kind]
    clock[0] += 1
    tick("safe")
    assert monitor_app._recovery_pending[("n1", kind)] == clock[0]
    clock[0] += 599
    invalid = tick("invalid")
    if metric in ("gpu_util", "gpu_mem"):
        block = invalid["gpus"][0]
        field, flag = (("utilization", "utilization_valid") if metric == "gpu_util"
                       else ("memory_used", "memory_valid"))
    else:
        block_name, field, flag = {
            "cpu": ("cpu", "usage", "usage_valid"),
            "memory": ("memory", "percent", "percent_valid"),
            "rx": ("network", "rx_bps", "rx_valid"),
            "tx": ("network", "tx_bps", "tx_valid"),
        }[metric]
        block = invalid[block_name]
    assert block[field] == 0
    assert block[flag] is False
    assert ("n1", kind) not in monitor_app._recovery_pending
    assert [(row["kind"], row["resolved"]) for row in _events()] == [(kind, 0)]

    # Missing network data needs one fresh counter baseline before a valid rate.
    clock[0] += 1
    tick("safe")
    clock[0] += 1
    tick("safe")
    since = monitor_app._recovery_pending[("n1", kind)]
    clock[0] = since + 599
    tick("safe")
    assert [(row["kind"], row["resolved"]) for row in _events()] == [(kind, 0)]
    clock[0] += 1
    tick("safe")
    assert [(row["kind"], row["resolved"]) for row in _events()] == [(kind, 1)]


def test_health_evaluation_preserves_offline_recovery_timer(isolated_alerts):
    clock = isolated_alerts
    assert storage.add_event("n1", "warning", "offline", "offline", latch=True) is True
    assert monitor_app._note_recovery("n1", "offline") == 0
    since = monitor_app._recovery_pending[("n1", "offline")]
    clock[0] += 599
    monitor_app.evaluate_health_events("n1", {})
    assert monitor_app._recovery_pending[("n1", "offline")] == since
    clock[0] += 1
    monitor_app.evaluate_health_events("n1", _sample())
    assert monitor_app._recovery_pending[("n1", "offline")] == since
    assert _events("n1", "offline")[0]["resolved"] == 0
    assert monitor_app._note_recovery("n1", "offline") == 1
    assert _events("n1", "offline")[0]["resolved"] == 1
