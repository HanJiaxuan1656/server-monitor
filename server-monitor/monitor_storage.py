#!/usr/bin/env python3
"""SQLite 历史持久化与事件记录。

仅使用标准库，每次操作独立连接（天然线程安全），不引入额外依赖。
存储不可用时全部降级为 no-op，绝不影响实时监控主链路。
"""
from collections import defaultdict, deque
from dataclasses import dataclass
import json
import logging
import math
import os
import re
import sqlite3
import tempfile
import threading
import time

from monitor_analysis import build_analysis, hour_edges, merged_intervals
from monitor_gpu_runs import MIN_RUN_SECONDS, RunState, migrate_legacy_runs, observe_runs
from monitor_metrics import history_values, metric_value

logger = logging.getLogger('server_monitor.storage')

_DB_PATH = ''
_RETENTION_DAYS = 7
_SAMPLE_INTERVAL = 10.0
_last_written = {}
_pending_writes = set()
_proc_candidates = {}
_POLL_INTERVAL = 1.0
_event_seen = {}
_latched = set()
_lock = threading.Lock()
_writes_idle = threading.Condition(_lock)
_event_lock = threading.RLock()
# A failed transition must survive both recovery and observation queue overflow.
_pending_events = {}
_events_waiting = threading.Event()
_MAX_PENDING_EVENTS = 1024  # per node, after coalescing repeated states
_initialized = False
_migration_pending = False
_failed_sample_nodes = set()
_MIGRATION_BATCH_SIZE = 5000

