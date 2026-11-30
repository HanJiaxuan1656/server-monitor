#!/usr/bin/env python3
"""SSH 连接管理与采集命令构建。"""
import os
import secrets
import stat
import tempfile
import threading

import paramiko

from monitor_parser import safe_int, safe_float

known_hosts_lock = threading.Lock()


# ============ SSH 数据采集命令构建 ============
STATIC_CMD_SNIPPET = r"""
echo "##S:hostname##"; hostname
echo "##S:os##"; grep PRETTY_NAME /etc/os-release 2>/dev/null | cut -d= -f2 | tr -d '"'
echo "##S:kernel##"; uname -r
echo "##S:cpu_model##"; LC_ALL=C lscpu 2>/dev/null | grep -i 'model name' | head -1 | sed 's/.*: *//'
echo "##S:cpu_cores##"; nproc 2>/dev/null
""".strip()

FIRST_CPU_SNIPPET = r"""
echo "##S:cpu_stat_prev##"; head -n 1 /proc/stat 2>/dev/null
sleep 0.15
""".strip()

DYNAMIC_CMD_SNIPPET = r"""
echo "##S:uptime##"; uptime
echo "##S:cpu_stat##"; head -n 1 /proc/stat 2>/dev/null
echo "##S:loadavg##"; cat /proc/loadavg 2>/dev/null
echo "##S:meminfo##"; grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached|SReclaimable|SwapTotal|SwapFree):' /proc/meminfo 2>/dev/null
echo "##S:disk##"; df -B1 --output=source,size,used,avail,pcent,target 2>/dev/null | grep '^/dev' | grep -v loop
echo "##S:net_dev##"; cat /proc/net/dev 2>/dev/null
echo "##S:gpu_info##"; nvidia-smi --query-gpu=index,gpu_bus_id,name,temperature.gpu,fan.speed,power.draw,power.limit,memory.used,memory.total,utilization.gpu --format=csv,noheader,nounits 2>/dev/null || echo "NONE"
echo "##S:gpu_procs##"
c_procs=$(nvidia-smi --query-compute-apps=pid,gpu_bus_id,used_memory --format=csv,noheader,nounits 2>/dev/null)
g_procs=$(nvidia-smi --query-graphics-apps=pid,gpu_bus_id,used_memory --format=csv,noheader,nounits 2>/dev/null)
if [ -n "$c_procs$g_procs" ]; then
  if [ -n "$c_procs" ]; then printf '%s\n' "$c_procs" | sed 's/$/, compute/'; fi
  if [ -n "$g_procs" ]; then printf '%s\n' "$g_procs" | sed 's/$/, graphics/'; fi
else
  echo "NONE"
fi
echo "##S:proc_details##"
if [ -n "$c_procs$g_procs" ]; then
  pids=$(printf '%s\n%s\n' "$c_procs" "$g_procs" | cut -d',' -f1 | tr -d ' ' | grep -E '^[0-9]+$' | sort -u | tr '\n' ',' | sed 's/,$//')
  if [ -n "$pids" ]; then
    LC_ALL=C ps -p "$pids" -o pid=,user:32=,pcpu=,pmem=,args= 2>/dev/null | while read -r p u c m a; do
      [ -z "$p" ] && continue
      cwd=$(readlink "/proc/$p/cwd" 2>/dev/null)
      printf '%s|%s|%s|%s|%s|%s\n' "$p" "$u" "$c" "$m" "$cwd" "$a"
    done
  fi
fi
echo "##S:who##"; LC_ALL=C who 2>/dev/null
echo "##S:w##"; LC_ALL=C PROCPS_USERLEN=32 w -h 2>/dev/null
echo "##S:end##"
""".strip()


def build_collect_cmd(include_static=True, sample_cpu_twice=False, nonce=None):
    """组合采集命令，返回 (命令, 本次随机分隔符 nonce)。"""
    nonce = nonce or secrets.token_hex(8)
    tag = '##S:' + nonce + ':'
    parts = []
    if include_static:
        parts.append(STATIC_CMD_SNIPPET.replace('##S:', tag))
    if sample_cpu_twice:
        parts.append(FIRST_CPU_SNIPPET.replace('##S:', tag))
    parts.append(DYNAMIC_CMD_SNIPPET.replace('##S:', tag))
    return '\n'.join(parts), nonce

def _load_trusted_host_keys(path):
    """A broken trust store is an error, never a new first-trust opportunity."""
    keys = paramiko.HostKeys()
    if os.path.exists(path):
        try:
            # HostKeys.load silently skips truncated and unsupported records.
            # Validate every record first so corruption cannot become TOFU.
            with open(path, 'r') as stream:
                for lineno, line in enumerate(stream, 1):
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    entry = paramiko.hostkeys.HostKeyEntry.from_line(line, lineno)
                    if entry is None or entry.key is None:
                        raise ValueError('Invalid SSH host key at line {}'.format(lineno))
            keys.load(path)
        except Exception as exc:
            raise paramiko.SSHException(
                'Cannot read trusted SSH host keys; verify and repair known_hosts') from exc
    return keys


def _save_host_keys_atomic(keys, path):
    target = os.path.abspath(path)
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.known_hosts-', dir=parent)
    os.close(fd)
    try:
        if os.path.exists(target):
            os.chmod(temporary, stat.S_IMODE(os.stat(target).st_mode))
        keys.save(temporary)
        # Windows requires a writable descriptor for FlushFileBuffers/fsync.
        with open(temporary, 'r+b') as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


class TofuHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """首次连接信任并持久化到 known_hosts，后续变更则拒绝以防中间人攻击。"""

    def __init__(self, known_hosts_path):
        self.known_hosts_path = known_hosts_path

    def missing_host_key(self, client, hostname, key):
        with known_hosts_lock:
            # Another client may have established trust since this client loaded
            # the file. Reload and compare while holding the same write lock.
            host_keys = _load_trusted_host_keys(self.known_hosts_path)
            existing = host_keys.lookup(hostname) or client.get_host_keys().lookup(hostname)
            if existing:
                expected = existing.get(key.get_name())
                if expected is None or expected != key:
                    raise paramiko.BadHostKeyException(
                        hostname, key, expected or next(iter(existing.values())))
            host_keys.add(hostname, key.get_name(), key)
            _save_host_keys_atomic(host_keys, self.known_hosts_path)
            # Do not update the live client until persistence has succeeded.
            client.get_host_keys().add(hostname, key.get_name(), key)


class SSHConnectionManager:
    """按节点管理保活 SSH 连接：全局锁只保护字典，建连按节点互斥。"""

    def __init__(self, config_getter, servers_getter, known_hosts_path, logger):
        self._config = config_getter
        self._servers = servers_getter
        self.known_hosts_path = known_hosts_path
        self.logger = logger
        self.clients = {}
        self.lock = threading.Lock()
        self._generation = 0
        self._server_generations = {}
        self._closed = False
        self._connect_locks = {}
        self._connect_locks_guard = threading.Lock()

    def get_connect_lock(self, server_id):
        with self._connect_locks_guard:
            if server_id not in self._connect_locks:
                self._connect_locks[server_id] = threading.Lock()
            return self._connect_locks[server_id]

    def _resolve_credentials(self, server_id):
        srv = self._servers()[server_id]
        global_ssh = self._config().get('ssh', {})
        username = srv.get('username') or global_ssh.get('username') or ''
        password = srv.get('password') if 'password' in srv else global_ssh.get('password', '')
        key_file = srv.get('key_filename') or global_ssh.get('key_filename') or ''
        timeout = safe_float(srv.get('timeout', global_ssh.get('timeout', 4)), 4.0)
        return {
            'host': srv['host'],
            'port': safe_int(srv.get('port', 22), 22),
            'username': username,
            'password': password,
            'key_filename': os.path.expanduser(key_file) if key_file else None,
            'timeout': timeout,
        }

    def _create_client(self, server_id):
        creds = self._resolve_credentials(server_id)
        policy_mode = str(self._config().get('ssh_host_key_policy', 'tofu')).lower()
        client = paramiko.SSHClient()
        try:
            if policy_mode == 'auto':
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            elif policy_mode == 'strict':
                client.load_system_host_keys()
                trusted = _load_trusted_host_keys(self.known_hosts_path)
                for hostname in trusted:
                    for key_type, key in trusted[hostname].items():
                        client.get_host_keys().add(hostname, key_type, key)
                client.set_missing_host_key_policy(paramiko.RejectPolicy())
            else:
                trusted = _load_trusted_host_keys(self.known_hosts_path)
                for hostname in trusted:
                    for key_type, key in trusted[hostname].items():
                        client.get_host_keys().add(hostname, key_type, key)
                client.set_missing_host_key_policy(TofuHostKeyPolicy(self.known_hosts_path))

            use_keys = bool(not creds['password'] or creds['key_filename'])
            connect_kwargs = {
                'hostname': creds['host'],
                'port': creds['port'],
                'username': creds['username'],
                'timeout': creds['timeout'],
                'banner_timeout': creds['timeout'],
                'auth_timeout': creds['timeout'],
                'allow_agent': use_keys,
                'look_for_keys': use_keys,
            }
            if creds['password']:
                connect_kwargs['password'] = creds['password']
            if creds['key_filename'] and os.path.exists(creds['key_filename']):
                connect_kwargs['key_filename'] = creds['key_filename']
            client.connect(**connect_kwargs)
            transport = client.get_transport()
            if transport:
                transport.set_keepalive(30)
            self.logger.info('节点 %s (%s) SSH 连接已建立', server_id, creds['host'])
            return client
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            raise

    def get_client(self, server_id):
        with self.lock:
            if self._closed:
                raise paramiko.SSHException('SSH connection manager is closed')
            generation = (self._generation, self._server_generations.get(server_id, 0))
            client = self.clients.get(server_id)
            if client:
                transport = client.get_transport()
                if transport and transport.is_active():
                    return client
        with self.get_connect_lock(server_id):
            with self.lock:
                if (self._closed or generation !=
                        (self._generation, self._server_generations.get(server_id, 0))):
                    raise paramiko.SSHException('SSH connection request was cancelled')
                client = self.clients.get(server_id)
                if client:
                    transport = client.get_transport()
                    if transport and transport.is_active():
                        return client
                stale = self.clients.pop(server_id, None)
            if stale:
                try:
                    stale.close()
                except Exception:
                    pass
            new_client = self._create_client(server_id)
            with self.lock:
                cancelled = (self._closed or generation !=
                             (self._generation, self._server_generations.get(server_id, 0)))
                if not cancelled:
                    self.clients[server_id] = new_client
            if cancelled:
                try:
                    new_client.close()
                except Exception:
                    pass
                raise paramiko.SSHException('SSH connection request was cancelled')
            return new_client

    def close(self, server_id):
        with self.lock:
            self._server_generations[server_id] = self._server_generations.get(server_id, 0) + 1
            client = self.clients.pop(server_id, None)
        if client:
            try:
                client.close()
            except Exception:
                pass

    def close_all(self):
        with self.lock:
            self._closed = True
            self._generation += 1
            clients = list(self.clients.values())
            self.clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def reopen(self):
        """Allow a restarted collector to connect without reviving old requests."""
        with self.lock:
            self._closed = False
