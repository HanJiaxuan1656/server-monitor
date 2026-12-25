#!/usr/bin/env python3
"""实验室服务器监控仪表盘 - 后端服务"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait as wait_for_futures
from datetime import datetime, timedelta
import base64
import copy
import gzip
import hashlib
import hmac
import atexit
import json
import logging
import math
import os
import re
import secrets
import socket
import sys
import threading
import time

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
import paramiko

import monitor_storage as storage
from monitor_analysis import DAY_OPTIONS
from monitor_persistence import PersistenceQueue
from monitor_metrics import gpu_user_memory, metric_value, gpu_average, gpu_memory_values, history_values
from monitor_config import (
    DEFAULT_CONFIG as _DEFAULT_CONFIG,
    load_config as _load_config, load_dotenv as _load_dotenv,
)
from monitor_security import (
    PBKDF2_ITERATIONS, hash_password, verify_password, SlidingWindowLimiter,
    is_loopback_host, configure_logging as _configure_logging,
    validate_config as _validate_config,
)
from monitor_ssh import (
    TofuHostKeyPolicy, build_collect_cmd, SSHConnectionManager,
)

logging.getLogger('paramiko').setLevel(logging.CRITICAL)
logging.getLogger('werkzeug').setLevel(logging.WARNING)
logger = logging.getLogger('server_monitor')

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
KNOWN_HOSTS_PATH = os.path.join(BASE_DIR, 'known_hosts')
DOTENV_PATH = os.environ.get('SERVER_MONITOR_ENV_FILE') or os.path.join(BASE_DIR, '.env')
PBKDF2_ITERATIONS = 200_000

app = Flask(__name__)

# ============ 默认配置与状态容器 ============
DEFAULT_CONFIG = _DEFAULT_CONFIG

CONFIG = {}
SERVERS = {}

server_cache = {}
static_cache = {}
prev_samples = {}
history_cache = {}
last_probe_mono = {}
cache_lock = threading.Lock()
_gpu_usage_cache = {}
_history_cache = {}
_range_cache_lock = threading.Lock()
_range_key_locks = tuple(threading.Lock() for _ in range(64))
_range_cache_generation = 0
_RANGE_CACHE_TTL_SECONDS = 15
_RANGE_CACHE_MAX_ENTRIES = 128

# 每节点当前处于告警状态的 kind 集合；持续恢复后清除闩锁，允许下次再告警
_active_health = {}
# key = (server_id, kind) -> 第一次有效超限的单调时钟
_alert_pending = {}
_last_observation = {}
_health_lock = threading.Lock()

# 告警恢复闩：指标连续处于安全区达到设定时长才解锁，避免阈值附近抖动刷屏
# key = (server_id, kind) -> 首次进入安全区的单调时钟
_recovery_pending = {}
_recovery_lock = threading.Lock()

# 安全线需比告警线低一档，否则在告警线附近抖动会不断重置恢复计时
TEMP_RECOVERY_MARGIN = 2    # 温度需 <= 阈值 - 2°C
DISK_RECOVERY_MARGIN = 5    # 磁盘需 <= 阈值 - 5%

server_locks = {}
server_locks_guard = threading.Lock()

_collector_pool = None
_pool_lock = threading.Lock()

_STORAGE_MAINTENANCE_INTERVAL = 3600
_EVENT_RETRY_INTERVAL = 5
_storage_maintenance_stop = threading.Event()
_storage_maintenance_thread = None
_persistence_worker = None
_persistence_context = threading.local()
_persistence_lock = threading.Lock()

# 采集调度：每节点独立在途任务，慢节点不阻塞其他节点
_inflight = {}
_inflight_started = {}
_last_submit = {}
_stalled_reported = set()
_scheduler_lock = threading.Lock()
_collection_tasks = {}
_collection_context = threading.local()
_collector_thread = None
_collector_stop = threading.Event()
_collector_started_mono = None
_collector_tick_mono = None
_last_success_mono = {}
_last_success_ms = {}
_collector_lifecycle_lock = threading.Lock()
COLLECT_TIMEOUT = 15
STALL_TIMEOUT = 45

AUTH_STATE = {
    'enabled': True,
    'username': 'admin',
    'password_hash': '',
    'secret_key': '',
    'session_hours': 12,
}
GENERATED_PASSWORD = None
ASSET_VERSION = str(int(time.time()))
# Task numbers are local to one collector process, even across rapid restarts.
INSTANCE_ID = secrets.token_hex(16)

# ============ 配置加载与凭据隔离 ============
def _cfg_int(val, default):
    try:
        return int(str(val).strip())
    except Exception:
        return default


def _cfg_float(val, default):
    try:
        return float(str(val).strip())
    except Exception:
        return default


def load_dotenv(path=None):
    """从被 gitignore 覆盖的 .env 注入凭据，不覆盖已有的进程环境变量。"""
    return _load_dotenv(path or DOTENV_PATH)


def load_config(config_path=None):
    """加载配置文件并应用环境变量覆盖，避免源码硬编码凭据。"""
    return _load_config(config_path, dotenv_path=DOTENV_PATH,
                        defaults=DEFAULT_CONFIG, default_path=DEFAULT_CONFIG_PATH)


def apply_config(cfg):
    """将加载后的配置应用到模块运行时状态。"""
    global CONFIG, SERVERS, _range_cache_generation
    # 配置重载可能改变服务器集合或数据库设置，避免继续复用旧查询结果。
    with _range_cache_lock:
        CONFIG = cfg
        SERVERS = cfg.get('servers', {})
        _range_cache_generation += 1
        _gpu_usage_cache.clear()
        _history_cache.clear()


apply_config(load_config())
AUTH_LOCAL_PATH = os.environ.get('SERVER_MONITOR_AUTH_FILE') or os.path.join(BASE_DIR, 'auth.local.json')

# ============ 组件装配（运行时状态仍由本模块持有） ============
ssh_manager = SSHConnectionManager(
    lambda: CONFIG, lambda: SERVERS, KNOWN_HOSTS_PATH, logger
)


def get_ssh_client(server_id):
    return ssh_manager.get_client(server_id)


def _close_ssh_client(server_id):
    ssh_manager.close(server_id)


def _get_ssh_connect_lock(server_id):
    return ssh_manager.get_connect_lock(server_id)


def configure_logging(cfg=None):
    return _configure_logging(logger, cfg)


def validate_config(cfg):
    return _validate_config(cfg, AUTH_STATE['enabled'], logger)


# ============ 认证与安全基础设施 ============
def _read_auth_local():
    try:
        with open(AUTH_LOCAL_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_auth_local(data):
    try:
        parent = os.path.dirname(AUTH_LOCAL_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(AUTH_LOCAL_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(AUTH_LOCAL_PATH, 0o600)
        except Exception:
            pass
        return True
    except Exception as exc:
        logger.warning('写入本地认证文件失败: %s', exc)
        return False


def _auth_credential_version(secret_key, credential):
    """Cookie-safe keyed fingerprint; never publish a credential or password hash."""
    payload = b'server-monitor-auth-v1\0' + str(credential).encode('utf-8')
    return hmac.new(str(secret_key).encode('utf-8'), payload, hashlib.sha256).hexdigest()


def init_auth(cfg):
    """解析鉴权配置；缺失口令时生成随机口令并持久化，返回 (状态, 本次生成的明文口令)。"""
    auth_cfg = cfg.get('auth') or {}
    local = _read_auth_local()
    enabled = bool(auth_cfg.get('enabled', True))
    username = str(auth_cfg.get('username') or 'admin')
    session_hours = max(1, _cfg_int(auth_cfg.get('session_hours', 12), 12))

    env_secret = os.environ.get('SERVER_MONITOR_SECRET_KEY')
    env_hash = os.environ.get('SERVER_MONITOR_AUTH_HASH')
    env_password = os.environ.get('SERVER_MONITOR_AUTH_PASSWORD')
    cfg_hash = str(auth_cfg.get('password_hash') or '')

    secret_key = env_secret or local.get('secret_key') or ''
    password_hash = env_hash or cfg_hash or local.get('password_hash') or ''
    if env_password:
        password_hash = hash_password(env_password)

    generated = None
    if not secret_key:
        secret_key = secrets.token_hex(32)
    if not password_hash and enabled:
        generated = secrets.token_urlsafe(12)
        password_hash = hash_password(generated)

    # 本机免登录模式不落盘，避免生成用不到的口令文件
    persist = {}
    if enabled:
        if not env_secret and not local.get('secret_key'):
            persist['secret_key'] = secret_key
        if (generated and not local.get('password_hash')
                and not env_hash and not env_password and not cfg_hash):
            persist['password_hash'] = password_hash
    if persist:
        merged = dict(local)
        merged.update(persist)
        _write_auth_local(merged)

    return {
        'enabled': enabled,
        'username': username,
        'password_hash': password_hash,
        # Plain environment credentials get a fresh PBKDF2 salt on each start.
        # Fingerprint their unchanged input so a restart alone keeps sessions valid.
        'credential_version': _auth_credential_version(
            secret_key, env_password if env_password else password_hash),
        'secret_key': secret_key,
        'session_hours': session_hours,
    }, generated


_auth_state, GENERATED_PASSWORD = init_auth(CONFIG)
AUTH_STATE.update(_auth_state)
app.secret_key = AUTH_STATE['secret_key']
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=str(os.environ.get('SERVER_MONITOR_COOKIE_SECURE', '')).strip().lower() in (
        '1', 'true', 'yes', 'on',
    ),
    PERMANENT_SESSION_LIFETIME=timedelta(hours=AUTH_STATE['session_hours']),
    SEND_FILE_MAX_AGE_DEFAULT=3600,
)


_login_limiter = SlidingWindowLimiter()
_refresh_limiter = SlidingWindowLimiter()
AUTH_EXEMPT_ENDPOINTS = {'login', 'logout', 'health', 'static'}


def _client_ip():
    """限流只信任 TCP 对端地址，避免伪造 X-Forwarded-For 绕过。"""
    return request.remote_addr or 'unknown'


def enforce_security_policy(cfg):
    """拒绝在不安全的组合下启动：非回环监听必须启用鉴权。"""
    host = str(cfg.get('listen_host', '127.0.0.1'))
    if not AUTH_STATE['enabled'] and not is_loopback_host(host):
        raise SystemExit(
            '[安全策略] 拒绝启动：未启用鉴权时不允许监听 %s。\n'
            '          请在 config.json 中设置 auth.enabled=true，'
            '或将 listen_host 改回 127.0.0.1。' % host
        )
    if AUTH_STATE['enabled'] and not AUTH_STATE['password_hash']:
        raise SystemExit('[安全策略] 拒绝启动：鉴权已启用但访问口令不可用。')


def handle_cli(argv):
    """支持 --set-password / --hash-password，返回是否应结束进程。"""
    if len(argv) < 2 or argv[1] not in ('--set-password', '--hash-password'):
        return False
    if len(argv) < 3 or len(argv[2]) < 8:
        print('用法: python app.py --set-password <至少8位的新口令>')
        print('      python app.py --hash-password <至少8位的新口令>  (仅输出哈希)')
        return True
    encoded = hash_password(argv[2])
    if argv[1] == '--hash-password':
        print(encoded)
    else:
        local = _read_auth_local()
        local['password_hash'] = encoded
        if not local.get('secret_key'):
            local['secret_key'] = secrets.token_hex(32)
        if _write_auth_local(local):
            print('访问口令已更新，请重启监控服务后生效。')
            print('注意：若 config.json 的 auth.password_hash 非空，其优先级更高。')
        else:
            print('[错误] 写入认证文件失败，请检查目录权限。')
    return True



def _get_server_lock(server_id):
    with server_locks_guard:
        if server_id not in server_locks:
            server_locks[server_id] = threading.Lock()
        return server_locks[server_id]


def _get_collector_pool():
    global _collector_pool
    with _pool_lock:
        if _collector_pool is None:
            workers = max(2, min(16, len(SERVERS) + 2))
            _collector_pool = ThreadPoolExecutor(max_workers=workers)
        return _collector_pool


# ============ 解析层（无状态纯函数，见 monitor_parser.py） ============
from monitor_parser import (
    MONTH_MAP, IGNORED_NET_PREFIXES, NA_STRINGS,
    set_gpu_free_thresholds, parse_sections, safe_int, safe_float,
    parse_optional_int, parse_optional_float, parse_cpu_stat_line,
    calc_cpu_usage, parse_meminfo, parse_net_dev, parse_who_login_map,
    parse_users, parse_server_data, is_gpu_free, gpu_allocation_state,
)


def _build_history_point(data):
    return dict(history_values(data), t=data['timestamp'], ts=data.get('timestamp_ms'))


def _collection_cancelled():
    task = getattr(_collection_context, 'task', None)
    return bool(task and task.get('cancelled'))


def collect_server_data(server_id):
    """带每节点互斥锁地执行 SSH 采集并更新静态缓存、差值基准与历史队列。"""
    srv_lock = _get_server_lock(server_id)
    with srv_lock:
        with cache_lock:
            has_static = bool(static_cache.get(server_id))
            prev_sample = prev_samples.get(server_id)
            has_cpu_prev = bool(prev_sample and prev_sample.get('cpu_stat'))
            last_probe_mono[server_id] = time.monotonic()

        cmd, nonce = build_collect_cmd(
            include_static=not has_static,
            sample_cpu_twice=not has_cpu_prev,
        )
        try:
            if _collection_cancelled():
                return server_cache.get(server_id)
            client = get_ssh_client(server_id)
            if _collection_cancelled():
                _close_ssh_client(server_id)
                return server_cache.get(server_id)
            _, stdout, _ = client.exec_command(cmd, timeout=COLLECT_TIMEOUT)
            output = stdout.read().decode('utf-8', errors='replace')
            now_mono = time.monotonic()
            data, new_static, new_sample = parse_server_data(
                output,
                server_id,
                server_meta=SERVERS.get(server_id),
                static_info=static_cache.get(server_id),
                prev_sample=prev_sample,
                now_mono=now_mono,
                nonce=nonce,
                max_idle_gap=_freshness_threshold(),
            )
            hist_limit = max(10, safe_int(CONFIG.get('history_size', 60), 60))
            with cache_lock:
                if _collection_cancelled():
                    return server_cache.get(server_id)
                static_cache[server_id] = new_static
                prev_samples[server_id] = new_sample
                server_cache[server_id] = data
                _last_success_mono[server_id] = now_mono
                _last_success_ms[server_id] = data['timestamp_ms']
                if server_id not in history_cache or history_cache[server_id].maxlen != hist_limit:
                    history_cache[server_id] = deque(
                        history_cache.get(server_id, []), maxlen=hist_limit
                    )
                history_cache[server_id].append(_build_history_point(data))
            if _collection_cancelled():
                return server_cache.get(server_id)
            _submit_observation(server_id, data, now_mono)
            return data
        except Exception as exc:
            if _collection_cancelled():
                return server_cache.get(server_id)
            _close_ssh_client(server_id)
            srv = SERVERS.get(server_id, {'name': server_id, 'host': ''})
            offline_data = {
                'status': 'offline',
                'server_id': server_id,
                'name': srv.get('name', server_id),
                'host': srv.get('host', ''),
                'error': str(exc),
                'timestamp': datetime.now().strftime('%H:%M:%S'),
                'timestamp_ms': int(time.time() * 1000),
            }
            with cache_lock:
                if _collection_cancelled():
                    return server_cache.get(server_id)
                prev_status = (server_cache.get(server_id) or {}).get('status')
                # 节点离线后清除动态差值基准与静态缓存，便于恢复后重新抓取
                prev_samples.pop(server_id, None)
                static_cache.pop(server_id, None)
                server_cache[server_id] = offline_data
            if prev_status != 'offline':
                logger.warning('节点 %s (%s) 转为离线: %s', server_id, srv.get('host', ''), exc)
            else:
                logger.debug('节点 %s 仍离线: %s', server_id, exc)
            _submit_observation(server_id, offline_data, time.monotonic())
            return offline_data


def _observation_time():
    now = getattr(_persistence_context, 'observed_at', None)
    return time.monotonic() if now is None else now


def _freshness_threshold():
    return max(45, 3 * safe_int(CONFIG.get('poll_interval', 1), 1))


def _write_alert(server_id, kind, **kwargs):
    # Standalone evaluations do not have the collector's per-observation retry pass.
    standalone = getattr(_persistence_context, 'observed_at', None) is None
    return storage.write_alert(server_id, kind, retry_duplicate=standalone, **kwargs)


def _persist_observation(server_id, observation):
    data, observed_at = observation
    _persistence_context.observed_at = observed_at
    _persistence_context.ts_ms = data.get('timestamp_ms')
    try:
        storage.retry_pending_events(server_id)
        if data.get('status') == 'online':
            storage.record_sample(server_id, data, observed_at)
            if _collection_cancelled():
                return
            evaluate_health_events(server_id, data)
            if _note_recovery(server_id, 'offline'):
                logger.info('节点 %s (%s) 已恢复在线', server_id, data.get('host', ''))
        else:
            _resolve_active_health(server_id)
            name = data.get('name', server_id)
            _write_alert(server_id, 'offline', ts_ms=data.get('timestamp_ms'),
                         message='%s 无法连接: %s' % (name, str(data.get('error', ''))[:200]))
    finally:
        _persistence_context.observed_at = None
        _persistence_context.ts_ms = None


def _submit_observation(server_id, data, observed_at):
    worker = _persistence_worker
    if worker is None:
        # Direct callers can collect synchronously without starting the service.
        _persist_observation(server_id, (data, observed_at))
    else:
        with _scheduler_lock:
            if _collection_cancelled():
                return
            accepted = worker.submit(server_id, (copy.deepcopy(data), observed_at))
        if not accepted:
            logger.warning('存储队列正在关闭，未接收节点 %s 的新采样', server_id)


def start_persistence_worker():
    global _persistence_worker
    with _persistence_lock:
        if _persistence_worker is None:
            _persistence_worker = PersistenceQueue(_persist_observation, _resolve_active_health,
                                                   workers=max(1, min(4, len(SERVERS))))
        return _persistence_worker


def _alert_trigger_seconds():
    """资源指标连续超限多久后触发告警，默认 5 分钟。"""
    return max(1, _cfg_int(CONFIG.get('alert_trigger_minutes', 5), 5)) * 60


def _alert_recovery_seconds(kind):
    """按告警类型取连续正常多久才解锁的分钟数（默认 10 分钟）。

    各指标分别使用其恢复等待时间，网络的两个方向共享配置、独立计时。
    """
    if kind == 'offline':
        key = 'offline_recovery_minutes'
    elif kind.startswith('gpu_temp_'):
        key = 'gpu_temp_recovery_minutes'
    elif kind == 'cpu_usage':
        key = 'cpu_recovery_minutes'
    elif kind == 'memory_usage':
        key = 'memory_recovery_minutes'
    elif kind.startswith('gpu_util_'):
        key = 'gpu_util_recovery_minutes'
    elif kind.startswith('gpu_mem_'):
        key = 'gpu_memory_recovery_minutes'
    elif kind in ('network_rx', 'network_tx'):
        key = 'network_recovery_minutes'
    else:
        key = 'disk_recovery_minutes'
    return max(1, _cfg_int(CONFIG.get(key, 10), 10)) * 60


def _reset_recovery(server_id, kind):
    """指标重新越界或回到中间地带时，重置恢复计时。"""
    with _recovery_lock:
        _recovery_pending.pop((server_id, kind), None)


def _note_recovery(server_id, kind):
    """持续安全后解锁；写入失败保留计时，下一次安全采样立即重试。"""
    key = (server_id, kind)
    now = _observation_time()
    with _recovery_lock:
        if _collection_cancelled():
            return 0
        since = _recovery_pending.get(key)
        if since is None:
            _recovery_pending[key] = now
            return 0
        if now - since < _alert_recovery_seconds(kind):
            return 0
    name = SERVERS.get(server_id, {}).get('name') or server_id
    resolved = _write_alert(
        server_id, kind, ts_ms=getattr(_persistence_context, 'ts_ms', None),
        online_message=f'{name} 已恢复在线' if kind == 'offline' else None)
    if resolved is not None:
        with _recovery_lock:
            if _collection_cancelled():
                return 0
            if _recovery_pending.get(key) == since:
                _recovery_pending.pop(key, None)
    return resolved


def _resolve_active_health(server_id):
    """节点不可用时清空健康状态与恢复计时，但保留已活动的告警闩锁。"""
    storage.interrupt_gpu_runs(server_id)
    with _health_lock:
        _last_observation.pop(server_id, None)
        _active_health[server_id] = set()
    _clear_alert_timers(server_id)


def _clear_alert_timers(server_id):
    with _health_lock:
        for key in [key for key in _alert_pending if key[0] == server_id]:
            _alert_pending.pop(key, None)
    with _recovery_lock:
        for key in [key for key in _recovery_pending if key[0] == server_id]:
            _recovery_pending.pop(key, None)


def _alert_reading(value, maximum=None):
    """无效或缺失的读数不能被当作正常值推进恢复计时。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or (maximum is not None and number > maximum):
        return None
    return number


