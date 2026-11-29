#!/usr/bin/env python3
"""SQLite 历史持久化与事件记录。

仅使用标准库，每次操作独立连接（天然线程安全），不引入额外依赖。
存储不可用时全部降级为 no-op，绝不影响实时监控主链路。
"""
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time

logger = logging.getLogger('server_monitor.storage')

_DB_PATH = ''
_RETENTION_DAYS = 7
_SAMPLE_INTERVAL = 10.0
_last_written = {}
_event_seen = {}
_latched = set()
_lock = threading.Lock()
_event_lock = threading.Lock()
_initialized = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id TEXT NOT NULL,
    ts_ms INTEGER NOT NULL,
    cpu REAL,
    mem REAL,
    rx_bps REAL,
    tx_bps REAL,
    gpu_json TEXT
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
    cmd TEXT
);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_server_ts ON gpu_procs(server_id, ts_ms);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_ts ON gpu_procs(ts_ms);
CREATE INDEX IF NOT EXISTS idx_gpu_procs_key ON gpu_procs(server_id, gpu_index, pid, ts_ms DESC);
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
    global _DB_PATH, _RETENTION_DAYS, _SAMPLE_INTERVAL, _initialized
    cfg = cfg or {}
    try:
        _DB_PATH = os.path.abspath(os.path.expanduser(
            str(cfg.get('storage_path') or os.path.join(base_dir, 'monitor.db'))
        ))
        _RETENTION_DAYS = max(1, int(cfg.get('history_retention_days', 7)))
        _SAMPLE_INTERVAL = max(1.0, float(cfg.get('storage_interval', 10)))
        parent = os.path.dirname(_DB_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = _connect()
        try:
            conn.executescript(SCHEMA)
            cols = {r['name'] for r in conn.execute('PRAGMA table_info(events)').fetchall()}
            if 'resolved' not in cols:
                conn.execute('ALTER TABLE events ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0')
            conn.commit()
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
                conn.execute('DELETE FROM events WHERE ts_ms < ?', (cutoff,))
                conn.execute('DELETE FROM gpu_procs WHERE ts_ms < ?', (cutoff,))
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('清理历史数据失败: %s', exc)


def record_sample(server_id, data, now_mono=None):
    """按 storage_interval 节流后写入一条采样；返回是否实际写入。"""
    if not _initialized:
        return False
    now_mono = time.monotonic() if now_mono is None else now_mono
    with _lock:
        if now_mono - _last_written.get(server_id, 0.0) < _SAMPLE_INTERVAL:
            return False
        _last_written[server_id] = now_mono
    try:
        ts_ms = int(data.get('timestamp_ms') or time.time() * 1000)
        gpus = [
            {
                'index': g.get('index'),
                'util': g.get('utilization'),
                'temp': g.get('temperature'),
                'mem_pct': round(g.get('memory_used', 0) / g.get('memory_total', 1) * 100, 1)
                if g.get('memory_total') else 0.0,
            }
            for g in data.get('gpus', [])
        ]
        _execute(
            'INSERT INTO samples (server_id, ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (
                server_id, ts_ms,
                float(data.get('cpu', {}).get('usage', 0) or 0),
                float(data.get('memory', {}).get('percent', 0) or 0),
                float(data.get('network', {}).get('rx_bps', 0) or 0),
                float(data.get('network', {}).get('tx_bps', 0) or 0),
                json.dumps(gpus, ensure_ascii=False),
            ),
        )
        procs = []
        for g in data.get('gpus', []):
            for p in (g.get('processes') or []):
                procs.append((
                    server_id, ts_ms, int(g.get('index') or 0), int(p.get('pid') or 0),
                    str(p.get('user') or 'unknown'), int(p.get('gpu_memory') or 0),
                    str(p.get('type') or 'compute'),
                    float(p.get('cpu_percent') or 0), float(p.get('mem_percent') or 0),
                    str(p.get('cwd') or ''), str(p.get('command') or ''),
                ))
        if procs:
            _execute(
                'INSERT INTO gpu_procs (server_id, ts_ms, gpu_index, pid, user, gpu_mem, '
                'type, cpu_percent, mem_percent, cwd, cmd) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                procs,
            )
        return True
    except Exception as exc:
        logger.warning('写入节点 %s 采样失败: %s', server_id, exc)
        return False


