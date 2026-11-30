"""Inspect and restart only verified Windows instances of this project.

No configuration or application modules are imported. Windows internals are
read only to disambiguate legacy relative ``python app.py`` command lines.
If that identity cannot be read safely, the listener is left untouched.
"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import _thread
import math
import os
from pathlib import Path
import re
import socket
import threading


RESTART_EXIT_CODE = 75
_windows = None


class PortInUseError(RuntimeError):
    """A listener cannot safely be replaced."""


class _Tcp4Row(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in (
        'state', 'local_address', 'local_port', 'remote_address', 'remote_port', 'pid')]


class _Tcp6Row(ctypes.Structure):
    _fields_ = [
        ('local_address', ctypes.c_ubyte * 16), ('local_scope', wintypes.DWORD),
        ('local_port', wintypes.DWORD), ('remote_address', ctypes.c_ubyte * 16),
        ('remote_scope', wintypes.DWORD), ('remote_port', wintypes.DWORD),
        ('state', wintypes.DWORD), ('pid', wintypes.DWORD),
    ]


class _ProcessBasicInformation(ctypes.Structure):
    _fields_ = [
        ('reserved1', ctypes.c_void_p), ('peb', ctypes.c_void_p),
        ('reserved2', ctypes.c_void_p * 2), ('pid', ctypes.c_size_t),
        ('reserved3', ctypes.c_void_p),
    ]


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ('length', wintypes.USHORT), ('maximum_length', wintypes.USHORT),
        ('buffer', ctypes.c_void_p),
    ]


class _Windows:
    def __init__(self):
        self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        self.ntdll = ctypes.WinDLL('ntdll')
        self.ip = ctypes.WinDLL('iphlpapi')
        self.shell = ctypes.WinDLL('shell32', use_last_error=True)
        self.kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.kernel.CloseHandle.restype = wintypes.BOOL
        self.kernel.GetCurrentProcess.restype = wintypes.HANDLE
        self.kernel.IsWow64Process.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
        self.kernel.IsWow64Process.restype = wintypes.BOOL
        self.kernel.ReadProcessMemory.argtypes = (
            wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t))
        self.kernel.ReadProcessMemory.restype = wintypes.BOOL
        self.kernel.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        self.kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        self.kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
        self.kernel.TerminateProcess.restype = wintypes.BOOL
        self.kernel.GetProcessTimes.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME))
        self.kernel.GetProcessTimes.restype = wintypes.BOOL
        self.kernel.CreateEventW.argtypes = (
            ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
        self.kernel.CreateEventW.restype = wintypes.HANDLE
        self.kernel.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
        self.kernel.OpenEventW.restype = wintypes.HANDLE
        self.kernel.SetEvent.argtypes = (wintypes.HANDLE,)
        self.kernel.SetEvent.restype = wintypes.BOOL
        self.kernel.LocalFree.argtypes = (ctypes.c_void_p,)
        self.kernel.LocalFree.restype = ctypes.c_void_p
        self.ntdll.NtQueryInformationProcess.argtypes = (
            wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG,
            ctypes.POINTER(wintypes.ULONG))
        self.ntdll.NtQueryInformationProcess.restype = wintypes.LONG
        self.ip.GetExtendedTcpTable.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
            wintypes.ULONG, ctypes.c_int, wintypes.ULONG)
        self.ip.GetExtendedTcpTable.restype = wintypes.DWORD
        self.shell.CommandLineToArgvW.argtypes = (wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int))
        self.shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)


def _api():
    global _windows
    if os.name != 'nt':
        raise PortInUseError('Windows process inspection is unavailable')
    if _windows is None:
        _windows = _Windows()
    return _windows


def _port(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise ValueError('port must be an integer between 1 and 65535')
    return value


def listening_pids(port):
    """Return IPv4 and IPv6 TCP listening owners for the exact local port."""
    port = _port(port)
    api = _api()
    owners = set()
    for family, row_type in ((socket.AF_INET, _Tcp4Row), (socket.AF_INET6, _Tcp6Row)):
        size = wintypes.DWORD()
        # TCP_TABLE_OWNER_PID_LISTENER includes listening rows only.
        result = api.ip.GetExtendedTcpTable(None, ctypes.byref(size), False, family, 3, 0)
        for _ in range(4):
            if result not in (0, 122):
                raise PortInUseError('Unable to inspect TCP listening owners')
            if size.value < ctypes.sizeof(wintypes.DWORD):
                raise PortInUseError('Invalid TCP listening table')
            table = ctypes.create_string_buffer(size.value)
            result = api.ip.GetExtendedTcpTable(
                table, ctypes.byref(size), False, family, 3, 0)
            if result == 122:
                continue
            if result:
                raise PortInUseError('Unable to inspect TCP listening owners')
            count = wintypes.DWORD.from_buffer(table).value
            offset = ctypes.sizeof(wintypes.DWORD)
            if offset + count * ctypes.sizeof(row_type) > len(table):
                raise PortInUseError('Incomplete TCP listening table')
            for index in range(count):
                row = row_type.from_buffer(table, offset + index * ctypes.sizeof(row_type))
                if row.state == 2 and socket.ntohs(row.local_port & 0xffff) == port:
                    owners.add(int(row.pid))
            break
        else:
            raise PortInUseError('TCP listening table kept changing')
    return owners


def _read_memory(handle, address, size):
    if not address or size < 1 or size > 65536:
        raise OSError('Invalid process parameter location')
    buffer = ctypes.create_string_buffer(size)
    count = ctypes.c_size_t()
    if not _api().kernel.ReadProcessMemory(handle, address, buffer, size, ctypes.byref(count)):
        raise ctypes.WinError(ctypes.get_last_error())
    if count.value != size:
        raise OSError('Incomplete process parameter read')
    return buffer.raw


def _unicode_parameter(handle, address):
    value = _UnicodeString.from_buffer_copy(
        _read_memory(handle, address, ctypes.sizeof(_UnicodeString)))
    if not (0 < value.length <= value.maximum_length <= 65534) or value.length % 2:
        raise OSError('Invalid process Unicode parameter')
    return _read_memory(handle, value.buffer, value.length).decode('utf-16-le')


@dataclass(frozen=True)
class _Identity:
    image: str
    directory: str
    arguments: tuple


def _read_identity(handle):
    api = _api()
    own_wow = wintypes.BOOL()
    other_wow = wintypes.BOOL()
    if not api.kernel.IsWow64Process(api.kernel.GetCurrentProcess(), ctypes.byref(own_wow)):
        raise ctypes.WinError(ctypes.get_last_error())
    if not api.kernel.IsWow64Process(handle, ctypes.byref(other_wow)):
        raise ctypes.WinError(ctypes.get_last_error())
    if own_wow.value != other_wow.value:
        raise OSError('Cannot safely inspect a different process architecture')
    image = ctypes.create_unicode_buffer(32768)
    image_length = wintypes.DWORD(len(image))
    if not api.kernel.QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(image_length)):
        raise ctypes.WinError(ctypes.get_last_error())
    information = _ProcessBasicInformation()
    status = api.ntdll.NtQueryInformationProcess(
        handle, 0, ctypes.byref(information), ctypes.sizeof(information), None)
    if status != 0 or not information.peb:
        raise OSError('Cannot locate process parameters')
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    # These native RTL layouts are used only for equal-bitness processes.
    # Any denied, incomplete or invalid read fails closed before a stop.
    parameters_offset, directory_offset, command_offset = (
        (0x20, 0x38, 0x70) if pointer_size == 8 else (0x10, 0x24, 0x40))
    parameters = int.from_bytes(
        _read_memory(handle, information.peb + parameters_offset, pointer_size), 'little')
    directory = _unicode_parameter(handle, parameters + directory_offset)
    command = _unicode_parameter(handle, parameters + command_offset)
    argument_count = ctypes.c_int()
    argv = api.shell.CommandLineToArgvW(command, ctypes.byref(argument_count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        arguments = tuple(argv[index] for index in range(argument_count.value))
    finally:
        api.kernel.LocalFree(ctypes.cast(argv, ctypes.c_void_p))
    return _Identity(image.value, directory, arguments)


def _creation_time(handle):
    creation, exit_time = wintypes.FILETIME(), wintypes.FILETIME()
    kernel_time, user_time = wintypes.FILETIME(), wintypes.FILETIME()
    if not _api().kernel.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel_time), ctypes.byref(user_time)):
        raise ctypes.WinError(ctypes.get_last_error())
    return (creation.dwHighDateTime << 32) | creation.dwLowDateTime


def current_process_stamp():
    """Return the current Windows process creation FILETIME, without rounding."""
    return _creation_time(_api().kernel.GetCurrentProcess())


def _shutdown_event_name(pid, stamp):
    return f'Local{chr(92)}ServerMonitorStop-{pid}-{stamp:016x}'


def install_shutdown_event():
    """Request KeyboardInterrupt through a private process-generation event.

    The returned idempotent cleanup stops the watcher before waking it, so a
    normal exit cannot accidentally trigger a late main-thread interrupt.
    """
    api = _api()
    name = _shutdown_event_name(os.getpid(), current_process_stamp())
    event = api.kernel.CreateEventW(None, True, False, name)
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    state = {'stopping': False, 'closed': False}
    state_lock = threading.Lock()

    def watch():
        try:
            result = api.kernel.WaitForSingleObject(event, 0xffffffff)
            with state_lock:
                if result == 0 and not state['stopping']:
                    _thread.interrupt_main()
        finally:
            with state_lock:
                api.kernel.CloseHandle(event)
                state['closed'] = True

    watcher = threading.Thread(target=watch, name='monitor-launcher-stop', daemon=True)
    try:
        watcher.start()
    except BaseException:
        api.kernel.CloseHandle(event)
        raise

    def cleanup():
        with state_lock:
            state['stopping'] = True
            if not state['closed']:
                api.kernel.SetEvent(event)
        if watcher is not threading.current_thread():
            watcher.join(timeout=1)

    return cleanup


def _normal_path(path):
    value = os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(path))))
    extended_prefix = chr(92) * 2 + '?' + chr(92)
    if value.startswith(extended_prefix + 'unc' + chr(92)):
        return chr(92) * 2 + value[8:]
    if value.startswith(extended_prefix):
        return value[4:]
    return value


def _project_mode(identity, app_dir):
    if not re.fullmatch(r'python(?:[0-9]+(?:\.[0-9]+)*)?w?\.exe',
                        os.path.basename(identity.image), re.IGNORECASE):
        return None
    arguments = list(identity.arguments[1:])
    while arguments and arguments[0].startswith('-'):
        option = arguments.pop(0)
        if option == '--':
            break
        if option in ('-u', '-B', '-E', '-I', '-O', '-OO', '-q', '-s', '-S', '-v', '-b', '-bb', '-d'):
            continue
        if option in ('-X', '-W'):
            if not arguments:
                return None
            arguments.pop(0)
            continue
        if option.startswith(('-X', '-W')) and len(option) > 2:
            continue
        return None
    if not arguments:
        return None
    script = arguments.pop(0)
    if not os.path.isabs(script):
        script = os.path.join(identity.directory, script)
    script = _normal_path(script)
    if script == _normal_path(Path(app_dir) / 'app.py') and not arguments:
        return 'legacy'
    if (script == _normal_path(Path(app_dir) / 'monitor_launcher.py')
            and arguments == ['--run-app']):
        return 'wrapper'
    return None


class _Process:
    def __init__(self, pid):
        if pid <= 0 or pid == os.getpid():
            raise PortInUseError('Refusing to stop an invalid or current process')
        self.pid = pid
        self.api = _api()
        # Query + VM_READ + TERMINATE + SYNCHRONIZE. Keep this same handle
        # from identity validation through stopping; never kill by recycled PID.
        self.handle = self.api.kernel.OpenProcess(0x00100411, False, pid)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        self.mode = None

    def verify(self, app_dir):
        self.mode = _project_mode(_read_identity(self.handle), app_dir)
        if self.mode is None:
            raise PortInUseError('Port is occupied by a different or unverified application')

    def exited(self, milliseconds=0):
        result = self.api.kernel.WaitForSingleObject(self.handle, milliseconds)
        if result == 0:
            return True
        if result == 258:
            return False
        raise ctypes.WinError(ctypes.get_last_error())

    def stop(self, grace_seconds):
        if self.exited():
            return
        if self.mode == 'wrapper':
            name = _shutdown_event_name(self.pid, _creation_time(self.handle))
            event = self.api.kernel.OpenEventW(0x0002, False, name)
            if event:
                try:
                    signalled = self.api.kernel.SetEvent(event)
                finally:
                    self.api.kernel.CloseHandle(event)
                if signalled and self.exited(min(int(grace_seconds * 1000), 0x7fffffff)):
                    return
            # A venv redirector can have a different PID/process group from
            # its worker. No console signal is safe without a verified group.
            # Missing events therefore fall back to the verified handle.
        if not self.api.kernel.TerminateProcess(self.handle, RESTART_EXIT_CODE):
            if not self.exited():
                raise ctypes.WinError(ctypes.get_last_error())
        if not self.exited(5000):
            raise PortInUseError('Confirmed application did not stop within the timeout')

    def close(self):
        self.api.kernel.CloseHandle(self.handle)


def stop_project_process(app_dir, pid, creation_time, grace_seconds=4):
    """Stop one recorded child only if its exact generation still belongs here."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    grace_seconds = float(grace_seconds)
    if not math.isfinite(grace_seconds) or grace_seconds < 0:
        raise ValueError('grace_seconds must be a finite nonnegative number')
    process = None
    try:
        process = _Process(pid)
        if process.exited() or _creation_time(process.handle) != creation_time:
            return False
        process.verify(app_dir)
        process.stop(grace_seconds)
        return True
    except OSError as exc:
        if getattr(exc, 'winerror', None) in (87, 1168):
            return False
        raise PortInUseError('Cannot safely inspect or stop the recorded child') from exc
    except (ValueError, UnicodeError) as exc:
        raise PortInUseError('Cannot safely inspect the recorded child') from exc
    finally:
        if process is not None:
            process.close()


def restart_existing(app_dir, port, grace_seconds=4):
    """Stop all verified project listeners, refusing every ambiguous owner.

    All initial owners are validated before any stop. An owner that appears
    after stopping is reported as a conflict and is never stopped in a retry.
    """
    port = _port(port)
    grace_seconds = float(grace_seconds)
    if not math.isfinite(grace_seconds) or grace_seconds < 0:
        raise ValueError('grace_seconds must be a finite nonnegative number')
    owners = sorted(listening_pids(port))
    if not owners:
        return []
    handles = []
    try:
        for pid in owners:
            process = _Process(pid)
            handles.append(process)
            process.verify(app_dir)
        for process in handles:
            process.stop(grace_seconds)
        if listening_pids(port):
            raise PortInUseError('Port was claimed again; the new owner was not stopped')
        return owners
    except (OSError, ValueError, UnicodeError) as exc:
        raise PortInUseError('Cannot safely inspect or stop the existing listener') from exc
    finally:
        for process in handles:
            process.close()
