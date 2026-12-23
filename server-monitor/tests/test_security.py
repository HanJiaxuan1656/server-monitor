"""server-monitor 鉴权、CSRF、限流与凭据隔离的安全回归测试"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
import app as monitor_app

TEST_USERNAME = 'admin'
TEST_PASSWORD = 'test-pass-123'


@pytest.fixture
def client():
    monitor_app.app.config['TESTING'] = True
    monitor_app.AUTH_STATE['enabled'] = True
    monitor_app._login_limiter._hits.clear()
    monitor_app._refresh_limiter._hits.clear()
    with monitor_app.app.test_client() as c:
        yield c
    monitor_app.AUTH_STATE['enabled'] = True


def _form_token(html):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return m.group(1) if m else ''


def _meta_token(html):
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    return m.group(1) if m else ''


def _do_login(client, password=TEST_PASSWORD):
    html = client.get('/login').get_data(as_text=True)
    return client.post('/login', data={
        'username': TEST_USERNAME,
        'password': password,
        'csrf_token': _form_token(html),
        'next': '',
    })


def test_password_hash_is_salted_and_verifiable():
    encoded = monitor_app.hash_password('correct horse battery')
    assert encoded.startswith('pbkdf2_sha256$')
    assert monitor_app.verify_password('correct horse battery', encoded)
    assert not monitor_app.verify_password('wrong password', encoded)
    assert monitor_app.hash_password('correct horse battery') != encoded
    assert not monitor_app.verify_password('x', 'malformed')
    assert not monitor_app.verify_password('x', 'pbkdf2_sha256$1$!!!$!!!')


def test_unauthenticated_access_is_blocked(client):
    page = client.get('/')
    assert page.status_code == 302
    assert '/login' in page.headers['Location']

    api = client.get('/api/servers')
    assert api.status_code == 401
    assert api.get_json()['login_url'] == '/login'

    detail = client.get('/api/server/182')
    assert detail.status_code == 401

    health = client.get('/api/health')
    assert health.status_code == 503
    assert health.get_json()['status'] == 'degraded'


def test_login_rejects_wrong_password_and_succeeds_with_correct(client):
    bad = _do_login(client, 'not-the-password')
    assert bad.status_code == 200
    assert '不正确' in bad.get_data(as_text=True)
    assert client.get('/api/servers').status_code == 401

    good = _do_login(client)
    assert good.status_code == 302
    assert client.get('/').status_code == 200
    assert client.get('/api/servers').status_code == 200


def test_login_page_carries_csrf_token_and_next_is_sanitized(client):
    html = client.get('/login?next=https://evil.example').get_data(as_text=True)
    assert _form_token(html)
    assert 'name="next" value=""' in html


def test_security_headers_present(client):
    resp = client.get('/api/health')
    assert resp.headers['X-Frame-Options'] == 'DENY'
    assert resp.headers['X-Content-Type-Options'] == 'nosniff'
    assert resp.headers['Referrer-Policy'] == 'same-origin'
    assert 'no-store' in resp.headers['Cache-Control']
    assert "default-src 'self'" in resp.headers['Content-Security-Policy']


def test_refresh_requires_csrf_and_is_rate_limited(client, monkeypatch):
    monkeypatch.setitem(monitor_app.SERVERS, 'n1', {'host': '10.0.0.1', 'name': 'N1'})
    monkeypatch.setattr(
        monitor_app, 'collect_server_data',
        lambda sid: {'status': 'offline', 'server_id': sid, 'name': 'N1',
                     'host': '10.0.0.1', 'timestamp': '00:00:00'},
    )
    _do_login(client)
    page = client.get('/').get_data(as_text=True)
    token = _meta_token(page)
    assert token

    no_csrf = client.post('/api/server/n1/refresh')
    assert no_csrf.status_code == 403

    bad_csrf = client.post('/api/server/n1/refresh', headers={'X-CSRF-Token': 'forged'})
    assert bad_csrf.status_code == 403

    ok = client.post('/api/server/n1/refresh', headers={'X-CSRF-Token': token})
    assert ok.status_code == 202
    assert ok.get_json()['refresh']['id'] > 0

    limited = client.post('/api/server/n1/refresh', headers={'X-CSRF-Token': token})
    assert limited.status_code == 429
    assert '频繁' in limited.get_json()['error']


def test_logout_clears_session(client):
    _do_login(client)
    token = _meta_token(client.get('/').get_data(as_text=True))
    resp = client.post('/logout', headers={'X-CSRF-Token': token})
    assert resp.status_code == 200
    assert client.get('/api/servers').status_code == 401


def test_open_listener_without_auth_is_rejected(monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    with pytest.raises(SystemExit):
        monitor_app.enforce_security_policy({'listen_host': '0.0.0.0'})
    monitor_app.enforce_security_policy({'listen_host': '127.0.0.1'})

    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', True)
    monitor_app.enforce_security_policy({'listen_host': '0.0.0.0'})


def test_auth_disabled_allows_local_access(client, monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    monkeypatch.setattr(monitor_app.storage, '_initialized', False)
    assert client.get('/').status_code == 200
    assert client.get('/api/servers').status_code == 200
    assert client.post('/api/events/ack').status_code == 403
    token = _meta_token(client.get('/').get_data(as_text=True))
    acknowledged = client.post('/api/events/ack', headers={'X-CSRF-Token': token}, json={'ids': [1]})
    assert acknowledged.status_code == 503
    assert acknowledged.get_json()['error']


def test_load_config_merges_auth_defaults_and_env(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor_app, 'DOTENV_PATH', str(tmp_path / 'missing.env'))
    cfg_file = tmp_path / 'cfg.json'
    cfg_file.write_text(json.dumps({
        'auth': {'username': 'lab-admin'},
        'servers': {},
    }), encoding='utf-8')
    monkeypatch.setenv('SERVER_MONITOR_CONFIG', str(cfg_file))
    monkeypatch.setenv('SERVER_MONITOR_AUTH_SESSION_HOURS', '24')

    cfg = monitor_app.load_config()
    assert cfg['auth']['username'] == 'lab-admin'
    assert cfg['auth']['enabled'] is True
    assert cfg['auth']['session_hours'] == 24
    assert isinstance(cfg['ssh'], dict)


def test_load_dotenv_injects_and_does_not_override(tmp_path, monkeypatch):
    env_file = tmp_path / '.env'
    env_file.write_text(
        '# local credentials\nSM_TEST_KEY=plain-value\nSM_TEST_QUOTED="quoted value"\n',
        encoding='utf-8',
    )
    monkeypatch.delenv('SM_TEST_KEY', raising=False)
    monkeypatch.delenv('SM_TEST_QUOTED', raising=False)
    monitor_app.load_dotenv(str(env_file))
    assert os.environ['SM_TEST_KEY'] == 'plain-value'
    assert os.environ['SM_TEST_QUOTED'] == 'quoted value'

    monkeypatch.setenv('SM_TEST_KEY', 'already-set')
    monitor_app.load_dotenv(str(env_file))
    assert os.environ['SM_TEST_KEY'] == 'already-set'


def test_cli_set_password_writes_verifiable_hash(tmp_path, monkeypatch, capsys):
    target = tmp_path / 'auth.json'
    monkeypatch.setattr(monitor_app, 'AUTH_LOCAL_PATH', str(target))
    assert monitor_app.handle_cli(['app.py', '--set-password', 'new-password-123']) is True
    data = json.loads(target.read_text(encoding='utf-8'))
    assert monitor_app.verify_password('new-password-123', data['password_hash'])
    assert not monitor_app.verify_password('old-password-123', data['password_hash'])
    assert data['secret_key']

    capsys.readouterr()
    assert monitor_app.handle_cli(['app.py', '--hash-password', 'another-pass-123']) is True
    printed = capsys.readouterr().out.strip()
    assert monitor_app.verify_password('another-pass-123', printed)


@pytest.mark.parametrize('credential_source', ['cli', 'config', 'env_hash', 'env_password'])
def test_password_change_invalidates_existing_browser_session(
        tmp_path, monkeypatch, client, credential_source):
    monkeypatch.setattr(monitor_app, 'AUTH_STATE', dict(monitor_app.AUTH_STATE))
    target = tmp_path / 'auth.json'
    secret = monitor_app.app.secret_key
    old_hash = monitor_app.hash_password(TEST_PASSWORD)
    target.write_text(json.dumps({
        'secret_key': secret, 'password_hash': old_hash,
    }), encoding='utf-8')
    monkeypatch.setattr(monitor_app, 'AUTH_LOCAL_PATH', str(target))
    monkeypatch.setenv('SERVER_MONITOR_SECRET_KEY', secret)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_HASH', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_PASSWORD', raising=False)
    cfg = {'auth': {'enabled': True, 'username': TEST_USERNAME}}
    if credential_source == 'config':
        cfg['auth']['password_hash'] = old_hash
    elif credential_source == 'env_hash':
        monkeypatch.setenv('SERVER_MONITOR_AUTH_HASH', old_hash)
    elif credential_source == 'env_password':
        monkeypatch.setenv('SERVER_MONITOR_AUTH_PASSWORD', TEST_PASSWORD)
    old_state, _ = monitor_app.init_auth(cfg)
    monitor_app.AUTH_STATE.update(old_state)

    assert _do_login(client).status_code == 302
    assert client.get('/api/servers').status_code == 200
    unchanged_state, _ = monitor_app.init_auth(cfg)
    monitor_app.AUTH_STATE.update(unchanged_state)
    assert client.get('/api/servers').status_code == 200

    if credential_source == 'cli':
        assert monitor_app.handle_cli(['app.py', '--set-password', 'new-password-123']) is True
    elif credential_source == 'config':
        cfg['auth']['password_hash'] = monitor_app.hash_password('new-password-123')
    elif credential_source == 'env_hash':
        monkeypatch.setenv('SERVER_MONITOR_AUTH_HASH', monitor_app.hash_password('new-password-123'))
    else:
        monkeypatch.setenv('SERVER_MONITOR_AUTH_PASSWORD', 'new-password-123')
    new_state, _ = monitor_app.init_auth(cfg)
    monitor_app.AUTH_STATE.update(new_state)

    assert monitor_app.verify_password('new-password-123', new_state['password_hash'])
    assert client.get('/api/servers').status_code == 401
    assert _do_login(client, 'new-password-123').status_code == 302
    assert client.get('/api/servers').status_code == 200


def test_credential_version_tracks_effective_config_and_environment_credentials(
        tmp_path, monkeypatch):
    monkeypatch.setattr(monitor_app, 'AUTH_LOCAL_PATH', str(tmp_path / 'auth.json'))
    monkeypatch.setenv('SERVER_MONITOR_SECRET_KEY', 'stable-test-secret')
    monkeypatch.delenv('SERVER_MONITOR_AUTH_HASH', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_PASSWORD', raising=False)

    first_config, _ = monitor_app.init_auth({
        'auth': {'enabled': True, 'password_hash': monitor_app.hash_password('first-config-pass')},
    })
    second_config, _ = monitor_app.init_auth({
        'auth': {'enabled': True, 'password_hash': monitor_app.hash_password('second-config-pass')},
    })
    assert first_config['credential_version'] != second_config['credential_version']

    monkeypatch.setenv('SERVER_MONITOR_AUTH_HASH', monitor_app.hash_password('first-env-pass'))
    first_env, _ = monitor_app.init_auth({'auth': {'enabled': True}})
    monkeypatch.setenv('SERVER_MONITOR_AUTH_HASH', monitor_app.hash_password('second-env-pass'))
    second_env, _ = monitor_app.init_auth({'auth': {'enabled': True}})
    assert first_env['credential_version'] != second_env['credential_version']

    monkeypatch.delenv('SERVER_MONITOR_AUTH_HASH')
    monkeypatch.setenv('SERVER_MONITOR_AUTH_PASSWORD', 'stable-plain-env-pass')
    first_plain, _ = monitor_app.init_auth({'auth': {'enabled': True}})
    second_plain, _ = monitor_app.init_auth({'auth': {'enabled': True}})
    assert first_plain['password_hash'] != second_plain['password_hash']
    assert first_plain['credential_version'] == second_plain['credential_version']
    assert first_plain['credential_version'] != first_plain['password_hash']
    monkeypatch.setenv('SERVER_MONITOR_SECRET_KEY', 'different-test-secret')
    changed_secret, _ = monitor_app.init_auth({'auth': {'enabled': True}})
    assert first_plain['credential_version'] != changed_secret['credential_version']


def test_legacy_session_without_credential_version_is_rejected(client):
    with client.session_transaction() as browser_session:
        browser_session['auth_user'] = TEST_USERNAME
    assert client.get('/api/servers').status_code == 401


def test_login_session_contains_only_opaque_credential_version(client):
    assert _do_login(client).status_code == 302
    with client.session_transaction() as browser_session:
        values = list(browser_session.values())
        assert browser_session['auth_credential_version']
        assert monitor_app.AUTH_STATE['password_hash'] not in values
        assert TEST_PASSWORD not in values


def test_generated_password_session_survives_unchanged_restart(tmp_path, monkeypatch, client):
    monkeypatch.setattr(monitor_app, 'AUTH_STATE', dict(monitor_app.AUTH_STATE))
    monkeypatch.setattr(monitor_app, 'AUTH_LOCAL_PATH', str(tmp_path / 'generated-auth.json'))
    monkeypatch.setenv('SERVER_MONITOR_SECRET_KEY', monitor_app.app.secret_key)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_HASH', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_PASSWORD', raising=False)
    cfg = {'auth': {'enabled': True, 'username': TEST_USERNAME}}
    first_state, generated = monitor_app.init_auth(cfg)
    assert generated
    monitor_app.AUTH_STATE.update(first_state)
    assert _do_login(client, generated).status_code == 302

    restarted_state, second_generated = monitor_app.init_auth(cfg)
    assert second_generated is None
    monitor_app.AUTH_STATE.update(restarted_state)
    assert client.get('/api/servers').status_code == 200


def test_refresh_without_csrf_when_auth_disabled(client, monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    monkeypatch.setitem(monitor_app.SERVERS, 'n2', {'host': '10.0.0.2', 'name': 'N2'})
    monkeypatch.setattr(
        monitor_app, 'collect_server_data',
        lambda sid: {'status': 'offline', 'server_id': sid, 'name': 'N2',
                     'host': '10.0.0.2', 'timestamp': '00:00:00'},
    )
    assert client.post('/api/server/n2/refresh').status_code == 403
    token = _meta_token(client.get('/').get_data(as_text=True))
    assert client.post('/api/server/n2/refresh', headers={'X-CSRF-Token': token}).status_code == 202
    assert client.get('/').status_code == 200


def test_non_ascii_username_can_log_in(client, monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', True)
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'username', '管理员')
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'password_hash', monitor_app.hash_password(TEST_PASSWORD))
    html = client.get('/login').get_data(as_text=True)
    response = client.post('/login', data={
        'username': '管理员',
        'password': TEST_PASSWORD,
        'csrf_token': _form_token(html),
    })
    assert response.status_code == 302
    assert response.headers['Location'].endswith('/')


def test_non_ascii_csrf_token_is_rejected_without_server_error(client, monkeypatch):
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    response = client.post('/api/events/ack', headers={'X-CSRF-Token': '伪造'})
    assert response.status_code == 403


def test_auth_disabled_generates_no_password_file(tmp_path, monkeypatch):
    target = tmp_path / 'auth.json'
    monkeypatch.setattr(monitor_app, 'AUTH_LOCAL_PATH', str(target))
    monkeypatch.delenv('SERVER_MONITOR_AUTH_HASH', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_AUTH_PASSWORD', raising=False)
    monkeypatch.delenv('SERVER_MONITOR_SECRET_KEY', raising=False)
    cfg = {'auth': {'enabled': False, 'username': 'admin',
                    'password_hash': '', 'session_hours': 12}}
    state, generated = monitor_app.init_auth(cfg)
    assert state['enabled'] is False
    assert state['password_hash'] == ''
    assert generated is None
    assert not target.exists()


def test_local_only_config_is_consistent_with_policy(monkeypatch, tmp_path):
    monkeypatch.delenv('SERVER_MONITOR_AUTH_ENABLED', raising=False)
    monkeypatch.setattr(monitor_app, 'DOTENV_PATH', str(tmp_path / 'missing.env'))
    config_file = tmp_path / 'local-config.json'
    config_file.write_text(json.dumps({
        'listen_host': '127.0.0.1', 'auth': {'enabled': False}, 'servers': {},
    }), encoding='utf-8')
    cfg = monitor_app.load_config(str(config_file))
    assert monitor_app.is_loopback_host(cfg['listen_host'])
    assert cfg['auth']['enabled'] is False
    monkeypatch.setitem(monitor_app.AUTH_STATE, 'enabled', False)
    monitor_app.enforce_security_policy(cfg)
