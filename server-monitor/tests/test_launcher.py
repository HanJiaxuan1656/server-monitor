"""Exercise Windows launcher failure paths without starting a real service."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time

import pytest


BASE_DIR = Path(__file__).resolve().parents[1]
LAUNCHER = BASE_DIR.parent / '启动服务器监控.bat'


@pytest.fixture
def launcher_sandbox(tmp_path):
    launcher = tmp_path / LAUNCHER.name
    shutil.copy2(LAUNCHER, launcher)
    app_dir = tmp_path / 'server-monitor'
    app_dir.mkdir()
    for filename in ('monitor_config.py', 'monitor_security.py',
                     'monitor_launcher.py', 'monitor_process.py'):
        shutil.copy2(BASE_DIR / filename, app_dir / filename)
    config = app_dir / 'config.json'
    config.write_text(json.dumps({'auth': {'enabled': False}}), encoding='utf-8')
    env_file = app_dir / '.env'
    env_file.write_text('', encoding='utf-8')
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('SERVER_MONITOR_')}
    env.update({
        'SERVER_MONITOR_CONFIG': str(config),
        'SERVER_MONITOR_ENV_FILE': str(env_file),
        'SERVER_MONITOR_PYTHON': sys.executable,
        'SERVER_MONITOR_USE_VENV': '0',
        'PYTHONIOENCODING': 'utf-8',
    })
    return launcher, app_dir, env


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
@pytest.mark.parametrize('failure,expected_message', [
    ('invalid_config', '配置校验失败'),
    ('missing_port', '未能读取监听端口'),
    ('occupied_port', '已被占用'),
    ('unreadable_port', '无法确认'),
])
def test_launcher_keeps_failure_visible_until_acknowledged(
        tmp_path, launcher_sandbox, failure, expected_message):
    # Copy the actual launcher and side-effect-free config loader, never app.py.
    launcher, app_dir, env = launcher_sandbox
    started = app_dir / 'app-started.txt'
    (app_dir / 'app.py').write_text(
        "from pathlib import Path\n"
        "Path('app-started.txt').write_text('unexpected start')\n"
        "raise SystemExit(86)\n", encoding='utf-8')
    config = app_dir / 'config.json'
    if failure == 'invalid_config':
        config.write_text('{invalid', encoding='utf-8')
    elif failure == 'missing_port':
        (app_dir / 'monitor_config.py').write_text(
            "print('AUTH_ENABLED=0')\n", encoding='utf-8')
    elif failure == 'unreadable_port':
        (app_dir / 'monitor_process.py').write_text(
            'class PortInUseError(RuntimeError): pass\n'
            'def listening_pids(port):\n'
            "    raise PortInUseError('TCP table access denied')\n"
            'def restart_existing(*args, **kwargs): return []\n', encoding='utf-8')

    with socket.socket() as listener:
        if failure == 'occupied_port':
            listener.bind(('127.0.0.1', 0))
            listener.listen(1)
            env['SERVER_MONITOR_PORT'] = str(listener.getsockname()[1])
        process = subprocess.Popen(
            [env.get('COMSPEC', 'cmd.exe'), '/d', '/c', str(launcher), '--no-browser'],
            cwd=tmp_path, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, encoding='utf-8', errors='replace', bufsize=1)
        output = []
        message_seen = threading.Event()

        def read_output():
            for line in process.stdout:
                output.append(line)
                if expected_message in line:
                    message_seen.set()

        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        try:
            assert message_seen.wait(10), ''.join(output)
            # Keep stdin open: a real pause must await acknowledgement.
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=0.4)
            process.stdin.write('\n')
            process.stdin.flush()
            assert process.wait(timeout=5) == 1, ''.join(output)
            reader.join(timeout=2)
            assert not started.exists(), 'Failure must not start the application'
            assert 'is not recognized' not in ''.join(output), ''.join(output)
            assert 'Traceback' not in ''.join(output), ''.join(output)
            if failure == 'occupied_port':
                with socket.create_connection(listener.getsockname(), timeout=1):
                    pass
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            process.stdin.close()
            reader.join(timeout=2)
            process.stdout.close()


def _wait_for_start(marker, previous_pid, launcher, output):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if marker.exists():
            pids = [int(line) for line in marker.read_text().splitlines() if line]
            if pids and pids[-1] != previous_pid:
                return pids[-1]
        if launcher.poll() is not None:
            break
        time.sleep(0.05)
    pytest.fail('Launcher did not start the requested instance:\n' +
                output.read_text(encoding='utf-8', errors='replace'))


def _install_safe_app(app_dir):
    marker = app_dir / 'started.txt'
    # A listening test process, with no imports of the real app or SSH modules.
    (app_dir / 'app.py').write_text(
        "import os, socket, time\n"
        "from pathlib import Path\n"
        "Path('booting.txt').touch()\n"
        "time.sleep(float(os.environ.get('LAUNCHER_TEST_DELAY', '0')))\n"
        "listener = socket.socket()\n"
        "listener.bind(('127.0.0.1', int(os.environ['SERVER_MONITOR_PORT'])))\n"
        "listener.listen(1)\n"
        "with open('started.txt', 'a') as output: output.write(str(os.getpid()) + '\\n')\n"
        "try:\n"
        "    while True: time.sleep(0.1)\n"
        "finally:\n"
        "    listener.close()\n"
        "    Path('clean-exit-' + str(os.getpid())).touch()\n", encoding='utf-8')
    return marker


def _kill_test_tree(process):
    if process.poll() is None:
        subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'],
                       capture_output=True, timeout=10)
    process.wait(timeout=5)


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
@pytest.mark.parametrize('existing', ['legacy', 'managed'])
def test_double_click_restarts_only_this_project(launcher_sandbox, tmp_path, existing):
    launcher, app_dir, env = launcher_sandbox
    marker = _install_safe_app(app_dir)
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        env['SERVER_MONITOR_PORT'] = str(probe.getsockname()[1])
    command = [env.get('COMSPEC', 'cmd.exe'), '/d', '/c', str(launcher), '--no-browser']
    processes = []
    output = tmp_path / 'launcher-output.txt'
    with output.open('w', encoding='utf-8') as log:
        try:
            first_command = [sys.executable, '-u', 'app.py'] if existing == 'legacy' else command
            first = subprocess.Popen(first_command, cwd=app_dir, env=env,
                                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            processes.append(first)
            first_pid = _wait_for_start(marker, None, first, output)
            if existing == 'managed':
                deadline = time.monotonic() + 10
                while '服务已就绪' not in output.read_text(encoding='utf-8', errors='replace'):
                    assert first.poll() is None
                    assert time.monotonic() < deadline, output.read_text(encoding='utf-8', errors='replace')
                    time.sleep(0.05)
            second = subprocess.Popen(command, cwd=tmp_path, env=env,
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=log)
            processes.append(second)
            second_pid = _wait_for_start(marker, first_pid, second, output)
            assert second_pid != first_pid
            first.wait(timeout=8)
            assert second.poll() is None
            if existing == 'managed':
                assert first.returncode == 0
                assert (app_dir / ('clean-exit-' + str(first_pid))).exists()
            text = output.read_text(encoding='utf-8', errors='replace')
            assert 'is not recognized' not in text, text
            assert '重启' in text, text
        finally:
            for process in reversed(processes):
                _kill_test_tree(process)


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
def test_simultaneous_click_during_startup_joins_existing_launch(launcher_sandbox, tmp_path):
    launcher, app_dir, env = launcher_sandbox
    marker = _install_safe_app(app_dir)
    env['LAUNCHER_TEST_DELAY'] = '2'
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        env['SERVER_MONITOR_PORT'] = str(probe.getsockname()[1])
    command = [env.get('COMSPEC', 'cmd.exe'), '/d', '/c', str(launcher), '--no-browser']
    output = tmp_path / 'first-launch.txt'
    with output.open('w', encoding='utf-8') as log:
        first = subprocess.Popen(command, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=log)
        try:
            deadline = time.monotonic() + 10
            while not (app_dir / 'booting.txt').exists():
                assert first.poll() is None
                assert time.monotonic() < deadline
                time.sleep(0.05)
            second = subprocess.run(command, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, encoding='utf-8', errors='replace',
                                    timeout=10)
            assert second.returncode == 0, second.stdout + second.stderr
            assert '正在进行' in second.stdout, second.stdout
            _wait_for_start(marker, None, first, output)
            assert len(marker.read_text().splitlines()) == 1
        finally:
            _kill_test_tree(first)


@pytest.mark.skipif(os.name != 'nt', reason='Windows batch launcher')
@pytest.mark.parametrize('interrupt_mode', ['thread', 'expired_wait'])
def test_parent_interrupt_cleans_up_real_venv_worker(
        launcher_sandbox, tmp_path, interrupt_mode):
    _, app_dir, env = launcher_sandbox
    marker = _install_safe_app(app_dir)
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        port = probe.getsockname()[1]
    env['SERVER_MONITOR_PORT'] = str(port)
    runner = app_dir / 'interrupt_parent.py'
    if interrupt_mode == 'thread':
        interrupt = (
            'import _thread, threading, time\n'
            'from pathlib import Path\n'
            'def interrupt():\n'
            "    while not Path('started.txt').exists(): time.sleep(0.05)\n"
            '    _thread.interrupt_main()\n'
            'threading.Thread(target=interrupt, daemon=True).start()\n')
    else:
        # Model an interrupt delivered after Popen.wait's deadline. Python
        # 3.10 retries that wait with a negative Windows timeout; abort the
        # retry instead of letting the regression leave a child hung for days.
        # Inject the same interrupt into a sleep-based lifetime loop.
        interrupt = '''\
import subprocess, time
from types import SimpleNamespace
ready = False
interrupted = False
original_ready = launcher.wait_ready
original_wait = subprocess.Popen._wait
original_remaining = subprocess.Popen._remaining_time
def wait_ready(*args):
    global ready
    result = original_ready(*args)
    ready = True
    return result
def interrupt_once():
    global interrupted
    if ready and not interrupted:
        interrupted = True
        raise KeyboardInterrupt
def sleep(seconds):
    interrupt_once()
    time.sleep(seconds)
def wait(self, timeout):
    if timeout is not None and timeout < 0:
        raise RuntimeError('expired subprocess wait retried with negative timeout')
    interrupt_once()
    return original_wait(self, timeout)
def remaining(self, endtime):
    return -0.016 if interrupted else original_remaining(self, endtime)
launcher.wait_ready = wait_ready
launcher.time = SimpleNamespace(monotonic=time.monotonic, sleep=sleep)
subprocess.Popen._wait = wait
subprocess.Popen._remaining_time = remaining
'''
    runner.write_text(
        'import monitor_launcher as launcher\n'
        'from monitor_launcher import main\n' + interrupt +
        "raise SystemExit(main(['--no-browser']))\n", encoding='utf-8')
    output = tmp_path / 'parent-interrupt.txt'
    with output.open('w', encoding='utf-8') as log:
        parent = subprocess.Popen([sys.executable, '-X', 'utf8', str(runner)],
                                  cwd=app_dir, env=env, stdin=subprocess.DEVNULL,
                                  stdout=log, stderr=log,
                                  creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            parent.wait(timeout=12)
            assert parent.returncode == 0, output.read_text(encoding='utf-8', errors='replace')
            child_pid = int(marker.read_text().strip())
            assert (app_dir / ('clean-exit-' + str(child_pid))).exists()
            import monitor_process
            assert monitor_process.listening_pids(port) == set()
        finally:
            _kill_test_tree(parent)
