"""Regressions for process collection, task cancellation and event write failures."""
import io
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from concurrent.futures import Future

import pytest

import app as monitor
import monitor_parser as parser
import monitor_storage as storage
from monitor_ssh import build_collect_cmd


def _gpu_output(processes='', section='gpu_procs_xml'):
    output = ('##S:meminfo##\nMemTotal: 1000 kB\nMemAvailable: 900 kB\n'
              '##S:gpu_info##\n0, 00000000:01:00.0, GPU, 40, 20, 20, 100, 50, 24000, 0\n')
    if section is not None:
        output += '##S:%s##\n%s\n' % (section, processes)
    return output + ('##S:proc_details##\n'
                     '1002|alice|1.0|0.5|/usr/bin|Xorg\n##S:end##\n')


def _gpu_xml(processes):
    return ('<?xml version="1.0"?><nvidia_smi_log><gpu id="00000000:01:00.0">'
            '<processes>%s</processes></gpu></nvidia_smi_log>') % processes


def test_small_graphics_xml_stays_allocatable_and_keeps_owner():
    xml = _gpu_xml('<process_info><pid>1002</pid><type>G</type>'
                   '<process_name>Xorg</process_name><used_memory>50 MiB</used_memory>'
                   '</process_info>')
    gpu = parser.parse_server_data(_gpu_output(xml), 'n1')[0]['gpus'][0]
    assert gpu['allocation_state'] == 'free'
    assert gpu['processes'][0]['type'] == 'graphics'
    assert gpu['processes'][0]['user'] == 'alice'
    assert gpu['processes'][0]['gpu_memory'] == 50


def test_large_graphics_process_keeps_gpu_busy():
    xml = _gpu_xml('<process_info><pid>1002</pid><type>G</type>'
                   '<process_name>Xorg</process_name><used_memory>512 MiB</used_memory>'
                   '</process_info>')
    gpu = parser.parse_server_data(_gpu_output(xml), 'n1')[0]['gpus'][0]
    assert gpu['allocation_state'] == 'busy'


def test_small_compute_process_keeps_gpu_busy():
    xml = _gpu_xml('<process_info><pid>1002</pid><type>C</type>'
                   '<process_name>python</process_name><used_memory>50 MiB</used_memory>'
                   '</process_info>')
    gpu = parser.parse_server_data(_gpu_output(xml), 'n1')[0]['gpus'][0]
    assert gpu['allocation_state'] == 'busy'


def test_negligible_process_threshold_is_configurable():
    xml = _gpu_xml('<process_info><pid>1002</pid><type>G</type>'
                   '<process_name>Xorg</process_name><used_memory>50 MiB</used_memory>'
                   '</process_info>')
    gpu = parser.parse_server_data(_gpu_output(xml), 'n1')[0]['gpus'][0]
    parser.set_gpu_free_thresholds(10, 0.05, 0)
    try:
        assert parser.gpu_allocation_state(gpu) == 'busy'
    finally:
        parser.set_gpu_free_thresholds(10, 0.05)


def test_valid_empty_xml_confirms_gpu_is_free():
    gpu = parser.parse_server_data(_gpu_output(_gpu_xml('')), 'n1')[0]['gpus'][0]
    assert gpu.get('processes_valid') is True
    assert gpu['allocation_state'] == 'free'


def test_missing_xml_and_legacy_process_sections_cannot_confirm_free_gpu():
    gpu = parser.parse_server_data(_gpu_output(section=None), 'n1')[0]['gpus'][0]
    assert gpu.get('processes_valid') is False
    assert gpu['allocation_state'] == 'unknown'
    assert gpu['free'] is False


@pytest.mark.parametrize('output', ['', 'UNAVAILABLE', '<broken>',
    '<nvidia_smi_log/>', _gpu_xml('N/A'),
    _gpu_xml('<process_info><pid>N/A</pid><type>G</type></process_info>')])
def test_unavailable_process_data_cannot_advertise_free_gpu(output):
    gpu = parser.parse_server_data(_gpu_output(output), 'n1')[0]['gpus'][0]
    assert gpu.get('processes_valid') is False
    assert gpu['allocation_state'] == 'unknown'
    assert gpu['free'] is False


def test_legacy_process_csv_still_supported():
    gpu = parser.parse_server_data(
        _gpu_output('1002, 00000000:01:00.0, 50, graphics', 'gpu_procs'), 'n1')[0]['gpus'][0]
    assert gpu['processes'][0]['user'] == 'alice'
    assert gpu['allocation_state'] == 'free'


