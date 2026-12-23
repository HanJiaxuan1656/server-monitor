#!/usr/bin/env python3
"""无状态解析层：把远端采集输出转换为结构化指标。

本模块不依赖 Flask、SSH 或任何运行时全局状态，可独立单元测试。
"""
from datetime import datetime
import math
import re
import time
import xml.etree.ElementTree as ET

from monitor_metrics import gpu_memory_values, metric_value

MONTH_MAP = {
    'Jan': '01', 'Feb': '02', 'Mar': '03', 'Apr': '04',
    'May': '05', 'Jun': '06', 'Jul': '07', 'Aug': '08',
    'Sep': '09', 'Oct': '10', 'Nov': '11', 'Dec': '12',
}

IGNORED_NET_PREFIXES = ('lo', 'docker', 'veth', 'br-', 'virbr', 'tun', 'tap')
NA_STRINGS = {'', 'none', 'n/a', '[n/a]', '[not supported]', 'not supported', 'err!'}

GPU_FREE_UTIL_THRESHOLD = 10
GPU_FREE_MEM_RATIO = 0.05
GPU_NEGLIGIBLE_PROC_MIB = 256


def set_gpu_free_thresholds(util_threshold=10, mem_ratio=0.05, negligible_proc_mib=256):
    """由主程序在启动时注入可配置的 GPU 空闲判定阈值。"""
    global GPU_FREE_UTIL_THRESHOLD, GPU_FREE_MEM_RATIO, GPU_NEGLIGIBLE_PROC_MIB
    GPU_FREE_UTIL_THRESHOLD = util_threshold
    GPU_FREE_MEM_RATIO = mem_ratio
    GPU_NEGLIGIBLE_PROC_MIB = negligible_proc_mib


# ============ 通用解析辅助函数 ============
def parse_sections(output, nonce=None):
    """按分隔符切分采集输出；nonce 模式下忽略远端输出里的伪造标记。"""
    prefix = '##S:' + (nonce + ':' if nonce else '')
    sections = {}
    current = None
    lines = []
    for line in output.splitlines():
        if line.startswith(prefix) and line.endswith('##'):
            if current:
                sections[current] = lines
            current = line[len(prefix):-2]
            lines = []
        elif current:
            lines.append(line)
    if current:
        sections[current] = lines
    return sections


def safe_int(val, default=0):
    try:
        return int(str(val).strip())
    except Exception:
        return default


def safe_float(val, default=0.0):
    try:
        return float(str(val).strip())
    except Exception:
        return default


def parse_optional_int(val):
    """解析可能为 [Not Supported] / N/A 的整型读数，不支持时返回 None。"""
    text = str(val).strip()
    if text.lower() in NA_STRINGS:
        return None
    try:
        return int(float(text))
    except Exception:
        return None


def parse_optional_float(val):
    """解析可能为 [Not Supported] / N/A 的浮点读数，不支持时返回 None。"""
    text = str(val).strip()
    if text.lower() in NA_STRINGS:
        return None
    try:
        return float(text)
    except Exception:
        return None


def _finite_optional_float(val):
    number = parse_optional_float(val)
    return number if number is not None and math.isfinite(number) else None


def _first(section_lines, default=''):
    return section_lines[0] if section_lines else default


def parse_cpu_stat_line(line):
    """解析 /proc/stat 的第一行 cpu 累计 jiffies，返回 (total, idle_all)。"""
    parts = line.strip().split()
    if len(parts) < 5 or parts[0] != 'cpu':
        return None
    nums = [safe_int(x, -1) for x in parts[1:]]
    if any(n < 0 for n in nums[:8]):
        return None
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
    # Linux /proc/stat 列顺序: user nice system idle iowait irq softirq steal [guest guest_nice]
    # guest/guest_nice 已包含在 user/nice 中，计算 total 时只累加前 8 项
    total = sum(nums[:8])
    return total, idle


def calc_cpu_usage(prev_stat, curr_stat):
    """根据两次 /proc/stat 快照计算区间瞬时 CPU 使用率百分比。"""
    if not curr_stat:
        return 0.0
    if prev_stat:
        delta_total = curr_stat[0] - prev_stat[0]
        delta_idle = curr_stat[1] - prev_stat[1]
        if delta_total > 0:
            busy = max(0, delta_total - delta_idle)
            return round(min(100.0, busy / delta_total * 100.0), 1)
    # 没有任何前置快照时退回累计占比
    total, idle = curr_stat
    if total > 0:
        return round(min(100.0, max(0, total - idle) / total * 100.0), 1)
    return 0.0