_INSERT_GPU_PROCS = (
    'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
    'type, cpu_percent, mem_percent, cwd, cmd, run_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    cpu REAL,
    mem REAL,
    rx_bps REAL,
    tx_bps REAL,
    gpu_json TEXT,
    gpu_util_avg REAL
);
CREATE INDEX IF NOT EXISTS idx_samples_server_ts ON samples(server_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_samples_ts ON samples(ts_ms);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_ms INTEGER NOT NULL,
    server_id TEXT NOT NULL,
    level TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    resolved INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_events_unread ON events(acknowledged, ts_ms DESC);
CREATE INDEX IF NOT EXISTS idx_events_server_kind_ts ON events(server_id, kind, ts_ms DESC);
CREATE TABLE IF NOT EXISTS gpu_procs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    gpu_index INTEGER NOT NULL,
    pid INTEGER NOT NULL,
    user TEXT,
    gpu_mem INTEGER,
    type TEXT,
    cpu_percent REAL,
    mem_percent REAL,
    cwd TEXT,
    cmd TEXT,
    run_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_server_ts ON gpu_procs(server_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_ts ON gpu_procs(ts_ms);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_key ON gpu_procs(server_id, gpu_index, pid, ts_ms DESC);
CREATE TABLE IF NOT EXISTS storage_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def _connect():
    conn = sqlite3.connect(_DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    return conn


def _execute(query, params=(), fetch=False):
    conn = _connect()
    try:
        if isinstance(params, (list, tuple)) and params and isinstance(params[0], (list, tuple)):
            cur = conn.executemany(query, params)
        else:
            cur = conn.execute(query, params)
        rows = [dict(r) for r in cur.fetchall()] if fetch else None
        conn.commit()
        return rows
    finally:
        conn.close()


def init_storage(cfg, base_dir):
    """初始化数据库；失败时降级为不持久化，返回数据库路径或 None。"""
    global _DB_PATH, _RETENTION_DAYS, _SAMPLE_INTERVAL, _POLL_INTERVAL, _initialized
    global _migration_pending
    cfg = cfg or {}
    _initialized = False
    try:
        db_path = os.path.abspath(os.path.expanduser(
            str(cfg.get('storage_path') or os.path.join(base_dir, 'monitor.db'))
        ))
        if db_path != _DB_PATH:
            _migration_pending = False
        with _lock:
            _proc_candidates.clear()
            _last_written.clear()
            _failed_sample_nodes.clear()
        with _event_lock:
            _latched.clear()
            _event_seen.clear()
            if db_path != _DB_PATH:
                _pending_events.clear()
                _events_waiting.clear()
        _DB_PATH = db_path
        _POLL_INTERVAL = max(1.0, float(cfg.get('poll_interval', 1)))
        _RETENTION_DAYS = max(1, int(cfg.get('history_retention_days', 7)))
        _SAMPLE_INTERVAL = max(1.0, float(cfg.get('storage_interval', 10)))
        parent = os.path.dirname(_DB_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = _connect()
        try:
            sample_cols = {r['name'] for r in conn.execute('PRAGMA table_info(samples)')}
            proc_cols = {r['name'] for r in conn.execute('PRAGMA table_info(gpu_procs)')}
            had_gpu_table = bool(proc_cols)
            needs_run_column = had_gpu_table and 'run_id' not in proc_cols
            meta_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_meta'").fetchone()
            runs_complete = None
            gpu_avg_complete = None
            if meta_exists:
                runs_complete = conn.execute(
                    "SELECT value FROM storage_meta WHERE key='gpu_runs_complete'").fetchone()
                gpu_avg_complete = conn.execute(
                    "SELECT value FROM storage_meta WHERE key='gpu_avg_complete'").fetchone()
            needs_runs = had_gpu_table and (needs_run_column or not runs_complete)
            needs_gpu_average = bool(sample_cols) and (
                'gpu_util_avg' not in sample_cols or not gpu_avg_complete)
            if needs_run_column or (sample_cols and 'gpu_util_avg' not in sample_cols):
                _migration_pending = True
                label = 'gpu-runs-v1' if needs_run_column else 'gpu-quality-v1'
                _backup_before_migration(conn, label)
            else:
                _migration_pending = needs_runs or needs_gpu_average
            conn.executescript(SCHEMA)
            cols = {r['name'] for r in conn.execute('PRAGMA table_info(events)').fetchall()}
            if 'resolved' not in cols:
                conn.execute('ALTER TABLE events ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0')
            conn.commit()
            if needs_runs:
                migrate_legacy_runs(conn, _gpu_gap_seconds())
            elif not had_gpu_table:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO storage_meta(key,value) "
                                 "VALUES ('gpu_runs_complete','1')")
            with conn:
                conn.execute('CREATE INDEX IF NOT EXISTS idx_gpu_procs_run '
                             'ON gpu_procs(server_id, gpu_index, pid, run_id, ts_ms DESC)')
            _migrate_gpu_averages(conn)
            _migration_pending = False
        finally:
            conn.close()
        cleanup()
        _initialized = True
        logger.info('历史存储已启用: %s (保留 %s 天, 每 %ss 落盘一次)',
                    _DB_PATH, _RETENTION_DAYS, int(_SAMPLE_INTERVAL))
        return _DB_PATH
    except Exception as exc:
        _initialized = False
        logger.warning('历史存储不可用，已降级为仅内存模式: %s', exc)
        return None


def _backup_before_migration(conn, label='gpu-quality-v1'):
    """Back up legacy data with SQLite's consistent snapshot API before ALTER."""
    fd, backup_path = tempfile.mkstemp(
        prefix=os.path.basename(_DB_PATH) + '.bak-' + label + '-',
        dir=os.path.dirname(_DB_PATH),
    )
    try:
        os.close(fd)
        target = sqlite3.connect(backup_path)
        try:
            conn.backup(target)
            # The archived snapshot is standalone, even when the source uses WAL.
            target.execute('PRAGMA journal_mode=DELETE')
        finally:
            target.close()
    except Exception:
        os.unlink(backup_path)
        raise
    logger.info('升级前数据库备份: %s', backup_path)


def _legacy_gpu_average(encoded):
    try:
        gpus = json.loads(encoded or '[]')
        if not isinstance(gpus, list):
            return None
        values = [metric_value(gpu.get('util'), maximum=100) for gpu in gpus
                  if isinstance(gpu, dict)]
        known = [value for value in values if value is not None]
        return sum(known) / len(known) if known else None
    except (TypeError, ValueError):
        return None


def _migrate_gpu_averages(conn):
    """Resume backfill from the last committed batch, without rewriting old zeroes."""
    cols = {r['name'] for r in conn.execute('PRAGMA table_info(samples)')}
    if 'gpu_util_avg' not in cols:
        with conn:
            conn.execute('ALTER TABLE samples ADD COLUMN gpu_util_avg REAL')
    complete = conn.execute(
        "SELECT value FROM storage_meta WHERE key = 'gpu_avg_complete'").fetchone()
    if not complete:
        cursor_row = conn.execute(
            "SELECT value FROM storage_meta WHERE key = 'gpu_avg_cursor'").fetchone()
        cursor = int(cursor_row['value']) if cursor_row else 0
        while True:
            rows = conn.execute(
                'SELECT id,gpu_json FROM samples WHERE id > ? ORDER BY id LIMIT ?',
                (cursor, _MIGRATION_BATCH_SIZE),
            ).fetchall()
            if not rows:
                break
            with conn:
                conn.executemany('UPDATE samples SET gpu_util_avg = ? WHERE id = ?',
                                 [(_legacy_gpu_average(row['gpu_json']), row['id']) for row in rows])
                cursor = rows[-1]['id']
                conn.execute(
                    "INSERT OR REPLACE INTO storage_meta(key,value) VALUES ('gpu_avg_cursor',?)",
                    (str(cursor),))
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO storage_meta(key,value) VALUES ('gpu_avg_complete','1')")
    with conn:
        conn.execute('CREATE INDEX IF NOT EXISTS idx_samples_quality '
                     'ON samples(server_id,ts_ms,id,cpu,mem,gpu_util_avg)')


def cleanup():
    """在同一事务中删除超过保留期的采样、事件与 GPU 进程快照。"""
    if not _initialized and not _DB_PATH:
        return
    try:
        cutoff = int((time.time() - _RETENTION_DAYS * 86400) * 1000)
        conn = _connect()
        try:
            with conn:
                conn.execute('DELETE FROM samples WHERE ts_ms < ?', (cutoff,))
                # The latest unresolved warning is also the durable latch. Keep it
                # across restarts, even if older duplicates exist in a legacy DB.
                conn.execute("""
                    DELETE FROM events WHERE ts_ms < ? AND (
                        level != 'warning' OR resolved != 0 OR EXISTS (
                            SELECT 1 FROM events AS newer
                            WHERE newer.server_id = events.server_id AND newer.kind = events.kind
                              AND newer.level = 'warning' AND newer.resolved = 0
                              AND (newer.ts_ms, newer.id) > (events.ts_ms, events.id)
                        )
                    )
                """, (cutoff,))
                conn.execute('DELETE FROM gpu_procs WHERE ts_ms < ?', (cutoff,))
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('清理历史数据失败: %s', exc)


def _gpu_gap_seconds():
    return 3 * max(_POLL_INTERVAL, _SAMPLE_INTERVAL)


def interrupt_gpu_runs(server_id):
    """Do not let offline time confirm a candidate or extend a running task."""
    with _lock:
        state = _proc_candidates.pop(server_id, None)
        if state and state.ready:
            _proc_candidates[server_id] = RunState(ready=state.ready)


def _discard_committed_batch(server_id, ready):
    # Called under _lock. An offline transition keeps the batch but drops active runs.
    state = _proc_candidates.get(server_id)
    if state and ready and state.ready is ready:
        _proc_candidates[server_id] = RunState(active=state.active)


def flush_gpu_runs():
    """Persist confirmed snapshots on shutdown, without promoting short visits."""
    if not _initialized:
        return
    with _writes_idle:
        if not _writes_idle.wait_for(lambda: not _pending_writes, timeout=6):
            logger.warning('关闭时仍有采样写入，繁忙节点的 GPU 记录将留待重试')
        batches = {sid: state.ready for sid, state in _proc_candidates.items()
                   if state.ready and sid not in _pending_writes}
        if not batches:
            return
        _pending_writes.update(batches)
    try:
        _execute(_INSERT_GPU_PROCS, [row for batch in batches.values() for row in batch])
        with _lock:
            for sid, ready in batches.items():
                _discard_committed_batch(sid, ready)
    except Exception as exc:
        # Leave the batches available for the atexit retry after a failed commit.
        logger.warning('关闭时写入 GPU 进程历史失败: %s', exc)
    finally:
        with _writes_idle:
            _pending_writes.difference_update(batches)
            _writes_idle.notify_all()


def record_sample(server_id, data, now_mono=None):
    """Observe every poll for PID boundaries, throttling only the database writes."""
    if not _initialized:
        return False
    now_mono = time.monotonic() if now_mono is None else now_mono
    with _lock:
        if server_id in _pending_writes:
            return False
        last_written = _last_written.get(server_id)
        persist = last_written is None or now_mono - last_written >= _SAMPLE_INTERVAL
        previous = _proc_candidates.setdefault(server_id, RunState())
        _pending_writes.add(server_id)
    try:
        ts_ms = int(data.get('timestamp_ms') or time.time() * 1000)
        observed, snapshots = observe_runs(previous, server_id, data.get('gpus', []),
                                          now_mono, ts_ms, _gpu_gap_seconds(), persist,
                                          inventory_valid=data.get('gpu_inventory_valid', True))
        # Publish confirmed visits before I/O. Rollback must not erase the only
        # observation that proved a task lasted 60s, even if it has since exited.
        with _lock:
            if _proc_candidates.get(server_id) is previous:
                _proc_candidates[server_id] = observed
            elif observed.ready:
                # A concurrent offline transition invalidated only the active visits.
                _proc_candidates[server_id] = RunState(ready=observed.ready)
        if not persist:
            return False
        readings = history_values(data)
        conn = _connect()
        try:
            with conn:
                conn.execute(
                    'INSERT INTO samples (server_id, ts_ms, cpu, mem, rx_bps, tx_bps, '
                    'gpu_json, gpu_util_avg) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                    (server_id, ts_ms, readings['cpu'], readings['mem'], readings['rx_bps'],
                     readings['tx_bps'], json.dumps(readings['gpus'], ensure_ascii=False, allow_nan=False),
                     readings['gpu_util_avg']),
                )
                if observed.ready:
                    conn.executemany(_INSERT_GPU_PROCS, observed.ready)
                if snapshots:
                    conn.executemany(_INSERT_GPU_PROCS, snapshots)
        finally:
            conn.close()
        with _lock:
            _discard_committed_batch(server_id, observed.ready)
            _last_written[server_id] = now_mono
            _failed_sample_nodes.discard(server_id)
        return True
    except Exception as exc:
        with _lock:
            _failed_sample_nodes.add(server_id)
        logger.warning('写入节点 %s 采样失败: %s', server_id, exc)
        return False
    finally:
        with _writes_idle:
            _pending_writes.discard(server_id)
            _writes_idle.notify_all()


@dataclass(frozen=True)
class AlertChange:
    kind: str
    ts_ms: int
    message: str | None = None  # None means recovery, not a second warning.
    online_message: str | None = None
    log: bool = True

    def commit(self, server_id):
        if self.message is not None:
            return add_event(server_id, 'warning', self.kind, self.message,
                             latch=True, log=self.log, ts_ms=self.ts_ms)
        if self.online_message is not None:
            return resolve_event(server_id, self.kind, online_message=self.online_message,
                                 ts_ms=self.ts_ms)
        return resolve_event(server_id, self.kind)


def write_alert(server_id, kind, *, ts_ms=None, message=None, online_message=None, log=True,
                retry_duplicate=True):
    """Keep the first timestamp of each transition. Never resolve ahead of a failed insert."""
    change = AlertChange(kind, int(time.time() * 1000) if ts_ms is None else ts_ms,
                         message, online_message, log)
    with _event_lock:
        queue = _pending_events.get(server_id)
        if not queue:
            result = change.commit(server_id)
            if result is not None:
                return result
            queue = _pending_events[server_id] = deque()
        else:
            previous = next((item for item in reversed(queue) if item.kind == kind), None)
            if previous and (previous.message is None) == (message is None):
                # A collector already retried once at the start of its observation.
                # Don't pay a busy timeout for every simultaneous metric failure.
                return _drain_events(server_id, target=previous) if retry_duplicate else None
        if len(queue) >= _MAX_PENDING_EVENTS:
            logger.error('节点 %s 告警重试队列已满，无法保留 %s 的新状态', server_id, kind)
            return None
        queue.append(change)
        _events_waiting.set()
        return None


def _drain_events(server_id, target=None):
    # Caller holds _event_lock. False and 0 are successful idempotent operations.
    queue = _pending_events.get(server_id)
    result = None
    while queue:
        change = queue[0]
        committed = change.commit(server_id)
        if committed is None:
            break
        queue.popleft()
        if change is target:
            result = committed
    if not queue:
        _pending_events.pop(server_id, None)
        if not _pending_events:
            _events_waiting.clear()
    return result


def retry_pending_events(server_id=None):
    if not _events_waiting.is_set():
        return
    if server_id is not None and server_id not in _pending_events:
        return  # No need to wait behind an unrelated node's event write.
    with _event_lock:
        nodes = [server_id] if server_id is not None else list(_pending_events)
        for sid in nodes:
            _drain_events(sid)
            if sid in _pending_events:
                _pending_events[sid] = _pending_events.pop(sid)  # rotate for fair background retries
                break  # An unavailable SQLite writer should cost at most one busy timeout.


def add_event(server_id, level, kind, message, dedup_seconds=300,
              persistent=False, log=True, latch=False, ts_ms=None):
    """记录事件。

    latch=True：按“服务器 + 类型”闩锁，故障期间只记一条，直到 resolve_event()
    显式解锁；数据库中的未解决事件同样会抑制告警，因此重启后仍然有效。
    否则按 dedup_seconds 时间窗口去重；persistent=True 时结合数据库去重。
    log=False 用于抑制高噪音事件的控制台输出，事件仍会写入数据库供前端展示。
    返回 True 表示已提交新事件，False 表示已确认重复，None 表示存储不可用或失败。
    """
    if not _initialized:
        return None
    key = (server_id, kind)
    now = time.monotonic()
    try:
        with _event_lock:
            if latch:
                if key in _latched:
                    return False
                unresolved = _execute(
                    'SELECT id FROM events WHERE server_id = ? AND kind = ? AND resolved = 0 '
                    'ORDER BY ts_ms DESC LIMIT 1',
                    (server_id, kind), fetch=True,
                )
                if unresolved:
                    _latched.add(key)
                    return False
            else:
                if now - _event_seen.get(key, -1e9) < dedup_seconds:
                    return False
                if persistent:
                    cutoff = int((time.time() - dedup_seconds) * 1000)
                    recent = _execute(
                        'SELECT ts_ms FROM events '
                        'WHERE server_id = ? AND kind = ? AND ts_ms >= ? '
                        'ORDER BY ts_ms DESC LIMIT 1',
                        (server_id, kind, cutoff), fetch=True,
                    )
                    if recent:
                        _event_seen[key] = now
                        return False
            _execute(
                'INSERT INTO events (ts_ms, server_id, level, kind, message, '
                'acknowledged, resolved) VALUES (?, ?, ?, ?, ?, 0, 0)',
                (int(time.time() * 1000) if ts_ms is None else ts_ms, server_id, level, kind, message),
            )
            if latch:
                _latched.add(key)
            else:
                _event_seen[key] = now
        if log:
            logger.info('事件 [%s] %s: %s', level, server_id, message)
        return True
    except Exception as exc:
        logger.warning('写入事件失败: %s', exc)
        return None


def resolve_event(server_id, kind, *, online_message=None, ts_ms=None):
    """原子提交恢复状态和上线事件。失败返回 None，保留闩锁供下次重试。"""
    if not _initialized:
        return None
    try:
        with _event_lock:
            conn = _connect()
            try:
                # Most safe metrics never had a warning. Do not acquire a
                # SQLite writer lock for an UPDATE that cannot change a row.
                unresolved = conn.execute(
                    'SELECT 1 FROM events WHERE server_id = ? AND kind = ? AND resolved = 0 LIMIT 1',
                    (server_id, kind),
                ).fetchone()
                if unresolved is None:
                    _latched.discard((server_id, kind))
                    return 0
                with conn:
                    resolved = conn.execute(
                        'UPDATE events SET resolved = 1 '
                        'WHERE server_id = ? AND kind = ? AND resolved = 0',
                        (server_id, kind),
                    ).rowcount
                    if resolved and kind == 'offline' and online_message is not None:
                        conn.execute(
                            "INSERT INTO events (ts_ms, server_id, level, kind, message) "
                            "VALUES (?, ?, 'info', 'online', ?)",
                            (int(time.time() * 1000) if ts_ms is None else ts_ms, server_id, online_message),
                        )
                _latched.discard((server_id, kind))
                return resolved
            finally:
                conn.close()
    except Exception as exc:
        logger.warning('解除事件闩锁失败: %s', exc)
        return None


def _history_window_ms(hours):
    """Use a single clock reading for both inclusive history boundaries."""
    end_ms = int(time.time() * 1000)
    start_ms = int(end_ms - max(0.1, float(hours)) * 3600 * 1000)
    return start_ms, end_ms


def get_history(server_id, hours=24, limit=2000):
    """返回指定节点近 N 小时的采样，按时间升序。"""
    if not _initialized:
        return []
    try:
        start_ms, end_ms = _history_window_ms(hours)
        rows = _execute(
            'SELECT ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json FROM samples '
            'WHERE server_id = ? AND ts_ms >= ? AND ts_ms <= ? ORDER BY ts_ms DESC LIMIT ?',
            (server_id, start_ms, end_ms, int(limit)),
            fetch=True,
        )
        for row in rows:
            try:
                row['gpus'] = json.loads(row.pop('gpu_json') or '[]')
            except Exception:
                row['gpus'] = []
        return list(reversed(rows))
    except Exception as exc:
        logger.warning('读取历史失败: %s', exc)
        return []


def _history_selection(rows, count, max_points, start_ms, end_ms, gap_ms):
    """Scan the full window with memory bounded by the response point budget.

    Keep bucket extrema and evenly spaced fill candidates. Segment boundaries
    are calculated on every source row before any candidates are discarded.
    """
    series = ('cpu', 'mem', 'gpu_util_avg')
    names = ('cpu', 'mem', 'gpu')
    spread = ([count - 1] if max_points == 1 else
              [i * (count - 1) // (max_points - 1) for i in range(max_points)])
    fixed = set(spread) | set(range(min(count, max_points)))
    candidates = {}
    bucket_count = max(1, (max_points - 2) // 6)
    buckets = [{} for _ in range(bucket_count)]
    span = max(1, end_ms - start_ms + 1)
    counters, previous_valid = [0, 0, 0], [False, False, False]
    previous_time = None
    endpoints = {}
    for index, source in enumerate(rows):
        row = dict(source)
        values = [metric_value(row[key], maximum=100) for key in series]
        gap = previous_time is not None and row['ts_ms'] - previous_time > gap_ms
        segments = {}
        for i, value in enumerate(values):
            valid = value is not None
            if valid and (gap or not previous_valid[i]):
                counters[i] += 1
            segments[names[i]] = counters[i] if valid else None
            previous_valid[i] = valid
        previous_time = row['ts_ms']
        row['segments'] = segments
        if index in (0, count - 1):
            endpoints[index] = row
        if index in fixed:
            candidates[index] = row
        if count <= max_points or max_points <= 2:
            continue
        bucket_id = min(bucket_count - 1, max(0,
            (row['ts_ms'] - start_ms) * bucket_count // span))
        bucket = buckets[bucket_id]
        entry = (index, row, values)
        for i, value in enumerate(values):
            if value is None:
                continue
            low, high = bucket.get(i, (entry, entry))
            if value < low[2][i]:
                low = entry
            if value > high[2][i]:
                high = entry
            bucket[i] = low, high
    if count <= max_points:
        return [candidates[i] for i in sorted(candidates)]
    if max_points == 1:
        return [endpoints[count - 1]]
    selected = dict(endpoints)
    if max_points < 8:
        for side in (1, 0):  # Small budgets prioritize the three peaks.
            for i in range(3):
                if i in buckets[0] and len(selected) < max_points:
                    index, row, _ = buckets[0][i][side]
                    selected[index] = row
    else:
        for bucket in buckets:
            for pair in bucket.values():
                for index, row, _ in pair:
                    selected[index] = row
    for index in spread + list(range(min(count, max_points))):
        if len(selected) >= max_points:
            break
        selected[index] = candidates[index]
    return [selected[i] for i in sorted(selected)]


def get_history_page(server_id, hours=24, limit=None, max_points=120, raise_on_error=False,
                     poll_interval=1):
    """Read narrow quality rows first; decode only the selected extrema's JSON."""
    start_ms, end_ms = _history_window_ms(hours)
    interval_ms = int(max(_SAMPLE_INTERVAL, float(poll_interval), 1) * 1000)
    empty = {'points': [], 'total': 0, 'start_ms': start_ms, 'end_ms': end_ms,
             'sample_interval_ms': interval_ms, 'available_total': 0, 'truncated': False}
    if not _initialized:
        if raise_on_error:
            raise RuntimeError('History storage is unavailable')
        return empty
    try:
        max_points = max(1, int(max_points))
        conn = _connect()
        try:
            # SELECT 不会自动开启持久读事务；显式 BEGIN 保证 ID 与宽行
            # 即使遇到并发清理或采样写入，仍来自同一个数据库快照。
            with conn:
                conn.execute('BEGIN')
                available_total = conn.execute(
                    'SELECT COUNT(*) FROM samples WHERE server_id = ? AND ts_ms >= ? AND ts_ms <= ?',
                    (server_id, start_ms, end_ms),
                ).fetchone()[0]
                total = available_total if limit is None else min(available_total, max(0, int(limit)))
                if not total:
                    return {**empty, 'available_total': available_total, 'truncated': bool(available_total)}
                rows = conn.execute(
                    'SELECT id,ts_ms,cpu,mem,gpu_util_avg FROM samples INDEXED BY idx_samples_quality '
                    'WHERE server_id = ? AND ts_ms >= ? AND ts_ms <= ? '
                    'ORDER BY ts_ms,id LIMIT ? OFFSET ?',
                    (server_id, start_ms, end_ms, total, available_total - total),
                )
                started = time.perf_counter()
                selected = _history_selection(rows, total, max_points, start_ms, end_ms, 3 * interval_ms)
                sample_ms = (time.perf_counter() - started) * 1000
                ids = [row['id'] for row in selected]
                rows_by_id = {}
                # 保留对 SQLite 默认 999 个绑定变量上限的兼容。
                for start in range(0, len(ids), 900):
                    batch = ids[start:start + 900]
                    placeholders = ','.join('?' for _ in batch)
                    rows = conn.execute(
                        'SELECT id, ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json, gpu_util_avg '
                        'FROM samples WHERE id IN (' + placeholders + ')', batch,
                    ).fetchall()
                    for row in rows:
                        point = dict(row)
                        rows_by_id[point.pop('id')] = point
                points = [rows_by_id[sample_id] for sample_id in ids]
                for point, narrow in zip(points, selected):
                    point['segments'] = narrow['segments']
        finally:
            conn.close()
        for point in points:
            try:
                point['gpus'] = json.loads(point.pop('gpu_json') or '[]')
                if not isinstance(point['gpus'], list):
                    point['gpus'] = []
            except Exception:
                point['gpus'] = []
        return {**empty, 'points': points, 'total': total, '_sample_ms': sample_ms,
                'available_total': available_total, 'truncated': total < available_total}
    except Exception as exc:
        logger.warning('读取抽样历史失败: %s', exc)
        if raise_on_error:
            raise
        return empty


def get_gpu_usage(server_id, hours=24, limit=60000):
    """兼容列表调用；limit 限制完整聚合后的任务数量。"""
    return get_gpu_usage_page(server_id, hours=hours, limit=limit)['items']


def get_gpu_usage_page(server_id, hours=24, limit=60000, sort='time', raise_on_error=False):
    """聚合完整时间窗口；raise_on_error 供调用方区分读取失败与正常空页。

    sort='time' 按最近结束时间倒序，sort='duration' 按持续时长倒序。
    """
    empty = {'items': [], 'total': 0, 'truncated': False}
    if not _initialized:
        if raise_on_error:
            raise RuntimeError('GPU history storage is unavailable')
        return empty
    try:
        # 白名单映射，避免把外部输入拼进 SQL。
        order_by = {
            'duration': '(g.last_seen - g.first_seen) DESC, g.last_seen DESC, r.id DESC',
        }.get(sort, 'g.last_seen DESC, r.id DESC')
        start_ms, end_ms = _history_window_ms(hours)
        # Fixed-width timestamp/id keys select latest rows during the aggregate.
        # The leading sign bit preserves signed timestamp order; the final 20
        # digits contain the AUTOINCREMENT id for direct primary-key lookups.
        rows = _execute(
            """
            WITH grouped AS (
                SELECT gpu_index, pid, MIN(ts_ms) AS first_seen,
                       MAX(ts_ms) AS last_seen, COUNT(*) AS samples,
                       MAX(gpu_mem) AS peak_gpu_mem,
                       MAX(cpu_percent) AS peak_cpu,
                       MAX(mem_percent) AS peak_mem,
                       MAX(printf('%d%019d%020d', ts_ms >= 0,
                                  ts_ms & 9223372036854775807, id)) AS latest_key,
                       MAX(CASE WHEN user IS NOT NULL AND user NOT IN ('', 'unknown')
                                THEN printf('%d%019d%020d', ts_ms >= 0,
                                            ts_ms & 9223372036854775807, id) END) AS user_key,
                       MAX(CASE WHEN cwd IS NOT NULL AND cwd != ''
                                THEN printf('%d%019d%020d', ts_ms >= 0,
                                            ts_ms & 9223372036854775807, id) END) AS cwd_key,
                       MAX(CASE WHEN type IS NOT NULL AND type NOT IN ('', 'compute')
                                THEN printf('%d%019d%020d', ts_ms >= 0,
                                            ts_ms & 9223372036854775807, id) END) AS type_key,
                       MAX(CASE WHEN cmd IS NOT NULL AND cmd NOT IN ('', 'unknown')
                                THEN printf('%d%019d%020d', ts_ms >= 0,
                                            ts_ms & 9223372036854775807, id) END) AS cmd_key
                FROM gpu_procs
                WHERE server_id = ? AND ts_ms >= ? AND ts_ms <= ?
                GROUP BY gpu_index, pid, run_id
            ), totals AS (
                SELECT COUNT(*) AS total FROM grouped
            )
            SELECT g.gpu_index, g.pid, COALESCE(cm.cmd, '') AS command,
                   COALESCE(u.user, 'unknown') AS user,
                   COALESCE(c.cwd, '') AS cwd,
                   COALESCE(t.type, 'compute') AS type,
                   g.first_seen, g.last_seen, g.samples, g.peak_gpu_mem,
                   r.gpu_mem AS last_gpu_mem,
                   g.peak_cpu, g.peak_mem, totals.total
            FROM grouped g CROSS JOIN totals
            JOIN gpu_procs r ON r.id = CAST(SUBSTR(g.latest_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs cm ON cm.id = CAST(SUBSTR(g.cmd_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs u ON u.id = CAST(SUBSTR(g.user_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs c ON c.id = CAST(SUBSTR(g.cwd_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs t ON t.id = CAST(SUBSTR(g.type_key, 21) AS INTEGER)
            ORDER BY ${order_by} LIMIT ?
            """.replace('${order_by}', order_by),
            (server_id, start_ms, end_ms, max(1, int(limit))), fetch=True,
        )
        total = rows[0]['total'] if rows else 0
        for item in rows:
            item.pop('total')
            item['duration_ms'] = item['last_seen'] - item['first_seen']
        return {'items': rows, 'total': total, 'truncated': total > len(rows)}
    except Exception as exc:
        logger.warning('读取 GPU 进程历史失败: %s', exc)
        if raise_on_error:
            raise
        return empty


def _merge_usage_intervals(intervals):
    """同一张卡上的并行进程只计算一次占用时长（毫秒）。"""
    return sum(stop - start for start, stop in merged_intervals(intervals))


def _usage_runs(conn, where, params):
    # 先按运行记录聚合，再通过运行索引查找窗口内最后一个已知用户名。
    # 已确认的进程可能在窗口内只有一个采样，不再按 60 秒二次过滤。
    return conn.execute(f"""
        WITH runs AS (
            SELECT server_id, gpu_index, pid, run_id, MIN(ts_ms) AS first_seen,
                   MAX(ts_ms) AS last_seen, MAX(gpu_mem) AS peak_process_mem
            FROM gpu_procs WHERE {where}
            GROUP BY server_id, gpu_index, pid, run_id
        )
        SELECT r.server_id, r.gpu_index, r.pid, r.first_seen, r.last_seen, r.peak_process_mem,
               (SELECT trim(p.user) FROM gpu_procs p INDEXED BY idx_gpu_procs_run
                WHERE p.server_id = r.server_id AND p.gpu_index = r.gpu_index
                  AND p.pid = r.pid AND p.run_id = r.run_id
                  AND p.ts_ms BETWEEN r.first_seen AND r.last_seen
                  AND lower(trim(p.user)) NOT IN ('', 'unknown')
                ORDER BY p.ts_ms DESC, p.id DESC LIMIT 1) AS owner
        FROM runs r
    """, params)


def _gpu_readings(conn, where, params):
    # 按节点和时间流式读取，统计和分析共用相同的有效性规则。
    rows = conn.execute(f'SELECT server_id, ts_ms, gpu_json FROM samples WHERE {where} '
                        'ORDER BY server_id, ts_ms, id', params)
    for seq, (sid, ts, encoded) in enumerate(rows):
        try:
            gpus = json.loads(encoded or '[]')
        except (TypeError, ValueError):
            continue
        if not isinstance(gpus, list):
            continue
        for gpu in gpus:
            if not isinstance(gpu, dict):
                continue
            index = gpu.get('index')
            if isinstance(index, str) and index.isdecimal() and len(index) <= 10:
                index = int(index)
            if not isinstance(index, int) or isinstance(index, bool) or index < 0:
                continue
            # util 为 null 代表未知，不回退；仅在缺少该键时兼容旧格式。
            value = metric_value(gpu.get('util', gpu.get('utilization')),
                                 gpu.get('utilization_valid', True), maximum=100)
            yield sid, ts, index, value, gpu, seq


def _usage_utilization(conn, where, params):
    totals = {}
    for sid, _, index, value, _, _ in _gpu_readings(conn, where, params):
        key = (sid, index)
        total, count = totals.get(key, (0, 0))
        if value is not None:
            total += value
            count += 1
        totals[key] = total, count
    return {key: round(total / count, 1) if count else None
            for key, (total, count) in totals.items()}


def get_gpu_analysis(server_id, days=7, *, end_ms=None, efficiency_rules=None):
    """只读单节点分析。存储异常交给 API 返回 503，不将故障伪装成空数据。"""
    if not _initialized:
        raise RuntimeError('GPU 历史存储尚未初始化')
    if end_ms is None:
        end_ms = int(time.time() * 1000)
    edges = hour_edges(end_ms, days)
    interval_ms = int(max(_POLL_INTERVAL, _SAMPLE_INTERVAL, 1) * 1000)
    where = 'server_id = ? AND ts_ms BETWEEN ? AND ?'
    params = (server_id, edges[0], end_ms)
    conn = _connect()
    try:
        with conn:
            conn.execute('BEGIN')
            return build_analysis(edges, end_ms, interval_ms, _usage_runs(conn, where, params),
                                  _gpu_readings(conn, where, params), efficiency_rules=efficiency_rules)
    finally:
        conn.close()


def get_usage_summary(server_ids, hours=24, raise_on_error=False):
    """汇总当前配置节点的已确认 GPU 进程和整卡利用率，两个查询共用读快照。"""
    start_ms, end_ms = _history_window_ms(hours)
    empty = {
        'users': [], 'gpus': [], 'total_tasks': 0,
        'range_start': start_ms, 'range_end': end_ms,
        'coverage_note': (f'仅统计持续观测至少 {MIN_RUN_SECONDS} 秒的已确认进程。'
                          '卡时按窗口内首末观测估算，同卡重叠时段去重。'),
    }
    if not _initialized:
        if raise_on_error:
            raise RuntimeError('GPU 历史存储尚未初始化')
        return empty
    if not server_ids:
        return empty
    try:
        placeholders = ','.join('?' for _ in server_ids)
        where = f'server_id IN ({placeholders}) AND ts_ms BETWEEN ? AND ?'
        params = (*server_ids, start_ms, end_ms)
        users = {}
        owner_intervals = defaultdict(list)
        gpu_intervals = defaultdict(list)
        conn = _connect()
        try:
            with conn:
                conn.execute('BEGIN')
                for run in _usage_runs(conn, where, params):
                    key = (run['server_id'], run['gpu_index'])
                    owner = run['owner'] or 'unknown'
                    interval = (run['first_seen'], run['last_seen'])
                    owner_intervals[owner, key].append(interval)
                    gpu_intervals[key].append(interval)
                    row = users.setdefault(owner, {
                        'user': owner, 'duration_ms': 0, 'task_count': 0,
                        'peak_process_mem': None, 'last_seen': run['last_seen'],
                    })
                    row['task_count'] += 1
                    row['last_seen'] = max(row['last_seen'], run['last_seen'])
                    peak = metric_value(run['peak_process_mem'])
                    if peak is not None:
                        row['peak_process_mem'] = max(row['peak_process_mem'] or 0, peak)
                utilization = _usage_utilization(conn, where, params)
        finally:
            conn.close()

        for (owner, _), intervals in owner_intervals.items():
            users[owner]['duration_ms'] += _merge_usage_intervals(intervals)
        for row in users.values():
            row['gpu_hours'] = round(row.pop('duration_ms') / 3600000, 3)
        gpus = []
        for key in gpu_intervals.keys() | utilization.keys():
            intervals = gpu_intervals.get(key, [])
            gpus.append({
                'server_id': key[0], 'gpu_index': key[1],
                'gpu_hours': round(_merge_usage_intervals(intervals) / 3600000, 3),
                'task_count': len(intervals), 'avg_utilization': utilization.get(key),
                'last_seen': max((stop for _, stop in intervals), default=None),
            })
        gpus.sort(key=lambda item: (-item['gpu_hours'], item['server_id'], item['gpu_index']))
        return {
            **empty, 'gpus': gpus,
            'users': sorted(users.values(), key=lambda item: (-item['gpu_hours'], item['user'])),
            'total_tasks': sum(item['task_count'] for item in gpus),
        }
    except Exception as exc:
        logger.warning('读取 GPU 使用统计失败: %s', exc)
        if raise_on_error:
            raise
        return empty


_THRESHOLD_SUFFIX = re.compile(
    r'(?P<reading>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    r'[ \t]*(?P<unit>%|°C|MiB/s))[ \t]+(?:达到|超过)[ \t]+'
    r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[ \t]*(?P=unit)\Z'
)


def _format_warning_message(kind, message):
    fields = {
        'cpu_usage': ('CPU 使用率', '%'),
        'memory_usage': ('内存使用率', '%'),
        'network_rx': ('网络下行速率', 'MiB/s'),
        'network_tx': ('网络上行速率', 'MiB/s'),
    }
    field = fields.get(kind)
    gpu = re.fullmatch(r'gpu_(util|mem|temp)_(\d+)', kind)
    if gpu:
        label, unit = {
            'util': ('利用率', '%'), 'mem': ('显存使用率', '%'), 'temp': ('温度', '°C'),
        }[gpu[1]]
        field = ('GPU%s %s' % (gpu[2], label), unit)
    elif kind.startswith('disk_'):
        field = ('挂载点 %s 已用' % kind[5:], '%')
    if field is None:
        return message
    # Only the returned text changes; historical database records remain intact.
    original_message = message
    message = _THRESHOLD_SUFFIX.sub(r'\g<reading>', message)
    label, unit = field
    reading = re.search(
        re.escape(label) + r'[ \t]+(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+)'
        r'(?:[eE][+-]?\d+)?)[ \t]*' + re.escape(unit) + r'\Z', message,
    )
    if reading is None:
        return original_message
    value = float(reading['value'])
    if not math.isfinite(value):
        return original_message
    return message[:reading.start('value')] + format(value, '.1f') + message[reading.end('value'):]


def get_events(limit=30, unread_only=False, raise_on_error=False):
    """返回 (事件列表, 未读数量)。"""
    if not _initialized:
        if raise_on_error:
            raise RuntimeError('Event storage is unavailable')
        return [], 0
    try:
        where = 'WHERE acknowledged = 0' if unread_only else ''
        conn = _connect()
        try:
            # The badge and the displayed IDs must refer to the same SQLite snapshot.
            with conn:
                conn.execute('BEGIN')
                rows = [dict(row) for row in conn.execute(
                    'SELECT id, ts_ms, server_id, level, kind, message, acknowledged '
                    'FROM events ' + where + ' ORDER BY ts_ms DESC, id DESC LIMIT ?', (int(limit),))]
                count = conn.execute('SELECT COUNT(*) FROM events WHERE acknowledged = 0').fetchone()[0]
        finally:
            conn.close()
        for row in rows:
            if row['level'] == 'warning':
                row['message'] = _format_warning_message(row['kind'], row['message'])
        return rows, count
    except Exception as exc:
        logger.warning('读取事件失败: %s', exc)
        if raise_on_error:
            raise
        return [], 0


def ack_events(raise_on_error=False, *, ids=None):
    """HTTP callers must pass an explicit snapshot. None is for local bulk maintenance."""
    if not _initialized:
        if raise_on_error:
            raise RuntimeError('Event storage is unavailable')
        return 0
    try:
        conn = _connect()
        try:
            sql = 'UPDATE events SET acknowledged = 1 WHERE acknowledged = 0'
            with conn:
                if ids is None:
                    return conn.execute(sql).rowcount
                changed = 0
                for start in range(0, len(ids), 900):
                    batch = ids[start:start + 900]
                    placeholders = ','.join('?' for _ in batch)
                    changed += conn.execute(sql + f' AND id IN ({placeholders})', batch).rowcount
                return changed
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('确认事件失败: %s', exc)
        if raise_on_error:
            raise
        return 0


def stats():
    """Separate initialized storage from its current read/write availability."""
    status = {'enabled': _initialized, 'available': False,
              'migration_pending': _migration_pending}
    if not _initialized:
        return status
    try:
        s = _execute('SELECT COUNT(*) AS n FROM samples', (), fetch=True)[0]['n']
        e = _execute('SELECT COUNT(*) AS n FROM events', (), fetch=True)[0]['n']
        with _lock:
            available = not _failed_sample_nodes and not _events_waiting.is_set()
        return {**status, 'available': available,
                'path': _DB_PATH, 'samples': s, 'events': e,
                'retention_days': _RETENTION_DAYS}
    except Exception:
        return status
