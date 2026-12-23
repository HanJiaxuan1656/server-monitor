"""历史、JSON 压缩和 GPU 用量接口性能行为回归测试。"""
import gzip
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as monitor_app
import pytest


@pytest.fixture(autouse=True)
def isolated_api_state(monkeypatch):
    monkeypatch.setattr(monitor_app, 'CONFIG', {'storage_interval': 10})
    monkeypatch.setattr(monitor_app, 'SERVERS', {})
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {})
    monkeypatch.setitem(monitor_app.app.config, 'TESTING', True)


def _install_server(monkeypatch, server_id='n1'):
    monkeypatch.setitem(monitor_app.SERVERS, server_id, {'name': server_id, 'host': '127.0.0.1'})
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)


def test_history_forwards_point_budgets_and_preserves_storage_selected_extrema(monkeypatch):
    _install_server(monkeypatch)
    selected = [{'ts_ms': 0, 'cpu': 0}, {'ts_ms': 1, 'cpu': 100}, {'ts_ms': 999, 'cpu': 0}]
    calls = []
    def page(server_id, **kwargs):
        calls.append(kwargs['max_points'])
        return {'points': selected, 'total': 1000, 'start_ms': 0, 'end_ms': 1000,
                'sample_interval_ms': 10}
    monkeypatch.setattr(monitor_app.storage, 'get_history_page', page)
    with monitor_app.app.test_client() as client:
        default = client.get('/api/history/n1').get_json()
        requested = client.get('/api/history/n1?max_points=50').get_json()
    assert calls == [120, 50]
    assert default['points'] == requested['points'] == selected
    assert default['total'] == 1000
    assert (default['start_ms'], default['end_ms'], default['sample_interval_ms']) == (0, 1000, 10)


def test_history_exposes_storage_and_sampling_timings(monkeypatch):
    _install_server(monkeypatch)
    monkeypatch.setattr(monitor_app.storage, 'get_history_page',
                        lambda *a, **kw: {'points': [], 'total': 0}, raising=False)
    with monitor_app.app.test_client() as client:
        response = client.get('/api/history/n1')
    timing = response.headers.get('Server-Timing', '')
    assert 'storage;dur=' in timing
    assert 'sample;dur=' in timing


def test_history_api_requests_bounded_storage_page_and_preserves_full_count(monkeypatch):
    _install_server(monkeypatch)
    calls = []

    def page(server_id, **kwargs):
        calls.append((server_id, kwargs))
        return {'points': [{'ts_ms': 1}, {'ts_ms': 100000}], 'total': 100000}

    monkeypatch.setattr(monitor_app.storage, 'get_history_page', page, raising=False)
    with monitor_app.app.test_client() as client:
        response = client.get('/api/history/n1?hours=360&max_points=80')

    assert calls == [('n1', {'hours': 360.0, 'limit': None, 'max_points': 80,
                            'raise_on_error': True, 'poll_interval': 1})]
    payload = response.get_json()
    assert payload['total'] == 100000
    assert payload['points'] == [{'ts_ms': 1}, {'ts_ms': 100000}]


def test_gpu_usage_exposes_cache_miss_then_hit_without_another_query(monkeypatch):
    _install_server(monkeypatch)
    calls = []

    def get_page(*args, **kwargs):
        calls.append(1)
        return {'items': [], 'total': 0, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)
    with monitor_app.app.test_client() as client:
        miss = client.get('/api/gpu-usage/n1')
        hit = client.get('/api/gpu-usage/n1')
    assert 'cache;desc="miss"' in miss.headers.get('Server-Timing', '')
    assert 'cache;desc="hit"' in hit.headers.get('Server-Timing', '')
    assert 'storage;dur=' in miss.headers['Server-Timing']
    assert 'cache_wait;dur=' in hit.headers['Server-Timing']
    assert calls == [1]