def parse_meminfo(lines):
    """解析 /proc/meminfo 键值，返回 (memory_dict, swap_dict)，单位字节。"""
    kv = {}
    trusted = {}
    for line in lines:
        if ':' not in line:
            continue
        key, rest = line.split(':', 1)
        key = key.strip()
        match = re.fullmatch(r'\s*(\d+)\s*(?:kB)?\s*', rest)
        trusted[key] = int(match.group(1)) * 1024 if match else None
        nums = re.findall(r'\d+', rest)
        if nums:
            kv[key.strip()] = int(nums[0]) * 1024

    mem_total = kv.get('MemTotal', 0)
    mem_free = kv.get('MemFree', 0)
    if 'MemAvailable' in kv:
        mem_avail = kv['MemAvailable']
    else:
        mem_avail = min(
            mem_total,
            mem_free + kv.get('Buffers', 0) + kv.get('Cached', 0) + kv.get('SReclaimable', 0),
        )
    mem_used = max(0, mem_total - mem_avail) if mem_total else 0
    mem_pct = round(mem_used / mem_total * 100, 1) if mem_total else 0.0
    total_valid = trusted.get('MemTotal') is not None and mem_total > 0
    if 'MemAvailable' in trusted:
        percent_valid = (total_valid and trusted['MemAvailable'] is not None
                         and 0 <= trusted['MemAvailable'] <= mem_total)
    else:
        fallback_keys = ('MemFree', 'Buffers', 'Cached', 'SReclaimable')
        percent_valid = (total_valid and trusted.get('MemFree') is not None
                         and all(trusted.get(key, 0) is not None
                                 and 0 <= trusted.get(key, 0) <= mem_total
                                 for key in fallback_keys))

    swap_total = kv.get('SwapTotal', 0)
    swap_free = kv.get('SwapFree', 0)
    swap_used = max(0, swap_total - swap_free) if swap_total else 0
    swap_pct = round(swap_used / swap_total * 100, 1) if swap_total else 0.0

    return (
        {
            'total': mem_total,
            'used': mem_used,
            'free': mem_free,
            'available': mem_avail,
            'percent': mem_pct,
            'percent_valid': percent_valid,
        },
        {
            'total': swap_total,
            'used': swap_used,
            'free': swap_free,
            'percent': swap_pct,
        },
    )


def parse_net_dev(lines):
    """解析 /proc/net/dev，汇总物理/主网卡收发累计字节 (rx_bytes, tx_bytes)。"""
    rx, tx, _, _ = _parse_net_counters(lines)
    return rx, tx


def _parse_net_counters(lines):
    """Retain per-direction validity and interface identity beside numeric totals."""
    interfaces = []

    for line in lines:
        if ':' not in line:
            continue
        iface, rest = line.split(':', 1)
        iface = iface.strip()
        if not iface or iface == 'lo':
            continue
        fields = rest.split()
        if len(fields) < 9:
            rx, tx = -1, -1
        else:
            rx = safe_int(fields[0], -1)
            tx = safe_int(fields[8], -1)
        interfaces.append((iface, rx, tx))

    primary = [row for row in interfaces if not row[0].startswith(IGNORED_NET_PREFIXES)]
    selected = primary or interfaces
    rx_valid = bool(selected) and all(row[1] >= 0 for row in selected)
    tx_valid = bool(selected) and all(row[2] >= 0 for row in selected)
    rx = sum(max(0, row[1]) for row in selected)
    tx = sum(max(0, row[2]) for row in selected)
    names = tuple(sorted(row[0] for row in selected))
    return rx, tx, (rx_valid, tx_valid), names


def parse_who_login_map(lines):
    """将 `LC_ALL=C who` 解析为 {(user, tty): 'MM-DD HH:MM'} 与 {tty: 'MM-DD HH:MM'}。"""
    by_user_tty = {}
    by_tty = {}
    for line in lines:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        user, tty, rest = parts[0], parts[1], parts[2]
        login_str = None
        m = re.search(r'\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})\s+(\d{2}:\d{2})\b', rest)
        if m:
            login_str = f"{MONTH_MAP[m.group(1)]}-{int(m.group(2)):02d} {m.group(3)}"
        else:
            m_iso = re.search(r'\b(?:\d{4}-)?(\d{2}-\d{2})\s+(\d{2}:\d{2})\b', rest)
            if m_iso:
                login_str = f"{m_iso.group(1)} {m_iso.group(2)}"
        if login_str:
            by_user_tty[(user, tty)] = login_str
            by_tty[tty] = login_str
    return by_user_tty, by_tty


