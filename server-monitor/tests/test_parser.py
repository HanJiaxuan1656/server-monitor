"""server-monitor 后端解析与摘要逻辑单元测试"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as monitor_app


SAMPLE_OUTPUT_FULL = """##S:hostname##
gpu-node-01
##S:os##
Ubuntu 22.04.4 LTS
##S:kernel##
5.15.0-91-generic
##S:cpu_model##
Intel(R) Xeon(R) Gold 6338 CPU @ 2.00GHz
##S:cpu_cores##
64
##S:cpu_stat_prev##
cpu  1000 0 500 8000 500 0 0 0 0 0
##S:uptime##
 13:45:01 up 12 days,  4:20,  2 users,  load average: 4.50, 3.25, 2.10
##S:cpu_stat##
cpu  1400 0 600 8500 500 0 0 0 0 0
##S:loadavg##
4.50 3.25 2.10 3/1024 45678
##S:meminfo##
MemTotal:       131072000 kB
MemFree:         10240000 kB
MemAvailable:    65536000 kB
Buffers:          1024000 kB
Cached:          50000000 kB
SwapTotal:        8388608 kB
SwapFree:         6291456 kB
##S:disk##
/dev/nvme0n1p1  1000000000000  400000000000  600000000000  40% /
/dev/sdb1       2000000000000  500000000000 1500000000000  25% /mnt/data disk
##S:net_dev##
Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets
    lo: 1000000 100 0 0 0 0 0 0 1000000 100 0 0 0 0 0 0
docker0: 500000 50 0 0 0 0 0 0 500000 50 0 0 0 0 0 0
  eth0: 2048000 200 0 0 0 0 0 0 1024000 150 0 0 0 0 0 0
##S:gpu_info##
0, 00000000:17:00.0, NVIDIA A100-PCIE-40GB, 45, [Not Supported], 120.5, 250.0, 20480, 40960, 88
1, 00000000:65:00.0, NVIDIA A100-PCIE-40GB, 34, N/A, 38.0, 250.0, 100, 40960, 0
##S:gpu_procs##
12345, 00000000:17:00.0, 20480
##S:proc_details##
12345|alice|95.4|12.1|/home/alice/work/proj|/bin/sh -c python train.py | tee train.log
##S:who##
alice    pts/0        2026-11-27 09:30 (10.0.0.5)
bob      pts/1        Nov 26 18:05 (10.0.0.8)
##S:w##
alice    pts/0    10.0.0.5         09:30    2.00s  0.50s  0.01s python train.py
bob      pts/1    10.0.0.8         Thu18    1:20m  0.10s  0.02s -bash
##S:end##
"""


def test_parse_full_server_data():
    srv_meta = {'name': '测试节点', 'host': '10.0.0.10'}
    data, static_info, sample = monitor_app.parse_server_data(
        SAMPLE_OUTPUT_FULL,
        'node1',
        server_meta=srv_meta,
        now_mono=100.0,
    )

    assert data['status'] == 'online'
    assert data['hostname'] == 'gpu-node-01'
    assert data['cpu']['cores'] == 64
    # cpu_stat_prev total=10000, idle=8500; cpu_stat total=11000, idle=9000 -> busy=500/1000=50.0%
    assert data['cpu']['usage'] == 50.0
    assert data['cpu']['load_avg'] == [4.5, 3.25, 2.1]

    # /proc/meminfo 精度与 Swap 检查
    assert data['memory']['total'] == 131072000 * 1024
    assert data['memory']['percent'] == 50.0
    assert data['swap']['percent'] == 25.0

    # 含空格挂载点不应被截断
    assert len(data['disks']) == 2
    assert data['disks'][1]['mount'] == '/mnt/data disk'

    # 网络解析应忽略 lo 与 docker0，仅统计 eth0
    assert data['network']['rx_total'] == 2048000
    assert data['network']['tx_total'] == 1024000
    assert data['network']['rx_bps'] == 0.0

    # GPU: 不支持风扇测速的卡应返回 None 而非 0
    assert len(data['gpus']) == 2
    g0, g1 = data['gpus']
    assert g0['fan_speed'] is None
    assert g0['temperature'] == 45
    assert g0['power_draw'] == 120.5
    assert g1['fan_speed'] is None

    # 命令含管道符时 cwd 依然完整
    assert len(g0['processes']) == 1
    proc = g0['processes'][0]
    assert proc['user'] == 'alice'
    assert proc['cwd'] == '/home/alice/work/proj'
    assert proc['command'] == '/bin/sh -c python train.py | tee train.log'

    # 在线用户精准登录时间
    assert len(data['users']) == 2
    assert data['users'][0]['login'] == '11-27 09:30'
    assert data['users'][1]['login'] == '11-26 18:05'

    # 第二次增量采样（省略静态段落，验证静态缓存与网络速率计算）
    delta_output = """##S:uptime##
 13:45:03 up 12 days,  4:20,  2 users,  load average: 4.60, 3.30, 2.12
