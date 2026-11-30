"""The test bootstrap must not consume developer configuration or contact SSH."""
import json
import os
from pathlib import Path
import subprocess
import sys

import paramiko
import pytest


def test_bootstrap_uses_private_empty_configuration():
    config_path = Path(os.environ['SERVER_MONITOR_CONFIG'])
    root = config_path.parent
    assert root.name.startswith('server-monitor-tests-')
    assert json.loads(config_path.read_text(encoding='utf-8'))['servers'] == {}
    assert Path(os.environ['SERVER_MONITOR_ENV_FILE']).parent == root
    assert Path(os.environ['SERVER_MONITOR_ENV_FILE']).read_text(encoding='utf-8') == ''
    assert Path(os.environ['SERVER_MONITOR_AUTH_FILE']).parent == root
    assert not json.loads(config_path.read_text(encoding='utf-8')).get('ssh', {}).get('password')


def test_real_paramiko_connections_are_blocked_before_network_io():
    with pytest.raises(AssertionError, match='Real SSH connections are forbidden'):
        paramiko.SSHClient().connect('must-never-be-resolved.invalid')


def test_ssh_boundary_is_installed_before_test_collection():
    # Replace the real network method before loading conftest, including on the
    # failing regression path. Loading the bootstrap must replace this sentinel.
    bootstrap = Path(__file__).with_name('conftest.py')
    source = '''
import paramiko
import runpy
import sys
def network_sentinel(*args, **kwargs):
    raise RuntimeError('network boundary reached during collection')
paramiko.SSHClient.connect = network_sentinel
runpy.run_path(sys.argv[1])
try:
    paramiko.SSHClient().connect('must-never-be-resolved.invalid')
except AssertionError as exc:
    assert 'Real SSH connections are forbidden' in str(exc)
else:
    raise AssertionError('SSH bootstrap guard was not installed')
'''
    result = subprocess.run([sys.executable, '-c', source, str(bootstrap)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