def parse_users(w_lines, who_lines):
    """分别解析 w -h 与回退 who，避免回退时把登录时间错放到 idle/what。"""
    by_user_tty, by_tty = parse_who_login_map(who_lines)
    users = []

    w_valid = [ln.strip() for ln in w_lines if ln.strip()]
    if w_valid:
        for line in w_valid:
            parts = line.split(None, 7)
            if len(parts) >= 8:
                user, tty, frm, login_col, idle, what = (
                    parts[0], parts[1], parts[2], parts[3], parts[4], parts[7]
                )
                exact_login = by_user_tty.get((user, tty)) or by_tty.get(tty) or login_col
                users.append({
                    'name': user, 'tty': tty, 'from': frm,
                    'login': exact_login, 'idle': idle, 'what': what,
                })
            elif len(parts) == 7:
                # FROM 存在但 WHAT 为空（USER TTY FROM LOGIN@ IDLE JCPU PCPU）
                user, tty, frm, login_col, idle = (
                    parts[0], parts[1], parts[2], parts[3], parts[4]
                )
                exact_login = by_user_tty.get((user, tty)) or by_tty.get(tty) or login_col
                users.append({
                    'name': user, 'tty': tty, 'from': frm,
                    'login': exact_login, 'idle': idle, 'what': '-',
                })
            elif len(parts) >= 5:
                user, tty, frm, login_col, idle = (
                    parts[0], parts[1], parts[2], parts[3], parts[4]
                )
                exact_login = by_user_tty.get((user, tty)) or by_tty.get(tty) or login_col
                users.append({
                    'name': user, 'tty': tty, 'from': frm,
                    'login': exact_login, 'idle': idle, 'what': '-',
                })
        return users

    for line in who_lines:
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 2:
            continue
        user, tty = parts[0], parts[1]
        exact_login = by_user_tty.get((user, tty)) or by_tty.get(tty) or ''
        frm = ''
        m_from = re.search(r'\(([^)]+)\)\s*$', line)
        if m_from:
            frm = m_from.group(1)
        users.append({
            'name': user, 'tty': tty, 'from': frm or '-',
            'login': exact_login, 'idle': '-', 'what': '-',
        })
    return users


def _should_skip_mount(mount):
    return (
        mount == '/snap' or mount.startswith('/snap/')
        or mount == '/boot' or mount.startswith('/boot/')
        or '/docker/overlay' in mount
    )


def _gpu_bus_key(bus_id):
    """Normalize XML/CSV domain padding and hex case for the same PCI device."""
    parts = re.fullmatch(r'([0-9a-fA-F]+):([0-9a-fA-F]+):([0-9a-fA-F]+)\.([0-9a-fA-F]+)', bus_id)
    return tuple(int(part, 16) for part in parts.groups()) if parts else bus_id


def _xml_gpu_processes(lines, bus_map):
    """Return legacy-shaped process rows plus the GPUs with complete process data."""
    rows, valid = [], set()
    try:
        root = ET.fromstring('\n'.join(lines))
    except (ET.ParseError, ValueError):
        return rows, valid
    if root.tag != 'nvidia_smi_log':
        return rows, valid
    for device in root.findall('gpu'):
        bus_id = device.findtext('pci/pci_bus_id') or device.get('id', '')
        index = bus_map.get(_gpu_bus_key(bus_id))
        processes = device.find('processes')
        if index is None or processes is None:
            continue
        complete = not (processes.text or '').strip()
        for process in processes:
            if process.tag != 'process_info':
                complete = False
                continue
            pid = (process.findtext('pid') or '').strip()
            if not pid.isascii() or not pid.isdigit() or int(pid) <= 0:
                complete = False
                continue
            types = (process.findtext('type') or '').strip().upper().split('+')
            labels = {'C': 'compute', 'G': 'graphics', 'M': 'mps'}
            kind = '+'.join(labels.get(value, value.lower()) for value in types if value) or 'unknown'
            memory = re.fullmatch(r'([0-9]+) MiB', (process.findtext('used_memory') or '').strip())
            # An unsupported per-process memory reading still establishes occupancy.
            rows.append((pid, bus_id, memory[1] if memory else None, kind,
                         process.findtext('process_name') or 'unknown'))
        if complete:
            valid.add(index)
    return rows, valid


