"""本机入口应同时接受 localhost 解析得到的 IPv4 / IPv6 地址。"""
from types import SimpleNamespace
import sys

import pytest
import app as monitor_app


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost'])
def test_waitress_localhost_accepts_both_loopback_families(monkeypatch, host):
    calls = []
    monkeypatch.setitem(sys.modules, 'waitress', SimpleNamespace(
        serve=lambda app, **kwargs: calls.append(kwargs)))
    monkeypatch.setattr(monitor_app, '_ipv6_loopback_available', lambda: True, raising=False)

    monitor_app.serve_app(host, 5000, 'waitress')

    assert calls == [{'listen': '127.0.0.1:5000 [::1]:5000', 'threads': 8}]


@pytest.mark.parametrize('host', ['127.0.0.1', 'localhost'])
def test_waitress_falls_back_to_numeric_ipv4_if_ipv6_is_unavailable(monkeypatch, host):
    calls = []
    monkeypatch.setitem(sys.modules, 'waitress', SimpleNamespace(
        serve=lambda app, **kwargs: calls.append(kwargs)))
    monkeypatch.setattr(monitor_app, '_ipv6_loopback_available', lambda: False, raising=False)

    monitor_app.serve_app(host, 5301, 'waitress')

    assert calls == [{'host': '127.0.0.1', 'port': 5301, 'threads': 8}]


@pytest.mark.parametrize('host', ['0.0.0.0', '192.0.2.1', '::1'])
def test_explicit_nondefault_binding_is_preserved(monkeypatch, host):
    calls = []
    monkeypatch.setitem(sys.modules, 'waitress', SimpleNamespace(
        serve=lambda app, **kwargs: calls.append(kwargs)))

    monitor_app.serve_app(host, 5301, 'waitress')

    assert calls == [{'host': host, 'port': 5301, 'threads': 8}]


def test_dev_server_binding_is_preserved(monkeypatch):
    calls = []
    monkeypatch.setattr(monitor_app.app, 'run', lambda **kwargs: calls.append(kwargs))

    monitor_app.serve_app('127.0.0.1', 5301, 'dev')

    assert calls == [{'host': '127.0.0.1', 'port': 5301, 'debug': False, 'threaded': True}]
