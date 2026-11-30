"""SSH trust persistence must fail closed and survive concurrent first trust."""
from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import threading

import paramiko
import pytest

import monitor_ssh


@pytest.fixture(scope='module')
def keys():
    return (paramiko.RSAKey.generate(1024), paramiko.RSAKey.generate(1024))


@pytest.mark.parametrize('original', [
    b'test-node ssh-rsa invalid-base64\n',
    b'truncated-unparseable-trust-record\n',
    b'test-node unknown-key-type ZGF0YQ==\n',
])
def test_corrupt_trust_file_is_preserved_and_never_accepted(tmp_path, keys, original):
    path = tmp_path / 'known_hosts'
    path.write_bytes(original)
    client = paramiko.SSHClient()
    with pytest.raises(paramiko.SSHException, match='trusted SSH host keys'):
        monitor_ssh.TofuHostKeyPolicy(str(path)).missing_host_key(client, 'test-node', keys[0])
    assert path.read_bytes() == original
    assert client.get_host_keys().lookup('test-node') is None


@pytest.mark.parametrize('original', [
    'test-node ssh-rsa invalid-base64\n',
    'truncated-unparseable-trust-record\n',
])
def test_manager_fails_before_connect_when_trust_file_is_corrupt(
        tmp_path, monkeypatch, original):
    path = tmp_path / 'known_hosts'
    path.write_text(original, encoding='utf-8')
    connections = []
    monkeypatch.setattr(paramiko.SSHClient, 'connect', lambda *a, **kw: connections.append(kw))
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {'ssh_host_key_policy': 'tofu', 'ssh': {}},
        lambda: {'n1': {'host': 'test-node'}}, str(path), logging.getLogger('test'))
    with pytest.raises(paramiko.SSHException, match='trusted SSH host keys'):
        manager.get_client('n1')
    assert connections == []


def test_second_first_trust_callback_rejects_changed_same_host_key(tmp_path, keys):
    path = tmp_path / 'known_hosts'
    policy = monitor_ssh.TofuHostKeyPolicy(str(path))
    first, second = paramiko.SSHClient(), paramiko.SSHClient()
    policy.missing_host_key(first, 'test-node', keys[0])
    original = path.read_bytes()
    with pytest.raises(paramiko.BadHostKeyException):
        policy.missing_host_key(second, 'test-node', keys[1])
    assert path.read_bytes() == original
    assert second.get_host_keys().lookup('test-node') is None


def test_same_host_same_key_is_idempotent(tmp_path, keys):
    path = tmp_path / 'known_hosts'
    policy = monitor_ssh.TofuHostKeyPolicy(str(path))
    policy.missing_host_key(paramiko.SSHClient(), 'test-node', keys[0])
    second = paramiko.SSHClient()
    policy.missing_host_key(second, 'test-node', keys[0])
    assert second.get_host_keys().check('test-node', keys[0])
    assert paramiko.HostKeys(str(path)).check('test-node', keys[0])


def test_atomic_replace_failure_preserves_disk_and_client_trust(tmp_path, keys, monkeypatch):
    path = tmp_path / 'known_hosts'
    policy = monitor_ssh.TofuHostKeyPolicy(str(path))
    policy.missing_host_key(paramiko.SSHClient(), 'old-node', keys[0])
    original = path.read_bytes()
    client = paramiko.SSHClient()
    def fail_replace(*args):
        raise OSError('simulated replacement failure')
    monkeypatch.setattr(monitor_ssh.os, 'replace', fail_replace)
    with pytest.raises(OSError, match='replacement failure'):
        policy.missing_host_key(client, 'new-node', keys[1])
    assert path.read_bytes() == original
    assert client.get_host_keys().lookup('new-node') is None
    assert [p.name for p in tmp_path.iterdir()] == ['known_hosts']


def test_concurrent_distinct_hosts_keep_both_keys(tmp_path, keys):
    path = tmp_path / 'known_hosts'
    policy = monitor_ssh.TofuHostKeyPolicy(str(path))
    def add(pair):
        host, key = pair
        policy.missing_host_key(paramiko.SSHClient(), host, key)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(add, [('node-a', keys[0]), ('node-b', keys[1])]))
    saved = paramiko.HostKeys(str(path))
    assert saved.check('node-a', keys[0])
    assert saved.check('node-b', keys[1])


