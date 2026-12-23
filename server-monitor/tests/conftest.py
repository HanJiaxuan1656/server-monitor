"""Install a private test environment before importing application modules."""
import atexit
import base64
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor

import paramiko
import pytest


def _forbidden_ssh_connect(*args, **kwargs):
    raise AssertionError('Real SSH connections are forbidden in tests')


# Install before pytest imports test modules, not merely when fixtures run.
_original_ssh_connect = paramiko.SSHClient.connect
paramiko.SSHClient.connect = _forbidden_ssh_connect

TEST_USERNAME = 'admin'
TEST_PASSWORD = 'test-pass-123'

_salt = b'pytest-fixed-salt-000'
_derived = hashlib.pbkdf2_hmac('sha256', TEST_PASSWORD.encode('utf-8'), _salt, 200_000)
_hash = 'pbkdf2_sha256$200000${}${}'.format(
    base64.b64encode(_salt).decode('ascii'),
    base64.b64encode(_derived).decode('ascii'),
)

# Environment overrides must be in place before test collection imports app.
_original_environment = {key: value for key, value in os.environ.items()
                         if key.startswith('SERVER_MONITOR_')}
for _key in _original_environment:
    os.environ.pop(_key, None)
_test_directory = tempfile.TemporaryDirectory(prefix='server-monitor-tests-')
TEST_ROOT = Path(_test_directory.name)
(TEST_ROOT / '.env').write_text('', encoding='utf-8')
(TEST_ROOT / 'config.json').write_text(json.dumps({
    'servers': {}, 'ssh': {'username': '', 'password': '', 'key_filename': ''},
    'storage_path': str(TEST_ROOT / 'monitor.db'),
    'auth': {'enabled': True},
}), encoding='utf-8')
os.environ.update({
    'SERVER_MONITOR_CONFIG': str(TEST_ROOT / 'config.json'),
    'SERVER_MONITOR_ENV_FILE': str(TEST_ROOT / '.env'),
    'SERVER_MONITOR_AUTH_FILE': str(TEST_ROOT / 'auth.local.json'),
    'SERVER_MONITOR_SECRET_KEY': 'pytest-fixed-secret-key-0000000000',
    'SERVER_MONITOR_AUTH_HASH': _hash,
    'SERVER_MONITOR_AUTH_ENABLED': 'true',
})


def _restore_environment():
    paramiko.SSHClient.connect = _original_ssh_connect
    for key in list(os.environ):
        if key.startswith('SERVER_MONITOR_'):
            os.environ.pop(key, None)
    os.environ.update(_original_environment)
    _test_directory.cleanup()


atexit.register(_restore_environment)


@pytest.fixture(autouse=True)
def forbid_real_ssh(monkeypatch):
    """Tests may replace this method with fakes, but never open a real socket."""
    monkeypatch.setattr(paramiko.SSHClient, 'connect', _forbidden_ssh_connect)
    # app keeps this path outside configuration; redirect its manager as well.
    import sys
    application = sys.modules.get('app')
    if application is not None:
        monkeypatch.setattr(application, 'KNOWN_HOSTS_PATH', str(TEST_ROOT / 'known_hosts'))
        monkeypatch.setattr(application.ssh_manager, 'known_hosts_path',
                            str(TEST_ROOT / 'known_hosts'))


@pytest.fixture(autouse=True)
def isolate_collector_runtime(monkeypatch):
    """A shutdown/queued future in one test must not affect the next test."""
    import sys
    application = sys.modules.get('app')
    if application is None:
        yield
        return
    for name in ('_collection_tasks', '_inflight', '_inflight_started',
                 '_last_submit', 'last_probe_mono', '_last_success_mono',
                 '_last_success_ms', '_last_observation', '_history_cache'):
        if hasattr(application, name):
            monkeypatch.setattr(application, name, {})
    for name in ('_collector_thread', '_collector_started_mono', '_collector_tick_mono',
                 '_collector_pool', '_storage_maintenance_thread', '_persistence_worker'):
        if hasattr(application, name):
            monkeypatch.setattr(application, name, None)
    for name in ('_collector_stop', '_storage_maintenance_stop'):
        if hasattr(application, name):
            monkeypatch.setattr(application, name, threading.Event())
    if hasattr(application, '_stalled_reported'):
        monkeypatch.setattr(application, '_stalled_reported', set())
    if hasattr(application, '_collection_context'):
        monkeypatch.setattr(application, '_collection_context', threading.local())
    yield
    writer = getattr(application, '_persistence_worker', None)
    if writer is not None:
        assert writer.close(timeout=6), 'test persistence worker did not drain'
    for name in ('_collector_stop', '_storage_maintenance_stop'):
        event = getattr(application, name, None)
        if isinstance(event, threading.Event):
            event.set()
    for name in ('_collector_thread', '_storage_maintenance_thread'):
        worker = getattr(application, name, None)
        if isinstance(worker, threading.Thread) and worker is not threading.current_thread():
            worker.join(timeout=1)
    pool = getattr(application, '_collector_pool', None)
    if isinstance(pool, ThreadPoolExecutor):
        pool.shutdown(wait=False, cancel_futures=True)
