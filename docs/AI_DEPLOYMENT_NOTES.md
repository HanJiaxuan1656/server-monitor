# AI 部署笔记（供外部用户与 AI 助手使用）

本文面向通过 AI 助手部署本项目的其他实验室用户。AI 必须先向用户提问、获得明确回答和确认，再执行任何文件修改、命令或服务启动。文中示例均为占位值，不包含项目作者的真实服务器信息。

## 1. AI 行为约定

1. 先问后做：按第 2 节清单逐项询问，收到明确答复并复述确认后再动手。
2. 不猜测：不知道的 IP、端口、用户名、口令一律询问用户，不从示例值推断。
3. 最小改动：只创建或修改部署必需的文件，不改动被监控服务器的系统配置，不结束他人进程。
4. 口令不回显：密码、密钥、Web 登录口令不要写入聊天记录、README 或 `config.json`；需要代写 `.env` 时先征得用户同意，写完后只说明"已写入"，不输出明文。
5. 提交通知：如果用户要求把仓库改动提交到 Git，先展示将提交的文件清单，确认后再执行；永远不提交忽略列表中的文件。

## 2. 向用户收集的信息

| 编号 | 信息 | 用途 | 示例 / 默认值 | 必填 |
|---|---|---|---|---|
| 1 | 监控端操作系统 | 选择启动方式 | Windows 10/11 或 Linux/WSL | 是 |
| 2 | Python 版本 | 前置条件 | 3.10+ | 是 |
| 3 | 节点清单 | 填 `servers` | 节点 ID、显示名、IP/域名、SSH 端口、GPU 型号 | 是 |
| 4 | SSH 用户名 | 填 `ssh.username` | `<your_username>` | 是 |
| 5 | SSH 认证方式 | 决定凭据存放位置 | 密码写入 `.env`，或私钥路径写入 `ssh.key_filename` | 是 |
| 6 | SSH 密码 / 私钥路径 | 建立 SSH 连接 | 由用户单独提供，不写入 `config.json` | 按认证方式 |
| 7 | 监听地址与端口 | 填 `listen_host` / `listen_port` | 本机 `127.0.0.1:5000`；局域网 `0.0.0.0` | 是 |
| 8 | 是否开启 Web 鉴权 | 安全策略 | 非回环监听必须开启，用户名为 `admin` | 是 |
| 9 | 历史保留天数 | 填 `history_retention_days` | 15 | 否 |
| 10 | 采样周期 | 填 `poll_interval` | 1 秒 | 否 |

AI 可以直接把下面这段发给用户填写：

```text
请提供以下信息，我再开始部署：
1) 监控端是 Windows 还是 Linux？Python 版本是多少？
2) 要监控哪些服务器？每台给出：节点 ID、显示名称、IP 或域名、SSH 端口、是否有 NVIDIA GPU。
3) SSH 用户名是什么？使用密码登录还是私钥登录？
   - 密码登录：请明确告诉我"密码由我自己写入 .env"，或单独提供以便我代写（我不会回显）。
   - 私钥登录：请给出私钥文件路径。
4) 只在本机看，还是局域网其他人也要访问？
   - 局域网访问时必须设置 Web 登录用户名和密码。
5) 网页端口用 5000 吗？历史数据保留多少天？
```

## 3. 前置条件检查

监控端：

- Windows 10/11 或 Linux / WSL；
- Python 3.10+，可用 `python --version` 检查；
- 能 SSH 访问被监控节点的 22 端口；
- 可选：Node.js 18+，仅运行前端测试时需要。

被监控节点：

- Linux，SSH 服务可用；
- 需要 `hostname`、`uname`、`lscpu`、`nproc`、`df`、`uptime`、`who`、`w`；
- GPU 监控需要 `nvidia-smi` 在 PATH 中；没有 NVIDIA GPU 时页面显示 `N/A`，不影响其他指标。

连通性检查示例（把占位值替换为用户实际信息）：

```bash
python --version
ssh -p 22 <your_username>@192.168.1.10 echo ok
```

## 4. 部署步骤

### 4.1 获取代码

```bash
git clone <仓库地址> 服务器检测中心
cd 服务器检测中心
```