def parse_server_data(output, server_id, server_meta=None, static_info=None, prev_sample=None,
                      now_mono=None, nonce=None, max_idle_gap=45):
    """将远端采集输出解析为结构化指标，返回 (data, new_static_info, new_sample)。"""
    sec = parse_sections(output, nonce=nonce)
    if 'end' not in sec or ('meminfo' not in sec and 'cpu_stat' not in sec):
        raise ValueError('远端采集输出不完整或被截断')
    srv = server_meta or {'name': server_id, 'host': ''}
    now_mono = time.monotonic() if now_mono is None else now_mono
    prev_sample = prev_sample or {}
    static_info = dict(static_info) if static_info else {}

    # 静态硬件信息（本次含静态段落则刷新，否则复用缓存）
    if 'hostname' in sec:
        static_info['hostname'] = _first(sec.get('hostname', []), '').strip()
    if 'os' in sec:
        static_info['os'] = _first(sec.get('os', []), '').strip()
    if 'kernel' in sec:
        static_info['kernel'] = _first(sec.get('kernel', []), '').strip()
    if 'cpu_model' in sec:
        static_info['cpu_model'] = _first(sec.get('cpu_model', []), '').strip()
    if 'cpu_cores' in sec:
        static_info['cpu_cores'] = safe_int(_first(sec.get('cpu_cores', []), '0'))

    data = {
        'status': 'online',
        'server_id': server_id,
        'name': srv.get('name', server_id),
        'host': srv.get('host', ''),
        'timestamp': datetime.now().strftime('%H:%M:%S'),
        'timestamp_ms': int(time.time() * 1000),
        'hostname': static_info.get('hostname', ''),
        'uptime': _first(sec.get('uptime', []), '').strip(),
        'os': static_info.get('os', ''),
        'kernel': static_info.get('kernel', ''),
    }

    # CPU（优先对比首帧 cpu_stat_prev，否则对比上次轮询快照）
    inline_prev = parse_cpu_stat_line(_first(sec.get('cpu_stat_prev', []), ''))
    curr_cpu_stat = parse_cpu_stat_line(_first(sec.get('cpu_stat', []), ''))
    baseline_cpu_stat = inline_prev or prev_sample.get('cpu_stat')
    cpu_usage = calc_cpu_usage(baseline_cpu_stat, curr_cpu_stat)
    usage_valid = False
    if baseline_cpu_stat and curr_cpu_stat:
        delta_total = curr_cpu_stat[0] - baseline_cpu_stat[0]
        delta_idle = curr_cpu_stat[1] - baseline_cpu_stat[1]
        usage_valid = delta_total > 0 and 0 <= delta_idle <= delta_total

    loadavg_line = _first(sec.get('loadavg', []), '').strip()
    la = loadavg_line.split()[:3]
    load_avg = [_finite_optional_float(x) for x in la] if len(la) >= 3 else [0.0, 0.0, 0.0]

    data['cpu'] = {
        'model': static_info.get('cpu_model', ''),
        'cores': static_info.get('cpu_cores', 0),
        'usage': cpu_usage,
        'usage_valid': usage_valid,
        'load_avg': load_avg,
    }

    # 内存 & Swap（来自 /proc/meminfo）
    mem_dict, swap_dict = parse_meminfo(sec.get('meminfo', []))
    data['memory'] = mem_dict
    data['swap'] = swap_dict

    # 磁盘（过滤系统/snap/docker 挂载并按物理设备与容量去重，保留主挂载点）
    disk_by_dev = {}
    for line in sec.get('disk', []):
        parts = line.split(None, 5)
        if len(parts) >= 6:
            try:
                mount = parts[5].strip()
                if _should_skip_mount(mount):
                    continue
                dk = {
                    'device': parts[0],
                    'total': int(parts[1]),
                    'used': int(parts[2]),
                    'free': int(parts[3]),
                    'percent': int(parts[4].rstrip('%')),
                    'mount': mount,
                }
                dedup_key = (dk['device'], dk['total'])
                prev_dk = disk_by_dev.get(dedup_key)
                if prev_dk is None or len(dk['mount']) < len(prev_dk['mount']):
                    disk_by_dev[dedup_key] = dk
            except Exception:
                pass
    data['disks'] = list(disk_by_dev.values())

    # 网络 I/O 实时速率
    rx_total, tx_total, net_valid, net_interfaces = _parse_net_counters(sec.get('net_dev', []))
    rx_bps, tx_bps = 0.0, 0.0
    rx_valid, tx_valid = False, False
    prev_net = prev_sample.get('net')
    if prev_net:
        prev_ts, prev_rx, prev_tx = prev_net
        dt = now_mono - prev_ts
        prev_valid = prev_sample.get('net_valid', (True, True))
        same_interfaces = prev_sample.get('net_interfaces', net_interfaces) == net_interfaces
        if math.isfinite(dt) and dt > 0.05 and same_interfaces:
            rx_valid = net_valid[0] and prev_valid[0] and rx_total >= prev_rx
            tx_valid = net_valid[1] and prev_valid[1] and tx_total >= prev_tx
            if rx_valid:
                rx_bps = round((rx_total - prev_rx) / dt, 1)
            if tx_valid:
                tx_bps = round((tx_total - prev_tx) / dt, 1)
    data['network'] = {
        'rx_bps': rx_bps,
        'tx_bps': tx_bps,
        'rx_total': rx_total,
        'tx_total': tx_total,
        'rx_valid': rx_valid,
        'tx_valid': tx_valid,
    }

    # GPU 信息（index 与 gpu_bus_id 合并采集，非数值字段保留为 None）
    bus_map = {}
    data['gpus'] = []
    # Legacy NONE meant a failed nvidia-smi call, not a confirmed empty host.
    inventory = [line.strip() for line in sec.get('gpu_info', []) if line.strip()]
    for line in inventory:
        p = [x.strip() for x in line.split(',')]
        if len(p) >= 10:
            idx = safe_int(p[0], -1)
            if idx < 0:
                continue
            bus_id = p[1]
            bus_map[_gpu_bus_key(bus_id)] = idx
            utilization = _finite_optional_float(p[9])
            memory_used = _finite_optional_float(p[7])
            memory_total = _finite_optional_float(p[8])
            utilization_valid = utilization is not None and 0 <= utilization <= 100
            memory_valid = (memory_used is not None and memory_total is not None
                            and 0 <= memory_used <= memory_total and memory_total > 0)
            data['gpus'].append({
                'index': idx,
                'name': p[2],
                'temperature': parse_optional_int(p[3]),
                'fan_speed': parse_optional_int(p[4]),
                'power_draw': _finite_optional_float(p[5]),
                'power_limit': _finite_optional_float(p[6]),
                'memory_used': memory_used if memory_used is not None else 0,
                'memory_total': memory_total if memory_total is not None else 0,
                'utilization': max(0, min(100, utilization)) if utilization is not None else 0,
                'utilization_valid': utilization_valid,
                'memory_valid': memory_valid,
                'processes': [],
            })

    data['gpu_inventory_valid'] = inventory == ['NO_DEVICES'] or (
        bool(inventory) and len(inventory) == len(data['gpus']) == len(bus_map)
        == len({gpu['index'] for gpu in data['gpus']}))
    if not data['gpu_inventory_valid']:
        # A partial or ambiguous index-to-bus mapping cannot establish ownership.
        data['gpus'].clear()
        bus_map.clear()

    # v2 加入启动时间；旧采集数据没有该列。最后一列仍允许命令中含 |。
    proc_details = {}
    has_start = 'proc_details_v2' in sec
    section = 'proc_details_v2' if has_start else 'proc_details'
    for line in sec.get(section, []):
        parts = line.split('|', 6 if has_start else 5)
        if len(parts) != (7 if has_start else 6):
            continue
        proc_details[parts[0].strip()] = {
            'user': parts[1].strip() or 'unknown',
            'cpu_percent': _finite_optional_float(parts[2]),
            'mem_percent': _finite_optional_float(parts[3]),
            'started_at': parts[4].strip() if has_start else '',
            'cwd': parts[-2].strip(),
            'command': parts[-1].strip(),
        }

    gpu_by_idx = {g['index']: g for g in data['gpus']}
    gpu_proc_seen = {}
    if 'gpu_procs_xml' in sec:
        process_rows, valid_process_gpus = _xml_gpu_processes(sec['gpu_procs_xml'], bus_map)
    elif 'gpu_procs' in sec:
        # Compatibility with previously recorded CSV collection output.
        process_rows = [[x.strip() for x in line.split(',')]
                        for line in sec['gpu_procs'] if line.strip().upper() != 'NONE']
        valid_process_gpus = set(gpu_by_idx) if sec['gpu_procs'] else set()
        if any(len(row) < 3 or safe_int(row[0]) <= 0 or _gpu_bus_key(row[1]) not in bus_map
               for row in process_rows):
            valid_process_gpus.clear()
    else:
        process_rows, valid_process_gpus = [], set()
    for gpu in data['gpus']:
        gpu['processes_valid'] = gpu['index'] in valid_process_gpus
    for p in process_rows:
        if len(p) >= 3:
            pid, bus_id = p[:2]
            gpu_mem = safe_int(p[2], -1)
            if gpu_mem < 0:
                gpu_mem = None
            proc_type = p[3].lower() if len(p) >= 4 and p[3] else 'compute'
            gpu_idx = bus_map.get(_gpu_bus_key(bus_id), -1)
            if gpu_idx not in gpu_by_idx:
                continue
            pid_int = safe_int(pid)
            key = (gpu_idx, pid_int)
            if key in gpu_proc_seen:
                existing = gpu_proc_seen[key]
                old_mem = existing['gpu_memory']
                existing['gpu_memory'] = (max(old_mem, gpu_mem)
                                          if old_mem is not None and gpu_mem is not None else None)
                if proc_type not in existing['type']:
                    existing['type'] = f"{existing['type']}+{proc_type}"
                continue
            info = proc_details.get(pid, {})
            proc = {
                'pid': pid_int,
                'started_at': info.get('started_at', ''),
                'gpu_memory': gpu_mem,
                'type': proc_type,
                'user': info.get('user', 'unknown'),
                'command': info.get('command', p[4] if len(p) >= 5 else 'unknown'),
                'cpu_percent': info.get('cpu_percent'),
                'mem_percent': info.get('mem_percent'),
                'cwd': info.get('cwd', ''),
            }
            gpu_proc_seen[key] = proc
            gpu_by_idx[gpu_idx]['processes'].append(proc)

    # Only consecutive, confirmed idle observations count. Neither reading the
    # cache nor waiting for the next poll can add time to a card's streak.
    prior_idle = prev_sample.get('gpu_idle', {})
    idle = {}
    buses = {index: bus for bus, index in bus_map.items()}
    for g in data['gpus']:
        g['allocation_state'] = gpu_allocation_state(g)
        g['free'] = g['allocation_state'] == 'free'
        g['idle_seconds'] = None
        bus_id = buses.get(g['index'])
        if g['free'] and bus_id and math.isfinite(now_mono):
            key = (g['index'], bus_id, g['name'], g['memory_total'])
            start, last = prior_idle.get(key, (now_mono, now_mono))
            if not 0 <= now_mono - last <= max_idle_gap:
                start = now_mono
            idle[key] = (start, now_mono)
            g['idle_seconds'] = int(now_mono - start)

    # 在线用户
    data['users'] = parse_users(sec.get('w', []), sec.get('who', []))

    new_sample = {
        'gpu_idle': idle,
        'cpu_stat': curr_cpu_stat,
        'net': (now_mono, rx_total, tx_total),
        'net_valid': tuple(valid and math.isfinite(now_mono) for valid in net_valid),
        'net_interfaces': net_interfaces,
    }
    return data, static_info, new_sample


def is_gpu_free(gpu):
    """判定单张 GPU 是否处于空闲可分配状态。"""
    return gpu_allocation_state(gpu) == 'free'


def _gpu_process_state(gpu):
    """明确的占用优先；只有已测量、低于阈值的纯图形进程可以忽略。"""
    unknown = gpu.get('processes_valid', True) is not True
    for proc in gpu.get('processes') or []:
        if str(proc.get('type') or '').lower() != 'graphics' or GPU_NEGLIGIBLE_PROC_MIB <= 0:
            return 'busy'
        memory = metric_value(proc.get('gpu_memory'))
        if memory is None:
            unknown = True
        elif memory >= GPU_NEGLIGIBLE_PROC_MIB:
            return 'busy'
    return 'unknown' if unknown else 'free'


def gpu_allocation_state(gpu):
    """Unknown readings cannot establish that a GPU is safe to allocate."""
    util = metric_value(gpu.get('utilization'), gpu.get('utilization_valid', True), maximum=100)
    used, total = gpu_memory_values(gpu)
    if util is None or total is None:
        return 'unknown'
    if util > GPU_FREE_UTIL_THRESHOLD or used / total >= GPU_FREE_MEM_RATIO:
        return 'busy'
    return _gpu_process_state(gpu)