##S:cpu_stat##
cpu  2000 0 800 8700 500 0 0 0 0 0
##S:loadavg##
4.60 3.30 2.12 3/1024 45680
##S:meminfo##
MemTotal:       131072000 kB
MemFree:         10240000 kB
MemAvailable:    65536000 kB
##S:disk##
##S:net_dev##
  eth0: 4096000 300 0 0 0 0 0 0 2048000 200 0 0 0 0 0 0
##S:gpu_info##
NONE
##S:gpu_procs##
NONE
##S:proc_details##
##S:who##
##S:w##
##S:end##
"""
    data2, _, _ = monitor_app.parse_server_data(
        delta_output,
        'node1',
        server_meta=srv_meta,
        static_info=static_info,
        prev_sample=sample,
        now_mono=102.0,
    )
    assert data2['hostname'] == 'gpu-node-01'
    assert data2['cpu']['cores'] == 64
    # delta total=1000 (12000-11000), delta idle=200 (9200-9000) -> 80.0%
    assert data2['cpu']['usage'] == 80.0
    # rx delta = 2048000 bytes over 2.0s = 1024000.0 B/s
    assert data2['network']['rx_bps'] == 1024000.0
    assert data2['network']['tx_bps'] == 512000.0


def test_parse_users_who_fallback_and_7col_w():
    who_only = ['alice    pts/0        2026-11-27 09:30 (10.0.0.5)']
    users = monitor_app.parse_users([], who_only)
    assert len(users) == 1
    assert users[0]['name'] == 'alice'
    assert users[0]['from'] == '10.0.0.5'
    assert users[0]['login'] == '11-27 09:30'
    assert users[0]['idle'] == '-'
    assert users[0]['what'] == '-'

    w_7col = ['alice    pts/0    10.0.0.5    09:30    1:00    0.05s   0.01s']
    users7 = monitor_app.parse_users(w_7col, who_only)
    assert users7[0]['from'] == '10.0.0.5'
    assert users7[0]['what'] == '-'


def test_meminfo_without_memavailable():
    lines = [
        'MemTotal:       1000 kB',
        'MemFree:         200 kB',
        'Buffers:         100 kB',
        'Cached:          200 kB',
        'SReclaimable:    100 kB',
    ]
    mem, swap = monitor_app.parse_meminfo(lines)
    assert mem['available'] == 600 * 1024
    assert mem['used'] == 400 * 1024
    assert mem['percent'] == 40.0
    assert swap['total'] == 0


def test_gpu_free_and_summarize():
    srv_meta = {'name': '节点A', 'host': '10.0.0.1'}
    cached = {
        'status': 'online',
        'timestamp': '13:50:00',
        'hostname': 'host-a',
        'uptime': 'up 1 day',
        'cpu': {'usage': 12.5, 'cores': 32},
        'memory': {'percent': 40.0, 'used': 100, 'total': 250},
        'network': {'rx_bps': 1234.0, 'tx_bps': 567.0},
        'users': [{'name': 'u1'}],
        'gpus': [
            {
                'index': 0, 'name': 'RTX 4090', 'utilization': 0,
                'temperature': 30, 'memory_used': 10, 'memory_total': 24564, 'processes': [],
            },
            {
                'index': 1, 'name': 'RTX 4090', 'utilization': 95,
                'temperature': 72, 'memory_used': 20000, 'memory_total': 24564,
                'processes': [{'user': 'bob', 'pid': 10}],
            },
        ],
    }
    summary = monitor_app.summarize_server('a', srv_meta, cached)
    assert summary['gpu_total'] == 2
    assert summary['gpu_free'] == 1
    assert summary['gpus_brief'][0]['free'] is True
    assert summary['gpus_brief'][1]['free'] is False
    assert summary['gpus_brief'][1]['proc_users'] == ['bob']


def test_load_config_from_file_and_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / 'cfg.json'
    cfg_file.write_text(json.dumps({
        'listen_host': '127.0.0.1',
        'listen_port': 5050,
        'ssh': {'username': 'u_cfg', 'password': 'p_cfg'},
        'servers': {'n1': {'host': '1.2.3.4', 'name': 'N1'}},
    }), encoding='utf-8')
    monkeypatch.setenv('SERVER_MONITOR_CONFIG', str(cfg_file))
    monkeypatch.setenv('SERVER_MONITOR_PORT', '6060')
    cfg = monitor_app.load_config()
    assert cfg['listen_port'] == 6060
    assert cfg['ssh']['username'] == 'u_cfg'
    assert 'n1' in cfg['servers']


def test_incomplete_output_raises_and_graphics_procs_merged():
    import pytest
    with pytest.raises(ValueError):
        monitor_app.parse_server_data('##S:uptime##\nup 1 day\n', 'n1')

    with pytest.raises(ValueError):
        monitor_app.parse_server_data('', 'n1')

    raw = """##S:uptime##