def test_process_collection_command_uses_supported_xml_and_extracts_pids():
    command, _ = build_collect_cmd(nonce='review')
    assert 'nvidia-smi -q -x' in command
    assert '--query-graphics-apps' not in command
    assert '<pid>' in command
    bash = os.environ.get('MONITOR_TEST_BASH') or shutil.which('bash')
    if not bash:
        pytest.skip('bash is required to execute the remote sed expression')
    expression = re.search(r"sed -n '([^']+)'", command).group(1)
    xml = ('<pid>1002</pid>\n  <pid>1003</pid>\n'
           '<name>must-not-match</name>\n')
    # Send scripts on stdin so Windows argument parsing cannot strip shell quotes.
    script = "sed -n '%s' <<'TEST_XML'\n%sTEST_XML\n" % (expression, xml)
    result = subprocess.run([bash], input=script, text=True,
                            capture_output=True, timeout=5, check=True)
    assert result.stdout.splitlines() == ['1002', '1003']

    # Execute the complete process section using shell functions, never real GPUs or PIDs.
    process_section = command.split('echo "##S:review:gpu_procs_xml##"', 1)[1].split(
        'echo "##S:review:who##"', 1)[0]
    fake_tools = r'''
nvidia-smi() {
  [ "$*" = '-q -x' ] || return 1
  printf '%s\n' '<nvidia_smi_log><gpu>' '<processes>' \
    '<pid>1003</pid>' '  <pid>1002</pid>' '<pid>1002</pid>' \
    '</processes></gpu></nvidia_smi_log>'
}
ps() {
  [ "$1" = '-p' ] && [ "$2" = '1002,1003' ] || return 1
  printf '%s\n' '1002 alice 1.0 0.5 Tue Dec  1 08:09:10 2026 /usr/bin/Xorg --display :0' \
    '1003 bob 2.0 1.0 Tue Dec 15 08:10:11 2026 python train.py'
}
readlink() { printf '%s\n' '/work/test'; }
'''
    result = subprocess.run([bash], input=fake_tools + process_section,
                            text=True, capture_output=True, timeout=5, check=True)
    assert result.stderr == ''
    assert '1002|alice|1.0|0.5|Tue Dec 1 08:09:10 2026|/work/test|/usr/bin/Xorg --display :0' in result.stdout
    assert '1003|bob|2.0|1.0|Tue Dec 15 08:10:11 2026|/work/test|python train.py' in result.stdout


