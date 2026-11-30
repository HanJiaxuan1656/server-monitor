"""Restart only verified project processes; all listeners here are test children."""
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import textwrap
import time

import pytest


BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows process inspection')

LISTENER = '''\
import os, socket, time
from pathlib import Path
with socket.socket() as listener:
    listener.bind(('127.0.0.1', int(os.environ['LAUNCHER_TEST_PORT'])))
    listener.listen(1)
    Path(os.environ['LAUNCHER_TEST_READY']).write_text('ready')
    while True:
        time.sleep(0.05)
'''


@pytest.fixture
def process_api():
    import monitor_process
    return monitor_process


@pytest.fixture
def project(tmp_path):
    directory = tmp_path / '项目 A'
    directory.mkdir()
    (directory / 'app.py').write_text(LISTENER, encoding='utf-8')
    return directory


@pytest.fixture
def start_listener(tmp_path):
    children = []

    def start(directory, script='app.py', args=(), creationflags=None):
        ready = tmp_path / ('ready-' + str(len(children)))
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0))
            port = reserve.getsockname()[1]
        env = os.environ.copy()
        env.update(LAUNCHER_TEST_PORT=str(port), LAUNCHER_TEST_READY=str(ready))
        process = subprocess.Popen(
            [getattr(sys, '_base_executable', sys.executable),
             '-u', '-X', 'utf8', script, *args], cwd=directory,
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP if creationflags is None else creationflags))
        children.append(process)
        deadline = time.monotonic() + 10
        while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        if not ready.exists():
            if process.poll() is None:
                process.terminate()
            output = process.communicate(timeout=5)[0]
            pytest.fail('Safe listener did not start: ' + output.decode('utf-8', 'replace'))
        return process, port

    yield start
    for child in children:
        if child.poll() is None:
            child.terminate()
        child.communicate(timeout=5)


def test_listening_pids_reads_actual_ipv4_owner(process_api, project, start_listener):
    child, port = start_listener(project)
    assert child.pid in process_api.listening_pids(port)


def test_listening_pids_reads_actual_ipv6_owner(process_api):
    with socket.socket(socket.AF_INET6) as listener:
        try:
            listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            listener.bind(('::1', 0))
            listener.listen(1)
        except OSError:
            pytest.skip('IPv6 loopback is unavailable')
        assert os.getpid() in process_api.listening_pids(listener.getsockname()[1])


def test_restart_stops_relative_legacy_app_in_its_real_directory(
        process_api, project, start_listener):
    child, port = start_listener(project)
    assert process_api.restart_existing(project, port, grace_seconds=0.1) == [child.pid]
    assert child.wait(timeout=5) == 75
    assert process_api.listening_pids(port) == set()


def test_restart_accepts_only_exact_wrapper_child_mode(
        process_api, project, start_listener):
    helper = project / 'monitor_launcher.py'
    helper.write_text(LISTENER, encoding='utf-8')
    child, port = start_listener(project, str(helper), ('--run-app',))
    assert process_api.restart_existing(project, port, grace_seconds=0.2) == [child.pid]
    assert child.wait(timeout=5) in (0, 75)
    assert process_api.listening_pids(port) == set()


@pytest.mark.parametrize('args', [(), ('--run-app', '--extra')])
def test_wrapper_without_exact_child_arguments_is_preserved(
        process_api, project, start_listener, args):
    helper = project / 'monitor_launcher.py'
    helper.write_text(LISTENER, encoding='utf-8')
    child, port = start_listener(project, str(helper), args)
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert child.poll() is None
    assert child.pid in process_api.listening_pids(port)


def test_same_app_name_from_another_directory_is_preserved(
        process_api, project, start_listener, tmp_path):
    other = tmp_path / 'another-project'
    other.mkdir()
    (other / 'app.py').write_text(LISTENER, encoding='utf-8')
    child, port = start_listener(other)
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert child.poll() is None
    with socket.create_connection(('127.0.0.1', port), timeout=1):
        pass


def test_unrelated_script_in_same_directory_is_preserved(
        process_api, project, start_listener):
    (project / 'other.py').write_text(LISTENER, encoding='utf-8')
    child, port = start_listener(project, 'other.py')
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert child.poll() is None


