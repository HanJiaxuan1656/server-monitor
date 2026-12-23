"""Track continuous GPU visits without treating a reused PID as the same job."""
from dataclasses import dataclass, field, replace
from secrets import randbits

from monitor_metrics import metric_value

MIN_RUN_SECONDS = 60


@dataclass(frozen=True)
class GpuRun:
    run_id: int
    first_mono: float
    last_mono: float
    owner: str
    started_at: str
    # None marks a confirmed visit. Its rows are queued or already stored.
    pending: tuple | None = ()


@dataclass(frozen=True)
class RunState:
    active: dict = field(default_factory=dict)
    # Confirmed rows survive throttling, failed writes and the end of a task.
    ready: tuple = ()


def _changed(previous, current):
    return bool(previous and current and previous != current)


def observe_runs(previous, server_id, gpus, now, ts_ms, gap_seconds, persist, *, inventory_valid=True):
    """Keep newly confirmed visits until commit. Ordinary snapshots are best effort."""
    runs, confirmations, snapshots = {}, [], []
    if not inventory_valid:
        retained = {key: run for key, run in previous.active.items()
                    if 0 <= now - run.last_mono <= gap_seconds}
        return RunState(retained, previous.ready), []
    incomplete = set()
    for gpu in gpus:
        index = int(gpu.get('index') or 0)
        if gpu.get('processes_valid') is False:
            incomplete.add(index)
        for proc in gpu.get('processes') or []:
            pid = int(proc.get('pid') or 0)
            key = (index, pid)
            if pid <= 0 or key in runs:
                continue
            user = str(proc.get('user') or 'unknown')
            owner = '' if user == 'unknown' else user
            started = proc.get('started_at') or ''
            run = previous.active.get(key)
            if (run is None or not 0 <= now - run.last_mono <= gap_seconds
                    or _changed(run.owner, owner) or _changed(run.started_at, started)):
                run = GpuRun(randbits(63) or 1, now, now, owner, started)
            else:
                run = replace(run, last_mono=now, owner=owner or run.owner,
                              started_at=started or run.started_at)
            confirming = run.pending is not None and now - run.first_mono >= MIN_RUN_SECONDS
            if persist or run.pending == () or confirming:
                row = (server_id, ts_ms, index, pid, user, metric_value(proc.get('gpu_memory')),
                       str(proc.get('type') or 'compute'), metric_value(proc.get('cpu_percent')),
                       metric_value(proc.get('mem_percent'), maximum=100), str(proc.get('cwd') or ''),
                       str(proc.get('command') or ''), run.run_id)
                if run.pending is None:
                    # Retrying the confirmation frame must insert its queued row only once.
                    if row not in previous.ready:
                        snapshots.append(row)
                elif confirming:
                    confirmations.extend(run.pending)
                    confirmations.append(row)
                    run = replace(run, pending=None)
                else:
                    run = replace(run, pending=run.pending + (row,))
            runs[key] = run
    # A failed list read cannot establish an exit. Keep only the last actual
    # observation: missing frames never add rows or advance the 60s gate.
    for key, run in previous.active.items():
        if key[0] in incomplete and 0 <= now - run.last_mono <= gap_seconds:
            runs.setdefault(key, run)
    return RunState(runs, previous.ready + tuple(confirmations)), snapshots


def migrate_legacy_runs(conn, gap_seconds):
    """Split old snapshots only on owner changes or long observation gaps.

    Scan the existing key index from newest to oldest. Only ranges that need
    splitting are rewritten. DDL and the range updates roll back together.
    """
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(gpu_procs)')}
        if 'run_id' not in columns:
            conn.execute('ALTER TABLE gpu_procs ADD COLUMN run_id INTEGER NOT NULL DEFAULT 0')
        ranges = []
        previous_key = None
        owner = ''
        previous_ts = upper = None
        for server, gpu, pid, ts, user in conn.execute(
                'SELECT server_id,gpu_index,pid,ts_ms,user FROM gpu_procs '
                'ORDER BY server_id,gpu_index,pid,ts_ms DESC'):
            key = (server, gpu, pid)
            known = user if user and user != 'unknown' else ''
            if previous_key != key:
                if upper is not None:
                    ranges.append((*previous_key, previous_ts, upper))
                upper, owner = None, ''
            elif ts < previous_ts and (previous_ts - ts > gap_seconds * 1000 or _changed(owner, known)):
                if upper is not None:
                    ranges.append((*key, previous_ts, upper))
                upper, owner = ts, ''
            previous_key, previous_ts, owner = key, ts, known or owner
        if upper is not None:
            ranges.append((*previous_key, previous_ts, upper))
        conn.executemany('UPDATE gpu_procs SET run_id=? WHERE server_id=? AND gpu_index=? '
                         'AND pid=? AND ts_ms BETWEEN ? AND ?',
                         ((-i, *bounds) for i, bounds in enumerate(ranges, 1)))
        conn.execute("INSERT OR REPLACE INTO storage_meta(key,value) "
                     "VALUES ('gpu_runs_complete','1')")
