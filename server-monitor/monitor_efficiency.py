"""从历史观测中找出需要人工核对的整卡时段和长时进程，不做进程级算力归因。"""
from bisect import bisect_left
from datetime import datetime

from monitor_metrics import metric_value


LOW_LOAD_MS = 30 * 60 * 1000
LONG_RUN_MS = 24 * 60 * 60 * 1000
MAX_GAP_MS = 120_000
MAX_RELATED = 3


def _stamp(ts):
    return datetime.fromtimestamp(ts / 1000).strftime('%Y-%m-%d %H:%M:%S')


def _period(start, end):
    return {'first_seen': start, 'last_seen': end, 'duration_ms': end - start,
            'start_label': _stamp(start), 'end_label': _stamp(end)}


class _LowLoadRule:
    """独立跟踪有效观测和命中区间。已知未命中与无法判断是两种不同结果。"""

    def __init__(self, memory_limit, util_limit):
        self.memory_limit = memory_limit
        self.util_limit = util_limit
        self.observed_since = self.start = None
        self.sufficient = False
        self.episodes = []

    def observe(self, ts, util, memory, continuous):
        valid = memory is not None and util is not None
        match = valid and memory > self.memory_limit and util < self.util_limit
        if not continuous or not valid:
            self.observed_since = None
        if not continuous or not match:
            self.finish()
        if not valid:
            return
        if self.observed_since is None:
            self.observed_since = ts
        if ts - self.observed_since >= LOW_LOAD_MS:
            self.sufficient = True
        if not match:
            return
        if self.start is None:
            self.start = ts
            self.util_sum = self.count = 0
            self.minimum = memory
        self.end = ts
        self.minimum = min(self.minimum, memory)
        self.util_sum += util
        self.count += 1

    def finish(self):
        if self.start is not None and self.end - self.start >= LOW_LOAD_MS:
            self.episodes.append({**_period(self.start, self.end), 'samples': self.count,
                                  'avg_utilization': round(self.util_sum / self.count, 2),
                                  'min_memory': self.minimum, 'process_count': 0, 'processes': []})
        self.start = None

    def result(self, runs):
        self.finish()
        # 同一卡同一规则的区间有序且互不重叠。只关联实际相交的进程，限制展示数量。
        ends = [item['last_seen'] for item in self.episodes]
        for run in runs:
            i = bisect_left(ends, run['first_seen'])
            while i < len(ends) and self.episodes[i]['first_seen'] <= run['last_seen']:
                item = self.episodes[i]
                item['process_count'] += 1
                if len(item['processes']) < MAX_RELATED:
                    item['processes'].append({'user': run['owner'] or 'unknown', 'pid': run['pid']})
                i += 1
        return {'sufficient': self.sufficient, 'episodes': self.episodes}


class GpuEfficiency:
    """单卡按时间流式处理，只保留正在判断的区间、命中结果和已聚合的进程。"""

    def __init__(self, interval_ms):
        self.gap_ms = min(2 * interval_ms, MAX_GAP_MS)
        self.last_seq = self.last_ts = None
        self.high_memory = _LowLoadRule(80, 10)  # 百分比
        self.low_compute = _LowLoadRule(2048, 5)  # MiB

    def observe(self, seq, ts, util, gpu):
        # 序号来自整个节点的采样行。清单缺卡或某帧 JSON 损坏也必须中断连续计时。
        continuous = (self.last_seq is not None and seq == self.last_seq + 1
                      and 0 < ts - self.last_ts <= self.gap_ms)
        self.last_seq, self.last_ts = seq, ts
        valid = gpu.get('memory_valid', True)
        self.high_memory.observe(ts, util, metric_value(gpu.get('mem_pct'), valid, maximum=100), continuous)
        self.low_compute.observe(ts, util, metric_value(gpu.get('mem_used_mib'), valid), continuous)

    def result(self, runs):
        profiles, long_runs = {}, []
        runs.sort(key=lambda r: (-r['last_seen'], r['pid']))
        for run in runs:
            owner = run['owner'] or 'unknown'
            first, last = run['first_seen'], run['last_seen']
            peak = metric_value(run['peak_process_mem'])
            if owner not in profiles:
                profiles[owner] = {'user': owner, 'task_count': 0, 'peak_process_mem': None,
                                   'longest_ms': 0, 'last_seen': last, 'last_label': _stamp(last)}
            profile = profiles[owner]
            profile['task_count'] += 1
            profile['longest_ms'] = max(profile['longest_ms'], last - first)
            if peak is not None:
                profile['peak_process_mem'] = max(profile['peak_process_mem'] or 0, peak)
            if last - first >= LONG_RUN_MS:
                long_runs.append({**_period(first, last), 'user': owner, 'pid': run['pid'],
                                  'peak_process_mem': peak})
        return {'high_memory': self.high_memory.result(runs),
                'low_compute': self.low_compute.result(runs),
                'long_runs': long_runs, 'profiles': list(profiles.values())}
