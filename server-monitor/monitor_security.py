#!/usr/bin/env python3
"""安全与配置基础设施：不依赖应用运行时状态，可独立测试。"""
from collections import deque
import base64
import hashlib
import hmac
import logging
import math
import os
import secrets
import threading
import time

from monitor_config import validate_gpu_efficiency

PBKDF2_ITERATIONS = 200_000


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


def hash_password(password, iterations=PBKDF2_ITERATIONS):
    """使用 PBKDF2-HMAC-SHA256 生成带随机盐的口令哈希。"""
    salt = secrets.token_bytes(16)
    derived = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations)
    return 'pbkdf2_sha256${}${}${}'.format(
        iterations,
        base64.b64encode(salt).decode('ascii'),
        base64.b64encode(derived).decode('ascii'),
    )

def verify_password(password, encoded):
    """常数时间校验口令，任何格式异常一律视为失败。"""
    try:
        algo, iters, salt_b64, hash_b64 = encoded.split('$', 3)
        if algo != 'pbkdf2_sha256':
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(hash_b64)
        derived = hashlib.pbkdf2_hmac(
            'sha256', str(password).encode('utf-8'), salt, int(iters)
        )
        return hmac.compare_digest(derived, expected)
    except Exception:
        return False

class SlidingWindowLimiter:
    """基于单调时钟的滑动窗口限流器，按 key 独立计数。"""

    def __init__(self):
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, key, limit, window):
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and now - bucket[0] > window:
                bucket.popleft()
            if len(bucket) >= limit:
                return False
            bucket.append(now)
            if len(self._hits) > 2048:
                for stale in [k for k, v in self._hits.items() if not v or now - v[-1] > window]:
                    self._hits.pop(stale, None)
            return True

def is_loopback_host(host):
    return str(host).strip() in ('127.0.0.1', 'localhost', '::1')

def configure_logging(log, cfg=None):
    """配置监控服务日志，支持环境变量或配置指定级别与落盘路径。"""
    cfg = cfg or {}
    level_name = str(
        os.environ.get('SERVER_MONITOR_LOG_LEVEL') or cfg.get('log_level') or 'INFO'
    ).upper()
    level = getattr(logging, level_name, logging.INFO)
    fmt = logging.Formatter(
        '%(asctime)s %(levelname)s [%(threadName)s] %(message)s', '%H:%M:%S'
    )
    log.setLevel(level)
    if not log.handlers:
        stream = logging.StreamHandler()
        stream.setFormatter(fmt)
        log.addHandler(stream)
    log_file = os.environ.get('SERVER_MONITOR_LOG_FILE') or cfg.get('log_file')
    if log_file:
        path = os.path.abspath(os.path.expanduser(str(log_file)))
        already = any(
            isinstance(h, logging.FileHandler)
            and getattr(h, 'baseFilename', '') == path
            for h in log.handlers
        )
        if not already:
            try:
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                file_handler = logging.FileHandler(path, encoding='utf-8')
                file_handler.setFormatter(fmt)
                log.addHandler(file_handler)
            except Exception as exc:
                log.warning('日志文件 %s 不可用: %s', path, exc)
    log.propagate = False
    return level