def evaluate_health_events(server_id, data):
    """连续有效越界达到等待时间后触发，持续故障去重，连续安全后解锁。"""
    if _collection_cancelled():
        return
    now = _observation_time()
    with _health_lock:
        last = _last_observation.get(server_id)
        _last_observation[server_id] = now
    if last is not None and not 0 <= now - last <= _freshness_threshold():
        # Staleness cannot establish either a sustained breach or recovery.
        _clear_alert_timers(server_id)
    name = data.get('name', server_id)
    desired, safe, present = set(), set(), set()
    alerts = {}

    def check(kind, value, limit, recovery, label, unit='%', *, strict=False, log=True, maximum=None):
        value = _alert_reading(value, maximum)
        if value is None:
            return
        present.add(kind)
        triggered = value > limit if strict else value >= limit
        if triggered:
            desired.add(kind)
            alerts[kind] = ('%s %s %.1f%s' % (name, label, value, unit), log)
        elif value <= recovery:
            safe.add(kind)

    for block, field, validity, kind, key, default, label in (
        ('cpu', 'usage', 'usage_valid', 'cpu_usage', 'cpu_warn_percent', 90, 'CPU 使用率'),
        ('memory', 'percent', 'percent_valid', 'memory_usage', 'memory_warn_percent', 90, '内存使用率'),
    ):
        metric = data.get(block) or {}
        if metric.get(validity, True):
            limit = _cfg_float(CONFIG.get(key, default), default)
            check(kind, metric.get(field), limit, max(0, limit - 5), label, maximum=100)

    temp_limit = _cfg_float(CONFIG.get('gpu_temp_threshold', 80), 80)
    util_limit = _cfg_float(CONFIG.get('gpu_util_warn_percent', 95), 95)
    mem_limit = _cfg_float(CONFIG.get('gpu_memory_warn_percent', 90), 90)
    for gpu in data.get('gpus', []):
        index = gpu.get('index')
        check('gpu_temp_%s' % index, gpu.get('temperature'), temp_limit,
              max(0, temp_limit - TEMP_RECOVERY_MARGIN), 'GPU%s 温度' % index, '°C', strict=True)
        if gpu.get('utilization_valid', True):
            check('gpu_util_%s' % index, gpu.get('utilization'), util_limit,
                  max(0, util_limit - 5), 'GPU%s 利用率' % index, maximum=100)
        total = _alert_reading(gpu.get('memory_total'))
        used = _alert_reading(gpu.get('memory_used'))
        if gpu.get('memory_valid', True) and total and used is not None:
            check('gpu_mem_%s' % index, used / total * 100, mem_limit,
                  max(0, mem_limit - 5), 'GPU%s 显存使用率' % index, maximum=100)

    disk_limit = _cfg_float(CONFIG.get('disk_warn_percent', 90), 90)
    for disk in data.get('disks', []):
        check('disk_%s' % disk.get('mount'), disk.get('percent'), disk_limit,
              max(0, disk_limit - DISK_RECOVERY_MARGIN), '挂载点 %s 已用' % disk.get('mount'),
              log=False)

    network = data.get('network') or {}
    net_limit = _cfg_float(CONFIG.get('network_warn_mib_s', 100), 100)
    for direction, label in (('rx', '网络下行速率'), ('tx', '网络上行速率')):
        rate = _alert_reading(network.get(direction + '_bps'))
        if network.get(direction + '_valid', True) and rate is not None:
            check('network_' + direction, rate / (1024 * 1024), net_limit,
                  net_limit * 0.8, label, ' MiB/s')

    trigger_seconds = _alert_trigger_seconds()
    with _health_lock:
        # Timeout cleanup uses the same state lock: late workers cannot recreate timers.
        if _collection_cancelled():
            return
        active = _active_health.setdefault(server_id, set())
        active.intersection_update(desired)
        # 未满足触发条件（含中间区、缺失和无效值）即中断连续超限计时。
        for key in [key for key in _alert_pending
                    if key[0] == server_id and key[1] not in desired]:
            _alert_pending.pop(key, None)
        new_kinds = set()
        for kind in desired - active:
            since = _alert_pending.setdefault((server_id, kind), now)
            if now - since >= trigger_seconds:
                new_kinds.add(kind)

    for kind in sorted(new_kinds):
        if _collection_cancelled():
            return
        _reset_recovery(server_id, kind)
        message, log = alerts[kind]
        result = _write_alert(server_id, kind, message=message, log=log, ts_ms=data.get('timestamp_ms'))
        # False 也表示数据库中已有该告警；None 必须留待下次采样重试。
        if result is not None:
            with _health_lock:
                if _collection_cancelled():
                    return
                _active_health.setdefault(server_id, set()).add(kind)
                _alert_pending.pop((server_id, kind), None)

    with _recovery_lock:
        missing = [kind for sid, kind in _recovery_pending
                   if sid == server_id and kind != 'offline' and kind not in present]
    for kind in missing:
        _reset_recovery(server_id, kind)
    for kind in present:
        if _collection_cancelled():
            return
        if kind in safe:
            _note_recovery(server_id, kind)
        else:
            _reset_recovery(server_id, kind)