up 1 day
##S:cpu_stat##
cpu  1000 0 200 8000 0 0 0 0 0 0
##S:meminfo##
MemTotal: 1000 kB
MemAvailable: 500 kB
##S:disk##
/dev/sda1 1000 400 600 40% /
/dev/sda1 1000 400 600 40% /var/lib/docker/overlay2/abc
/dev/loop0 100 100 0 100% /snap/core/1
/dev/sda2 500 100 400 20% /boot/efi
##S:net_dev##
##S:gpu_info##
0, 00000000:17:00.0, RTX 4090, 40, 30, 50, 450, 1000, 24564, 15
##S:gpu_procs##
1001, 00000000:17:00.0, 600, compute
1001, 00000000:17:00.0, 800, graphics
1002, 00000000:17:00.0, 200, graphics
##S:proc_details##
1001|alice|20.0|5.0|/home/alice/app|python train.py
1002|alice|1.0|0.5|/usr/bin|Xorg
##S:who##
##S:w##
##S:end##
"""
    data, _, _ = monitor_app.parse_server_data(raw, 'n1', server_meta={'name': 'N1', 'host': '1.2.3.4'})
    assert len(data['disks']) == 1
    assert data['disks'][0]['mount'] == '/'
    procs = data['gpus'][0]['processes']
    assert len(procs) == 2
    assert procs[0]['pid'] == 1001
    assert procs[0]['gpu_memory'] == 800
    assert procs[0]['type'] == 'compute+graphics'
    assert procs[1]['pid'] == 1002
    assert procs[1]['type'] == 'graphics'


def test_tofu_known_hosts_merges_concurrent_writes(tmp_path):
    kh = tmp_path / 'known_hosts'
    policy = monitor_app.TofuHostKeyPolicy(str(kh))
    k1 = monitor_app.paramiko.RSAKey.generate(1024)
    k2 = monitor_app.paramiko.RSAKey.generate(1024)

    c1 = monitor_app.paramiko.SSHClient()
    c2 = monitor_app.paramiko.SSHClient()
    policy.missing_host_key(c1, '10.0.0.1', k1)
    policy.missing_host_key(c2, '10.0.0.2', k2)

    verifier = monitor_app.paramiko.SSHClient()
    verifier.load_host_keys(str(kh))
    assert '10.0.0.1' in verifier.get_host_keys()
    assert '10.0.0.2' in verifier.get_host_keys()