def add_event(server_id, level, kind, message, dedup_seconds=300,
              persistent=False, log=True, latch=False):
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
                (int(time.time() * 1000), server_id, level, kind, message),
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


def resolve_event(server_id, kind):
    """提交恢复状态后解除闩锁；失败返回 None，保留闩锁供下次重试。"""
    if not _initialized:
        return None
    try:
        with _event_lock:
            conn = _connect()
            try:
                cur = conn.execute(
                    'UPDATE events SET resolved = 1 '
                    'WHERE server_id = ? AND kind = ? AND resolved = 0',
                    (server_id, kind),
                )
                conn.commit()
                _latched.discard((server_id, kind))
                return cur.rowcount
            finally:
                conn.close()
    except Exception as exc:
        logger.warning('解除事件闩锁失败: %s', exc)
        return None


def get_history(server_id, hours=24, limit=2000):
    """返回指定节点近 N 小时的采样，按时间升序。"""
    if not _initialized:
        return []
    try:
        since = int((time.time() - max(0.1, float(hours)) * 3600) * 1000)
        rows = _execute(
            'SELECT ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json FROM samples '
            'WHERE server_id = ? AND ts_ms >= ? ORDER BY ts_ms DESC LIMIT ?',
            (server_id, since, int(limit)),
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


def get_history_page(server_id, hours=24, limit=2000, max_points=120, raise_on_error=False):
    """先用覆盖索引选取采样 ID，仅为最终抽样点读取宽行与解析 JSON。"""
    empty = {'points': [], 'total': 0}
    if not _initialized:
        return empty
    try:
        since = int((time.time() - max(0.1, float(hours)) * 3600) * 1000)
        max_points = max(1, int(max_points))
        conn = _connect()
        try:
            # SELECT 不会自动开启持久读事务；显式 BEGIN 保证 ID 与宽行
            # 即使遇到并发清理或采样写入，仍来自同一个数据库快照。
            with conn:
                conn.execute('BEGIN')
                ids = [row['id'] for row in conn.execute(
                    'SELECT id FROM samples WHERE server_id = ? AND ts_ms >= ? '
                    'ORDER BY ts_ms DESC LIMIT ?',
                    (server_id, since, int(limit)),
                ).fetchall()]
                total = len(ids)
                if not ids:
                    return empty
                ids.reverse()
                if total > max_points:
                    if max_points == 1:
                        ids = [ids[-1]]
                    else:
                        ids = [ids[(i * (total - 1)) // (max_points - 1)]
                               for i in range(max_points)]
                rows_by_id = {}
                # 保留对 SQLite 默认 999 个绑定变量上限的兼容。
                for start in range(0, len(ids), 900):
                    batch = ids[start:start + 900]
                    placeholders = ','.join('?' for _ in batch)
                    rows = conn.execute(
                        'SELECT id, ts_ms, cpu, mem, rx_bps, tx_bps, gpu_json '
                        'FROM samples WHERE id IN (' + placeholders + ')', batch,
                    ).fetchall()
                    for row in rows:
                        point = dict(row)
                        rows_by_id[point.pop('id')] = point
                points = [rows_by_id[sample_id] for sample_id in ids]
        finally:
            conn.close()
        for point in points:
            try:
                point['gpus'] = json.loads(point.pop('gpu_json') or '[]')
            except Exception:
                point['gpus'] = []
        return {'points': points, 'total': total}
    except Exception as exc:
        logger.warning('读取抽样历史失败: %s', exc)
        if raise_on_error:
            raise
        return empty


def get_gpu_usage(server_id, hours=24, limit=60000):
    """兼容列表调用；limit 限制完整聚合后的任务数量。"""
    return get_gpu_usage_page(server_id, hours=hours, limit=limit)['items']


def get_gpu_usage_page(server_id, hours=24, limit=60000, raise_on_error=False):
    """聚合完整时间窗口；raise_on_error 供调用方区分读取失败与正常空页。"""
    empty = {'items': [], 'total': 0, 'truncated': False}
    if not _initialized:
        return empty
    try:
        since = int((time.time() - max(0.1, float(hours)) * 3600) * 1000)
        # Fixed-width timestamp/id keys select latest rows during the aggregate.
        # The leading sign bit preserves signed timestamp order; the final 20
        # digits contain the AUTOINCREMENT id for direct primary-key lookups.
        rows = _execute(
            """
            WITH grouped AS (
                SELECT gpu_index, pid, cmd, MIN(ts_ms) AS first_seen,
                       MAX(ts_ms) AS last_seen, COUNT(*) AS samples,
                       MAX(COALESCE(gpu_mem, 0)) AS peak_gpu_mem,
                       MAX(COALESCE(cpu_percent, 0)) AS peak_cpu,
                       MAX(COALESCE(mem_percent, 0)) AS peak_mem,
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
                                            ts_ms & 9223372036854775807, id) END) AS type_key
                FROM gpu_procs
                WHERE server_id = ? AND ts_ms >= ?
                GROUP BY gpu_index, pid, cmd
            ), totals AS (
                SELECT COUNT(*) AS total FROM grouped
            )
            SELECT g.gpu_index, g.pid, COALESCE(g.cmd, '') AS command,
                   COALESCE(u.user, 'unknown') AS user,
                   COALESCE(c.cwd, '') AS cwd,
                   COALESCE(t.type, 'compute') AS type,
                   g.first_seen, g.last_seen, g.samples, g.peak_gpu_mem,
                   COALESCE(r.gpu_mem, 0) AS last_gpu_mem,
                   g.peak_cpu, g.peak_mem, totals.total
            FROM grouped g CROSS JOIN totals
            JOIN gpu_procs r ON r.id = CAST(SUBSTR(g.latest_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs u ON u.id = CAST(SUBSTR(g.user_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs c ON c.id = CAST(SUBSTR(g.cwd_key, 21) AS INTEGER)
            LEFT JOIN gpu_procs t ON t.id = CAST(SUBSTR(g.type_key, 21) AS INTEGER)
            ORDER BY g.last_seen DESC, r.id DESC LIMIT ?
            """,
            (server_id, since, max(1, int(limit))), fetch=True,
        )
        total = rows[0]['total'] if rows else 0
        for item in rows:
            item.pop('total')
            item['duration_ms'] = max(
                int(_SAMPLE_INTERVAL * 1000),
                item['last_seen'] - item['first_seen'],
            )
        return {'items': rows, 'total': total, 'truncated': total > len(rows)}
    except Exception as exc:
        logger.warning('读取 GPU 进程历史失败: %s', exc)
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


def get_events(limit=30, unread_only=False):
    """返回 (事件列表, 未读数量)。"""
    if not _initialized:
        return [], 0
    try:
        where = 'WHERE acknowledged = 0' if unread_only else ''
        rows = _execute(
            'SELECT id, ts_ms, server_id, level, kind, message, acknowledged '
            'FROM events ' + where + ' ORDER BY ts_ms DESC LIMIT ?',
            (int(limit),),
            fetch=True,
        )
        count = _execute(
            'SELECT COUNT(*) AS n FROM events WHERE acknowledged = 0', (), fetch=True
        )[0]['n']
        for row in rows:
            if row['level'] == 'warning':
                row['message'] = _format_warning_message(row['kind'], row['message'])
        return rows, count
    except Exception as exc:
        logger.warning('读取事件失败: %s', exc)
        return [], 0


def ack_events():
    if not _initialized:
        return 0
    try:
        conn = _connect()
        try:
            cur = conn.execute('UPDATE events SET acknowledged = 1 WHERE acknowledged = 0')
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()
    except Exception as exc:
        logger.warning('确认事件失败: %s', exc)
        return 0


def stats():
    if not _initialized:
        return {'enabled': False}
    try:
        s = _execute('SELECT COUNT(*) AS n FROM samples', (), fetch=True)[0]['n']
        e = _execute('SELECT COUNT(*) AS n FROM events', (), fetch=True)[0]['n']
        return {'enabled': True, 'path': _DB_PATH, 'samples': s, 'events': e,
                'retention_days': _RETENTION_DAYS}
    except Exception:
        return {'enabled': False}