def _storage_maintenance_loop():
    """Retry uncommitted events even when no more observations arrive."""
    next_cleanup = time.monotonic() + _STORAGE_MAINTENANCE_INTERVAL
    while not _storage_maintenance_stop.wait(min(_EVENT_RETRY_INTERVAL, max(0, next_cleanup - time.monotonic()))):
        try:
            storage.retry_pending_events()
            if time.monotonic() >= next_cleanup:
                next_cleanup = time.monotonic() + _STORAGE_MAINTENANCE_INTERVAL
                storage.cleanup()
        except Exception as exc:
            logger.warning('历史存储维护失败: %s', exc)


def start_storage_maintenance():
    global _storage_maintenance_thread
    if _storage_maintenance_thread and _storage_maintenance_thread.is_alive():
        return _storage_maintenance_thread
    _storage_maintenance_stop.clear()
    _storage_maintenance_thread = threading.Thread(
        target=_storage_maintenance_loop, name='storage-maintenance', daemon=True,
    )
    _storage_maintenance_thread.start()
    return _storage_maintenance_thread


def _start_persistence():
    path = storage.init_storage(CONFIG, BASE_DIR)
    if storage.stats().get('migration_pending'):
        raise RuntimeError('历史数据库迁移未完成，采集尚未启动；请修复存储故障后重试')
    if path is not None:
        start_storage_maintenance()
    return path