def test_unreadable_identity_fails_closed(
        process_api, project, start_listener, monkeypatch):
    child, port = start_listener(project)

    def denied(*args):
        raise PermissionError('access denied')

    monkeypatch.setattr(process_api, '_read_identity', denied)
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert child.poll() is None
    assert child.pid in process_api.listening_pids(port)


def test_all_owners_are_verified_before_any_is_stopped(
        process_api, project, start_listener, tmp_path, monkeypatch):
    own, port = start_listener(project)
    other = tmp_path / 'different-project'
    other.mkdir()
    (other / 'app.py').write_text(LISTENER, encoding='utf-8')
    foreign, _ = start_listener(other)
    monkeypatch.setattr(process_api, 'listening_pids', lambda value: {own.pid, foreign.pid})
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert own.poll() is None
    assert foreign.poll() is None


def test_reused_port_is_reported_without_stopping_new_owner(
        process_api, project, start_listener, monkeypatch):
    own, port = start_listener(project)
    (project / 'other.py').write_text(LISTENER, encoding='utf-8')
    foreign, _ = start_listener(project, 'other.py')
    query_results = iter([{own.pid}, {foreign.pid}])
    monkeypatch.setattr(process_api, 'listening_pids', lambda value: next(query_results))
    with pytest.raises(process_api.PortInUseError):
        process_api.restart_existing(project, port, grace_seconds=0.1)
    assert own.wait(timeout=5) == 75
    assert foreign.poll() is None


def test_idle_port_does_not_stop_anything(process_api, project):
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    assert process_api.restart_existing(project, port, grace_seconds=0.1) == []


def test_wrapper_shutdown_event_runs_finally_without_a_console(
        process_api, project, start_listener):
    # No console exists in this child: only the named event can request a
    # graceful exit, and a force-kill would skip the finally marker.
    shutil.copy2(Path(process_api.__file__), project / 'monitor_process.py')
    helper = project / 'monitor_launcher.py'
    shutil.copy2(BASE_DIR / 'monitor_launcher.py', helper)
    (project / 'app.py').write_text(
        'import atexit, os\n'
        'from pathlib import Path\n'
        'atexit.register(lambda: '
        "Path(os.environ['LAUNCHER_TEST_READY'] + '-atexit').write_text('atexit'))\n"
        'try:\n'
        + textwrap.indent(LISTENER, '    ') +
        'finally:\n'
        "    Path(os.environ['LAUNCHER_TEST_READY'] + '-stopped').write_text('finally')\n",
        encoding='utf-8')
    child, port = start_listener(project, str(helper), ('--run-app',),
                                 creationflags=subprocess.CREATE_NO_WINDOW)
    assert process_api.restart_existing(project, port, grace_seconds=3) == [child.pid]
    assert child.wait(timeout=5) == 0
    assert list(project.parent.glob('ready-*-stopped'))
    assert list(project.parent.glob('ready-*-atexit'))


def test_shutdown_event_cleanup_never_interrupts_normal_exit(process_api, tmp_path):
    target = tmp_path / 'cleanup_check.py'
    target.write_text(
        'from monitor_process import install_shutdown_event\n'
        'import time\n'
        'cleanup = install_shutdown_event()\n'
        'cleanup()\n'
        'cleanup()\n'
        'time.sleep(0.15)\n'
        "print('normal-exit')\n", encoding='utf-8')
    env = os.environ.copy()
    env['PYTHONPATH'] = str(Path(process_api.__file__).parent)
    result = subprocess.run(
        [getattr(sys, '_base_executable', sys.executable), str(target)], env=env,
        capture_output=True, timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == b'normal-exit'


def test_process_stamp_is_stable_for_the_current_process(process_api):
    stamp = process_api.current_process_stamp()
    assert isinstance(stamp, int) and stamp > 0
    assert process_api.current_process_stamp() == stamp


def test_stop_project_process_checks_creation_stamp_before_stopping(
        process_api, project, start_listener):
    child, port = start_listener(project)
    owner = process_api._Process(child.pid)
    try:
        stamp = process_api._creation_time(owner.handle)
    finally:
        owner.close()
    assert process_api.stop_project_process(project, child.pid, stamp + 1, 0.1) is False
    assert child.poll() is None
    assert process_api.stop_project_process(project, child.pid, stamp, 0.1) is True
    assert child.wait(timeout=5) == 75
    assert not process_api.listening_pids(port)
    assert process_api.stop_project_process(project, child.pid, stamp, 0.1) is False
