# SSH 信任、测试隔离与工具链验证记录

日期：2026-11-30（Asia/Shanghai）。工作区：`codex/telemetry-reliability`。

## 修改范围

- `monitor_ssh.py`：TOFU 先严格解析全部非空、非注释的信任记录，再加载信任库；解析异常、返回空记录或没有密钥均拒绝。并发首次信任在锁内重读/比较，持久化通过同目录临时文件、fsync 和原子替换完成；持久化成功后才更新客户端信任。
- `tests/test_ssh_trust.py`：覆盖损坏 Base64、截断记录、未知密钥类型、建连前拒绝、同主机换钥、同钥幂等、原子替换失败与并发不同主机。
- `tests/conftest.py` / `tests/test_test_isolation.py`：在收集测试模块前覆盖全部 `SERVER_MONITOR_*`，使用临时空配置、空 `.env`、认证/数据库/known_hosts 路径；模块导入即禁止真实 `SSHClient.connect`，并在每测试前重新安装边界。子进程回归使用不会联网的 sentinel 证明禁止边界早于夹具执行。
- 三份锁从 `requirements*.txt` 和共用 `requirements.constraints.txt` 重新进行 Python 3.10+ universal 解析，包含精确版本、平台/版本标记和 SHA-256。`greenlet==3.5.6` 与 `exceptiongroup==1.3.2` 已纳入约束。
- CI 保留三组系统/Python/Node 组合及独立 Chromium 作业，新增 `node tests/js_reliability.js`。Windows 启动脚本在缺依赖时从运行锁使用 `--require-hashes` 安装；已有依赖不会自动强制重装，README 给出显式同步命令。
- README 同步异步刷新 202 / 完成水位、未知与陈旧指标、历史极值/分段、迁移备份/恢复、health 200/503 和隐藏路径、暂停/后台行为、安装/更新锁及全部回归入口。

## 红灯与修复证据

1. 首次运行 `python -m pytest tests/test_ssh_trust.py tests/test_test_isolation.py -q`：**1 failed, 8 passed**。截断 known_hosts 行未抛异常。
2. 增加未知密钥类型和建连前截断回归后：**3 failed, 8 passed**。检查本机 Paramiko 5.1.0 实现确认：`HostKeys.load()` 会跳过解析返回 `None` 的记录，不能单独承担严格验证。
3. 增加逐行预验证后：**11 passed**。
4. 新增导入阶段 SSH 禁止边界回归：先见 **1 failed, 2 passed**；失败由安全 sentinel 抛出，无实际 DNS/SSH 请求。将禁止函数提前至 conftest 模块导入后：信任 + 隔离 **12 passed**。

## 本地最终测试

解释器：`D:/xuan/Apps/Anaconda/python.exe`，Python **3.14.6**；Paramiko **5.1.0**；uv **0.12.14**。以下命令工作目录均为 `server-monitor`。

```powershell
& 'D:/xuan/Apps/Anaconda/python.exe' -m pytest tests/test_ssh_trust.py tests/test_test_isolation.py tests/test_config.py -q
```

结果：**38 passed in 3.39s**，退出码 **0**。包含 Windows 启动脚本的生效端口冲突退出回归；没有启动正式服务或终止端口占用进程。

`git diff --check` 退出码 **0**，无空白错误；Git 提示运行锁的 LF 会在后续操作中转换为 CRLF，不影响依赖解析。

## 锁文件审计与可再生成性

使用以下形式对三份输入逐一生成：

```text
uv pip compile <input>.txt -c requirements.constraints.txt --universal --python-version 3.10 --generate-hashes --no-annotate --no-header -o <input>.lock.txt
```

随后在临时目录使用相同参数加 `--offline` 再生成，逐字比较成功；临时目录仅保存审计输出，不是新的 Python 环境。每个锁条目的精确版本均与 constraints 匹配，每项均有合法的 SHA-256。

| 锁文件 | 精确版本条目 | SHA-256 数量 | 离线再生成 |
|---|---:|---:|---|
| `requirements.lock.txt` | 17 | 347 | 内容相同 |
| `requirements-dev.lock.txt` | 24 | 406 | 内容相同 |
| `requirements-e2e.lock.txt` | 26 | 494 | 内容相同 |

三个目标安装预演均使用 `--dry-run --require-hashes --only-binary :all:`，并显式指定上述 Conda 解释器；退出码均为 **0**：

| 目标 | 锁 | 结果 |
|---|---|---|
| `--python-version 3.10 --python-platform x86_64-pc-windows-msvc` | dev | Resolved 24 packages |
| `--python-version 3.14 --python-platform x86_64-pc-windows-msvc` | dev | Resolved 21 packages |
| `--python-version 3.14 --python-platform x86_64-unknown-linux-gnu` | e2e | Resolved 22 packages |

这证明锁及条件依赖可按目标解析为二进制安装计划；预演没有安装或卸载包，也不等于已经在三种真实目标运行测试或逐一下载验证全部发行文件。上述锁文件审计与安装预演没有改动项目 `.venv`；后续集成阶段已在项目 `.venv` 使用 `pip install --require-hashes -r requirements-e2e.lock.txt` 完成真实安装，且 `pip check` 通过。

## CI 核对

| 作业 | Python | Node | 内容 |
|---|---|---|---|
| Windows regression | 3.10 | 18 | 开发锁、pip check、pytest、语法、两套 Node 回归 |
| Windows regression | 3.14 | 22 | 同上 |
| Ubuntu regression | 3.14 | 22 | 同上 |
| Ubuntu Chromium | 3.14 | 22 | 浏览器锁、pip check、Chromium 系统依赖、pytest e2e、失败截图/trace |

以 `git ls-remote --refs` 查询各官方 Actions 仓库的精确 tag，均与 CI 中固定 SHA 一致：checkout `v7.0.1` / `3d3c42e5aac5ba805825da76410c181273ba90b1`；setup-python `v7.1.0` / `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0`；setup-node `v7.1.0` / `949feb2413d6458794dcd2491c4babbbce0c15c1`；upload-artifact `v7.0.2` / `cf430e030ddbb5b0abf93d22962f4752f3646cd9`。

上述专项测试与锁文件审计由本子任务直接执行。后续项目集成阶段已记录：完整 pytest **409 passed in 16.72s**，Node 语法、冒烟和 **20 项 reliability 检查通过**，真实 Chromium **10 passed in 14.05s**，项目 `.venv` 的带哈希依赖安装及 `pip check` 通过。完整命令与验收边界见 `IMPLEMENTATION.md`。GitHub Actions 远端矩阵和真实 SSH 集群联调未执行，不声明通过。未提交、推送、合并或重启生产服务。