@pytest.mark.parametrize('pause_at', ['sample', 'evaluate'])
def test_cancelled_task_cannot_restart_health_timers(monkeypatch, pause_at):
    class PendingPool:
        def submit(self, fn, sid):
            self.future = Future()
            self.job = (fn, sid)
            return self.future

    pool = PendingPool()
    clock = [100.0]
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(monitor, 'SERVERS', {'n1': {'name': 'N1', 'host': 'example.invalid'}})
    monkeypatch.setattr(monitor, 'CONFIG', {'poll_interval': 1})
    for name in ('server_cache', 'history_cache', 'prev_samples', 'static_cache',
                 '_active_health', '_alert_pending', '_recovery_pending'):
        monkeypatch.setattr(monitor, name, {})
    monkeypatch.setattr(monitor, '_get_collector_pool', lambda: pool)
    monkeypatch.setattr(monitor.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(monitor, 'get_ssh_client', lambda sid: type('Client', (), {
        'exec_command': lambda *a, **kw: (None, io.BytesIO(b'synthetic'), None)})())
    monkeypatch.setattr(monitor, 'parse_server_data', lambda *a, **kw: ({
        'status': 'online', 'timestamp': '00:00:00', 'timestamp_ms': 100000,
        'cpu': {'usage': 95, 'usage_valid': True},
        'memory': {}, 'network': {}, 'gpus': []}, {}, {}))
    monkeypatch.setattr(monitor, '_close_ssh_client', lambda sid: None)
    monkeypatch.setattr(storage, 'add_event', lambda *a, **kw: True)
    original_evaluate = monitor.evaluate_health_events

    def wait():
        entered.set()
        assert release.wait(3)

    def record(*args):
        if pause_at == 'sample':
            wait()

    def evaluate(*args):
        if pause_at == 'evaluate':
            wait()
        return original_evaluate(*args)

    monkeypatch.setattr(storage, 'record_sample', record)
    monkeypatch.setattr(monitor, 'evaluate_health_events', evaluate)
    monitor.submit_collection('n1', force=True)
    fn, sid = pool.job
    errors = []

    def run():
        try:
            pool.future.set_result(fn(sid))
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert entered.wait(2)
        clock[0] = 146.0
        monitor._drain_inflight(146.0)
        assert monitor.server_cache['n1']['status'] == 'offline'
        release.set()
        worker.join(3)
        assert not worker.is_alive() and not errors
        assert monitor._alert_pending == {}
        assert monitor._recovery_pending == {}
        assert monitor._refresh_metadata('n1')['state'] == 'timed_out'
    finally:
        release.set()
        worker.join(3)


def test_ack_database_failure_returns_retryable_error_without_losing_unread(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    monkeypatch.setattr(storage, '_event_seen', {})
    assert storage.init_storage({'storage_path': str(tmp_path / 'ack.db')}, str(tmp_path))
    assert storage.add_event('n1', 'warning', 'test', 'test event')
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    original_connect = storage._connect

    def unavailable():
        raise sqlite3.OperationalError('temporary write failure')

    with monitor.app.test_client() as client:
        with client.session_transaction() as session:
            session['csrf_token'] = 'review'
        monkeypatch.setattr(storage, '_connect', unavailable)
        response = client.post('/api/events/ack', headers={'X-CSRF-Token': 'review'}, json={'ids': [1]})
        assert response.status_code == 503
        assert response.get_json().get('error')
        monkeypatch.setattr(storage, '_connect', original_connect)
        assert storage.get_events()[1] == 1
        retried = client.post('/api/events/ack', headers={'X-CSRF-Token': 'review'}, json={'ids': [1]})
        assert retried.status_code == 200
        assert retried.get_json() == {'acknowledged': 1}
        assert storage.get_events()[1] == 0


def test_ack_disabled_storage_is_a_failure(monkeypatch):
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    with monitor.app.test_client() as client:
        with client.session_transaction() as session:
            session['csrf_token'] = 'review'
        response = client.post('/api/events/ack', headers={'X-CSRF-Token': 'review'}, json={'ids': [1]})
    assert response.status_code == 503


@pytest.mark.parametrize('kind,reading,state', [
    ('G', 'N/A', 'unknown'), ('G', '', 'unknown'), ('G', '-1 MiB', 'unknown'),
    ('M', '8 MiB', 'busy'), ('G+M', '8 MiB', 'busy'), ('C+G', '8 MiB', 'busy'),
    ('G', '0 MiB', 'free'), ('G', '256 MiB', 'busy'),
])
def test_only_measured_small_graphics_can_be_ignored(kind, reading, state):
    xml = _gpu_xml(f'<process_info><pid>1002</pid><type>{kind}</type>'
                   f'<used_memory>{reading}</used_memory></process_info>')
    gpu = parser.parse_server_data(_gpu_output(xml), 'n1')[0]['gpus'][0]
    assert gpu['allocation_state'] == state
    if state == 'unknown':
        assert gpu['processes'][0]['gpu_memory'] is None
    assert monitor._gpu_brief(gpu, False)['free'] is (state == 'free')


def test_unreadable_legacy_process_memory_is_not_zero():
    data = _gpu_output('1002, 00000000:01:00.0, N/A, graphics', 'gpu_procs')
    gpu = parser.parse_server_data(data, 'n1')[0]['gpus'][0]
    assert gpu['processes'][0]['gpu_memory'] is None
    assert not gpu['free']


def test_shared_gpu_summary_uses_process_memory_and_preserves_partial_data():
    gpu = {'index': 0, 'name': 'test', 'memory_used': 12300, 'memory_total': 24576,
           'utilization': 10, 'processes': [
               {'pid': 1, 'user': 'alice', 'gpu_memory': 1024},
               {'pid': 2, 'user': 'bob', 'gpu_memory': 8192},
               {'pid': 3, 'user': 'alice', 'gpu_memory': 3072},
               {'pid': 4, 'user': 'carol', 'gpu_memory': None},
               {'pid': 5, 'user': 'unknown', 'gpu_memory': 12},
           ]}
    brief = monitor._gpu_brief(gpu, False)
    assert brief['proc_users'] == ['alice', 'bob', 'carol', 'unknown']
    assert brief['user_memory_mib'] == {'alice': 4096, 'bob': 8192, 'carol': None}
    assert brief['unattributed_mib'] == 12
    assert 'processes' not in brief
    gpu['processes'].append({'pid': 6, 'user': 'alice', 'gpu_memory': None})
    assert monitor._gpu_brief(gpu, False)['user_memory_mib']['alice'] is None


@pytest.mark.parametrize('failure', ['unavailable', 'read'])
def test_events_api_distinguishes_storage_failure_from_no_events(tmp_path, monkeypatch, failure):
    monkeypatch.setitem(monitor.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(storage, '_initialized', False)
    monkeypatch.setattr(storage, '_DB_PATH', '')
    assert storage.init_storage({'storage_path': str(tmp_path / 'events.db')}, str(tmp_path))
    with monitor.app.test_client() as client:
        assert client.get('/api/events').get_json() == {'events': [], 'unread': 0}
        storage.add_event('node', 'warning', 'offline', 'unread', dedup_seconds=0)
        with monkeypatch.context() as faults:
            if failure == 'unavailable':
                faults.setattr(storage, '_initialized', False)
            else:
                def fail(*args, **kw):
                    raise sqlite3.OperationalError('simulated read error')
                faults.setattr(storage, '_connect', fail)
            result = client.get('/api/events')
            assert result.status_code == 503
            assert 'unread' not in result.get_json()
        assert client.get('/api/events').get_json()['unread'] == 1


def test_parse_process_start_time_retains_pipes_in_command():
    text = _gpu_output('1002, 00000000:01:00.0, 512, compute', 'gpu_procs')
    text = text.replace('proc_details##', 'proc_details_v2##').replace(
        '/usr/bin|Xorg', 'Tue Dec 1 08:09:10 2026|/work|train | tee log')
    proc = parser.parse_server_data(text, 'node')[0]['gpus'][0]['processes'][0]
    assert (proc['started_at'], proc['cwd'], proc['command']) == (
        'Tue Dec 1 08:09:10 2026', '/work', 'train | tee log')