@pytest.mark.parametrize('close_mode', ['node', 'all', 'restart'])
def test_connection_finishing_after_close_is_closed_without_registration(tmp_path, monkeypatch, close_mode):
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {}, lambda: {}, str(tmp_path / 'known_hosts'), logging.getLogger('test'))
    entered, release = threading.Event(), threading.Event()

    class Client:
        closed = False

        def close(self):
            self.closed = True

    client = Client()

    def create(server_id):
        entered.set()
        assert release.wait(2)
        return client

    monkeypatch.setattr(manager, '_create_client', create)
    failures = []

    def connect():
        try:
            manager.get_client('n1')
        except Exception as exc:
            failures.append(exc)

    worker = threading.Thread(target=connect)
    worker.start()
    try:
        assert entered.wait(2)
        if close_mode != 'node':
            manager.close_all()
            if close_mode == 'restart':
                manager.reopen()
        else:
            manager.close('n1')
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert client.closed is True
    assert 'n1' not in manager.clients
    assert len(failures) == 1 and isinstance(failures[0], paramiko.SSHException)
    if close_mode == 'all':
        manager.reopen()
    fresh = paramiko.SSHClient()
    monkeypatch.setattr(manager, '_create_client', lambda sid: fresh)
    assert manager.get_client('n1') is fresh
    manager.close_all()


def test_close_all_blocks_new_connections_until_reopened(tmp_path, monkeypatch):
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {}, lambda: {}, str(tmp_path / 'known_hosts'), logging.getLogger('test'))
    created = []

    def create(server_id):
        client = paramiko.SSHClient()
        created.append(client)
        return client

    monkeypatch.setattr(manager, '_create_client', create)
    manager.close_all()
    with pytest.raises(paramiko.SSHException):
        manager.get_client('n1')
    assert created == []
    manager.reopen()
    assert manager.get_client('n1') is created[0]
    manager.close_all()


def test_strict_policy_rejects_truncated_local_trust_before_connect(tmp_path, monkeypatch):
    path = tmp_path / 'known_hosts'
    path.write_text('truncated-unparseable-trust-record\n', encoding='utf-8')
    connections = []
    monkeypatch.setattr(paramiko.SSHClient, 'connect', lambda *a, **kw: connections.append(kw))
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {'ssh_host_key_policy': 'strict', 'ssh': {}},
        lambda: {'n1': {'host': 'test-node'}}, str(path), logging.getLogger('test'))
    with pytest.raises(paramiko.SSHException, match='trusted SSH host keys'):
        manager.get_client('n1')
    assert connections == []


def test_strict_policy_keeps_system_and_local_trust_sources(tmp_path, monkeypatch, keys):
    path = tmp_path / 'known_hosts'
    local = paramiko.HostKeys()
    local.add('local-node', keys[0].get_name(), keys[0])
    local.save(str(path))

    def system_keys(client):
        client._system_host_keys.add('system-node', keys[1].get_name(), keys[1])

    def connect(client, **kwargs):
        assert client._system_host_keys.check('system-node', keys[1])
        assert client.get_host_keys().check('local-node', keys[0])
        assert isinstance(client._policy, paramiko.RejectPolicy)

    monkeypatch.setattr(paramiko.SSHClient, 'load_system_host_keys', system_keys)
    monkeypatch.setattr(paramiko.SSHClient, 'connect', connect)
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {'ssh_host_key_policy': 'strict', 'ssh': {}},
        lambda: {'n1': {'host': 'test-node'}}, str(path), logging.getLogger('test'))
    client = manager.get_client('n1')
    assert client.get_host_keys().check('local-node', keys[0])
    manager.close_all()


@pytest.mark.parametrize('failure_stage', ['trust', 'connect', 'keepalive'])
@pytest.mark.parametrize('close_fails', [False, True])
def test_initialization_failure_closes_unregistered_client(tmp_path, monkeypatch, failure_stage, close_fails):
    path = tmp_path / 'known_hosts'
    if failure_stage == 'trust':
        path.write_text('truncated-unparseable-trust-record\n', encoding='utf-8')
    client = paramiko.SSHClient()
    closed = []
    failure = RuntimeError('simulated ' + failure_stage + ' failure')

    def fail(*args, **kwargs):
        raise failure

    class Transport:
        set_keepalive = fail

    def close():
        closed.append(True)
        if close_fails:
            raise RuntimeError('simulated close failure')

    monkeypatch.setattr(client, 'close', close)
    monkeypatch.setattr(client, 'load_system_host_keys', lambda: None)
    monkeypatch.setattr(client, 'connect', fail if failure_stage == 'connect' else lambda **kw: None)
    monkeypatch.setattr(client, 'get_transport', lambda: Transport())
    monkeypatch.setattr(paramiko, 'SSHClient', lambda: client)
    manager = monitor_ssh.SSHConnectionManager(
        lambda: {'ssh_host_key_policy': 'strict', 'ssh': {}},
        lambda: {'n1': {'host': 'test-node'}}, str(path), logging.getLogger('test'))
    expected = paramiko.SSHException if failure_stage == 'trust' else RuntimeError
    with pytest.raises(expected) as caught:
        manager.get_client('n1')
    if failure_stage != 'trust':
        assert caught.value is failure
    else:
        assert 'trusted SSH host keys' in str(caught.value)
    assert closed == [True]
    assert manager.clients == {}
