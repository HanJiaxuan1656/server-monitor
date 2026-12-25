"""Shared, side-effect-free configuration and launcher regression tests."""
import json
import os
from pathlib import Path
import subprocess
import sys
import socket
import shutil
import pytest

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))


@pytest.mark.parametrize('process_override', [False, True])
def test_app_cli_auth_path_respects_dotenv_and_process_precedence(tmp_path, process_override):
    source_dir = tmp_path / 'isolated-app'
    source_dir.mkdir()
    for source in [BASE_DIR / 'app.py', *BASE_DIR.glob('monitor_*.py')]:
        shutil.copy2(source, source_dir / source.name)
    config_path = source_dir / 'config.json'
    config_path.write_text(json.dumps({'servers': {}, 'auth': {'enabled': True}}), encoding='utf-8')
    dotenv_auth = tmp_path / 'dotenv-auth.json'
    process_auth = tmp_path / 'process-auth.json'
    (source_dir / '.env').write_text(
        'SERVER_MONITOR_AUTH_FILE=' + str(dotenv_auth) + '\n'
        'SERVER_MONITOR_SECRET_KEY=private-subprocess-test-secret\n', encoding='utf-8')
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('SERVER_MONITOR_')}
    env['PYTHONIOENCODING'] = 'utf-8'
    if process_override:
        env['SERVER_MONITOR_AUTH_FILE'] = str(process_auth)
    script = '''
import app
import json
app.handle_cli(['app.py', '--set-password', 'isolated-new-pass-123'])
with open(app.AUTH_LOCAL_PATH, encoding='utf-8') as stream:
    credentials = json.load(stream)
assert app.verify_password('isolated-new-pass-123', credentials['password_hash'])
print(json.dumps({'auth_path': app.AUTH_LOCAL_PATH}))
'''
    result = subprocess.run([sys.executable, '-c', script], cwd=source_dir, env=env,
                            capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    target = process_auth if process_override else dotenv_auth
    assert json.loads(result.stdout.splitlines()[-1])['auth_path'] == str(target)
    assert target.exists()
    assert not (source_dir / 'auth.local.json').exists()
    if process_override:
        assert not dotenv_auth.exists()


def _summary(tmp_path, config, extra_env=None, *args):
    target = tmp_path / 'custom.json'
    target.write_text(json.dumps(config), encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if not k.startswith('SERVER_MONITOR_')}
    env.update({
        'SERVER_MONITOR_CONFIG': str(target),
        'SERVER_MONITOR_ENV_FILE': str(tmp_path / 'missing.env'),
        'SERVER_MONITOR_AUTH_FILE': str(tmp_path / 'must-not-exist.json'),
    })
    env.update(extra_env or {})
    result = subprocess.run([sys.executable, '-S', str(BASE_DIR / 'monitor_config.py'),
                             '--summary', *args], env=env, capture_output=True, text=True)
    assert not (tmp_path / 'must-not-exist.json').exists()
    return result


def test_summary_uses_effective_config_and_outputs_only_public_fields(tmp_path):
    result = _summary(tmp_path, {
        'listen_port': 5000, 'auth': {'enabled': False},
        'ssh': {'password': 'private-ssh-value'},
    }, {'SERVER_MONITOR_PORT': '5101'})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'listen_host': '127.0.0.1', 'listen_port': 5101, 'auth_enabled': False,
    }
    assert 'private-ssh-value' not in result.stdout + result.stderr


def test_summary_reads_dotenv_without_overriding_process_environment(tmp_path):
    env_file = tmp_path / '.env'
    env_file.write_text('SERVER_MONITOR_PORT=5201\nSERVER_MONITOR_HOST=localhost\n', encoding='utf-8')
    result = _summary(tmp_path, {'auth': {'enabled': False}}, {
        'SERVER_MONITOR_ENV_FILE': str(env_file), 'SERVER_MONITOR_PORT': '5202',
    })
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['listen_port'] == 5202
    assert json.loads(result.stdout)['listen_host'] == 'localhost'


