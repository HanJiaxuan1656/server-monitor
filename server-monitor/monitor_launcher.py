"""Windows launcher: validate configuration and restart only this project."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import webbrowser


APP_DIR = Path(__file__).resolve().parent
RESTART_EXIT_CODE = 75
# App finally and atexit cleanup can each wait for workers and futures.
SHUTDOWN_GRACE_SECONDS = 40


class LaunchError(RuntimeError):
    def __init__(self, message, exit_code=1):
        super().__init__(message)
        self.exit_code = exit_code


class LaunchInProgress(RuntimeError):
    pass


@contextmanager
def startup_lock(app_dir, port):
    """Serialize only startup, so simultaneous double-clicks coalesce."""
    key = os.path.normcase(str(app_dir.resolve())) + ':' + str(port)
    digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:24]
    path = Path(tempfile.gettempdir()) / ('server-monitor-start-' + digest + '.lock')
    with path.open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'\0')
            stream.flush()
        stream.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LaunchInProgress('已有启动或重启操作正在进行，请稍候。') from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def read_summary():
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', str(APP_DIR / 'monitor_config.py'),
         '--summary', '--batch'], cwd=APP_DIR,
        capture_output=True, encoding='utf-8', errors='replace')
    if result.returncode == 2:
        example = APP_DIR / 'config.example.json'
        target = APP_DIR / 'config.json'
        if example.exists() and not target.exists():
            shutil.copyfile(example, target)
            raise LaunchError('已从模板创建 config.json，请编辑服务器信息后重新启动。', 2)
    if result.returncode != 0:
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        raise LaunchError('配置校验失败，未启动服务。')
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    try:
        port = int(values['LISTEN_PORT'])
        auth = int(values['AUTH_ENABLED'])
        if not 1 <= port <= 65535 or auth not in (0, 1):
            raise ValueError
    except (KeyError, ValueError):
        raise LaunchError('未能读取监听端口或鉴权状态，未启动服务。') from None
    return port, bool(auth)


def ensure_dependencies():
    result = subprocess.run([sys.executable, '-c', 'import flask, paramiko, waitress'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode == 0:
        return
    print('[信息] 正在安装运行依赖……')
    lock = APP_DIR / 'requirements.lock.txt'
    command = [sys.executable, '-m', 'pip', 'install']
    if lock.exists() and '--hash=sha256:' in lock.read_text(encoding='utf-8'):
        command.extend(['--require-hashes', '-r', str(lock)])
    else:
        command.extend(['-r', str(APP_DIR / 'requirements.txt')])
    if subprocess.call(command, cwd=APP_DIR) != 0:
        raise LaunchError('依赖安装失败，请检查网络与 Python 环境；原有服务未停止。')


def read_receipt(path, token):
    try:
        receipt = json.loads(path.read_text(encoding='utf-8'))
        if (receipt.get('token') == token and
                isinstance(receipt.get('pid'), int) and receipt['pid'] > 0 and
                isinstance(receipt.get('creation_time'), int)):
            return receipt
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return None


def stop_child(child, receipt):
    from monitor_process import stop_project_process
    if receipt is not None:
        stop_project_process(APP_DIR, receipt['pid'], receipt['creation_time'],
                             grace_seconds=SHUTDOWN_GRACE_SECONDS)
    if child.poll() is not None:
        return
    try:
        child.send_signal(signal.CTRL_BREAK_EVENT)
        child.wait(timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        child.terminate()
        child.wait(timeout=4)


def wait_ready(child, port, receipt_path, token):
    from monitor_process import listening_pids
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise LaunchError('服务在完成启动前退出，请查看上方错误信息。')
        receipt = read_receipt(receipt_path, token)
        owners = listening_pids(port)
        if receipt and owners == {receipt['pid']}:
            return receipt
        if receipt and owners - {receipt['pid']}:
            raise LaunchError('启动期间端口被其他进程占用，未结束其他进程。')
        time.sleep(0.1)
    raise LaunchError('等待服务启动超时，请查看上方日志。')


def run_app():
    """Run app.py with cooperative stop support, including finally/atexit."""
    from monitor_process import current_process_stamp, install_shutdown_event
    cleanup = install_shutdown_event()
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    sys.argv = [str(APP_DIR / 'app.py')]
    os.chdir(APP_DIR)
    try:
        receipt_path = os.environ.pop('SERVER_MONITOR_LAUNCH_RECEIPT', None)
        token = os.environ.pop('SERVER_MONITOR_LAUNCH_TOKEN', None)
        if receipt_path and token:
            receipt = {'pid': os.getpid(), 'creation_time': current_process_stamp(), 'token': token}
            Path(receipt_path).write_text(json.dumps(receipt), encoding='utf-8')
        runpy.run_path(str(APP_DIR / 'app.py'), run_name='__main__')
    except KeyboardInterrupt:
        return 0
    finally:
        cleanup()
    return 0


def launch(no_browser):
    from monitor_process import PortInUseError, listening_pids, restart_existing
    if not (APP_DIR / 'app.py').is_file():
        raise LaunchError('未找到 app.py，未启动服务。')
    port, auth = read_summary()
    print('=' * 50)
    print('  服务器监控中心 (端口: %s)' % port)
    print('=' * 50)
    print('[信息] 使用 Python: ' + sys.executable)
    child = None
    receipt = None
    directory = tempfile.TemporaryDirectory(prefix='server-monitor-launch-')
    receipt_path = Path(directory.name) / 'started.json'
    token = secrets.token_hex(24)
    try:
        with startup_lock(APP_DIR, port):
            ensure_dependencies()
            if listening_pids(port):
                print('[信息] 端口已有监听，正在核对本项目实例并准备重启……')
            stopped = restart_existing(APP_DIR, port, grace_seconds=SHUTDOWN_GRACE_SECONDS)
            if stopped:
                print('[信息] 旧实例已停止，正在重启监控服务……')
            else:
                print('[信息] 正在启动监控服务……')
            env = dict(os.environ, SERVER_MONITOR_LAUNCH_RECEIPT=str(receipt_path),
                       SERVER_MONITOR_LAUNCH_TOKEN=token)
            child = subprocess.Popen(
                [sys.executable, '-u', str(APP_DIR / 'monitor_launcher.py'), '--run-app'],
                cwd=APP_DIR, env=env, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            receipt = wait_ready(child, port, receipt_path, token)
        print('[信息] 服务已就绪。访问地址: http://localhost:%s' % port)
        print('[提示] ' + ('当前配置已启用登录鉴权。' if auth else '当前为本机免登录模式。'))
        print('[提示] 再次双击启动脚本可重启本项目；按 Ctrl+C 可停止服务。')
        if not no_browser:
            try:
                webbrowser.open_new_tab('http://localhost:%s' % port)
            except webbrowser.Error:
                print('[提示] 未能自动打开浏览器，请手动访问上方地址。')
        while child.poll() is None:
            # Python 3.10 can retry an expired timed wait with a negative
            # Windows timeout after Ctrl+C, delaying finally indefinitely.
            # Polling plus sleep keeps the main thread interruptible.
            time.sleep(0.25)
        code = child.returncode
        return 0 if code == RESTART_EXIT_CODE else code
    except PortInUseError as exc:
        raise LaunchError('端口 %s 已被占用或无法确认进程归属，未结束其他程序。详情: %s'
                          % (port, exc)) from exc
    finally:
        try:
            if child is not None and child.poll() is None:
                receipt = receipt or read_receipt(receipt_path, token)
                stop_child(child, receipt)
        finally:
            directory.cleanup()


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
    parser = argparse.ArgumentParser(description='启动或重启本目录的服务器监控服务')
    parser.add_argument('--no-browser', action='store_true', help='不自动打开浏览器')
    parser.add_argument('--run-app', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.run_app:
        return run_app()
    if os.environ.get('SERVER_MONITOR_USE_VENV', '').lower() == '1':
        executable = APP_DIR / '.venv' / 'Scripts' / 'python.exe'
        if not executable.exists():
            print('[信息] 正在创建项目虚拟环境……')
            if subprocess.call([sys.executable, '-m', 'venv', str(APP_DIR / '.venv')]) == 0:
                env = dict(os.environ)
                prefix = str(executable.parent)
                env['PATH'] = prefix + os.pathsep + env.get('PATH', '')
                return subprocess.call(
                    [str(executable), '-X', 'utf8', str(Path(__file__)), *(argv or sys.argv[1:])],
                    env=env, cwd=APP_DIR)
            print('[警告] 创建虚拟环境失败，继续使用当前解释器。')
    try:
        return launch(args.no_browser)
    except LaunchInProgress as exc:
        print('[提示] ' + str(exc))
        return 0
    except LaunchError as exc:
        print('[错误] ' + str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        print('[错误] 启动失败: ' + str(exc))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