def test_json_response_uses_gzip_only_when_accepted_and_preserves_json(monkeypatch):
    _install_server(monkeypatch)
    for index in range(20):
        monkeypatch.setitem(monitor_app.SERVERS, 'node-%02d' % index,
                            {'name': 'node-%02d' % index, 'host': '10.0.0.%d' % index})
    monkeypatch.setattr(monitor_app, 'server_cache', {
        key: {'status': 'online', 'timestamp': '2026-11-29', 'hostname': 'node-' + key * 80,
              'gpus': [], 'cpu': {'usage': 1.0}, 'memory': {}, 'network': {}, 'users': []}
        for key in monitor_app.SERVERS
    })
    with monitor_app.app.test_client() as client:
        compressed = client.get('/api/servers', headers={'Accept-Encoding': 'gzip'})
        plain = client.get('/api/servers', headers={'Accept-Encoding': 'identity'})

    assert compressed.headers.get('Content-Encoding') == 'gzip'
    assert 'accept-encoding' in compressed.headers.get('Vary', '').lower()
    assert json.loads(gzip.decompress(compressed.data)) == json.loads(plain.data)
    assert plain.headers.get('Content-Encoding') is None


def test_json_response_does_not_compress_below_minimum_size(monkeypatch):
    _install_server(monkeypatch)
    with monitor_app.app.test_request_context('/api/servers', headers={'Accept-Encoding': 'gzip'}):
        response = monitor_app._gzip_json_response(
            monitor_app.app.response_class(b'{"ok":true}', content_type='application/json')
        )
    assert response.headers.get('Content-Encoding') is None
    assert response.get_data() == b'{"ok":true}'


def test_json_gzip_keeps_an_existing_content_encoding(monkeypatch):
    _install_server(monkeypatch)
    body = b'{"ok":true}' * 100
    with monitor_app.app.test_request_context('/api/servers', headers={'Accept-Encoding': 'gzip'}):
        response = monitor_app.app.response_class(body, content_type='application/json')
        response.headers['Content-Encoding'] = 'br'
        result = monitor_app._gzip_json_response(response)
    assert result.headers['Content-Encoding'] == 'br'
    assert result.get_data() == body


@pytest.mark.parametrize('path,content_type,status', [
    ('/login', 'text/html', 200),
    ('/api/health', 'application/json', 200),
    ('/api/servers', 'application/json', 401),
])
def test_gzip_does_not_compress_auth_or_non_telemetry_responses(path, content_type, status):
    body = b'{"csrf_token":"' + b'x' * 2000 + b'"}'
    with monitor_app.app.test_request_context(path, headers={'Accept-Encoding': 'gzip'}):
        response = monitor_app.app.response_class(body, content_type=content_type, status=status)
        result = monitor_app._gzip_json_response(response)
    assert result.headers.get('Content-Encoding') is None
    assert result.get_data() == body


@pytest.mark.parametrize('accept_encoding', ['identity', 'br', 'gzip;q=0', 'gzip;q=0, *;q=1'])
def test_gzip_respects_accept_encoding_refusals(accept_encoding):
    body = b'{"points":"' + b'0' * 2000 + b'"}'
    with monitor_app.app.test_request_context('/api/servers', headers={'Accept-Encoding': accept_encoding}):
        response = monitor_app._gzip_json_response(
            monitor_app.app.response_class(body, content_type='application/json'))
    assert response.headers.get('Content-Encoding') is None
    assert response.get_data() == body


@pytest.mark.parametrize('raw,maximum', [('invalid', 120), ('0', 1), ('-1', 1), ('9999999', 1200)])
def test_history_max_points_normalizes_untrusted_limits(monkeypatch, raw, maximum):
    _install_server(monkeypatch)
    calls = []
    def page(server_id, **kwargs):
        calls.append(kwargs['max_points'])
        return {'points': [{'ts_ms': 1999}], 'total': 2000}
    monkeypatch.setattr(monitor_app.storage, 'get_history_page', page)
    with monitor_app.app.test_client() as client:
        payload = client.get('/api/history/n1?max_points=' + raw).get_json()
    assert calls == [maximum]
    assert payload['max_points'] == maximum
    assert payload['points'] == [{'ts_ms': 1999}]