### 4.2 生成配置文件

仓库中只有 `config.example.json`，`config.json` 被 git 忽略，需要自行创建：

```bash
cd server-monitor
cp config.example.json config.json      # Windows 下用 copy
```

按用户回答编辑 `server-monitor/config.json`，重点是 `ssh`、`servers`、`listen_host` / `listen_port` 和 `auth`。示例：

```json
{
  "listen_host": "127.0.0.1",
  "listen_port": 5000,
  "ssh": {
    "username": "<your_username>",
    "password": "",
    "key_filename": "",
    "timeout": 4
  },
  "auth": {
    "enabled": false,
    "username": "admin",
    "session_hours": 12
  },
  "servers": {
    "node-a": {
      "host": "192.168.1.10",
      "name": "A 服务器",
      "port": 22
    },
    "node-b": {
      "host": "192.168.1.11",
      "name": "B 服务器",
      "port": 22
    }
  }
}
```

`servers` 的键是节点 ID，可自定义；`host` 填 IP 或主机名；`port` 默认 22。需要更多节点时按同样格式追加。

### 4.3 配置 SSH 凭据

密码登录：不要写进 `config.json`。新建 `server-monitor/.env`：

```dotenv
SERVER_MONITOR_SSH_PASS=用户提供的SSH密码
```

私钥登录：把 `ssh.key_filename` 指向私钥路径，`.env` 中不放密码。

### 4.4 启动服务

Windows：双击项目根目录的 `启动服务器监控.bat`。脚本会查找 Python、检查依赖、读取配置与 `.env`，并在检测到端口冲突时提示退出。

Linux / WSL 手动启动：

```bash
cd server-monitor
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

按 `Ctrl+C` 停止。

### 4.5 验证

```bash
curl http://127.0.0.1:5000/api/health
```

正常响应包含 `"status": "ok"`、节点数量和存储状态。浏览器打开 `http://127.0.0.1:<listen_port>`；若配置了局域网监听，用监控机 IP 替换 `127.0.0.1`。

## 5. Web 访问与鉴权

- 本机单人：`listen_host: "127.0.0.1"` + `auth.enabled: false`，免登录。
- 局域网多人：`listen_host: "0.0.0.0"` + `auth.enabled: true`，否则服务拒绝启动。
- 首次启动会在控制台打印一次随机初始口令，需立即保存；修改口令用 `python app.py --set-password 新口令`。
- 登录会话有效期由 `auth.session_hours` 控制；口令实际变更后旧会话失效。
- 所有写操作带 CSRF Token；登录失败有临时锁定；刷新接口有限流。

## 6. 常见问题

| 现象 | 处理 |
|---|---|
| 页面一直"正在连接服务器" | 检查 SSH 端口可达、`.env` 密码或私钥路径正确；看控制台离线日志 |
| GPU 显示 `N/A` | 被监控机器安装 NVIDIA 驱动，保证 `nvidia-smi` 在 PATH 中；无 GPU 属正常降级 |
| 启动报 `[安全策略] 拒绝启动` | 监听地址不是回环时必须同时开启 `auth.enabled` |
| 启动报 `[配置错误]` | 按提示修正端口、阈值或节点 `host` 字段 |
| 端口被占用 | 关闭旧监控窗口或改 `listen_port`；启动脚本不会结束其他进程 |
| 节点离线后恢复慢 | 离线节点按 `offline_retry_interval` 低频重试，默认 30 秒 |

## 7. 安全红线

- 不把 SSH 密码、Web 口令、私钥内容写入 `config.json`、README、聊天记录或提交信息。
- 以下文件已被 `.gitignore` 覆盖，不要强制提交：`server-monitor/config.json`、`server-monitor/.env`、`server-monitor/known_hosts`、`server-monitor/monitor.db`、`server-monitor/auth.local.json`。
- `known_hosts` 使用 TOFU 策略：首次信任并保存主机密钥，后续变更会拒绝连接；如需更严格或更宽松的策略，修改 `ssh_host_key_policy`。
- 不重启、不关闭他人进程，不在被监控服务器上执行部署以外的操作。
- 不要在未获用户确认的情况下执行 `git push`、删除分支或清理历史数据。
