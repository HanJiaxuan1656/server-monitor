#!/usr/bin/env python3
"""实验室服务器监控仪表盘 - 后端服务"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import base64
import hashlib
import hmac
import atexit
import json
import logging
import os
import re
import secrets
import sys
import threading
import time

from flask import Flask, jsonify, redirect, render_template, request, session, url_for
import paramiko

import monitor_storage as storage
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
AUTH_LOCAL_PATH = os.environ.get('SERVER_MONITOR_AUTH_FILE') or os.path.join(BASE_DIR, 'auth.local.json')
PBKDF2_ITERATIONS = 200_000

app = Flask(__name__)

# ============ 默认配置与状态容器 ============
DEFAULT_CONFIG = {
    'listen_host': '127.0.0.1',
    'listen_port': 5000,
    'server': 'auto',
    'poll_interval': 1,
    'offline_retry_interval': 30,
    'history_size': 60,
    'storage_path': '',
    'history_retention_days': 15,
    'storage_interval': 10,
    'gpu_free_util_threshold': 10,
    'gpu_free_mem_ratio': 0.05,
    'gpu_temp_threshold': 80,
    'disk_warn_percent': 90,
    'ssh_host_key_policy': 'tofu',
    'ssh': {
        'username': '',
        'password': '',
        'key_filename': '',
        'timeout': 4,
    },
    'auth': {
        'enabled': True,
        'username': 'admin',
        'password_hash': '',
        'session_hours': 12,
    },
    'servers': {},
}

CONFIG = {}
SERVERS = {}

server_cache = {}
static_cache = {}
prev_samples = {}
history_cache = {}
last_probe_mono = {}
cache_lock = threading.Lock()

# 每节点当前处于告警状态的 kind 集合；恢复后清除闩锁，允许下次再告警
_active_health = {}
_health_lock = threading.Lock()

server_locks = {}
server_locks_guard = threading.Lock()

_collector_pool = None
_pool_lock = threading.Lock()

# 采集调度：每节点独立在途任务，慢节点不阻塞其他节点
_inflight = {}
_inflight_started = {}
_last_submit = {}
_stalled_reported = set()
_scheduler_lock = threading.Lock()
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
    env_path = path or DOTENV_PATH
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, 'r', encoding='utf-8-sig') as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, val = line.split('=', 1)
                key = key.strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    except Exception as exc:
        logger.warning('读取凭据文件 %s 失败: %s', env_path, exc)


def load_config(config_path=None):
    """加载配置文件并应用环境变量覆盖，避免源码硬编码凭据。"""
    load_dotenv()
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    path = config_path or os.environ.get('SERVER_MONITOR_CONFIG') or DEFAULT_CONFIG_PATH

    if os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                ssh_cfg = user_cfg.pop('ssh', None)
                auth_cfg = user_cfg.pop('auth', None)
                cfg.update(user_cfg)
                if isinstance(ssh_cfg, dict):
                    cfg['ssh'].update(ssh_cfg)
                if isinstance(auth_cfg, dict):
                    cfg['auth'].update(auth_cfg)
        except Exception as exc:
            logger.warning('读取配置文件 %s 失败: %s', path, exc)
    else:
        logger.warning('未找到配置文件 %s，请参考 config.example.json 创建配置', path)

    # 环境变量覆盖（便于容器或临时调试使用）
    if os.environ.get('SERVER_MONITOR_HOST'):
        cfg['listen_host'] = os.environ['SERVER_MONITOR_HOST']
    if os.environ.get('SERVER_MONITOR_PORT'):
        cfg['listen_port'] = _cfg_int(os.environ['SERVER_MONITOR_PORT'], cfg['listen_port'])
    if os.environ.get('SERVER_MONITOR_POLL_INTERVAL'):
        cfg['poll_interval'] = max(1, _cfg_int(os.environ['SERVER_MONITOR_POLL_INTERVAL'], 1))
    if os.environ.get('SERVER_MONITOR_SSH_USER'):
        cfg['ssh']['username'] = os.environ['SERVER_MONITOR_SSH_USER']
    if os.environ.get('SERVER_MONITOR_SSH_PASS'):
        cfg['ssh']['password'] = os.environ['SERVER_MONITOR_SSH_PASS']
    if os.environ.get('SERVER_MONITOR_SSH_KEY'):
        cfg['ssh']['key_filename'] = os.environ['SERVER_MONITOR_SSH_KEY']
    if os.environ.get('SERVER_MONITOR_AUTH_USER'):
        cfg['auth']['username'] = os.environ['SERVER_MONITOR_AUTH_USER']
    if os.environ.get('SERVER_MONITOR_AUTH_ENABLED'):
        cfg['auth']['enabled'] = str(os.environ['SERVER_MONITOR_AUTH_ENABLED']).strip().lower() in (
            '1', 'true', 'yes', 'on',
        )
    if os.environ.get('SERVER_MONITOR_AUTH_SESSION_HOURS'):
        cfg['auth']['session_hours'] = max(
            1, _cfg_int(os.environ['SERVER_MONITOR_AUTH_SESSION_HOURS'], 12)
        )

    return cfg


def apply_config(cfg):
    """将加载后的配置应用到模块运行时状态。"""
    global CONFIG, SERVERS
    CONFIG = cfg
    SERVERS = cfg.get('servers', {})


apply_config(load_config())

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
    parse_users, parse_server_data, is_gpu_free,
)


def _build_history_point(data):
    return {
        't': data['timestamp'],
        'ts': data.get('timestamp_ms'),
        'cpu': data['cpu']['usage'],
        'mem': data['memory']['percent'],
        'rx_bps': data['network']['rx_bps'],
        'tx_bps': data['network']['tx_bps'],
        'gpus': [
            {
                'index': g['index'],
                'util': g['utilization'],
                'temp': g['temperature'],
                'mem_pct': round(g['memory_used'] / g['memory_total'] * 100, 1) if g['memory_total'] else 0.0,
            }
            for g in data.get('gpus', [])
        ],
    }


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
            client = get_ssh_client(server_id)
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
            )
            hist_limit = max(10, safe_int(CONFIG.get('history_size', 60), 60))
            with cache_lock:
                prev_status = (server_cache.get(server_id) or {}).get('status')
                static_cache[server_id] = new_static
                prev_samples[server_id] = new_sample
                server_cache[server_id] = data
                if server_id not in history_cache or history_cache[server_id].maxlen != hist_limit:
                    history_cache[server_id] = deque(
                        history_cache.get(server_id, []), maxlen=hist_limit
                    )
                history_cache[server_id].append(_build_history_point(data))
            storage.record_sample(server_id, data, now_mono)
            evaluate_health_events(server_id, data)
            offline_cleared = storage.resolve_event(server_id, 'offline')
            if prev_status == 'offline' or offline_cleared:
                logger.info('节点 %s (%s) 已恢复在线', server_id, data.get('host', ''))
                storage.add_event(server_id, 'info', 'online',
                                  '%s 已恢复在线' % data.get('name', server_id))
            return data
        except Exception as exc:
            _close_ssh_client(server_id)
            srv = SERVERS.get(server_id, {'name': server_id, 'host': ''})
            offline_data = {
                'status': 'offline',
                'server_id': server_id,
                'name': srv.get('name', server_id),
                'host': srv.get('host', ''),
                'error': str(exc),
                'timestamp': datetime.now().strftime('%H:%M:%S'),
            }
            with cache_lock:
                prev_status = (server_cache.get(server_id) or {}).get('status')
                # 节点离线后清除动态差值基准与静态缓存，便于恢复后重新抓取
                prev_samples.pop(server_id, None)
                static_cache.pop(server_id, None)
                server_cache[server_id] = offline_data
            _resolve_active_health(server_id)
            if prev_status != 'offline':
                logger.warning('节点 %s (%s) 转为离线: %s', server_id, srv.get('host', ''), exc)
            else:
                logger.debug('节点 %s 仍离线: %s', server_id, exc)
            storage.add_event(server_id, 'warning', 'offline',
                              '%s 无法连接: %s' % (srv.get('name', server_id), str(exc)[:200]),
                              latch=True)
            return offline_data


def _resolve_active_health(server_id):
    """节点不可用时解除该节点所有 GPU/磁盘告警闩锁。"""
    with _health_lock:
        kinds = list(_active_health.get(server_id, ()))
        _active_health[server_id] = set()
    for kind in kinds:
        storage.resolve_event(server_id, kind)


def evaluate_health_events(server_id, data):
    """阈值告警按“服务器 + 类型”闩锁：故障期间只告警一次，恢复后解锁。"""
    temp_limit = _cfg_float(CONFIG.get('gpu_temp_threshold', 80), 80)
    disk_limit = _cfg_float(CONFIG.get('disk_warn_percent', 90), 90)
    name = data.get('name', server_id)

    desired = set()
    gpu_alerts = {}
    for gpu in data.get('gpus', []):
        temp = gpu.get('temperature')
        if temp is not None and temp > temp_limit:
            kind = 'gpu_temp_%s' % gpu.get('index')
            desired.add(kind)
            gpu_alerts[kind] = ('%s GPU%s 温度 %s°C 超过 %s°C'
                                % (name, gpu.get('index'), temp, temp_limit))

    disk_alerts = {}
    for disk in data.get('disks', []):
        if (disk.get('percent') or 0) >= disk_limit:
            kind = 'disk_%s' % disk.get('mount')
            desired.add(kind)
            disk_alerts[kind] = ('%s 挂载点 %s 已用 %s%%'
                                 % (name, disk.get('mount'), disk.get('percent')))

    with _health_lock:
        active = _active_health.setdefault(server_id, set())
        new_kinds = desired - active
        gone_kinds = active - desired
        active.clear()
        active.update(desired)

    for kind in gone_kinds:
        storage.resolve_event(server_id, kind)
    for kind in sorted(new_kinds):
        if kind in gpu_alerts:
            storage.add_event(server_id, 'warning', kind, gpu_alerts[kind], latch=True)
        else:
            storage.add_event(server_id, 'warning', kind, disk_alerts[kind],
                              latch=True, log=False)


def shutdown_resources():
    """进程退出时关闭采集线程池与所有 SSH 连接。"""
    try:
        pool = _collector_pool
        if pool:
            pool.shutdown(wait=False, cancel_futures=True)
    except Exception as exc:
        logger.debug('关闭采集线程池失败: %s', exc)
    ssh_manager.close_all()
    logger.info('采集线程池与 SSH 连接已关闭')


def _record_future_failure(sid, exc):
    srv = SERVERS.get(sid, {'name': sid, 'host': ''})
    logger.error('节点 %s 采集任务异常: %s', sid, exc)
    with cache_lock:
        server_cache[sid] = {
            'status': 'offline',
            'server_id': sid,
            'name': srv.get('name', sid),
            'host': srv.get('host', ''),
            'error': str(exc),
            'timestamp': datetime.now().strftime('%H:%M:%S'),
        }


def _drain_inflight(now):
    """回收已完成任务；对长时间卡住的节点强制断开连接以打断阻塞读取。"""
    with _scheduler_lock:
        for sid, future in list(_inflight.items()):
            if not future.done():
                if (now - _inflight_started.get(sid, now) > STALL_TIMEOUT
                        and sid not in _stalled_reported):
                    _stalled_reported.add(sid)
                    logger.warning('节点 %s 采集超过 %ss，强制断开连接', sid, STALL_TIMEOUT)
                    _close_ssh_client(sid)
                continue
            try:
                future.result()
            except Exception as exc:
                _record_future_failure(sid, exc)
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

    with _scheduler_lock:
        due = [
            sid for sid in candidates
            if sid not in _inflight
            and now - _last_submit.get(sid, 0.0) >= poll_interval
        ]
        if due:
            pool = _get_collector_pool()
            for sid in due:
                try:
                    _inflight[sid] = pool.submit(collect_server_data, sid)
                    _inflight_started[sid] = now
                    _last_submit[sid] = now
                except Exception as exc:
                    logger.error('提交节点 %s 采集任务失败: %s', sid, exc)
    return due


def background_collector():
    """后台调度循环：短 tick 驱动，每节点按自身节奏独立采样。"""
    while True:
        poll_interval = max(1, safe_int(CONFIG.get('poll_interval', 1), 1))
        collector_tick()
        time.sleep(min(0.25, poll_interval))


def summarize_server(sid, srv_meta, cached):
    """构建 /api/servers 使用的轻量服务器摘要（支持 Tab 徽标与多机总览）。"""
    if not cached:
        return {
            'status': 'loading',
            'name': srv_meta['name'],
            'host': srv_meta['host'],
        }

    status = cached.get('status', 'loading')
    summary = {
        'status': status,
        'name': srv_meta['name'],
        'host': srv_meta['host'],
        'timestamp': cached.get('timestamp', ''),
    }
    if status == 'offline':
        summary['error'] = cached.get('error', '')
        return summary
    if status != 'online':
        return summary

    gpus = cached.get('gpus', [])
    gpu_total = len(gpus)
    gpu_free = sum(1 for g in gpus if is_gpu_free(g))
    avg_gpu = round(sum(g['utilization'] for g in gpus) / gpu_total) if gpu_total else 0

    summary.update({
        'hostname': cached.get('hostname', ''),
        'uptime': cached.get('uptime', ''),
        'cpu_usage': cached.get('cpu', {}).get('usage', 0.0),
        'cpu_cores': cached.get('cpu', {}).get('cores', 0),
        'mem_percent': cached.get('memory', {}).get('percent', 0.0),
        'mem_used': cached.get('memory', {}).get('used', 0),
        'mem_total': cached.get('memory', {}).get('total', 0),
        'net_rx_bps': cached.get('network', {}).get('rx_bps', 0.0),
        'net_tx_bps': cached.get('network', {}).get('tx_bps', 0.0),
        'users_count': len(cached.get('users', [])),
        'gpu_total': gpu_total,
        'gpu_free': gpu_free,
        'avg_gpu_util': avg_gpu,
        'gpus_brief': [
            {
                'index': g['index'],
                'name': g['name'],
                'utilization': g['utilization'],
                'temperature': g['temperature'],
                'memory_used': g['memory_used'],
                'memory_total': g['memory_total'],
                'free': is_gpu_free(g),
                'proc_users': list(dict.fromkeys(p['user'] for p in g.get('processes', []))),
            }
            for g in gpus
        ],
    })
    return summary


# ============ Flask 安全钩子 ============
@app.before_request
def security_gate():
    """统一处理会话 CSRF 令牌、写操作校验与登录态拦截。"""
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(24)

    # 本机免登录模式：无跨站登录态可伪造，跳过 CSRF 与鉴权，仅保留接口限流
    if not AUTH_STATE['enabled']:
        return None

    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        expected = str(session.get('csrf_token', ''))
        provided = str(
            request.headers.get('X-CSRF-Token') or request.form.get('csrf_token') or ''
        )
        if not expected or not provided or not hmac.compare_digest(expected, provided):
            if request.path.startswith('/api/'):
                return jsonify({'error': 'CSRF 校验失败，请刷新页面后重试'}), 403
            return render_template(
                'login.html', error='会话已过期，请重新提交',
                csrf_token=session['csrf_token'], next_url='',
                username=AUTH_STATE['username'],
            ), 403

    if request.endpoint in AUTH_EXEMPT_ENDPOINTS or request.path == '/favicon.ico':
        return None
    if session.get('auth_user') == AUTH_STATE['username']:
        return None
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
            if (hmac.compare_digest(username, AUTH_STATE['username'])
                    and verify_password(password, AUTH_STATE['password_hash'])):
                session.clear()
                session['auth_user'] = username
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
    return jsonify({
        'status': 'ok',
        'auth_enabled': bool(AUTH_STATE['enabled']),
        'servers': len(SERVERS),
        'storage': storage.stats(),
    })


# ============ Flask 路由 ============
@app.route('/')
def index():
    return render_template(
        'index.html',
        csrf_token=session.get('csrf_token', ''),
        auth_enabled=bool(AUTH_STATE['enabled']),
        offline_retry_interval=max(5, safe_int(CONFIG.get('offline_retry_interval', 30), 30)),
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
    with cache_lock:
        data = server_cache.get(server_id)
        if data is None:
            return jsonify({
                'status': 'loading',
                'server_id': server_id,
                'name': SERVERS[server_id]['name'],
                'host': SERVERS[server_id]['host'],
            })
        payload = dict(data)
        payload['history'] = list(history_cache.get(server_id, []))
        payload['poll_interval'] = safe_int(CONFIG.get('poll_interval', 1), 1)
    return jsonify(payload)


@app.route('/api/server/<server_id>/refresh', methods=['POST'])
def api_server_refresh(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    ip = _client_ip()
    if not _refresh_limiter.allow(('node', ip, server_id), 1, 2):
        return jsonify({'error': '该节点探测过于频繁，请稍后再试'}), 429
    if not _refresh_limiter.allow(('ip', ip), 30, 60):
        return jsonify({'error': '请求过于频繁，请稍后再试'}), 429
    data = collect_server_data(server_id)
    with cache_lock:
        payload = dict(data)
        payload['history'] = list(history_cache.get(server_id, []))
        payload['poll_interval'] = safe_int(CONFIG.get('poll_interval', 1), 1)
    return jsonify(payload)


HISTORY_API_MAX_POINTS = 200000


def _history_point_limit(hours):
    """按查询时长与落盘间隔估算需要的点数，覆盖近 15 天窗口。"""
    interval = max(1.0, safe_float(CONFIG.get('storage_interval', 10), 10))
    needed = int(hours * 3600 / interval) + 120
    return max(2000, min(HISTORY_API_MAX_POINTS, needed))


def _downsample_history(points, max_points=2000, keep_tail=48):
    """长区间传输降采样：保留最近 keep_tail 个原始点，其余等步长抽样。"""
    n = len(points)
    if n <= max_points:
        return points
    tail_n = min(keep_tail, max_points)
    head = points[:-tail_n] if tail_n else points
    tail = points[-tail_n:] if tail_n else []
    budget = max(1, max_points - tail_n)
    if len(head) <= budget:
        return head + tail
    step = (len(head) + budget - 1) // budget
    return head[::step][:budget] + tail


@app.route('/api/history/<server_id>')
def api_history(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    hours = max(0.1, min(720, safe_float(request.args.get('hours', 24), 24)))
    limit = max(1, min(HISTORY_API_MAX_POINTS,
                       safe_int(request.args.get('limit'), _history_point_limit(hours))))
    points = storage.get_history(server_id, hours=hours, limit=limit)
    return jsonify({
        'server_id': server_id,
        'hours': hours,
        'limit': limit,
        'total': len(points),
        'points': _downsample_history(points),
    })


@app.route('/api/gpu-usage/<server_id>')
def api_gpu_usage(server_id):
    if server_id not in SERVERS:
        return jsonify({'error': 'Unknown server'}), 404
    hours = max(0.1, min(720, safe_float(request.args.get('hours', 24), 24)))
    limit = max(1, min(100000, safe_int(request.args.get('limit'), 60000)))
    return jsonify({
        'server_id': server_id,
        'hours': hours,
        'items': storage.get_gpu_usage(server_id, hours=hours, limit=limit),
    })


@app.route('/api/events')
def api_events():
    limit = max(1, min(200, safe_int(request.args.get('limit', 30), 30)))
    unread = str(request.args.get('unread', '')).lower() in ('1', 'true', 'yes')
    rows, count = storage.get_events(limit=limit, unread_only=unread)
    return jsonify({'events': rows, 'unread': count})


@app.route('/api/events/ack', methods=['POST'])
def api_events_ack():
    return jsonify({'acknowledged': storage.ack_events()})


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


def serve_app(host, port, backend):
    if backend == 'waitress':
        from waitress import serve
        logger.info('使用 waitress WSGI 服务器 (threads=8)')
        serve(app, host=host, port=port, threads=8)
    else:
        logger.info('使用 Werkzeug 开发服务器')
        app.run(host=host, port=port, debug=False, threaded=True)


def start_background_collector():
    collector = threading.Thread(target=background_collector, daemon=True)
    collector.start()
    return collector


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
    )
    storage.init_storage(CONFIG, BASE_DIR)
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
    serve_app(listen_host, listen_port, _backend)