def test_invalid_environment_port_keeps_configured_fallback(tmp_path):
    result = _summary(tmp_path, {'listen_port': 5300, 'auth': {'enabled': False}},
                      {'SERVER_MONITOR_PORT': 'invalid'})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['listen_port'] == 5300


@pytest.mark.parametrize('key,value', [
    ('cpu_warn_percent', 101), ('memory_warn_percent', 0),
    ('gpu_util_warn_percent', -1), ('gpu_memory_warn_percent', float('nan')),
    ('network_warn_mib_s', 0), ('network_warn_mib_s', float('inf')),
    ('cpu_recovery_minutes', 0), ('memory_recovery_minutes', 1441),
    ('gpu_util_recovery_minutes', 'bad'), ('gpu_memory_recovery_minutes', 1.5),
    ('network_recovery_minutes', -1),
    ('offline_recovery_minutes', 1.5), ('gpu_temp_recovery_minutes', True),
    ('disk_recovery_minutes', 'invalid'),
    ('alert_trigger_minutes', 0), ('alert_trigger_minutes', 1441),
    ('alert_trigger_minutes', 1.5), ('alert_trigger_minutes', True),
    ('alert_trigger_minutes', float('nan')), ('alert_trigger_minutes', float('inf')),
    ('alert_trigger_minutes', 'bad'),
])
def test_summary_rejects_invalid_resource_alert_settings(tmp_path, key, value):
    result = _summary(tmp_path, {'auth': {'enabled': False}, key: value})
    assert result.returncode != 0
    assert not result.stdout.strip()


def test_new_resource_defaults_are_applied_without_editing_local_config(tmp_path):
    import monitor_config
    from monitor_security import validate_config
    cfg = dict(monitor_config.DEFAULT_CONFIG)
    cfg['auth'] = {'enabled': False}
    valid = validate_config(cfg, False)
    assert valid['cpu_warn_percent'] == 90
    assert valid['memory_warn_percent'] == 90
    assert valid['gpu_util_warn_percent'] == 95
    assert valid['gpu_memory_warn_percent'] == 90
    assert valid['network_warn_mib_s'] == 100
    assert valid['network_recovery_minutes'] == 10
    assert valid['alert_trigger_minutes'] == 5


def test_gpu_efficiency_partial_config_inherits_defaults_and_matches_example(tmp_path):
    import monitor_config
    from monitor_security import validate_config
    example = json.loads((BASE_DIR / 'config.example.json').read_text(encoding='utf-8'))
    defaults = validate_config({}, True)['gpu_efficiency']
    assert defaults == example['gpu_efficiency'] == monitor_config.DEFAULT_CONFIG['gpu_efficiency']
    path = tmp_path / 'custom.json'
    custom = {'low_compute_memory_mode': 'percent', 'low_compute_memory_percent': 12.5}
    path.write_text(json.dumps({'gpu_efficiency': custom}), encoding='utf-8')
    cfg = monitor_config.load_config(path, dotenv_path=tmp_path / 'absent.env')
    assert cfg['gpu_efficiency'] == {**defaults, **custom}
    assert validate_config(cfg, True)['gpu_efficiency'] == cfg['gpu_efficiency']
    assert monitor_config.DEFAULT_CONFIG['gpu_efficiency']['low_compute_memory_mode'] == 'absolute'


@pytest.mark.parametrize('rules', [
    None, [], {'wrong_key': 9}, {'low_compute_memory_mode': 'ratio'},
    {'high_memory_percent': 100}, {'high_memory_percent': True},
    {'low_compute_memory_percent': -1}, {'low_compute_memory_percent': float('nan')},
    {'low_compute_util_below': 0}, {'high_memory_util_below': float('inf')},
    {'high_memory_util_below': '6'}, {'low_compute_memory_mib': -1},
    {'low_compute_memory_mib': 1048577}, {'low_load_minutes': 1.5}, {'low_load_minutes': 0},
    {'long_run_hours': 361}, {'max_gap_seconds': False}, {'max_gap_seconds': 3601},
])
def test_gpu_efficiency_rejects_invalid_overrides(rules):
    from monitor_security import validate_config
    with pytest.raises(ValueError, match='gpu_efficiency'):
        validate_config({'gpu_efficiency': rules}, True)