def shutdown_resources():
    """Stop submitting before closing transports that unblock running reads."""
    global _collector_pool, _persistence_worker
    _collector_stop.set()
    _storage_maintenance_stop.set()
    with _scheduler_lock:
        for task in _collection_tasks.values():
            if task['state'] in ('queued', 'running'):
                task['cancelled'] = True
        futures = list(_inflight.values())
    for future in futures:
        future.cancel()
    ssh_manager.close_all()
    for worker in (_collector_thread, _storage_maintenance_thread):
        if worker and worker is not threading.current_thread():
            worker.join(timeout=6)
    if futures:
        wait_for_futures(futures, timeout=6)
    try:
        pool = _collector_pool
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)
            _collector_pool = None
    except Exception as exc:
        logger.debug('关闭采集线程池失败: %s', exc)
    if _persistence_worker:
        if _persistence_worker.close(timeout=6):
            _persistence_worker = None
        else:
            logger.warning('关闭时存储队列未排空，进程退出可能丢失未写入采样')
    storage.retry_pending_events()
    storage.flush_gpu_runs()
    logger.info('采集线程池与 SSH 连接已关闭')


def _record_future_failure(sid, exc):
    srv = SERVERS.get(sid, {'name': sid, 'host': ''})
    logger.error('节点 %s 采集任务异常: %s', sid, exc)
    with cache_lock:
        prev_samples.pop(sid, None)
        static_cache.pop(sid, None)
        server_cache[sid] = {
            'status': 'offline',
            'server_id': sid,
            'name': srv.get('name', sid),
            'host': srv.get('host', ''),
            'error': str(exc),
            'timestamp': datetime.now().strftime('%H:%M:%S'),
            'timestamp_ms': int(time.time() * 1000),
        }
    _submit_observation(sid, server_cache[sid], time.monotonic())


