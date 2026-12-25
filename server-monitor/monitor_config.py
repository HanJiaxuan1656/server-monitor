#!/usr/bin/env python3
"""Shared configuration loading; importing this module has no runtime side effects."""
import argparse
import copy
import json
import logging
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_PATH = os.path.join(BASE_DIR, 'config.json')
logger = logging.getLogger('server_monitor.config')
GPU_EFFICIENCY_DEFAULTS = {
    'high_memory_percent': 80, 'high_memory_util_below': 10,
    'low_compute_memory_mode': 'absolute', 'low_compute_memory_mib': 2048,
    'low_compute_memory_percent': 10, 'low_compute_util_below': 5,
    'low_load_minutes': 30, 'long_run_hours': 24, 'max_gap_seconds': 120,
}
DEFAULT_CONFIG = {
    'listen_host': '127.0.0.1', 'listen_port': 5000, 'server': 'auto',
    'poll_interval': 1, 'offline_retry_interval': 30, 'history_size': 60,
    'storage_path': '', 'history_retention_days': 15, 'storage_interval': 10,
    'gpu_free_util_threshold': 10, 'gpu_free_mem_ratio': 0.05,
    'gpu_negligible_proc_mib': 256,
    'gpu_efficiency': GPU_EFFICIENCY_DEFAULTS.copy(),
    'gpu_temp_threshold': 80, 'disk_warn_percent': 90,
    'cpu_warn_percent': 90, 'memory_warn_percent': 90,
    'gpu_util_warn_percent': 95, 'gpu_memory_warn_percent': 90,
    'network_warn_mib_s': 100,
    'alert_trigger_minutes': 5,
    'offline_recovery_minutes': 10, 'gpu_temp_recovery_minutes': 10,
    'disk_recovery_minutes': 10, 'ssh_host_key_policy': 'tofu',
    'cpu_recovery_minutes': 10, 'memory_recovery_minutes': 10,
    'gpu_util_recovery_minutes': 10, 'gpu_memory_recovery_minutes': 10,
    'network_recovery_minutes': 10,
    'ssh': {'username': '', 'password': '', 'key_filename': '', 'timeout': 4},
    'auth': {'enabled': True, 'username': 'admin', 'password_hash': '', 'session_hours': 12},
    'servers': {},
}


def validate_gpu_efficiency(overrides):
    """只接受公开的规则字段；部分配置继承默认值，不修改调用者的字典。"""
    if not isinstance(overrides, dict) or overrides.keys() - GPU_EFFICIENCY_DEFAULTS.keys():
        raise ValueError('gpu_efficiency 必须为仅含已支持规则的对象')
    rules = {**GPU_EFFICIENCY_DEFAULTS, **overrides}
    if rules['low_compute_memory_mode'] not in ('absolute', 'percent'):
        raise ValueError('gpu_efficiency.low_compute_memory_mode 只能是 absolute / percent')
    for key in ('high_memory_percent', 'low_compute_memory_percent'):
        value = rules[key]
        if type(value) not in (int, float) or not 0 <= value < 100:
            raise ValueError(f'gpu_efficiency.{key} 必须是大于等于 0 且小于 100 的数值')
    for key in ('high_memory_util_below', 'low_compute_util_below'):
        value = rules[key]
        if type(value) not in (int, float) or not 0 < value <= 100:
            raise ValueError(f'gpu_efficiency.{key} 必须是大于 0 且小于等于 100 的数值')
    for key, minimum, maximum in (
        ('low_compute_memory_mib', 0, 1048576), ('low_load_minutes', 1, 1440),
        ('long_run_hours', 1, 360), ('max_gap_seconds', 1, 3600),
    ):
        if type(rules[key]) is not int or not minimum <= rules[key] <= maximum:
            raise ValueError(f'gpu_efficiency.{key} 必须是 {minimum}..{maximum} 之间的整数')
    return rules


def _int(value, default):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def load_dotenv(path=None):
    """Load local values without overriding the caller's environment."""
    path = path or os.environ.get('SERVER_MONITOR_ENV_FILE') or os.path.join(BASE_DIR, '.env')
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding='utf-8-sig') as stream:
            for raw in stream:
                line = raw.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                key, value = line.split('=', 1)
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ('\"', "'"):
                    value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError as exc:
        raise ValueError('Cannot read environment file') from exc