def test_launcher_rejects_invalid_gpu_efficiency(tmp_path):
    for rules in (None, {'long_run_hours': 0}):
        assert _summary(tmp_path, {'gpu_efficiency': rules}).returncode != 0


def test_summary_rejects_unsafe_listener_and_invalid_explicit_config(tmp_path):
    result = _summary(tmp_path, {'listen_host': '0.0.0.0', 'auth': {'enabled': False}})
    assert result.returncode != 0
    assert not result.stdout.strip()
    target = tmp_path / 'bad.json'
    target.write_text('{invalid', encoding='utf-8')
    result = _summary(tmp_path, {}, {'SERVER_MONITOR_CONFIG': str(target)})
    assert result.returncode != 0
    assert not result.stdout.strip()


def test_summary_batch_values_are_numeric(tmp_path):
    result = _summary(tmp_path, {'auth': {'enabled': False}}, None, '--batch')
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ['LISTEN_PORT=5000', 'AUTH_ENABLED=0']


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_launcher_help_does_not_require_valid_config(tmp_path):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('SERVER_MONITOR_')}
    env.update({'SERVER_MONITOR_CONFIG': str(tmp_path / 'missing.json'),
                'SERVER_MONITOR_ENV_FILE': str(tmp_path / 'missing.env'),
                'SERVER_MONITOR_PYTHON': sys.executable})
    result = subprocess.run(
        [env.get('COMSPEC', 'cmd.exe'), '/d', '/c',
         str(BASE_DIR.parent / '启动服务器监控.bat'), '--help'],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding='utf-8', errors='replace', timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert '--no-browser' in result.stdout


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_launcher_rejects_unknown_arguments_instead_of_reporting_success(tmp_path):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('SERVER_MONITOR_')}
    env.update({'SERVER_MONITOR_CONFIG': str(tmp_path / 'missing.json'),
                'SERVER_MONITOR_ENV_FILE': str(tmp_path / 'missing.env'),
                'SERVER_MONITOR_PYTHON': sys.executable})
    result = subprocess.run(
        [env.get('COMSPEC', 'cmd.exe'), '/d', '/c',
         str(BASE_DIR.parent / '启动服务器监控.bat'), '--unknown-launcher-argument'],
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
        encoding='utf-8', errors='replace', timeout=15)
    assert result.returncode != 0, result.stdout + result.stderr
    assert '--unknown-launcher-argument' in result.stderr


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_launcher_exits_on_effective_port_conflict(tmp_path):
    target = tmp_path / 'config.json'
    target.write_text(json.dumps({'listen_port': 5000, 'auth': {'enabled': False}}), encoding='utf-8')
    env = {k: v for k, v in os.environ.items() if not k.startswith('SERVER_MONITOR_')}
    env.update({
        'SERVER_MONITOR_CONFIG': str(target),
        'SERVER_MONITOR_ENV_FILE': str(tmp_path / 'missing.env'),
        'SERVER_MONITOR_PYTHON': sys.executable,
        'SERVER_MONITOR_USE_VENV': '0',
    })
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        env['SERVER_MONITOR_PORT'] = str(port)
        result = subprocess.run([env.get('COMSPEC', 'cmd.exe'), '/d', '/c',
                                 str(BASE_DIR.parent / '启动服务器监控.bat'), '--no-browser'],
                                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                encoding='utf-8', errors='replace', timeout=15)
        assert result.returncode == 1, result.stdout + result.stderr
        assert str(port) in result.stdout
        assert '已被占用' in result.stdout
        with socket.create_connection(('127.0.0.1', port), timeout=1):
            pass
