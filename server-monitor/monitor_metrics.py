"""Shared metric quality rules for summaries, live history and persistence."""
import math


def metric_value(value, valid=True, minimum=0, maximum=None):
    """Return a finite valid reading, keeping zero distinct from unknown."""
    if valid is not True or value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if (not math.isfinite(number) or (minimum is not None and number < minimum)
            or (maximum is not None and number > maximum)):
        return None
    return number


def gpu_memory_values(gpu):
    used = metric_value(gpu.get('memory_used'), gpu.get('memory_valid', True))
    total = metric_value(gpu.get('memory_total'), gpu.get('memory_valid', True))
    if used is None or total is None or total <= 0 or used > total:
        return None, None
    return used, total


def gpu_memory_percent(gpu):
    used, total = gpu_memory_values(gpu)
    return round(used / total * 100, 1) if total is not None else None


def gpu_average(gpus):
    values = [metric_value(gpu.get('utilization'), gpu.get('utilization_valid', True),
                           maximum=100) for gpu in gpus]
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def _history_gpu(gpu, inventory_valid):
    # 旧采样只有比例，不能根据当前显卡容量反推当时的已用显存。
    percent = gpu_memory_percent(gpu) if inventory_valid else None
    state = gpu.get('allocation_state')
    return {
        'index': gpu.get('index'),
        'util': metric_value(gpu.get('utilization'), gpu.get('utilization_valid', True), maximum=100),
        'temp': metric_value(gpu.get('temperature'), maximum=200),
        'mem_pct': percent,
        'mem_used_mib': float(gpu['memory_used']) if percent is not None else None,
        'allocation_state': state if inventory_valid and state in ('free', 'busy') else 'unknown',
    }


def history_values(data):
    cpu = data.get('cpu') or {}
    memory = data.get('memory') or {}
    network = data.get('network') or {}
    gpus = data.get('gpus') or []
    return {
        'cpu': metric_value(cpu.get('usage'), cpu.get('usage_valid', True), maximum=100),
        'mem': metric_value(memory.get('percent'), memory.get('percent_valid', True), maximum=100),
        'rx_bps': metric_value(network.get('rx_bps'), network.get('rx_valid', True)),
        'tx_bps': metric_value(network.get('tx_bps'), network.get('tx_valid', True)),
        'gpu_util_avg': gpu_average(gpus),
        'gpus': [_history_gpu(gpu, data.get('gpu_inventory_valid', True)) for gpu in gpus],
    }


def gpu_user_memory(gpu, total_used):
    """一个用户在同一卡只计一次。任一进程显存缺失则不虚报该用户的合计。"""
    by_user = {}
    for proc in gpu.get('processes') or []:
        user = str(proc.get('user') or '').strip()
        if not user or user == 'unknown':
            continue
        previous = by_user.get(user, 0)
        memory = metric_value(proc.get('gpu_memory'))
        by_user[user] = previous + memory if previous is not None and memory is not None else None
    known = sum(value for value in by_user.values() if value is not None)
    remaining = max(0, total_used - known) if total_used is not None else None
    return by_user, remaining