def validate_config(cfg, auth_enabled, log=None):
    """启动前校验配置结构，返回归一化副本；非法配置直接抛 ValueError。"""
    if not isinstance(cfg, dict):
        raise ValueError('配置必须是 JSON 对象')
    normalized = dict(cfg)

    port = _cfg_int(cfg.get('listen_port', 5000), 5000)
    if not 1 <= port <= 65535:
        raise ValueError('listen_port 必须在 1..65535 之间')
    normalized['listen_port'] = port

    for key, default, minimum in (
        ('poll_interval', 1, 1),
        ('offline_retry_interval', 30, 1),
        ('history_size', 60, 10),
    ):
        value = _cfg_int(cfg.get(key, default), default)
        if value < minimum:
            raise ValueError('%s 不能小于 %s' % (key, minimum))
        normalized[key] = value

    for key, default, minimum, maximum in (
        ('history_retention_days', 15, 1, 3650),
        ('storage_interval', 10, 1, 3600),
        ('gpu_free_util_threshold', 10, 0, 100),
        ('gpu_negligible_proc_mib', 256, 0, 65536),
        ('gpu_temp_threshold', 80, 1, 120),
        ('disk_warn_percent', 90, 1, 100),
    ):
        value = _cfg_float(cfg.get(key, default), float(default))
        if not minimum <= value <= maximum:
            raise ValueError('%s 必须在 %s..%s 之间' % (key, minimum, maximum))
        normalized[key] = value
    for key, default, maximum in (
        ('cpu_warn_percent', 90, 100),
        ('memory_warn_percent', 90, 100),
        ('gpu_util_warn_percent', 95, 100),
        ('gpu_memory_warn_percent', 90, 100),
        ('network_warn_mib_s', 100, None),
        ('alert_trigger_minutes', 5, 1440),
        ('offline_recovery_minutes', 10, 1440),
        ('gpu_temp_recovery_minutes', 10, 1440),
        ('disk_recovery_minutes', 10, 1440),
        ('cpu_recovery_minutes', 10, 1440),
        ('memory_recovery_minutes', 10, 1440),
        ('gpu_util_recovery_minutes', 10, 1440),
        ('gpu_memory_recovery_minutes', 10, 1440),
        ('network_recovery_minutes', 10, 1440),
    ):
        raw = cfg.get(key, default)
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError('%s 必须为有效数值' % key) from exc
        if (isinstance(raw, bool) or not math.isfinite(value)
                or value <= 0 or (maximum is not None and value > maximum)
                or (maximum == 100 and value < 1)
                or (key.endswith('_minutes') and (value < 1 or not value.is_integer()))
                or (key == 'network_warn_mib_s' and not math.isfinite(value * 1024 * 1024))):
            raise ValueError('%s 超出有效范围' % key)
        normalized[key] = int(value) if key.endswith('_minutes') else value
    mem_ratio = _cfg_float(cfg.get('gpu_free_mem_ratio', 0.05), 0.05)
    if not 0 <= mem_ratio <= 1:
        raise ValueError('gpu_free_mem_ratio 必须在 0..1 之间')
    normalized['gpu_free_mem_ratio'] = mem_ratio
    normalized['gpu_efficiency'] = validate_gpu_efficiency(cfg.get('gpu_efficiency', {}))
    normalized['storage_path'] = str(cfg.get('storage_path') or '')
    server_mode = str(cfg.get('server', 'auto')).lower()
    if server_mode not in ('auto', 'waitress', 'dev'):
        raise ValueError('server 只能是 auto / waitress / dev')
    normalized['server'] = server_mode

    policy = str(cfg.get('ssh_host_key_policy', 'tofu')).lower()
    if policy not in ('tofu', 'auto', 'strict'):
        raise ValueError('ssh_host_key_policy 只能是 tofu / auto / strict')

    ssh_cfg = cfg.get('ssh') or {}
    if not isinstance(ssh_cfg, dict):
        raise ValueError('ssh 必须是对象')
    timeout = _cfg_float(ssh_cfg.get('timeout', 4), 4.0)
    if timeout <= 0:
        raise ValueError('ssh.timeout 必须大于 0')
    normalized['ssh'] = dict(ssh_cfg)
    normalized['ssh']['timeout'] = timeout

    auth_cfg = cfg.get('auth') or {}
    if not isinstance(auth_cfg, dict):
        raise ValueError('auth 必须是对象')
    hours = _cfg_int(auth_cfg.get('session_hours', 12), 12)
    if hours < 1:
        raise ValueError('auth.session_hours 必须大于 0')
    normalized['auth'] = dict(auth_cfg)
    normalized['auth']['session_hours'] = hours

    servers = cfg.get('servers') or {}
    if not isinstance(servers, dict):
        raise ValueError('servers 必须是对象')
    clean_servers = {}
    for sid, srv in servers.items():
        if not isinstance(srv, dict):
            raise ValueError('服务器 %s 的配置必须是对象' % sid)
        host = str(srv.get('host') or '').strip()
        if not host:
            raise ValueError('服务器 %s 缺少 host' % sid)
        srv_port = _cfg_int(srv.get('port', 22), 22)
        if not 1 <= srv_port <= 65535:
            raise ValueError('服务器 %s 的 port 非法' % sid)
        item = dict(srv)
        item['host'] = host
        item['port'] = srv_port
        item['name'] = str(srv.get('name') or sid)
        clean_servers[str(sid)] = item
    if not clean_servers:
        (log.warning('配置中未定义任何服务器，仪表盘将没有可展示节点') if log else None)
    normalized['servers'] = clean_servers

    if not auth_enabled and not is_loopback_host(cfg.get('listen_host', '127.0.0.1')):
        raise ValueError('非回环监听必须先启用 auth.enabled')
    return normalized
