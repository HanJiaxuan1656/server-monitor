"""测试进程使用固定鉴权凭据，避免 pytest 生成随机口令或写入项目目录。"""
import base64
import hashlib
import os
import tempfile

TEST_USERNAME = 'admin'
TEST_PASSWORD = 'test-pass-123'

_salt = b'pytest-fixed-salt-000'
_derived = hashlib.pbkdf2_hmac('sha256', TEST_PASSWORD.encode('utf-8'), _salt, 200_000)
_hash = 'pbkdf2_sha256$200000${}${}'.format(
    base64.b64encode(_salt).decode('ascii'),
    base64.b64encode(_derived).decode('ascii'),
)

os.environ.setdefault('SERVER_MONITOR_SECRET_KEY', 'pytest-fixed-secret-key-0000000000')
os.environ.setdefault('SERVER_MONITOR_AUTH_HASH', _hash)
os.environ.setdefault('SERVER_MONITOR_AUTH_ENABLED', 'true')
os.environ.setdefault(
    'SERVER_MONITOR_AUTH_FILE',
    os.path.join(tempfile.gettempdir(), 'server-monitor-test-auth.json'),
)