def load_config(config_path=None, *, dotenv_path=None, defaults=None, default_path=None):
    """Merge defaults, JSON and environment using one precedence for every entrypoint."""
    load_dotenv(dotenv_path)
    cfg = copy.deepcopy(DEFAULT_CONFIG if defaults is None else defaults)
    explicit_path = config_path or os.environ.get('SERVER_MONITOR_CONFIG')
    path = explicit_path or default_path or DEFAULT_CONFIG_PATH
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8-sig') as stream:
                user_cfg = json.load(stream)
            if not isinstance(user_cfg, dict):
                raise ValueError('Configuration must be an object')
            for key in ('ssh', 'auth', 'gpu_efficiency'):
                if key not in user_cfg:
                    continue
                nested = user_cfg.pop(key)
                if nested is None and key != 'gpu_efficiency':
                    continue
                if not isinstance(nested, dict):
                    raise ValueError('Invalid nested configuration')
                cfg.setdefault(key, {}).update(nested)
            cfg.update(user_cfg)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError('Cannot read valid configuration JSON') from exc
    elif explicit_path:
        raise ValueError('Explicit configuration file does not exist')
    else:
        logger.warning('No configuration file; using defaults')
    if os.environ.get('SERVER_MONITOR_HOST'):
        cfg['listen_host'] = os.environ['SERVER_MONITOR_HOST']
    if os.environ.get('SERVER_MONITOR_PORT'):
        cfg['listen_port'] = _int(os.environ['SERVER_MONITOR_PORT'], cfg['listen_port'])
    if os.environ.get('SERVER_MONITOR_POLL_INTERVAL'):
        cfg['poll_interval'] = max(1, _int(os.environ['SERVER_MONITOR_POLL_INTERVAL'], 1))
    for env_key, key in (('SERVER_MONITOR_SSH_USER', 'username'),
                         ('SERVER_MONITOR_SSH_PASS', 'password'),
                         ('SERVER_MONITOR_SSH_KEY', 'key_filename')):
        if os.environ.get(env_key):
            cfg['ssh'][key] = os.environ[env_key]
    if os.environ.get('SERVER_MONITOR_AUTH_USER'):
        cfg['auth']['username'] = os.environ['SERVER_MONITOR_AUTH_USER']
    if os.environ.get('SERVER_MONITOR_AUTH_ENABLED'):
        cfg['auth']['enabled'] = os.environ['SERVER_MONITOR_AUTH_ENABLED'].strip().lower() in (
            '1', 'true', 'yes', 'on',
        )
    if os.environ.get('SERVER_MONITOR_AUTH_SESSION_HOURS'):
        cfg['auth']['session_hours'] = max(1, _int(os.environ['SERVER_MONITOR_AUTH_SESSION_HOURS'], 12))
    cfg['listen_port'] = _int(cfg['listen_port'], 5000)
    return cfg


def main(argv=None):
    parser = argparse.ArgumentParser(description='Inspect effective listener configuration')
    parser.add_argument('--summary', action='store_true', required=True)
    parser.add_argument('--batch', action='store_true', help='Print numeric values for the Windows launcher')
    args = parser.parse_args(argv)
    try:
        from monitor_security import validate_config
        load_dotenv()
        if not os.environ.get('SERVER_MONITOR_CONFIG') and not os.path.exists(DEFAULT_CONFIG_PATH):
            print('Default configuration file is missing.', file=sys.stderr)
            return 2
        cfg = load_config()
        auth_enabled = bool(cfg['auth'].get('enabled', True))
        cfg = validate_config(cfg, auth_enabled)
    except (OSError, ValueError, TypeError):
        print('Configuration is invalid; check JSON, listener and authentication settings.', file=sys.stderr)
        return 1
    if args.batch:
        print('LISTEN_PORT=' + str(cfg['listen_port']))
        print('AUTH_ENABLED=' + str(int(auth_enabled)))
    else:
        print(json.dumps({'listen_host': cfg['listen_host'], 'listen_port': cfg['listen_port'],
                          'auth_enabled': auth_enabled}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