def _task_public(task):
    return {key: task[key] for key in ('id', 'state', 'completed_id')}


def _refresh_metadata(server_id):
    with _scheduler_lock:
        task = _collection_tasks.get(server_id)
        return _task_public(task) if task else {'id': 0, 'state': 'idle', 'completed_id': 0}


def _run_collection(server_id):
    with _scheduler_lock:
        task = _collection_tasks[server_id]
        if task.get('cancelled'):
            return None
        task['state'] = 'running'
        _inflight_started[server_id] = time.monotonic()
    _collection_context.task = task
    try:
        return collect_server_data(server_id)
    except Exception as exc:
        # Publish failure before clients can observe the completed watermark.
        if not task.get('cancelled'):
            _record_future_failure(server_id, exc)
        return None
    finally:
        with _scheduler_lock:
            if task['state'] != 'timed_out':
                task['completed_id'] = task['id']
                task['state'] = 'completed'
        _collection_context.task = None


def submit_collection(server_id, force=False, now=None):
    """Submit once per node, returning existing work without waiting for I/O."""
    now = time.monotonic() if now is None else now
    with _scheduler_lock:
        if _collector_stop.is_set():
            return None
        future = _inflight.get(server_id)
        if future is not None:
            current_task = _collection_tasks[server_id]
            if (not future.done() or current_task['completed_id'] < current_task['id']
                    or (not future.cancelled() and future.exception() is not None)):
                return _task_public(current_task)
            _inflight.pop(server_id, None)
            _inflight_started.pop(server_id, None)
            _stalled_reported.discard(server_id)
        interval = max(1, safe_int(CONFIG.get('poll_interval', 1), 1))
        if not force and now - _last_submit.get(server_id, 0.0) < interval:
            return None
        previous = _collection_tasks.get(server_id, {})
        task = {
            'id': previous.get('id', 0) + 1, 'state': 'queued',
            'completed_id': previous.get('completed_id', 0), 'cancelled': False,
        }
        _collection_tasks[server_id] = task
        try:
            _inflight[server_id] = _get_collector_pool().submit(_run_collection, server_id)
        except Exception:
            if previous:
                _collection_tasks[server_id] = previous
            else:
                _collection_tasks.pop(server_id, None)
            raise
        _last_submit[server_id] = now
        return _task_public(task)


def _drain_inflight(now):
    """Do not time out queued work or release slots until workers actually exit."""
    expired, finished = [], []
    with _scheduler_lock:
        for sid, future in list(_inflight.items()):
            task = _collection_tasks.get(sid)
            started = _inflight_started.get(sid)
            if not future.done():
                if (started is not None and now - started > STALL_TIMEOUT
                        and sid not in _stalled_reported):
                    _stalled_reported.add(sid)
                    if task:
                        task.update(state='timed_out', cancelled=True)
                    expired.append((sid, task))
                continue
            finished.append((sid, future, bool(task and task.get('cancelled'))))
    for sid, task in expired:
        _record_future_failure(sid, TimeoutError('采集超过 %s 秒' % STALL_TIMEOUT))
        _close_ssh_client(sid)
        with _scheduler_lock:
            if task:
                task['completed_id'] = task['id']
    for sid, future, cancelled in finished:
        try:
            if not cancelled and not future.cancelled():
                future.result()
        except Exception as exc:
            _record_future_failure(sid, exc)
        finally:
            with _scheduler_lock:
                if _inflight.get(sid) is future:
                    _inflight.pop(sid, None)
                    _inflight_started.pop(sid, None)
                    _stalled_reported.discard(sid)


def collector_tick(now=None):
    """执行一轮调度，返回本轮提交的节点；在途任务不会重复提交。"""
    now = time.monotonic() if now is None else now
    poll_interval = max(1, safe_int(CONFIG.get('poll_interval', 1), 1))
    offline_retry = max(5, safe_int(CONFIG.get('offline_retry_interval', 30), 30))

    _drain_inflight(now)

    with cache_lock:
        candidates = []
        for sid in SERVERS:
            cached = server_cache.get(sid)
            if not cached or cached.get('status') != 'offline':
                candidates.append(sid)
            elif now - last_probe_mono.get(sid, 0.0) >= offline_retry:
                candidates.append(sid)

    due = []
    for sid in candidates:
        with _scheduler_lock:
            already_running = sid in _inflight
        if already_running:
            continue
        try:
            if submit_collection(sid, now=now):
                due.append(sid)
        except Exception as exc:
            logger.error('提交节点 %s 采集任务失败: %s', sid, exc)
    return due


def background_collector():
    global _collector_tick_mono
    while not _collector_stop.is_set():
        try:
            collector_tick()
            _collector_tick_mono = time.monotonic()
        except Exception:
            logger.exception('采集调度异常，将在下一轮重试')
        _collector_stop.wait(0.25)


def _freshness(server_id, cached, now=None):
    now = time.monotonic() if now is None else now
    last = _last_success_mono.get(server_id)
    age = max(0.0, now - last) if last is not None else None
    threshold = _freshness_threshold()
    status = (cached or {}).get('status', 'loading')
    stale = bool(status == 'online' and age is not None and age > threshold)
    if status in ('loading', 'online') and last is None and _collector_started_mono is not None:
        stale = now - _collector_started_mono > 45
    return {
        'instance_id': INSTANCE_ID,
        'sample_seq': int(last * 1_000_000) if last is not None else None,
        'last_success_ms': _last_success_ms.get(server_id),
        'sample_age_seconds': round(age, 3) if age is not None else None,
        'stale_after_seconds': threshold,
        'stale': stale,
    }


def _detail_payload(server_id):
    # Read the watermark first: a newer cache with an older watermark is safe;
    # an older cache with a newer watermark would finish a probe prematurely.
    refresh = _refresh_metadata(server_id)
    with cache_lock:
        cached = server_cache.get(server_id)
        payload = copy.deepcopy(cached) if cached else {
            'status': 'loading', 'server_id': server_id,
            'name': SERVERS[server_id]['name'], 'host': SERVERS[server_id]['host'],
        }
        payload.update(_freshness(server_id, cached))
        payload['history'] = list(history_cache.get(server_id, []))
        payload['poll_interval'] = safe_int(CONFIG.get('poll_interval', 1), 1)
        for gpu in payload.get('gpus', []):
            gpu.update(_gpu_availability(gpu, payload['stale'] or not payload.get('gpu_inventory_valid', True)))
    payload['refresh'] = refresh
    return payload


def _gpu_availability(gpu, stale):
    """Recommendation is stricter than occupancy; keep the original free count."""
    allocation = 'unknown' if stale else gpu_allocation_state(gpu)
    idle = None
    advice = allocation
    if allocation == 'free':
        idle = gpu.get('idle_seconds')
        temp = metric_value(gpu.get('temperature'), gpu.get('temperature_valid', True))
        if temp is None:
            advice = 'temperature_unknown'
        elif temp > _cfg_float(CONFIG.get('gpu_temp_threshold', 80), 80):
            advice = 'hot'
        elif idle is None or idle < 60:
            advice = 'observing'
        else:
            advice = 'ready'
    return {'allocation_state': allocation, 'free': allocation == 'free',
            'idle_seconds': idle, 'recommendation_state': advice}