def test_gpu_usage_cache_keys_queries_and_expires_after_about_15_seconds(monkeypatch):
    _install_server(monkeypatch)
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {}, raising=False)
    monkeypatch.setattr(monitor_app.time, 'monotonic', lambda: 100.0, raising=False)
    calls = []

    def get_page(server_id, hours=24, limit=60000, sort='time', raise_on_error=False):
        calls.append((server_id, hours, limit, sort))
        return {'items': [{'command': str(len(calls))}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)
    with monitor_app.app.test_client() as client:
        first = client.get('/api/gpu-usage/n1?hours=1&limit=10').get_json()
        client.get('/api/gpu-usage/n1?hours=2&limit=10')
        client.get('/api/gpu-usage/n1?hours=1&limit=11')
        client.get('/api/gpu-usage/n1?hours=1&limit=10&sort=duration')
        again = client.get('/api/gpu-usage/n1?hours=1&limit=10').get_json()

    assert calls == [('n1', 1.0, 10, 'time'), ('n1', 2.0, 10, 'time'),
                     ('n1', 1.0, 11, 'time'), ('n1', 1.0, 10, 'duration')]
    assert again == first

    monkeypatch.setattr(monitor_app.time, 'monotonic', lambda: 116.0)
    with monitor_app.app.test_client() as client:
        client.get('/api/gpu-usage/n1?hours=1&limit=10')
    assert calls[-1] == ('n1', 1.0, 10, 'time')
    assert len(calls) == 5


def test_gpu_usage_cache_does_not_cache_errors(monkeypatch):
    _install_server(monkeypatch)
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {}, raising=False)
    calls = []

    def fail_once(server_id, hours=24, limit=60000, sort='time', raise_on_error=False):
        calls.append(server_id)
        if len(calls) == 1:
            raise RuntimeError('temporary storage error')
        return {'items': [], 'total': 0, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', fail_once)
    with monitor_app.app.test_client() as client:
        assert client.get('/api/gpu-usage/n1').status_code == 503
        result = client.get('/api/gpu-usage/n1')

    assert result.status_code == 200
    assert calls == ['n1', 'n1']


def test_gpu_query_requests_error_propagation_to_avoid_caching_a_failed_empty_page(monkeypatch):
    _install_server(monkeypatch)
    calls = []

    def fail_once(server_id, hours=24, limit=60000, sort='time', raise_on_error=False):
        calls.append(server_id)
        if len(calls) == 1:
            if raise_on_error:
                raise RuntimeError('temporary storage error')
            return {'items': [], 'total': 0, 'truncated': False}
        return {'items': [{'command': 'recovered'}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', fail_once)
    with monitor_app.app.test_client() as client:
        assert client.get('/api/gpu-usage/n1').status_code == 503
        result = client.get('/api/gpu-usage/n1').get_json()
    assert result['items'] == [{'command': 'recovered'}]


def test_gpu_cache_ttl_begins_after_a_slow_query_completes(monkeypatch):
    _install_server(monkeypatch)
    clock = [100.0]
    monkeypatch.setattr(monitor_app.time, 'monotonic', lambda: clock[0])
    calls = []

    def get_page(server_id, **kwargs):
        calls.append(server_id)
        clock[0] += 14
        return {'items': [{'command': 'expensive query'}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)
    with monitor_app.app.test_client() as client:
        first = client.get('/api/gpu-usage/n1').get_json()
        clock[0] += 13
        second = client.get('/api/gpu-usage/n1').get_json()
    assert first == second
    assert calls == ['n1']


def test_simultaneous_gpu_usage_requests_share_one_cache_fill(monkeypatch):
    _install_server(monkeypatch)
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {}, raising=False)
    lock = threading.Lock()
    calls = []

    def get_page(server_id, hours=24, limit=60000, sort='time', raise_on_error=False):
        with lock:
            calls.append((server_id, hours, limit, sort))
        time.sleep(0.08)
        return {'items': [{'command': 'python job.py'}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)

    def request_page(_):
        with monitor_app.app.test_client() as client:
            return client.get('/api/gpu-usage/n1?hours=3&limit=25').get_json()

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(request_page, range(8)))

    assert calls == [('n1', 3.0, 25, 'time')]
    assert all(result['items'] == results[0]['items'] for result in results)


def test_gpu_cache_does_not_reuse_another_server_result(monkeypatch):
    _install_server(monkeypatch)
    _install_server(monkeypatch, 'n2')
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {})
    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page',
                        lambda server_id, **kw: {'items': [{'command': server_id}], 'total': 1,
                                                 'truncated': False})
    with monitor_app.app.test_client() as client:
        assert client.get('/api/gpu-usage/n1').get_json()['items'][0]['command'] == 'n1'
        assert client.get('/api/gpu-usage/n2').get_json()['items'][0]['command'] == 'n2'


def test_apply_config_invalidates_gpu_cache(monkeypatch):
    _install_server(monkeypatch)
    monkeypatch.setattr(monitor_app, '_gpu_usage_cache', {})
    monkeypatch.setattr(monitor_app, 'CONFIG', dict(monitor_app.CONFIG))
    monkeypatch.setattr(monitor_app, 'SERVERS', dict(monitor_app.SERVERS))
    calls = []

    def get_page(*args, **kwargs):
        calls.append(1)
        return {'items': [{'command': str(len(calls))}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)
    with monitor_app.app.test_client() as client:
        first = client.get('/api/gpu-usage/n1').get_json()['items'][0]['command']
        monitor_app.apply_config(dict(monitor_app.CONFIG, servers=monitor_app.SERVERS))
        second = client.get('/api/gpu-usage/n1').get_json()['items'][0]['command']
    assert (first, second) == ('1', '2')


def test_config_reload_does_not_allow_an_old_inflight_query_to_repopulate_cache(monkeypatch):
    _install_server(monkeypatch)
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def get_page(server_id, **kwargs):
        calls.append(server_id)
        number = len(calls)
        if number == 1:
            entered.set()
            assert release.wait(timeout=3)
        return {'items': [{'command': str(number)}], 'total': 1, 'truncated': False}

    monkeypatch.setattr(monitor_app.storage, 'get_gpu_usage_page', get_page)

    def request_page():
        with monitor_app.app.test_client() as client:
            return client.get('/api/gpu-usage/n1').get_json()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first_request = pool.submit(request_page)
        try:
            assert entered.wait(timeout=3)
            monitor_app.apply_config(dict(monitor_app.CONFIG, servers=monitor_app.SERVERS))
        finally:
            release.set()
        assert first_request.result(timeout=3)['items'] == [{'command': '1'}]
    assert request_page()['items'] == [{'command': '2'}]


def test_history_cache_merges_concurrent_reads_and_separates_query_budgets(monkeypatch):
    _install_server(monkeypatch)
    _install_server(monkeypatch, 'n2')
    calls = []

    def load(sid, **kwargs):
        calls.append((sid, kwargs))
        time.sleep(0.025)
        return {'points': [{'ts_ms': len(calls)}], 'total': 5, 'truncated': True, 'available_total': 7}

    monkeypatch.setattr(monitor_app.storage, 'get_history_page', load)

    def read(path):
        with monitor_app.app.test_client() as client:
            r = client.get('/api/history/' + path)
            assert r.status_code == 200
            return r.get_json(), r.headers['Server-Timing']

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(read, ['n1?hours=360'] * 6))
    assert len(calls) == 1
    assert sum('cache;desc="miss"' in timing for _, timing in results) == 1
    assert all(page == results[0][0] for page, _ in results)
    for path in ('n2?hours=360', 'n1?hours=24', 'n1?hours=360&limit=20', 'n1?hours=360&max_points=33'):
        assert 'cache;desc="miss"' in read(path)[1]
    assert len(calls) == 5


def test_history_cache_ttl_rollback_and_config_reload(monkeypatch):
    _install_server(monkeypatch)
    clock = [1000, 2000]
    calls = []

    def load(*args, **kwargs):
        calls.append(1)
        return {'points': [], 'total': len(calls)}

    monkeypatch.setattr(monitor_app.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(monitor_app.time, 'time', lambda: clock[1])
    monkeypatch.setattr(monitor_app.storage, 'get_history_page', load)
    with monitor_app.app.test_client() as client:
        def total():
            return client.get('/api/history/n1').get_json()['total']

        assert total() == total() == 1
        clock[0] += 16
        assert total() == 2
        clock[1] -= 100
        assert total() == 3
        monitor_app.apply_config(dict(monitor_app.CONFIG, servers=monitor_app.SERVERS))
        assert total() == 4
