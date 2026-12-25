"""GPU 分析：按监控服务本地日历分桶，输入为同一读快照中的有序采样和已确认进程。"""
from bisect import bisect_right
from collections import defaultdict
from datetime import datetime, timedelta

from monitor_config import validate_gpu_efficiency
from monitor_efficiency import GpuEfficiency


DAY_OPTIONS = (7, 15)


def hour_edges(end_ms, days):
    """包含今天的自然日。每个边界单独转时间戳，避免假设每天都是 24 个实际小时。"""
    if days not in DAY_OPTIONS:
        raise ValueError('统计范围仅支持 7 天或 15 天')
    today = datetime.fromtimestamp(end_ms / 1000).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    start = today - timedelta(days=days - 1)
    return [int((start + timedelta(hours=i)).timestamp() * 1000) for i in range(days * 24 + 1)]


def merged_intervals(intervals):
    """同一用户在同一卡上的并行进程合并为一段；保留孤立观测点。"""
    current = None
    for start, stop in sorted(intervals):
        if current is None or start > current[1]:
            if current is not None:
                yield current
            current = start, stop
        else:
            current = current[0], max(current[1], stop)
    if current is not None:
        yield current


def _clock(ts):
    return datetime.fromtimestamp(ts / 1000).strftime('%H:%M:%S')


def _daily_tracks(runs, day_edges):
    # 先按卡和用户合并，再按午夜拆分。保留多用户共享时各自的时长。
    owners = defaultdict(list)
    for run in runs:
        owners[run['owner'] or 'unknown'].append((run['first_seen'], run['last_seen']))
    tracks = [[] for _ in day_edges[1:]]
    for user, intervals in sorted(owners.items()):
        by_day = {}
        for start, stop in merged_intervals(intervals):
            day = bisect_right(day_edges, start) - 1
            while True:
                midnight, tomorrow = day_edges[day], day_edges[day + 1]
                end = min(stop, tomorrow)
                if day not in by_day:
                    by_day[day] = {'user': user, 'duration_ms': 0, 'spans': []}
                    tracks[day].append(by_day[day])
                row = by_day[day]
                row['duration_ms'] += end - start
                label = _clock(start) if start == end else _clock(start) + '–' + (
                    '24:00:00' if end == tomorrow else _clock(end))
                row['spans'].append((start - midnight, end - midnight, label))
                if end == stop:
                    break
                start, day = end, day + 1
    return tracks


def _empty_hour():
    return {'util_sum': 0, 'valid': 0, 'free': 0, 'known': 0, 'util_slots': 0, 'state_slots': 0}


def _card_efficiency(tracker, runs):
    result = tracker.result(runs)
    # 仅在同卡上合并已达标时段，不能将两段未达标的短观测拼成一次命中。
    intervals = ((e['first_seen'], e['last_seen']) for key in ('high_memory', 'low_compute')
                 for e in result[key]['episodes'])
    count = duration = 0
    for start, stop in merged_intervals(intervals):
        count += 1
        duration += stop - start
    result['low_load_summary'] = {'count': count, 'duration_ms': duration}
    return result


def build_analysis(edges, end_ms, interval_ms, runs, readings, *, efficiency_rules=None):
    """有效覆盖率按去重的采样时间槽计算；均值和可分配比例按实际有效样本计算。"""
    day_edges = edges[::24]
    rules = validate_gpu_efficiency({} if efficiency_rules is None else efficiency_rules)
    rules['effective_gap_ms'] = min(2 * interval_ms, rules['max_gap_seconds'] * 1000)
    efficiency = defaultdict(lambda: GpuEfficiency(rules))
    runs_by_card = defaultdict(list)
    for run in runs:
        runs_by_card[run['gpu_index']].append(run)
    expected = []
    for start, stop in zip(edges, edges[1:]):
        elapsed = max(0, min(stop, end_ms + 1) - start)
        expected.append((elapsed + interval_ms - 1) // interval_ms)
    hours = defaultdict(lambda: [_empty_hour() for _ in expected])
    # readings 按时间升序，重复落在同一槽的采样不会填平其他缺口。
    last_util, last_state = {}, {}
    for _, ts, index, util, gpu, seq in readings:
        efficiency[index].observe(seq, ts, util, gpu)
        state = gpu.get('allocation_state')
        bucket = bisect_right(edges, ts) - 1
        slot = bucket, (ts - edges[bucket]) // interval_ms
        hour = hours[index][bucket]
        if util is not None:
            hour['util_sum'] += util
            hour['valid'] += 1
            if last_util.get(index) != slot:
                hour['util_slots'] += 1
                last_util[index] = slot
        if state in ('free', 'busy'):
            hour['known'] += 1
            hour['free'] += int(state == 'free')
            if last_state.get(index) != slot:
                hour['state_slots'] += 1
                last_state[index] = slot
    return {
        'range_start': edges[0], 'range_end': end_ms, 'next_midnight_ms': edges[-1],
        'as_of': _clock(end_ms),
        'dates': [datetime.fromtimestamp(ts / 1000).date().isoformat() for ts in day_edges[:-1]],
        'day_lengths_ms': [stop - start for start, stop in zip(day_edges, day_edges[1:])],
        'sample_interval_ms': interval_ms, 'expected_slots': expected, 'efficiency_rules': rules,
        'gpus': [{'gpu_index': index, 'hours': hours[index],
                  'tracks': _daily_tracks(runs_by_card[index], day_edges),
                  'efficiency': _card_efficiency(efficiency[index], runs_by_card[index])}
                 for index in sorted(hours.keys() | runs_by_card.keys())],
    }