def _gpu_brief(gpu, stale):
    utilization = metric_value(gpu.get('utilization'), gpu.get('utilization_valid', True), maximum=100)
    temperature = metric_value(gpu.get('temperature'), gpu.get('temperature_valid', True))
    used, total = gpu_memory_values(gpu)
    by_user, remaining = gpu_user_memory(gpu, used)
    return {
        'index': gpu['index'], 'name': gpu['name'],
        'utilization': utilization, 'temperature': temperature,
        'memory_used': used, 'memory_total': total,
        'utilization_valid': utilization is not None,
        'temperature_valid': temperature is not None,
        'memory_valid': used is not None and total is not None,
        **_gpu_availability(gpu, stale),
        'processes_valid': gpu.get('processes_valid', True) is True,
        'proc_users': list(dict.fromkeys(p.get('user') or 'unknown' for p in gpu.get('processes', []))),
        'user_memory_mib': by_user, 'unattributed_mib': remaining,
    }


def summarize_server(sid, srv_meta, cached):
    """构建 /api/servers 使用的轻量服务器摘要（支持 Tab 徽标与多机总览）。"""
    if not cached:
        return {
            'status': 'loading',
            'name': srv_meta['name'],
            'host': srv_meta['host'],
            **_freshness(sid, cached),
        }

    status = cached.get('status', 'loading')
    summary = {
        'status': status,
        'name': srv_meta['name'],
        'host': srv_meta['host'],
        'timestamp': cached.get('timestamp', ''),
        **_freshness(sid, cached),
    }
    if status == 'offline':
        summary['error'] = cached.get('error', '')
        return summary
    if status != 'online':
        return summary

    gpus = cached.get('gpus', [])
    gpu_total = len(gpus)
    unavailable = summary['stale'] or not cached.get('gpu_inventory_valid', True)
    brief = [_gpu_brief(g, unavailable) for g in gpus]
    avg_gpu = gpu_average(gpus)
    cpu = cached.get('cpu', {})
    memory = cached.get('memory', {})
    network = cached.get('network', {})
    cpu_value = metric_value(cpu.get('usage'), cpu.get('usage_valid', True), maximum=100)
    mem_value = metric_value(memory.get('percent'), memory.get('percent_valid', True), maximum=100)
    rx = metric_value(network.get('rx_bps'), network.get('rx_valid', True))
    tx = metric_value(network.get('tx_bps'), network.get('tx_valid', True))

    summary.update({
        'hostname': cached.get('hostname', ''),
        'uptime': cached.get('uptime', ''),
        'cpu_usage': cpu_value,
        'cpu_usage_valid': cpu_value is not None,
        'cpu_cores': cached.get('cpu', {}).get('cores', 0),
        'mem_percent': mem_value,
        'mem_percent_valid': mem_value is not None,
        'mem_used': metric_value(memory.get('used'), mem_value is not None),
        'mem_total': metric_value(memory.get('total'), mem_value is not None),
        'net_rx_bps': rx,
        'net_tx_bps': tx,
        'net_rx_valid': rx is not None,
        'net_tx_valid': tx is not None,
        'users_count': len(cached.get('users', [])),
        'gpu_total': gpu_total,
        'gpu_inventory_valid': cached.get('gpu_inventory_valid', True),
        'gpu_free': sum(g['free'] for g in brief),
        'avg_gpu_util': avg_gpu,
        'gpus_brief': brief,
    })
    return summary


# ============ Flask 安全钩子 ============
@app.before_request
def security_gate():
    """统一处理会话 CSRF 令牌、写操作校验与登录态拦截。"""
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(24)

    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        expected = str(session.get('csrf_token', ''))
        provided = str(
            request.headers.get('X-CSRF-Token') or request.form.get('csrf_token') or ''
        )
        if not expected or not provided or not hmac.compare_digest(
                expected.encode('utf-8'), provided.encode('utf-8')):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'CSRF 校验失败，请刷新页面后重试'}), 403
            return render_template(
                'login.html', error='会话已过期，请重新提交',
                csrf_token=session['csrf_token'], next_url='',
                username=AUTH_STATE['username'],
            ), 403

    # 免登录只跳过登录态检查，写请求仍需由本页面提供 CSRF 令牌。
    if not AUTH_STATE['enabled']:
        return None
    if request.endpoint in AUTH_EXEMPT_ENDPOINTS or request.path == '/favicon.ico':
        return None
    if session.get('auth_user') == AUTH_STATE['username']:
        session_version = str(session.get('auth_credential_version', ''))
        current_version = str(AUTH_STATE['credential_version'])
        if hmac.compare_digest(session_version.encode('utf-8'), current_version.encode('utf-8')):
            return None
        session.pop('auth_user', None)
        session.pop('auth_credential_version', None)
    if request.path.startswith('/api/'):
        return jsonify({'error': '未登录或登录已过期', 'login_url': '/login'}), 401
    target = request.full_path if request.query_string else request.path
    return redirect(url_for('login', next=target))


@app.after_request
def apply_security_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    resp.headers.setdefault('Referrer-Policy', 'same-origin')
    resp.headers.setdefault('Cache-Control', 'no-store')
    resp.headers.setdefault(
        'Content-Security-Policy',
        "default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    return _gzip_json_response(resp)


_JSON_GZIP_MIN_SIZE = 512
_GZIP_TELEMETRY_ENDPOINTS = frozenset((
    'api_servers', 'api_server', 'api_history', 'api_gpu_usage', 'api_usage_summary', 'api_gpu_analysis',
))


def _gzip_json_response(resp):
    """按客户端能力压缩足够大的 JSON 响应，并保留既有编码。"""
    if (request.endpoint not in _GZIP_TELEMETRY_ENDPOINTS
            or request.method not in ('GET', 'HEAD')
            or resp.status_code != 200
            or not resp.mimetype or resp.mimetype.lower() != 'application/json'):
        return resp
    resp.vary.add('Accept-Encoding')
    if (request.accept_encodings.best_match(['gzip']) != 'gzip'
            or resp.headers.get('Content-Encoding')
            or resp.is_streamed):
        return resp
    body = resp.get_data()
    if len(body) < _JSON_GZIP_MIN_SIZE:
        return resp
    compressed = gzip.compress(body, compresslevel=5, mtime=0)
    if len(compressed) >= len(body):
        return resp
    resp.set_data(compressed)
    resp.headers['Content-Encoding'] = 'gzip'
    return resp


@app.route('/login', methods=['GET', 'POST'])
def login():
    if not AUTH_STATE['enabled']:
        return redirect(url_for('index'))
    error = ''
    next_url = request.args.get('next') or request.form.get('next') or ''
    if not next_url.startswith('/') or next_url.startswith('//'):
        next_url = ''
    if request.method == 'POST':
        if not _login_limiter.allow(('login', _client_ip()), 8, 60):
            error = '尝试次数过多，请一分钟后重试'
        else:
            username = request.form.get('username', '')
            password = request.form.get('password', '')
            if (hmac.compare_digest(username.encode('utf-8'), AUTH_STATE['username'].encode('utf-8'))
                    and verify_password(password, AUTH_STATE['password_hash'])):
                session.clear()
                session['auth_user'] = username
                session['auth_credential_version'] = AUTH_STATE['credential_version']
                session['csrf_token'] = secrets.token_urlsafe(24)
                session.permanent = True
                return redirect(next_url or url_for('index'))
            error = '用户名或访问口令不正确'
    return render_template(
        'login.html', error=error, csrf_token=session.get('csrf_token', ''),
        next_url=next_url, username=AUTH_STATE['username'],
    )


@app.route('/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'ok': True, 'login_url': '/login'})


@app.route('/api/health')
def health():
    now = time.monotonic()
    running = bool(_collector_thread and _collector_thread.is_alive() and not _collector_stop.is_set())
    tick_age = max(0.0, now - _collector_tick_mono) if _collector_tick_mono is not None else None
    with cache_lock:
        nodes = {'online': 0, 'offline': 0, 'loading': 0, 'stale': 0}
        for sid in SERVERS:
            cached = server_cache.get(sid)
            status = (cached or {}).get('status', 'loading')
            nodes[status if status in nodes else 'loading'] += 1
            nodes['stale'] += int(_freshness(sid, cached, now)['stale'])
    storage_state = storage.stats()
    storage_enabled = bool(storage_state.get('enabled'))
    storage_available = bool(storage_state.get('available', storage_enabled))
    healthy = running and tick_age is not None and tick_age <= 5 and not nodes['stale'] and storage_available
    return jsonify({
        'status': 'ok' if healthy else 'degraded',
        'auth_enabled': bool(AUTH_STATE['enabled']),
        'servers': len(SERVERS),
        'storage': {'enabled': storage_enabled, 'available': storage_available},
        'collector': {'running': running, 'last_tick_age_seconds': tick_age},
        'nodes': nodes,
    }), 200 if healthy else 503


# ============ Flask 路由 ============
@app.route('/')
def index():
    return render_template(
        'index.html',
        csrf_token=session.get('csrf_token', ''),
        auth_enabled=bool(AUTH_STATE['enabled']),
        offline_retry_interval=max(5, safe_int(CONFIG.get('offline_retry_interval', 30), 30)),
        gpu_temp_threshold=_cfg_float(CONFIG.get('gpu_temp_threshold', 80), 80),
        asset_version=ASSET_VERSION,
    )


@app.route('/api/servers')
def api_servers():
    with cache_lock:
        result = {
            sid: summarize_server(sid, srv, server_cache.get(sid))
            for sid, srv in SERVERS.items()
        }
    return jsonify(result)


@app.route('/api/server/<server_id>')
def api_server(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    return jsonify(_detail_payload(server_id))


@app.route('/api/server/<server_id>/refresh', methods=['POST'])
def api_server_refresh(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    ip = _client_ip()
    if not _refresh_limiter.allow(('node', ip, server_id), 1, 2):
        return jsonify({'error': '该节点探测过于频繁，请稍后再试'}), 429
    if not _refresh_limiter.allow(('ip', ip), 30, 60):
        return jsonify({'error': '请求过于频繁，请稍后再试'}), 429
    try:
        task = submit_collection(server_id, force=True)
    except Exception:
        logger.exception('无法提交节点 %s 的手动采集', server_id)
        return jsonify({'error': '采集调度暂不可用'}), 503
    if task is None:
        return jsonify({'error': '采集器正在停止'}), 503
    payload = _detail_payload(server_id)
    payload['refresh'] = task
    return jsonify(payload), 202


HISTORY_API_MAX_POINTS = 200000
HISTORY_API_DEFAULT_RESPONSE_POINTS = 120
HISTORY_API_MAX_RESPONSE_POINTS = 1200


def _cached_range(cache, key, load):
    """Share an immutable page between identical reads; only successful loads are cached."""
    # Fixed stripes bound lock count independently of query cardinality.
    stripe = _range_key_locks[hash((id(cache), key)) % len(_range_key_locks)]
    started = time.perf_counter()
    with stripe:
        wait_ms = (time.perf_counter() - started) * 1000
        with _range_cache_lock:
            generation = _range_cache_generation
            cached = cache.get(key)
            if cached:
                expires, page, saved_at = cached
                if time.monotonic() < expires and time.time() >= saved_at:
                    return page, 'hit', wait_ms, 0.0
                cache.pop(key)
        started = time.perf_counter()
        page = load()
        elapsed = (time.perf_counter() - started) * 1000
        with _range_cache_lock:
            if generation == _range_cache_generation:
                if len(cache) >= _RANGE_CACHE_MAX_ENTRIES:
                    cache.pop(min(cache, key=lambda k: cache[k][0]))
                cache[key] = (time.monotonic() + _RANGE_CACHE_TTL_SECONDS, page, time.time())
        return page, 'miss', wait_ms, elapsed


@app.route('/api/history/<server_id>')
def api_history(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    hours = max(0.1, min(720, safe_float(request.args.get('hours', 24), 24)))
    raw_limit = request.args.get('limit')
    limit = (max(1, min(HISTORY_API_MAX_POINTS, safe_int(raw_limit, HISTORY_API_MAX_POINTS)))
             if raw_limit is not None else None)
    max_points = max(1, min(HISTORY_API_MAX_RESPONSE_POINTS, safe_int(
        request.args.get('max_points'), HISTORY_API_DEFAULT_RESPONSE_POINTS)))
    key = (server_id, hours, limit, max_points)
    try:
        page, cache_status, cache_wait_ms, storage_ms = _cached_range(
            _history_cache, key, lambda: storage.get_history_page(
                server_id, hours=hours, limit=limit, max_points=max_points, raise_on_error=True,
                poll_interval=CONFIG.get('poll_interval', 1)))
    except Exception:
        return jsonify({'error': '历史数据暂不可用，请稍后重试'}), 503
    sample_ms = page.get('_sample_ms', 0.0) if cache_status == 'miss' else 0.0
    response = jsonify({
        'server_id': server_id,
        'hours': hours,
        'limit': limit,
        'total': page['total'],
        'available_total': page.get('available_total', page['total']),
        'truncated': page.get('truncated', False),
        'max_points': max_points,
        'points': page['points'],
        'start_ms': page.get('start_ms'),
        'end_ms': page.get('end_ms'),
        'sample_interval_ms': page.get('sample_interval_ms'),
    })
    response.headers['Server-Timing'] = (
        'cache;desc="%s", cache_wait;dur=%.2f, storage;dur=%.2f, sample;dur=%.2f'
        % (cache_status, cache_wait_ms, storage_ms, sample_ms))
    return response


@app.route('/api/gpu-usage/<server_id>')
def api_gpu_usage(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    hours = max(0.1, min(720, safe_float(request.args.get('hours', 24), 24)))
    limit = max(1, min(100000, safe_int(request.args.get('limit'), 60000)))
    sort = request.args.get('sort', 'time')
    if sort not in ('time', 'duration'):
        sort = 'time'
    key = (server_id, hours, limit, sort)
    try:
        page, cache_status, cache_wait_ms, storage_ms = _cached_range(
            _gpu_usage_cache, key, lambda: storage.get_gpu_usage_page(
                server_id, hours=hours, limit=limit, sort=sort, raise_on_error=True))
    except Exception:
        return jsonify({'error': 'GPU 进程历史暂不可用，请稍后重试'}), 503
    response = jsonify({
        'server_id': server_id,
        'hours': hours,
        'sort': sort,
        **page,
    })
    response.headers['Server-Timing'] = (
        'cache;desc="%s", cache_wait;dur=%.2f, storage;dur=%.2f'
        % (cache_status, cache_wait_ms, storage_ms))
    return response


@app.route('/api/usage-summary')
def api_usage_summary():
    server_id = request.args.get('server_id') or None
    if server_id is not None and server_id not in SERVERS:
        return jsonify({'error': '未知服务器'}), 404
    server_ids = (server_id,) if server_id else tuple(SERVERS)
    hours = max(0.1, min(720, safe_float(request.args.get('hours', 24), 24)))
    user = request.args.get('user', '').strip() or None
    # 用户筛选只作用于排行，同一组节点和时间窗口共享整卡统计。
    key = ('usage-summary', server_ids, hours)
    try:
        summary, cache_status, cache_wait_ms, storage_ms = _cached_range(
            _gpu_usage_cache, key, lambda: storage.get_usage_summary(
                server_ids, hours=hours, raise_on_error=True))
    except Exception:
        return jsonify({'error': 'GPU 使用统计暂不可用，请稍后重试'}), 503
    if user:
        summary = {**summary, 'users': [item for item in summary['users'] if item['user'] == user]}
    response = jsonify({'server_id': server_id, 'hours': hours, 'user': user, **summary})
    response.headers['Server-Timing'] = (
        'cache;desc="%s", cache_wait;dur=%.2f, storage;dur=%.2f'
        % (cache_status, cache_wait_ms, storage_ms))
    return response


@app.route('/api/gpu-analysis/<server_id>')
def api_gpu_analysis(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': '未知服务器'}), 404
    days = safe_int(request.args.get('days', 7), 0)
    if days not in DAY_OPTIONS:
        return jsonify({'error': '统计范围仅支持 7 天或 15 天'}), 400
    end_ms = int(time.time() * 1000)
    key = ('gpu-analysis', server_id, days, datetime.fromtimestamp(end_ms / 1000).date())
    try:
        analysis, cache_status, cache_wait_ms, storage_ms = _cached_range(
            _gpu_usage_cache, key, lambda: storage.get_gpu_analysis(
                server_id, days, end_ms=end_ms, efficiency_rules=CONFIG.get('gpu_efficiency', {})))
    except Exception:
        logger.exception('读取 GPU 资源分析失败')
        return jsonify({'error': 'GPU 资源分析暂不可用，请稍后重试'}), 503
    response = jsonify({'server_id': server_id, 'days': days, **analysis})
    response.headers['Server-Timing'] = (
        'cache;desc="%s", cache_wait;dur=%.2f, storage;dur=%.2f'
        % (cache_status, cache_wait_ms, storage_ms))
    return response


@app.route('/api/events')
def api_events():
    limit = max(1, min(2000, safe_int(request.args.get('limit', 30), 30)))
    unread = str(request.args.get('unread', '')).lower() in ('1', 'true', 'yes')
    try:
        rows, count = storage.get_events(limit=limit, unread_only=unread, raise_on_error=True)
    except Exception:
        return jsonify({'error': '告警数据暂不可用，请稍后重试'}), 503
    return jsonify({'events': rows, 'unread': count})


@app.route('/api/events/ack', methods=['POST'])
def api_events_ack():
    body = request.get_json(silent=True)
    ids = body.get('ids') if isinstance(body, dict) else None
    if (not isinstance(ids, list) or len(ids) > 2000
            or any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
        return jsonify({'error': '请提供本页告警 ID 列表（最多 2000 条），或刷新页面后重试'}), 400
    try:
        acknowledged = storage.ack_events(ids=ids, raise_on_error=True)
    except Exception:
        return jsonify({'error': '确认告警失败，存储暂不可用，请稍后重试'}), 503
    return jsonify({'acknowledged': acknowledged})


def resolve_server_backend():
    """按配置选择 HTTP 服务器；未安装 waitress 时自动回退开发服务器。"""
    mode = str(CONFIG.get('server', 'auto')).lower()
    if mode == 'dev':
        return 'dev'
    try:
        import waitress  # noqa: F401
    except ImportError:
        if mode == 'waitress':
            logger.warning('已指定 waitress 但未安装，回退到 Werkzeug 开发服务器')
        return 'dev'
    return 'waitress'


def _ipv6_loopback_available():
    """Probe only the local IPv6 interface; do not widen the listening address."""
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(('::1', 0))
        return True
    except OSError:
        return False


def serve_app(host, port, backend):
    if backend == 'waitress':
        from waitress import serve
        logger.info('使用 waitress WSGI 服务器 (threads=8)')
        if host in ('127.0.0.1', 'localhost'):
            if _ipv6_loopback_available():
                # localhost commonly resolves to ::1 first. Listen on both
                # loopbacks so each new connection avoids an IPv6 failure.
                serve(app, listen='127.0.0.1:%s [::1]:%s' % (port, port), threads=8)
            else:
                serve(app, host='127.0.0.1', port=port, threads=8)
        else:
            serve(app, host=host, port=port, threads=8)
    else:
        logger.info('使用 Werkzeug 开发服务器')
        app.run(host=host, port=port, debug=False, threaded=True)


def start_background_collector():
    global _collector_thread, _collector_started_mono, _collector_tick_mono
    with _collector_lifecycle_lock:
        if _collector_thread and _collector_thread.is_alive():
            return _collector_thread
        start_persistence_worker()
        ssh_manager.reopen()
        _collector_stop.clear()
        _collector_started_mono = time.monotonic()
        _collector_tick_mono = None
        _collector_thread = threading.Thread(
            target=background_collector, name='collection-scheduler', daemon=True)
        _collector_thread.start()
        return _collector_thread


if __name__ == '__main__':
    if handle_cli(sys.argv):
        sys.exit(0)

    configure_logging(CONFIG)
    try:
        CONFIG = validate_config(CONFIG)
        apply_config(CONFIG)
    except ValueError as exc:
        logger.error('配置校验失败: %s', exc)
        raise SystemExit('[配置错误] %s' % exc)

    set_gpu_free_thresholds(
        CONFIG.get('gpu_free_util_threshold', 10),
        CONFIG.get('gpu_free_mem_ratio', 0.05),
        CONFIG.get('gpu_negligible_proc_mib', 256),
    )
    _start_persistence()
    atexit.register(shutdown_resources)

    listen_host = CONFIG.get('listen_host', '127.0.0.1')
    listen_port = safe_int(CONFIG.get('listen_port', 5000), 5000)
    enforce_security_policy(CONFIG)
    start_background_collector()

    cred_source = '来自 .env / 环境变量' if CONFIG.get('ssh', {}).get('password') else '未提供（可使用 SSH 密钥认证）'
    print('=' * 60)
    print('  服务器监控仪表盘已启动')
    print('  访问 http://localhost:' + str(listen_port) + '  (绑定 ' + str(listen_host) + ')')
    print('  SSH 凭据: ' + cred_source)
    print('  日志级别: ' + logging.getLevelName(logger.level))
    _backend = resolve_server_backend()
    print('  HTTP 服务器: ' + _backend)
    _storage_stats = storage.stats()
    print('  历史存储: ' + (_storage_stats.get('path', '') if _storage_stats.get('enabled') else '未启用（仅内存）'))
    if AUTH_STATE['enabled']:
        print('  登录账号: ' + AUTH_STATE['username'])
        if GENERATED_PASSWORD:
            print('  初始口令: ' + GENERATED_PASSWORD + '   <- 仅显示一次，请立即保存')
            print('  修改口令: python app.py --set-password <至少8位新口令>')
        else:
            print('  登录口令: 由配置或环境变量提供')
        if not is_loopback_host(listen_host):
            print('  安全策略: 已启用鉴权，允许局域网访问')
    else:
        print('  访问方式: 本机免登录（已绑定回环地址）')
        print('  安全策略: 改为局域网监听前必须先启用 auth.enabled')
    print('=' * 60)
    try:
        serve_app(listen_host, listen_port, _backend)
    finally:
        shutdown_resources()
