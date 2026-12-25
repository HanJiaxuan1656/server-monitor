# 服务器监控中心 · Lab Telemetry

一个面向实验室 GPU 集群的**单机轻量监控仪表盘**：通过 SSH 周期性采集多台 Linux 服务器的 CPU、内存、磁盘、网络、GPU 与在线用户/进程信息，在浏览器中实时展示，并把历史采样与告警事件持久化到 SQLite。

默认按 **本机单人、免登录** 方式运行；需要给局域网其他人访问时，可切换为 **鉴权 + 局域网监听**，并提供完整的登录、CSRF、限流与安全响应头保护。

---

## 目录

- [1. 项目简介](#1-项目简介)
- [2. 功能总览](#2-功能总览)
- [3. 技术架构](#3-技术架构)
- [4. 目录结构](#4-目录结构)
- [5. 快速开始](#5-快速开始)
- [6. 部署方式](#6-部署方式)
- [7. 配置参考](#7-配置参考)
- [8. 安全设计](#8-安全设计)
- [9. HTTP API](#9-http-api)
- [10. 数据存储与告警事件](#10-数据存储与告警事件)
- [11. 前端说明](#11-前端说明)
- [12. 测试](#12-测试)
- [13. 运维与常见问题](#13-运维与常见问题)
- [14. 已知限制与路线图](#14-已知限制与路线图)
- [15. 推送 GitHub 前检查清单](#15-推送-github-前检查清单)
- [16. 许可证](#16-许可证)

---

## 1. 项目简介

### 1.1 它解决什么问题

实验室里往往有多台装了 GPU 的服务器，想知道“哪张卡空着、谁在跑、跑得怎么样、温度是否正常”，常规做法是逐台 SSH 上去敲 `nvidia-smi`、`top`、`df`、`who`。本项目把这些命令封装成一个常驻采集服务，统一在一个网页里呈现：

- 不用逐个登录服务器，就能看到所有节点的实时状态；
- GPU 空闲判定、用户进程、工作目录一屏可见，方便分配机器；
- 高温、磁盘将满、节点掉线会自动留痕，而不是一闪而过；
- 历史数据落盘，可回看 1 / 6 / 24 小时及近 3 / 7 / 15 天趋势与明细表格。

### 1.2 适用场景

| 场景 | 是否适合 |
|---|---|
| 实验室 / 课题组 3～20 台 Linux GPU 服务器 | 适合 |
| 只需要“看状态”，不需要改服务器配置 | 适合 |
| 单人本机查看 | 默认模式，开箱即用 |
| 局域网多人查看 | 支持，需开启鉴权 |
| 大规模生产集群、完整监控告警体系 | 不适合，建议 Prometheus + Grafana |
| Windows 被监控节点 | 不适合，采集命令依赖 `/proc`、`nvidia-smi`、`w` 等 Linux 工具 |

### 1.3 截图

以下截图来自实际运行页面。图 1～2 为集群总览页，图 3～5 为 205 服务器详情页；图中 IP 地址已做遮蔽。

**图 1：集群总览 — KPI 与节点卡片**

![集群总览 KPI 与节点卡片](docs/screenshots/overview-kpi.png)

顶部为七项集群指标：空闲 GPU、在线节点、节点平均 CPU、活跃终端会话、集群显存水位、网络吞吐与高温 GPU 数。下方按服务器展示 CPU、内存、磁盘 I/O、每卡显存/温度/占用状态；离线节点显示错误原因并自动低频重试。

**图 2：集群总览 — 资源分配速览与警告**

![资源分配速览与警告](docs/screenshots/overview-allocation-alerts.png)

「资源分配速览」支持按实验需求推荐同机 GPU、复制 `CUDA_VISIBLE_DEVICES` 和订阅空闲提醒。下方保留全部空闲卡和用户占用排行，显存按进程实测值归属。「警告」区域按时间倒序展示告警与恢复事件。

**图 3：205 服务器详情 — 实时概览与 GPU 状态**

![205 服务器实时概览与 GPU 状态](docs/screenshots/server-205-detail.png)

顶部为主机名、系统、内核、IP 与运行时长，随后是 CPU、内存、GPU 数量与系统负载。每张 GPU 卡片包含利用率、核心温度、风扇转速、实时功耗、显存占用、最近 60 次采样的算力趋势图，以及正在运行的计算进程。

**图 4：205 服务器详情 — GPU 历史趋势与明细**

![205 服务器历史趋势与 GPU 明细](docs/screenshots/server-205-history.png)

24 小时视图叠加 CPU、内存与 GPU 平均利用率曲线，支持切换时间范围和逐条显隐曲线。下方「近期 GPU 使用明细」按任务列出用户、PID、命令、显存峰值/末次值与持续时长。

**图 5：205 服务器详情 — 在线用户与系统资源**

![205 服务器在线用户与磁盘](docs/screenshots/server-205-users-disk.png)

展示在线终端会话（终端、来源、登录时间、空闲时长、当前任务），以及 CPU、内存、Swap、负载均值、网络速率和磁盘分区使用情况。

---

## 2. 功能总览

### 2.1 实时资源监控

每节点每秒采集一次（可通过 `poll_interval` 调整），展示：

- **CPU**：型号、核心数、使用率、负载均值（1/5/15 分钟）、运行时间；
- **内存**：总量、已用、使用率、Swap；
- **磁盘**：各物理分区的容量、已用、使用率、挂载点；
- **网络**：实时上行/下行速率，基于 `/proc/net/dev` 差值计算；
- **系统**：主机名、操作系统、内核版本、在线时长。

### 2.2 GPU 与进程监控

- 每张 GPU 的型号、利用率、温度、风扇、功耗、显存占用/总量；
- GPU 上运行的计算/图形进程：PID、用户、CPU%、内存%、**完整命令行**与工作目录；
- 按卡聚合的进程用户列表，快速判断“谁占着这张卡”；
- GPU 可分配状态要求没有占用进程（单进程显存小于 `gpu_negligible_proc_mib` 的纯图形进程可忽略），且利用率与显存占用满足 `gpu_free_util_threshold`、`gpu_free_mem_ratio` 两个可配置阈值；
- 利用率、显存和进程采集必须有效才能判为可分配；缺失、`N/A`、非有限数、越界、陈旧数据或进程采集失败均不能进入空闲卡池；
- **算力利用率趋势图**：最近 60 次采样，带横纵坐标轴、时间刻度、网格线与渐变面积；
- **近期 GPU 使用明细**：按「GPU + 实际任务」聚合；利用采集到的进程启动时间、用户变化、观测缺口拆分 PID 复用，同时命令行变化仍合并在同一任务中，展示用户、开始/结束时间、命令与工作目录、显存峰值/末次、持续时长与采样次数；支持 1 小时 / 6 小时 / 24 小时 / 近 3 天 / 近 7 天 / 近 15 天切换，并可切换「时间倒序」与「时长倒序」两种排序；载入的任务全部展示（默认请求上限 100000 条），仅观测到实际运行至少 60 秒的进程才会落库（实时观察任务边界，数据库快照仍按 `storage_interval` 节流），ollama 等反复启停的短进程不会写入数据库。

### 2.3 集群总览与多节点切换

- 顶栏 Tab 展示所有节点，带在线/离线状态徽标；
- `__overview__` 总览页汇总全部节点的 CPU、内存、GPU、网络，并额外提供集群显存水位、集群上下行吞吐、高温 GPU 数三张 KPI；
- 总览页底部有「资源分配速览」：**GPU 选卡助手**、**全部空闲卡**和**用户占用排行**（按卡数和进程实测显存汇总，显存未知时显示未知），下方是可展开的「GPU 资源使用统计」和最近异常事件时间线；
- 每节点卡片同时显示下行与上行速率、每卡显存/温度/占用用户；
- 单机详情页展示该节点的完整指标；
- 节点离线时按 `offline_retry_interval` 低频重试，恢复后自动重新采集静态信息。

#### 选卡与空闲提醒

打开「集群总览 → 资源分配速览 → GPU 选卡助手」。仅配置一台服务器时，助手直接显示在节点详情的 GPU 列表上方。

![GPU 选卡助手：同机双卡筛选与空闲提醒（模拟节点）](docs/screenshots/gpu-advisor.png)

例如，选择 RTX 4090、2 张、每卡至少 20 GiB、连续空闲至少 3 分钟。助手会实时列出满足条件的服务器，每台只选 2 张，**不会把不同服务器的卡拼在一起**。点击首选或备选行的复制按钮，即可得到类似 `CUDA_VISIBLE_DEVICES=1,3` 的环境变量。推荐不预留资源、不执行命令，启动任务前请再次确认。

- **空闲与推荐分开统计。** 空闲依据利用率、显存和进程判定。首次确认空闲从 0 秒起算，只有新采样才会推进计时。占用、进程或清单采集失败、设备标识变化、离线、服务重启、单调时钟回退或采样间隔超过 `max(45, 3 × poll_interval)` 秒都会中断计时。时长保存在采集进程内，不写数据库。
- **推荐门槛。** 连续空闲至少 1 分钟、温度已知且不超过 `gpu_temp_threshold`，再应用用户筛选条件。显存按每张卡总量减已用量计算，1 GiB = 1024 MiB。「全部空闲卡」和节点快捷复制不应用助手的筛选条件，包含观察期的卡，但排除高温和温度未知的卡。
- **排序。** 同一节点优先选剩余显存多的卡，再看温度低、空闲久、卡号小。节点间依次比较入选卡的最低剩余显存、最高温度和最短空闲时间。选择「不限型号」允许混用不同型号。
- **订阅。** 选择提醒频率，点击「开启桌面提醒」并允许浏览器通知。GPU 空闲时只发送桌面通知，不在网页内弹窗。按钮显示「取消提醒」时表示订阅已开启。「只提醒一次」触发后自动结束；若桌面通知发送失败，会明确提示单次订阅已结束，需要重新开启。未授权时仍可手动选卡，但不会开启订阅。
- **持续提醒。** 开启后首次匹配就提醒。之后需要先没有任何匹配，再重新匹配，两次至少间隔 5 分钟。冷却结束时仍满足才补发。一直有卡符合条件时，不会每 5 分钟重复提醒。修改条件前先取消提醒。
- **桌面通知排查。** 浏览器授权后，可点「测试桌面通知」，不影响订阅和冷却。发送失败时，选卡助手在按钮下方显示错误；手动取消会清除旧错误。权限仍有效时，持续订阅会在下次符合规则时再尝试；撤销通知权限会停止订阅并显示停止原因。若测试没有弹窗，请检查浏览器的站点权限，以及系统对该浏览器的通知横幅和勿扰设置。
- **有效范围。** 每个标签页可订阅一组条件，切换节点不丢失，刷新、关闭或退出登录后失效。暂停自动刷新也暂停提醒。订阅期间切到后台仅每 15 秒尝试读取一次节点摘要，浏览器休眠或节流可能延迟提醒。不会发送额外的 SSH 探测。

#### GPU 资源使用统计

在「集群总览 → 资源分配速览」下方展开「GPU 资源使用统计」。只配置一台服务器时，在该节点详情页查看。可选近 **24 小时 / 7 天 / 15 天**，默认覆盖当前配置的所有服务器。按服务器筛选会同时更新两张表；按用户筛选只改变用户排行，不改变整卡数据或进程总数。

- **卡时**：一张 GPU 被占用一小时记为 1 卡时。按服务器和 GPU 编号分别计算，合并同一卡上重叠的进程区间，再跨卡相加。用户排行按用户名合并各节点的数据，同一用户的重叠时段只计一次。两名用户共享一张卡一小时，各计 1 卡时，整卡只计 1 卡时。
- **进程记录**：只统计持续观测至少 60 秒后写入历史的进程。按服务器、GPU 编号、PID 和 `run_id` 区分；一个进程使用两张卡会计两条，并不等于两个训练作业。峰值显存取窗口内单个进程的最大有效读数，不是所有进程显存之和。
- **观测边界**：卡时按查询窗口内首次至末次观测估算。只有一个观测点时保留进程记录，时长计 0；没有已确认进程不代表一直空闲。只统计数据库中仍保留的数据，受采集缺口和 `history_retention_days`（默认 15 天）影响。
- **平均利用率**：对该卡窗口内所有有效采样求算术平均，包含空闲时的 0%，不分摊到用户。无有效采样显示「未知」。最近使用时间指最后一次观测到已确认进程的时间。

面板默认折叠，展开后才读取历史。自动刷新开启且页面可见时，约每分钟更新一次；折叠、暂停或切到后台会取消在途统计请求。读取失败可手动重试，不会每秒重复查询。统计只读 SQLite，不会触发 SSH 探测。

#### 资源分析标签页

点击顶栏的「资源分析」，选择一台服务器和近 **7 天 / 15 天**。从节点详情进入时优先选择该节点。页面按**监控服务所在机器的本地时间**划分自然日，包含今天，截至查询时刻；与总览里按最近 168 / 360 小时统计的滚动窗口不同。

![资源分析：小时热力图、每日用户卡时与占用时间轴（模拟数据）](docs/screenshots/gpu-analysis.png)

- **每小时负载**：切换平均利用率和可分配采样占比。悬停、点选或用方向键移动可查看该小时的有效样本数与覆盖率。点击色块或选中后按回车，下方时间轴切换到对应日期。选择「全部 GPU」时，按有效采样条数加权，而不是直接平均各卡的百分比。
- **可分配采样占比**：`空闲样本数 / (空闲样本数 + 占用样本数)`。这是采集时的空闲判定，不代表还满足选卡助手的温度、连续空闲等推荐条件。只有升级后新写入的样本包含该状态；旧记录仍可分析利用率和进程，不用迁移，不会根据低利用率猜测空闲。
- **有效采样覆盖率**：每张卡每小时按当前 `max(storage_interval, poll_interval)` 划分采样时间槽，分母只计算截至查询时刻的时间槽。同一槽内多次有效读数只增加一次覆盖，利用率与可分配状态分别计算。采样间隔或显卡配置变更后，历史覆盖率仅供参考。覆盖率不足 50% 时显示斜纹或「未知」，未到的时段留白。比较高低时段时，按每天相同小时合并已结束的小时，排除覆盖不足的时段；不足两组或数值完全相同时不作排名。
- **每日用户卡时和占用时间轴**：选择 GPU 会更新全部图表，选择用户只更新该用户的详情、卡时和时间轴。跨午夜的进程按日拆分，同卡同用户重叠区间去重，共享同一卡的不同用户分行展示。点选日期柱查看当天各卡占用，选中时间段可查看起止时间。`—` 表示没有确认记录，单点观测计 0 卡时。时间轴留白不能证明当时空闲。

只有进入分析页才请求历史。切换 GPU、用户、日期或热力图指标不重新查询数据库。页面可见且自动刷新开启时约每分钟更新一次。切换页面、暂停或进入后台会取消在途分析请求；暂停时仍可点「刷新分析」手动读取。所有图表复用 SQLite 数据，不发起新的 SSH 探测。

#### GPU 使用效率

进入「资源分析 → GPU 使用效率」，按所选服务器、GPU 和自然日范围回看以下记录。列表按最后观测时间倒序排列，每页 5 条。下表是默认规则，实际阈值见页面，配置方法见 7.1 节。

**低负载合计**先按规则分别判定，再合并同一张卡上重叠的达标时段。两条规则在同卡分别命中 10:00–10:45 和 10:30–11:00 时，合计为 1 个时段、1 小时，而不是 75 分钟。不同卡分别累计，长时进程不参与合计。各规则下方的明细仍独立计数，不能直接相加。部分规则采样不足时只汇总可判断的结果，全部不足时不显示为零。

| 视图 | 判定条件 | 适用数据 |
|---|---|---|
| 高显存低负载 | 每次采样显存占用 **> 80%** 且整卡利用率 **< 10%**，连续至少 30 分钟 | 含 `mem_pct` 的历史采样 |
| 持续低负载 | 每次采样已用显存 **> 2 GiB** 且整卡利用率 **< 5%**，连续至少 30 分钟 | 默认读取 `mem_used_mib`，不反推旧数据；切换到百分比模式可使用历史 `mem_pct` |
| 长时进程 | 同一 GPU 上同一 PID 和 `run_id` 的已确认进程，在窗口内首末观测相隔至少 24 小时 | 已有的 `gpu_procs` 记录，按卡计数 |

![GPU 使用效率：低负载时段与同期进程（模拟数据）](docs/screenshots/gpu-efficiency.png)

- **连续性**：低负载规则按原始采样逐帧判断，不用小时均值代替。任一条件不满足、所需读数无效、显卡缺失、采样时间不递增，或相邻观测间隔超过 `min(2 × max(storage_interval, poll_interval), max_gap_seconds)` 时中断。只统计首末有效观测之间的时间，不向查询时刻延长。所需读数从未连续有效达到 `low_load_minutes` 时，页面提示采样不足。
- **同期进程**：仅列出该卡上与时段相交的已确认进程，最多预览 3 条用户和 PID。点击「查看时间轴」定位显卡及起始日，在独立轨道用橙色框标出当天的目标时段。即使当天没有已确认进程，仍保留时间刻度和定位框，不虚构用户或卡时。整卡记录展示当天全部已确认用户，长时进程则选中对应用户。跨日记录可继续用日期选择器查看后续日期。
- **用户详情**：在「每日用户卡时」选择用户可查看累计卡时、用过的显卡数量、按卡进程数、单进程峰值显存、最长单次观测和最近使用时间。该筛选不改变整卡历史判断。
- **解读限制**：低负载可能是推理服务等待请求、训练加载数据或调试暂停。整卡利用率无法归因到单个用户；长时进程也不等于浪费。历史时段不代表当前仍在运行，请先在节点详情核对。系统不会自动结束进程或发送额外通知。

### 2.4 历史趋势与数据表

每个服务器详情页底部都有历史区块：

- 支持切换 **1 小时 / 6 小时 / 24 小时 / 近 3 天 / 近 7 天 / 近 15 天**；24 小时及以上区间的横坐标显示「月/日 时:分」，短区间显示「时:分:秒」；
- **带坐标轴的折线图**：X 轴为秒级采集时间，Y 轴为利用率百分比；
- 可逐条隐藏/显示曲线：CPU、内存、GPU 平均利用率；状态在切换时间范围与节点后保留；
- 鼠标悬停显示十字准星与数值浮层；
- 只展示趋势图，不再显示采样明细表格与区间均值/峰值/最低统计；
- 历史接口默认扫描完整时间窗口，再将响应限制在最多 120 点，保留区间首尾及分桶极值；按流式方式保留候选点，内存占用随响应预算变化。每秒落盘一次时，近 3 / 7 / 15 天也不会因 200000 条上限丢掉早期采样。原始采样保留在数据库中，`total` 返回参与抽样的原始点数。显式传入 `limit` 时只取最近的指定条数，并通过 `available_total` 和 `truncated` 披露截断，页面显示截断提示。
- 无效读数为 `null`，曲线在未知点或长采样缺口处断开；分段在抽样前计算，单点读数仍有可见标记。

### 2.5 告警事件

资源指标需连续满足触发条件 5 分钟才记录告警，短时尖峰不会触发；节点离线仍即时记录。默认规则如下：

| 告警 | 触发条件 | 安全恢复条件 |
|---|---|---|
| 节点离线 | SSH 采集失败 | 连续在线 10 分钟 |
| CPU 使用率高 | ≥90% | 连续 ≤85% 达 10 分钟 |
| 内存使用率高 | ≥90% | 连续 ≤85% 达 10 分钟 |
| GPU 利用率高（每卡） | ≥95% | 连续 ≤90% 达 10 分钟 |
| 显存使用率高（每卡） | ≥90% | 连续 ≤85% 达 10 分钟 |
| 网络下行速率高 | ≥100 MiB/s | 连续 ≤80 MiB/s 达 10 分钟 |
| 网络上行速率高 | ≥100 MiB/s | 连续 ≤80 MiB/s 达 10 分钟 |
| GPU 高温（每卡） | >80°C | 连续 ≤78°C 达 10 分钟 |
| 磁盘使用率高（每挂载点） | ≥90% | 连续 ≤85% 达 10 分钟 |

- 所有警告按「服务器 + 告警类型」闩锁：故障期间只告警一次，恢复后再次越界会产生新告警；每张 GPU、每个挂载点和网络两个方向独立计时，不同服务器互不影响；
- 资源告警的超限等待时间由 `alert_trigger_minutes` 配置，默认 5 分钟。从第一次有效超限采样开始，在满 5 分钟后的首个有效超限采样触发；期间任何一次不满足触发条件、缺失/无效采样或节点离线均重新计时。等待时间保存在内存中，服务重启后重新累计；
- 告警描述保留实测读数，例如“GPU0 利用率 100%”，省略末尾“达到 95%”或“超过 80°C”等阈值说明；已有历史事件展示也采用这一格式；
- 触发阈值和各类恢复等待时间可在 `config.json` 配置，字段见 7.1 节。CPU、内存、GPU 利用率、显存、磁盘的安全线为触发线减 5 个百分点（最低 0%），GPU 温度减 2°C，网络为触发线的 80%；
- 指标回到触发线与安全线之间、再次超限或缺失/无效时，重新累计安全恢复时间。未支持的 GPU 指标、缺失的 CPU/内存数据、首次网络采样、网络计数器回退等均不会按占位值 0 推进恢复；
- 告警和恢复状态写入 SQLite，重启后仍保持故障去重；“已读”只影响未读数，不代表指标已恢复；磁盘告警不重复输出控制台日志；
- 顶栏“告警”按钮显示未读数；面板优先展示未读事件，未读超过 2000 条时先展示 2000 条并提示确认后继续查看，确认按当前展示的 ID 提交，全部已读后展示最近 5 条；
- 集群总览的「警告」区域展示全部事件（含已读），不受面板未读筛选影响；时间列显示完整的年/月/日 时:分:秒；
- 告警面板与总览「警告」卡片均设最大高度并内部滚动，事件增多时不会把页面无限撑高；
- 采样、GPU 进程快照和历史事件按 `history_retention_days`（默认 15 天）清理。每个节点的每类故障会保留最近一条未恢复警告，即使已经标为已读。故障恢复后，下一次清理会删除已超期的记录。
- 用户占用排行按进程级实测显存归属统计；显存未知不会伪装成 0。告警接口遇到 SQLite 不可用会返回 503；告警面板会提示暂不可用。切回总览后仍能看到上次成功读取的完整事件列表，包括已读事件。
- 页面暂停或后台标签页不再收到新采样时，基于采样年龄显示数据过期、撤下空闲卡复制入口，并提供详情页手动探测。

### 2.6 安全与可靠性

- 默认绑定 `127.0.0.1`，无需登录；非回环监听必须开启鉴权，否则**启动即拒绝**；
- PBKDF2-SHA256（20 万次迭代）口令哈希 + Flask 签名会话；
- CSRF Token 校验、登录防爆破、刷新接口限流；
- 安全响应头：CSP、`nosniff`、`DENY`、`same-origin`、`no-store`；
- SSH 主机密钥 TOFU 策略，首次信任后原子写入 `known_hosts`，后续变更拒绝；损坏或无法解析的信任记录会阻止连接，写入失败不会覆盖原文件或更新客户端信任；
- 每次采集使用随机 nonce 分隔符，远端输出无法伪造分段标记；
- 每节点独立在途任务 + 看门狗，慢节点不会拖住其他节点；
- 存储故障自动降级为仅内存模式，不影响监控主链路。

### 2.7 界面交互

- 顶栏可切换 1s / 3s / 5s 前端刷新周期、暂停/恢复自动刷新；手动触发即时刷新使用各节点卡片上的「重新探测连接」按钮；
- 暂停时停止全部页面自动请求；进入后台（`document.hidden`）时停止常规轮询，仅已开启的选卡提醒保留低频摘要读取。手动操作仍可用，后端采集持续运行；恢复可见且未暂停后，各相关资源补拉一次；
- 请求超时 8 秒并带重连提示，不会因单个挂起请求永久卡住；
- 浅色设计，顶栏为深色玻璃质感；支持 `prefers-reduced-motion`；
- 全局 `:focus-visible` 焦点环；
- 静态资源带版本参数与 1 小时缓存，更新后自动失效。

---

## 3. 技术架构

### 3.1 技术栈

| 层次 | 技术 |
|---|---|
| 后端 | Python 3、Flask 3、Paramiko 5 |
| WSGI | waitress 3（可选，默认自动启用） |
| 存储 | SQLite（标准库 `sqlite3`，WAL 模式） |
| 前端 | 原生 HTML / CSS / JavaScript，SVG 手绘图表，无前端框架与 CDN |
| 测试 | pytest、Node.js 内置 `vm` + DOM stub、真实 Chromium / Playwright |

### 3.2 模块划分

| 模块 | 行数级别 | 职责 |
|---|---|---|
| `app.py` | ~900 | 配置加载、Flask 路由、安全钩子、采集调度、事件判定、启动入口 |
| `monitor_parser.py` | ~490 | 无状态解析：把 SSH 输出转成结构化指标；可独立测试 |
| `monitor_ssh.py` | ~210 | SSH 命令构建、TOFU 主机密钥策略、按节点连接管理 |
| `monitor_storage.py` | ~1100 | SQLite 采样落盘、事件去重、历史查询、保留期清理 |
| `monitor_analysis.py` | ~100 | GPU 分时统计、采样覆盖率、按用户合并区间与跨日拆分 |
| `monitor_efficiency.py` | ~110 | 整卡低负载时段、同期进程、长时进程与用户详情 |
| `monitor_security.py` | ~200 | 口令哈希、限流器、配置校验、日志装配 |
| `monitor_config.py` | ~140 | 共用配置加载与无认证副作用的启动摘要命令 |
| `templates/` | 3 个文件 | 仪表盘、资源分析与登录页模板 |
| `static/` | 2 个 CSS / 4 个 JS | 仪表盘、选卡提醒、卡时统计与资源分析 |

### 3.3 数据流

```text
浏览器 ──HTTP──> Flask（waitress / Werkzeug）
                      │
                      ├── 后台采集线程（每节点独立在途任务）
                      │       └── Paramiko SSH ──> 被监控服务器
                      │             ├─ 静态信息：hostname / os / CPU 型号
                      │             ├─ 动态信息：/proc、df、net/dev、uptime、who、w
                      │             └─ GPU：nvidia-smi + ps + /proc/<pid>/cwd
                      │
                      ├── 内存缓存：server_cache / history_cache（最近 60 点）
                      │
                      └── SQLite：samples（节流落盘） + events（告警）
```

### 3.4 采集命令与解析

远端执行的是一段组合 shell 脚本，通过形如 `##S:<nonce>:section##` 的标记分段输出。`<nonce>` 每次采集随机生成，解析器只认本次 nonce；即使某个用户的命令行里包含 `##S:...##` 也不会污染分段。

CPU 使用率通过两次读取 `/proc/stat`（间隔 0.15 秒）计算；网络速率通过两次 `/proc/net/dev` 差值计算。解析层专门处理了 `N/A`、`[not supported]`、7 列 `w` 输出、命令行中含管道符等边界情况。

GPU 进程通过 `nvidia-smi -q -x` 的 XML 同时采集计算与图形进程，再按 PID 补充用户、命令行和工作目录。进程列表缺失、解析失败或不完整时，低负载 GPU 显示为未知；已有进程或负载达到占用阈值时仍显示为占用。

### 3.5 调度模型

- `collector_tick()` 每 0.25 秒检查一次；
- 每个节点最多一个在途任务（`_inflight`），完成后才允许提交下一轮；
- 单次采集超时 15 秒；在途超过 45 秒判定卡死，强制关闭该节点 SSH 连接；
- 实时缓存发布后，采样和告警交给独立存储队列；SQLite 锁等待不会阻塞下一次 SSH 探测或把正常节点判为离线。同一节点按观测顺序处理，告警持续时间按采集时的单调时钟计算。
- 离线节点退避到 `offline_retry_interval` 才重试；
- 手动刷新只提交或复用该节点的在途任务，HTTP 立即返回 `202` 和任务编号，随后通过详情接口确认完成；
- SSH 建连使用**按节点互斥锁 + 双重检查**，全局锁只保护字典的短临界区，因此多节点首次建连是并行的。

---

## 4. 目录结构

```text
服务器检测中心/
├── .gitignore                       # 忽略配置、凭据、数据库、日志、虚拟环境
├── README.md                        # 本文件
├── 启动服务器监控.bat                # Windows 一键启动脚本
└── server-monitor/
    ├── app.py                       # 主程序与路由
    ├── monitor_parser.py            # 解析层
    ├── monitor_metrics.py           # 可空指标与有效性公共规则
    ├── monitor_ssh.py               # SSH 与采集命令
    ├── monitor_storage.py           # SQLite 存储
    ├── monitor_analysis.py          # GPU 历史分桶、覆盖率与占用时间轴
    ├── monitor_efficiency.py        # GPU 使用效率与用户详情
    ├── monitor_persistence.py       # 有界后台存储队列与节点内顺序处理
    ├── monitor_gpu_runs.py          # GPU 任务边界识别与 PID 复用拆分
    ├── monitor_security.py          # 安全与配置校验
    ├── monitor_config.py            # 共用配置与启动摘要（仅标准库）
    ├── monitor_launcher.py          # Windows 启动、重启与中文控制台输出
    ├── monitor_process.py           # 核验本项目进程、监听端口与退出事件（仅标准库）
    ├── config.json                  # 本地配置（被 gitignore，需自行创建）
    ├── config.example.json          # 配置模板（提交到仓库）
    ├── .env                         # SSH 密码等敏感值（被 gitignore）
    ├── known_hosts                  # SSH 主机密钥信任记录（被 gitignore）
    ├── monitor.db                   # 运行时 SQLite 数据库（被 gitignore）
    ├── auth.local.json              # 启用鉴权时生成的哈希与会话密钥（被 gitignore）
    ├── requirements.txt             # 运行依赖
    ├── requirements-dev.txt         # 开发/测试依赖
    ├── requirements-e2e.txt         # 浏览器测试依赖
    ├── requirements.constraints.txt # 三份锁共用的版本基线
    ├── requirements.lock.txt        # 运行依赖通用锁，含 SHA-256
    ├── requirements-dev.lock.txt    # 后端/Node 回归依赖通用锁
    ├── requirements-e2e.lock.txt    # 真实 Chromium 回归依赖通用锁
    ├── e2e/                        # Playwright 真实浏览器交互测试
    ├── templates/
    │   ├── index.html               # 仪表盘模板
    │   ├── gpu-analysis.html        # 资源分析模板
    │   └── login.html               # 登录页
    ├── static/
    │   ├── monitor.css              # 样式
    │   ├── gpu-advisor.js           # 同机选卡、空闲提醒和通知权限处理
    │   ├── gpu-analysis.css         # 资源分析与窄屏布局
    │   ├── gpu-analysis.js          # 热力图、卡时趋势与占用时间轴联动
    │   ├── usage-summary.js         # GPU 卡时排行、筛选与按需加载
    │   └── monitor.js               # 前端逻辑与图表
    └── tests/
        ├── conftest.py              # 导入前隔离配置/凭据，禁止真实 SSH
        ├── test_parser.py           # 解析器测试
        ├── test_security.py         # 鉴权、CSRF、限流、启动策略
        ├── test_reliability.py      # 采集调度、超时、分隔符
        ├── test_storage.py          # SQLite、事件与 GPU 进程 API
        ├── test_gpu_analysis.py     # 自然日、有效覆盖与资源分析接口
        ├── test_gpu_usage_summary.py # GPU 卡时、利用率与统计接口
        ├── test_frontend.py         # 静态资源、CSP、Node 检查
        ├── js_smoke.js              # Node + DOM stub 前端冒烟
        └── js_reliability.js        # 未知指标、分段图表、刷新与轮询回归
```

---

## 5. 快速开始

> 如果你打算让 AI 助手代为部署，请先阅读 [AI 部署笔记](docs/AI_DEPLOYMENT_NOTES.md)：其中列出了 AI 需要向用户询问的信息、部署步骤与安全红线。

### 5.1 前置条件

**监控端（运行本项目的机器）：**

- Windows 10/11 或 Linux / WSL；
- Python 3.10+（开发验证环境为 Python 3.14.6）；
- 能 SSH 访问被监控服务器（22 端口可达）；
- 可选：Node.js 18+（仅运行前端测试时需要，开发验证用 Node 22）。

**被监控节点：**

- Linux，SSH 服务可用；
- 核心工具：`hostname`、`uname`、`lscpu`、`nproc`、`df`、`uptime`、`who`、`w`；
- GPU 监控需要 `nvidia-smi` 在 PATH 中；没有 NVIDIA GPU 时页面会显示 `N/A`，不影响其他指标。

### 5.2 克隆与配置

```bash
git clone <你的仓库地址> 服务器检测中心
cd 服务器检测中心
```

仓库里只有 `config.example.json`（`config.json` 被忽略）。首次双击 `启动服务器监控.bat` 会自动复制模板并提示你编辑；也可以手动复制：

```bash
cd server-monitor
cp config.example.json config.json      # Windows 下用 copy
```

编辑 `server-monitor/config.json`，至少填三处：

```json
{
  "ssh": {
    "username": "your_username",
    "password": "",
    "key_filename": "",
    "timeout": 4
  },
  "servers": {
    "node-a": {
      "host": "192.168.1.10",
      "name": "A 服务器",
      "port": 22
    }
  }
}
```

SSH 密码**不要写进 `config.json`**。新建 `server-monitor/.env`：

```dotenv
# server-monitor/.env（不要提交）
SERVER_MONITOR_SSH_PASS=你的SSH密码
```

如果使用 SSH 密钥，把 `ssh.key_filename` 指向私钥路径，`.env` 可以不含密码。

### 5.3 一键启动（Windows）

直接双击项目根目录的 **启动服务器监控.bat**：

- 自动查找 Python：显式环境变量 `SERVER_MONITOR_PYTHON` > 项目 `.venv` > Conda > 系统 Python；
- 检测依赖，缺则执行 `python -m pip install --require-hashes -r requirements.lock.txt`；已有环境可按下方命令显式同步锁定版本；
- 通过共用配置加载器应用配置文件、`.env` 与环境变量，校验实际监听端口；
- 未运行时启动；再次双击时，核对监听进程的实际脚本路径与项目目录，仅重启本项目实例，等待端口释放后再启动；其他程序占用端口或无法核实归属时保留提示并退出，不结束其他程序；
- 启动过程中连续双击会合并操作，避免重复启动。新入口启动的实例先请求正常退出，最多等待 60 秒，包含后台存储队列排空与 GPU 记录刷盘的时间；超时才结束已核实的旧实例。旧版直接运行的 `python app.py` 没有合作退出事件，只能在核实归属后结束该进程；
- 服务监听就绪后自动打开生效端口的本机地址；传入 `--no-browser` 可关闭自动打开。配置校验失败或未取得监听端口时会保留错误提示，等待按键后退出。批处理入口仅包含 ASCII 命令，中文提示由 Python 输出。

想在隔离环境里运行：

```bat
set SERVER_MONITOR_USE_VENV=1
启动服务器监控.bat
```

首次会创建 `server-monitor/.venv` 并安装依赖；之后直接双击脚本即可自动使用这个虚拟环境。

### 5.4 手动启动

```bash
cd server-monitor
python -m venv .venv
.venv\Scripts\activate          # Linux/macOS: source .venv/bin/activate
python -m pip install --require-hashes -r requirements.lock.txt
python -m pip check
python app.py
```

浏览器打开 <http://localhost:5000>。按 `Ctrl+C` 停止，退出时会自动关闭采集线程池与所有 SSH 连接。

`requirements.txt`、`requirements-dev.txt`、`requirements-e2e.txt` 保存维护用版本范围；安装和 CI 使用相应的 `*.lock.txt`。三份锁包含全部传递依赖、环境标记和 SHA-256，基于 Python 3.10+ 做通用解析。运行环境用 `requirements.lock.txt`，pytest / Node 回归用 `requirements-dev.lock.txt`，真实浏览器回归用 `requirements-e2e.lock.txt`。

需要更新依赖时，先有意修改 `requirements.constraints.txt` 的共用版本基线，再用 uv 重新生成全部锁并运行第 12 节的回归；不要手工删掉哈希或只更新其中一份：

```bash
uv pip compile requirements.txt -c requirements.constraints.txt --universal --python-version 3.10 --generate-hashes --no-annotate --no-header -o requirements.lock.txt
uv pip compile requirements-dev.txt -c requirements.constraints.txt --universal --python-version 3.10 --generate-hashes --no-annotate --no-header -o requirements-dev.lock.txt
uv pip compile requirements-e2e.txt -c requirements.constraints.txt --universal --python-version 3.10 --generate-hashes --no-annotate --no-header -o requirements-e2e.lock.txt
```

### 5.5 启动后验证

```bash
curl http://127.0.0.1:5000/api/health
```

典型响应：

```json
{
  "auth_enabled": false,
  "servers": 3,
  "status": "ok",
  "storage": {"enabled": true, "available": true},
  "collector": {"running": true, "last_tick_age_seconds": 0.1},
  "nodes": {"online": 3, "offline": 0, "loading": 0, "stale": 0}
}
```

`/api/health` 是匿名接口：仅在采集线程存活、最近 tick 不超过 5 秒、存储可用、且没有陈旧在线/加载中节点时返回 HTTP `200` / `status: "ok"`，否则返回 `503` / `"degraded"`。`storage.enabled` 表示初始化完成，`storage.available` 还要求数据库可读，且所有发生写入失败的节点都已各自成功写入新采样。启动后有 45 秒首次采样宽限；在线数据新鲜度阈值为 `max(45, 3 * poll_interval)` 秒，使用单调时钟判断。节点离线本身不使健康检查失败。匿名存储状态仅含 `enabled` / `available`，不披露数据库路径，路径只在本机日志/启动横幅中查看。

控制台启动横幅会显示实际 HTTP 服务器（`waitress` 或 `dev`）、监听地址、日志级别、历史存储路径与 SSH 凭据来源。

---

## 6. 部署方式

### 6.1 本机单人（默认，推荐）

保持 `config.json`：

```json
{ "listen_host": "127.0.0.1", "auth": { "enabled": false } }
```

此时只有本机能访问，不需要登录，也不会生成 `auth.local.json`。**这是当前项目的默认交付状态。**

注意：如果这台机器有其他登录账户，或启用了远程桌面/端口转发，那些会话同样能访问该页面。这种场景下建议开启鉴权。

### 6.2 局域网多人访问

必须同时满足两个条件，否则启动策略会直接拒绝：

```json
{
  "listen_host": "0.0.0.0",
  "auth": {
    "enabled": true,
    "username": "admin",
    "session_hours": 12
  }
}
```

启动流程：

1. 首次启动时控制台会打印一次随机初始口令，立即保存；
2. 浏览器访问 `http://<监控机IP>:5000`，自动跳转登录页；
3. 用 `admin` + 初始口令登录，会话保持 12 小时；
4. 如需修改口令：

   ```bash
   python app.py --set-password 你的新口令
   ```

   口令至少 8 位，写入 `auth.local.json`，重启生效。实际生效口令变更后，旧登录会话失效，需重新登录；口令和会话密钥未变时，重启保留有效会话。

Windows 防火墙需放行 5000 端口入站。若使用反向代理且要求安全 Cookie，设置环境变量 `SERVER_MONITOR_COOKIE_SECURE=1`。

> 注意：限流基于 TCP 对端地址。经过反向代理后所有请求看起来都来自代理 IP，因此“按 IP 限流”的粒度会退化为全局；如需精确控制，应在代理层做限流或改造为信任 `X-Forwarded-For`。

### 6.3 反向代理与 HTTPS

本项目本身不提供 HTTPS。推荐用 Nginx / Caddy 在前面终止 TLS，后端仍监听 `127.0.0.1:5000`：

```nginx
server {
    listen 443 ssl;
    server_name monitor.example.local;

    ssl_certificate     /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

配合：

```bash
set SERVER_MONITOR_COOKIE_SECURE=1
```

### 6.4 Linux / WSL 开机自启（systemd 示例）

```ini
[Unit]
Description=Lab Server Monitor
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/lab-monitor/server-monitor
Environment=SERVER_MONITOR_CONFIG=/opt/lab-monitor/server-monitor/config.json
EnvironmentFile=-/opt/lab-monitor/server-monitor/.env
ExecStart=/opt/lab-monitor/server-monitor/.venv/bin/python app.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now server-monitor
sudo journalctl -u server-monitor -f
```

更推荐用 SSH 密钥而不是密码；把 `key_filename` 指向受权限保护的私钥，`.env` 留空即可。

### 6.5 Docker

项目**未附带 Dockerfile 或官方镜像**，因为需要把宿主机的 SSH 私钥/`known_hosts` 挂载进容器。如果确需容器化，可基于 `python:3.12-slim` 安装 `requirements.lock.txt`（加 `--require-hashes`），并把 `config.json`、`.env`、`known_hosts`、数据库目录作为卷挂载。

---

## 7. 配置参考

### 7.1 `config.json` 完整字段

| 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `listen_host` | string | `127.0.0.1` | 监听地址。改为 `0.0.0.0` 时必须同时开启 `auth.enabled` |
| `listen_port` | int | `5000` | 监听端口，范围 1..65535 |
| `server` | string | `auto` | `auto` / `waitress` / `dev`。未安装 waitress 时自动回退开发服务器 |
| `poll_interval` | int | `1` | 后端采样周期（秒），最小 1 |
| `offline_retry_interval` | int | `30` | 离线节点重试间隔（秒），最小 5 |
| `history_size` | int | `60` | 内存中保留的采样点数，最小 10 |
| `storage_path` | string | `""` | SQLite 路径，留空则使用 `server-monitor/monitor.db` |
| `storage_interval` | int/float | `10` | 落盘节流间隔（秒），范围 1..3600 |
| `history_retention_days` | int | `15` | 采样与历史事件保留天数，范围 1..3650。每类故障最近一条未恢复警告保留至恢复 |
| `gpu_free_util_threshold` | number | `10` | GPU 判定为空闲的利用率上限（%） |
| `gpu_free_mem_ratio` | number | `0.05` | GPU 判定为空闲的显存占用比例上限（0..1） |
| `gpu_efficiency` | object | 见下表 | 历史效率分析规则，与实时选卡、告警阈值相互独立 |
| `gpu_negligible_proc_mib` | number | `256` | 可忽略的纯图形进程单进程显存上限（MiB），范围 0..65536；设为 0 表示任何图形进程都算占用 |
| `gpu_temp_threshold` | number | `80` | GPU 高温告警阈值（°C），范围 1..120 |
| `disk_warn_percent` | number | `90` | 磁盘使用率告警阈值（%），范围 1..100 |
| `cpu_warn_percent` | number | `90` | CPU 使用率 ≥ 此值告警，范围 1..100；安全线为阈值减 5 个百分点，最低 0% |
| `memory_warn_percent` | number | `90` | 内存使用率 ≥ 此值告警，范围 1..100；安全线为阈值减 5 个百分点，最低 0% |
| `gpu_util_warn_percent` | number | `95` | 每卡 GPU 利用率 ≥ 此值告警，范围 1..100；安全线为阈值减 5 个百分点，最低 0% |
| `gpu_memory_warn_percent` | number | `90` | 每卡显存使用率 ≥ 此值告警，范围 1..100；安全线为阈值减 5 个百分点，最低 0% |
| `network_warn_mib_s` | number | `100` | 网络下行/上行分别 ≥ 此值告警，单位 MiB/s，必须为正有限数且换算为字节/秒后仍有限；安全线为阈值的 80% |
| `alert_trigger_minutes` | int | `5` | CPU、内存、GPU 利用率、显存、网络、GPU 温度和磁盘连续满足超限条件后才告警的等待分钟数，范围 1..1440；不影响即时离线告警 |
| `offline_recovery_minutes` | int | `10` | 离线告警解锁前需连续在线的分钟数，范围 1..1440 |
| `gpu_temp_recovery_minutes` | int | `10` | GPU 高温告警解锁门（分钟），范围 1..1440；需 ≤ 阈值-2°C 才算正常 |
| `disk_recovery_minutes` | int | `10` | 磁盘告警解锁门（分钟），范围 1..1440；需 ≤ 阈值-5% 才算正常 |
| `cpu_recovery_minutes` | int | `10` | CPU 告警解除前需连续处于安全区的分钟数，范围 1..1440 |
| `memory_recovery_minutes` | int | `10` | 内存告警解除前需连续处于安全区的分钟数，范围 1..1440 |
| `gpu_util_recovery_minutes` | int | `10` | 每卡 GPU 利用率告警解除前需连续处于安全区的分钟数，范围 1..1440 |
| `gpu_memory_recovery_minutes` | int | `10` | 每卡显存告警解除前需连续处于安全区的分钟数，范围 1..1440 |
| `network_recovery_minutes` | int | `10` | 网络告警解除前需连续处于安全区的分钟数，范围 1..1440；上下行共用时长、独立计时 |
| `ssh_host_key_policy` | string | `tofu` | `tofu` / `auto` / `strict`，见 8 节 |
| `ssh.username` | string | `""` | SSH 用户名 |
| `ssh.password` | string | `""` | 建议留空，改用 `.env` 或 SSH 密钥 |
| `ssh.key_filename` | string | `""` | SSH 私钥路径 |
| `ssh.timeout` | number | `4` | 建连/认证超时（秒） |
| `auth.enabled` | bool | `true`（模板为 `false`） | 是否启用登录鉴权 |
| `auth.username` | string | `admin` | 登录账号 |
| `auth.password_hash` | string | `""` | PBKDF2 哈希；非空时优先级高于 `auth.local.json` |
| `auth.session_hours` | int | `12` | 会话有效期（小时） |
| `servers` | object | `{}` | 节点字典，键为节点 ID |

`gpu_efficiency` 是可选对象。未设置的字段沿用默认值；数值使用 JSON 数字，不接受布尔值、数字字符串或未知字段。修改后重启服务，新的规则会用于所选窗口内的全部历史采样，不更改原始数据。

| 字段 | 默认值 | 含义与范围 |
|---|---|---|
| `high_memory_percent` | `80` | 高显存低负载：显存占比须大于此值，0 ≤ 值 < 100 |
| `high_memory_util_below` | `10` | 高显存低负载：整卡利用率须低于此值，0 < 值 ≤ 100 |
| `low_compute_memory_mode` | `"absolute"` | 持续低负载按已用显存 `absolute` 或显存占比 `percent` 判断 |
| `low_compute_memory_mib` | `2048` | `absolute` 模式下已用显存须大于此值，整数 0..1048576 MiB |
| `low_compute_memory_percent` | `10` | `percent` 模式下显存占比须大于此值，0 ≤ 值 < 100 |
| `low_compute_util_below` | `5` | 持续低负载：整卡利用率须低于此值，0 < 值 ≤ 100 |
| `low_load_minutes` | `30` | 两条低负载规则的最短连续时间，整数 1..1440 分钟 |
| `long_run_hours` | `24` | 长时进程的最短观测跨度，整数 1..360 小时，受所选时间窗口限制 |
| `max_gap_seconds` | `120` | 相邻采样允许间隔的上限，整数 1..3600 秒；实际间隔还受两倍采样周期限制 |

例如，混用多种显存容量的显卡时，在 `config.json` 顶层加入 `"gpu_efficiency": {"low_compute_memory_mode": "percent", "low_compute_memory_percent": 12.5}`，即可按每张卡采样时的显存占比是否超过 12.5% 判断持续低负载的显存条件。

`servers` 中每个节点：

| 字段 | 说明 |
|---|---|
| `host` | IP 或主机名，必填 |
| `name` | 页面显示名称，缺省用节点 ID |
| `port` | SSH 端口，默认 22 |

配置在启动时会完整校验：端口范围、阈值范围、节点结构、鉴权与监听组合等；非法配置直接输出 `[配置错误] ...` 并以退出码 1 结束。

已有配置无需补齐新增告警字段，缺省字段自动采用内置默认值；修改配置或更新代码后需重启监控服务生效。网络字段 `rx_bps` / `tx_bps` 的实际单位为字节/秒，告警按 `1 MiB = 1024 × 1024` 字节换算。

### 7.2 环境变量覆盖

优先级：**进程环境变量 > `.env` > `config.json` > 内置默认值**。`.env` 中已存在于进程环境的同名变量不会被覆盖。

| 变量 | 作用 |
|---|---|
| `SERVER_MONITOR_CONFIG` | 指定配置文件路径 |
| `SERVER_MONITOR_HOST` / `SERVER_MONITOR_PORT` | 覆盖监听地址/端口 |
| `SERVER_MONITOR_POLL_INTERVAL` | 覆盖采样周期 |
| `SERVER_MONITOR_SSH_USER` / `SERVER_MONITOR_SSH_PASS` / `SERVER_MONITOR_SSH_KEY` | 覆盖 SSH 凭据 |
| `SERVER_MONITOR_AUTH_ENABLED` / `SERVER_MONITOR_AUTH_USER` / `SERVER_MONITOR_AUTH_SESSION_HOURS` | 覆盖鉴权配置 |
| `SERVER_MONITOR_AUTH_PASSWORD` | 明文口令，启动时转为哈希；不写回文件 |
| `SERVER_MONITOR_AUTH_HASH` | 直接提供 PBKDF2 哈希 |
| `SERVER_MONITOR_SECRET_KEY` | 固定 Flask 会话签名密钥（多实例时需一致） |
| `SERVER_MONITOR_COOKIE_SECURE` | HTTPS 反向代理下设为 `1` |
| `SERVER_MONITOR_ENV_FILE` | 指定 `.env` 路径 |
| `SERVER_MONITOR_AUTH_FILE` | 指定 `auth.local.json` 路径 |
| `SERVER_MONITOR_LOG_LEVEL` / `SERVER_MONITOR_LOG_FILE` | 日志级别与文件 |
| `SERVER_MONITOR_PYTHON` | 启动脚本使用的 Python 解释器 |
| `SERVER_MONITOR_USE_VENV` | 设为 `1` 时启动脚本自动创建/使用 `.venv` |

日志示例：

```bat
set SERVER_MONITOR_LOG_FILE=D:\服务器检测中心\monitor.log
set SERVER_MONITOR_LOG_LEVEL=INFO
```

不设置时日志只输出到控制台。

---

## 8. 安全设计

### 8.1 双模式与启动策略

| 模式 | 配置 | 行为 |
|---|---|---|
| 本机单人 | `127.0.0.1` + `auth.enabled=false` | 免登录，写操作保留 CSRF 校验和限流 |
| 局域网 | `0.0.0.0` + `auth.enabled=true` | 强制登录 + CSRF + 限流 |
| 危险组合 | `0.0.0.0` + `auth.enabled=false` | **拒绝启动** |

### 8.2 鉴权实现

- 口令使用 PBKDF2-HMAC-SHA256，20 万次迭代，带随机盐；
- 比较使用 `hmac.compare_digest`，防止时序侧信道；
- Flask 签名会话：`HttpOnly` + `SameSite=Lax`，HTTPS 下可开 `Secure`；
- 会话保存由密钥派生的凭据版本，不包含口令或口令哈希；生效凭据变更并重启后拒绝旧会话；升级前未携带版本的旧会话需重新登录；
- 首次启动自动生成 16 字符随机口令，仅打印一次；
- 登录失败 8 次/分钟即临时锁定；
- 刷新接口：同 IP 同节点 1 次/2 秒，同 IP 总计 30 次/分钟。

### 8.3 凭据隔离

- SSH 密码放在被 gitignore 覆盖的 `.env`，不进入 `config.json`；
- 口令哈希与会话密钥放在 `auth.local.json`，同样被忽略；
- 主机密钥写入 `known_hosts`，支持三种策略：
  - `tofu`（默认）：首次信任并保存，后续变更拒绝；
  - `strict`：只接受已知主机，未知主机拒绝；
  - `auto`：自动接受任意密钥，仅限可信内网测试环境。

`tofu` 会在同一进程锁内重新读取并核对磁盘信任记录，然后通过同目录临时文件、同步写盘和原子替换保存；并发首次连接不会互相覆盖。文件包含损坏 Base64、截断行或无法识别的密钥类型时会拒绝连接并保留原文件。修复前请通过可信渠道核对主机指纹；不要为绕过错误而删除整个 `known_hosts` 或切换 `auto`。

> 需要说明：`.env` 中的 SSH 密码仍是明文，只是从容易随项目复制的 `config.json` 隔离到了受忽略保护的文件。彻底方案是改用专用只读账号 + SSH 密钥。

### 8.4 HTTP 安全头

所有响应都会带上：

```text
Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'
X-Content-Type-Options: nosniff
X-Frame-Options: DENY
Referrer-Policy: same-origin
Cache-Control: no-store
```

前端 JS/CSS 已拆成静态文件，因此 CSP 不需要 `script-src 'unsafe-inline'`；`style-src` 保留了 `unsafe-inline`，因为图表 SVG 使用内联样式属性。

---

## 9. HTTP API

所有接口默认返回 JSON。启用鉴权时，除 `/login`、`/logout`、`/api/health`、静态资源外均要求登录。两种访问模式下的写操作都需携带 `X-CSRF-Token`（值来自同一会话页面的 `<meta name="csrf-token">`），登录表单也可使用隐藏字段 `csrf_token`。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/` | 仪表盘页面 |
| `GET` | `/login` | 登录页（鉴权关闭时重定向首页） |
| `POST` | `/login` | 表单登录，支持 `next` 跳转 |
| `POST` | `/logout` | 退出登录 |
| `GET` | `/api/health` | 匿名健康检查；健康为 200，降级为 503，不返回数据库路径 |
| `GET` | `/api/servers` | 全部节点摘要。每个 `gpus_brief` 条目含 `idle_seconds`（连续观测的空闲秒数，非空闲或过期为 `null`）和 `recommendation_state`（`ready`、`observing`、`hot`、`temperature_unknown`、`busy` 或 `unknown`） |
| `GET` | `/api/server/<id>` | 单节点完整数据 + 内存历史；`gpus` 中的空闲时长和推荐状态与摘要同口径 |
| `POST` | `/api/server/<id>/refresh` | 提交/复用该节点的异步探测，返回 202、缓存详情和 `refresh` 任务元数据（有限流） |
| `GET` | `/api/history/<id>?hours=24&max_points=120` | SQLite 历史点，`hours` 范围 0.1～720；默认扫描完整窗口。可选 `limit` 限制为最近 1～200000 条原始采样。`max_points` 控制响应点数，默认 120、范围 1～1200；预算允许时保留分桶极值与区间首尾（1 点时保留最新点）。`total` 为参与抽样的原始点数，`available_total` 为完整窗口总点数，`truncated` 表示是否受显式 `limit` 截断；缺省 `limit` 返回 `null`。相同节点、`hours`、`limit` 和 `max_points` 的成功结果缓存 15 秒。 |
| `GET` | `/api/gpu-usage/<id>?hours=24&limit=60000&sort=time` | 在完整时间窗口内按 GPU 和实际任务（`run_id`）聚合，包含用户、首末时间、采样数、峰值与末次显存。`limit` 限制返回的任务组数量（上限 100000）。`sort=time` 按最近结束时间倒序（默认），`sort=duration` 按持续时长倒序。响应包含 `items`、总组数 `total` 和截断标记 `truncated`。相同节点、范围、上限和排序的成功结果缓存 15 秒。 |
| `GET` | `/api/usage-summary?hours=24` | 返回 GPU 资源使用统计，`hours` 范围 0.1～720。可选 `server_id` 限定节点，未知节点返回 `404`；可选 `user` 精确筛选用户排行。相同节点范围、时段的成功结果缓存 15 秒，不因用户名不同而重复读取数据库。 |
| `GET` | `/api/gpu-analysis/<id>?days=7` | 单节点资源分析。`days` 仅支持 7（默认）或 15，其他值返回 `400`。未知节点返回 `404`，存储不可用返回 `503`。按节点、天数和服务端日期缓存成功结果 15 秒，支持 gzip 和 `Server-Timing`。 |
| `GET` | `/api/events?limit=30&unread=1` | 事件列表与未读计数；`limit` 上限 2000，`unread=1` 只返回未读事件 |
| `POST` | `/api/events/ack` | 确认本页显示的告警，请求体为 `{"ids": [1, 2, ...]}`，最多 2000 条正整数 ID；成功返回 `acknowledged` 数量，ID 列表无效返回 400，存储不可用或写入失败返回 503，页面提示失败并保留重试入口 |

`/api/servers` 摘要示例（节选）：

```json
{
  "182": {
    "status": "online",
    "name": "182 服务器",
    "host": "192.168.1.182",
    "timestamp": "16:09:05",
    "hostname": "gpu-node-182",
    "cpu_usage": 23.5,
    "cpu_usage_valid": true,
    "mem_percent": 61.2,
    "mem_percent_valid": true,
    "last_success_ms": 1796026145000,
    "sample_age_seconds": 0.3,
    "stale": false,
    "gpu_total": 4,
    "gpu_free": 2,
    "avg_gpu_util": 47,
    "gpus_brief": [
      {
        "index": 0,
        "name": "RTX 3090",
        "utilization": 98,
        "temperature": 88,
        "memory_used": 21000,
        "memory_total": 24576,
        "utilization_valid": true,
        "memory_valid": true,
        "free": false,
        "allocation_state": "busy",
        "processes_valid": true,
        "proc_users": ["alice"]
      }
    ]
  }
}
```

节点离线时返回 `status: "offline"` 与 `error` 字段；尚未采集到数据时返回 `status: "loading"`。

摘要和详情中的 `processes_valid` 表示该卡进程列表是否完整。采集失败时，进程数显示为“未知”。只采到部分进程时，明细保留可见的记录，用户排行也会提示覆盖不全。功耗、系统负载或进程占用读数为 `NaN` 或无穷大时，详情将该读数返回为 `null`，其他指标继续更新。

指标的真实零与未知值有区别：摘要中的无效标量为 `null` 并带有效性标志；详情保留原始数值和 `*_valid` 标志以兼容现有调用方，读取时必须同时检查标志。GPU 的 `allocation_state` 为 `unknown` / `free` / `busy`；未知或陈旧时 `free: false`，不能仅凭占位零判断空闲。详情和摘要均含 `last_success_ms`、`sample_age_seconds`、`stale`，用于显示上次成功采样时间、样本年龄和陈旧提示。

刷新返回 `202 Accepted` 只表示任务已被接受，不能据此声称数据已经更新。响应及后续 `GET /api/server/<id>` 都包含：

```json
{
  "server_id": "node-a",
  "instance_id": "345d937cbb3746f19e415d3968026ee7",
  "refresh": {"id": 7, "state": "running", "completed_id": 6}
}
```

摘要、详情和探测响应都提供 `instance_id`，每次启动服务时生成。只有同一实例、同一节点的任务编号可以比较。服务重启后，页面会清空上一个实例的缓存并接收新的采样。若重启中断了手动探测，页面会提示重新探测。若最新摘要确认节点离线或原先空闲的 GPU 已不可分配，页面会立即撤下旧详情中的复制按钮，等新详情确认后再开放。

`id` 在每个节点上递增。任务状态包括 `queued`、`running`、`completed`、`timed_out`。从未提交任务时为 `id: 0, state: "idle", completed_id: 0`。已有在途任务会复用同一编号。调用方记录 `instance_id` 和 `id` 后轮询详情。实例发生变化时停止等待旧任务。实例相同时，`completed_id >= 请求编号` 表示探测完成，离线结果也算完成。刷新仍要求有效 CSRF Token，限流返回 `429`，调度不可用返回 `503`。

历史趋势、GPU 使用明细和 GPU 资源使用统计使用相同的时间范围规则，包含起点和查询时刻。查询会先排除超出范围的采样，再做抽样或任务聚合。时间晚于查询时刻的记录不会影响任务数、时长、显存峰值或排序。系统时间回调后，下次读取时会重新查询生成时间晚于当前时间的缓存结果。

GPU 使用明细的汇总只统计已载入任务中有效的显存峰值。全部缺失时显示“峰值显存 未知”，实测最大值为零时显示“峰值显存 0 MiB”。

历史趋势、GPU 使用明细和 GPU 资源使用统计在存储未初始化或读取失败时返回 `503`，页面显示重试按钮。只有查询成功且没有记录时才显示空列表。失败结果不会写入缓存。

`/api/history/<id>` 返回 `{points, total, start_ms, end_ms, sample_interval_ms}` 等元数据。每点包含 `ts_ms`（epoch 毫秒）、可空的 `cpu`、`mem`、`gpu_util_avg`、上下行速率、每卡明细 `gpus`，以及 `segments: {cpu, mem, gpu}`；分段编号为整数，未知点对应 `null`。分段在抽样前计算，读数无效或间隔超过 `3 * max(storage_interval, poll_interval)` 时断开。`start_ms` / `end_ms` 保留请求时间窗口，`sample_interval_ms` 表示当前落盘/采集间隔基准；浏览器直接使用有界响应，不再抽样。

`/api/usage-summary` 返回 `server_id`、`hours`、`user`、查询窗口 `range_start` / `range_end`（epoch 毫秒）、`coverage_note`、`users`、`gpus` 和 `total_tasks`。两张表均按 `gpu_hours` 降序，提供 `task_count` 和 `last_seen`（epoch 毫秒）。`users` 另含 `user`、`peak_process_mem`（MiB）；`gpus` 另含 `server_id`、`gpu_index`、`avg_utilization`（%）。`user` 只筛选 `users`，`gpus` 和 `total_tasks` 始终覆盖所选节点的全部用户。未知显存、利用率和最近使用时间返回 `null`。前端缓存 60 秒，切换用户直接筛选本地结果。

`/api/gpu-analysis/<id>` 返回 `dates`（从早到晚）、`range_start` / `range_end` / `next_midnight_ms`（epoch 毫秒）、`as_of`（服务端时分秒）、`day_lengths_ms`、`sample_interval_ms`、每小时的 `expected_slots` 和各卡 `gpus`。每张卡的 `hours` 按日期、小时排列，含 `util_sum` / `valid`、`free` / `known` 以及 `util_slots` / `state_slots`。`tracks` 与日期一一对应，每个用户有 `duration_ms` 和 `spans`；每段为 `[距当天零点的开始毫秒数, 结束毫秒数, 本地时间标签]`，不返回命令或工作目录。

顶层 `efficiency_rules` 返回生效的分析规则及 `effective_gap_ms`（实际允许的最大采样间隔）。每张卡的 `efficiency` 包含 `high_memory`、`low_compute`、`low_load_summary`、`long_runs` 和 `profiles`。前两项的 `sufficient` 表示至少有一段达到配置时长的连续有效观测，`episodes` 返回各时段的首末时间、持续毫秒数、采样数、平均利用率、最低显存占用 `min_memory`、同期进程记录总数及预览。`high_memory` 的显存单位是百分比；`low_compute` 按配置使用 MiB 或百分比。`low_load_summary` 的 `count` 和 `duration_ms` 是两种低负载规则按卡去重后的时段数和累计毫秒数，需结合两项 `sufficient` 判断是否有足够数据。长时进程和用户详情共用原有按卡、PID 和运行标识聚合的进程记录，不额外查询历史库。

监控 JSON 在客户端接受时使用 gzip 压缩。历史及 GPU 明细的前端范围缓存有效 25 秒，切回已加载范围可直接显示；过期后重新请求，切换节点或范围会取消旧请求。两类接口通过 `Server-Timing` 提供存储、采样或缓存耗时，便于排查性能。

---

## 10. 数据存储与告警事件

数据库默认位于 `server-monitor/monitor.db`，使用 WAL 模式，主要数据表如下，另有 `storage_meta` 记录迁移进度：

**`samples`** — 历史采样

| 列 | 说明 |
|---|---|
| `id` | 自增主键 |
| `server_id` | 节点 ID |
| `ts_ms` | epoch 毫秒时间戳 |
| `cpu` / `mem` | CPU 与内存使用率，无效时为 SQL `NULL` |
| `rx_bps` / `tx_bps` | 上下行速率（字节/秒），无效时为 SQL `NULL` |
| `gpu_json` | 每卡编号、利用率、温度、显存占比、已用显存 `mem_used_mib`（MiB）与 `allocation_state`（`free` / `busy` / `unknown`）。旧记录缺失的字段按未知处理 |
| `gpu_util_avg` | 有效 GPU 利用率的平均值，无有效读数时为 SQL `NULL` |

**`gpu_procs`** — GPU 进程快照

| 列 | 说明 |
|---|---|
| `ts_ms` / `server_id` | 采样时间与节点 |
| `gpu_index` / `pid` | 显卡序号与进程 PID |
| `user` / `type` | 进程用户与类型（compute / graphics） |
| `gpu_mem` | 该进程占用的显存（MiB） |
| `cpu_percent` / `mem_percent` | 进程 CPU / 系统内存占用 |
| `cwd` / `cmd` | 工作目录与完整命令行 |

持续不足一分钟的进程不会写入 `gpu_procs`：采集端记录进程启动时间，写入端按真实经过时间观察任务边界，实际运行满 60 秒才落库（数据库快照仍按 `storage_interval` 节流），短进程直接丢弃；检测到启动时间变化、用户变化或观测缺口时会切分任务，避免 PID 复用串成一条，命令行变化则仍合并在同一任务中。聚合查询按「GPU + PID + `run_id`」分组，命令行取最近一条有效值。

**`events`** — 告警事件

| 列 | 说明 |
|---|---|
| `id` | 自增主键 |
| `ts_ms` | epoch 毫秒时间戳 |
| `server_id` | 节点 ID |
| `level` | `warning` / `info` |
| `kind` | `offline`、`online`、`cpu_usage`、`memory_usage`、`gpu_util_<index>`、`gpu_mem_<index>`、`network_rx`、`network_tx`、`gpu_temp_<index>`、`disk_<mount>` |
| `message` | 事件描述 |
| `acknowledged` | 是否已读 |
| `resolved` | 是否已恢复（与已读状态独立） |

说明：

- 实时采集每秒一次，但默认每 10 秒落盘一条（`storage_interval`），避免数据库写入过于频繁；
- 服务运行时，后台最多 4 个存储线程处理各节点队列，每节点最多积压 120 次观测。极端阻塞导致队列满时会记录日志、丢弃该节点待处理积压并重置 GPU / 告警连续计时，避免无限占用内存或把缺口当作连续运行。实时探测完成不代表该次采样已经落盘；正常退出会限时等待队列处理并尝试刷盘，强制退出或持续存储故障可能丢失积压数据。
- GPU 进程列表暂时采集失败时，短缺口内保留已有候选任务，缺失帧不补写进程记录、不单独推进 60 秒确认；下一次有效采样会重新核对 PID、启动时间、用户与实际观测间隔。有效空列表、节点离线、身份变化和长缺口仍会拆分任务。
- GPU 任务达到 60 秒时，如果写入失败，已确认的快照会暂存在内存中。即使任务随后结束或节点离线，下一次该节点写入时也会重试，正常退出时同样会尝试保存。运行不足 60 秒的任务仍会丢弃。断电、强制退出或退出时存储仍不可用，都可能丢失未写入的数据。
- 启动时清理超期历史数据，运行期间每小时清理一次。每个节点、每种告警类型最近一条未恢复的警告会继续保留。
- 警告类事件按“服务器 + 类型”闩锁：故障期间只记一条；需连续一段时间处于安全区才解锁（每类告警的门单独配置，默认 10 分钟），期间越过安全线或出现缺失/无效读数都会重新计时；解锁状态写入 SQLite（`events.resolved`），因此进程重启后仍不会重复提示；
- 数据库不可用时写入安全降级，页面仍可正常实时刷新；告警写入失败不会把在线节点标为离线，持续越界的告警在存储恢复后会重试。离线警告的解除和恢复在线事件在同一事务中提交，失败后下一次连续在线采样会重试。
- 同一节点的采样及 GPU 进程快照在同一事务中提交，写入失败回滚且不消耗该节点的落盘节流名额；不同节点不共用写入预留；
- 删除 `monitor.db` 不会影响程序运行，下次启动自动重建，但历史数据会丢失。

首次打开旧版数据库时，会先使用 SQLite 一致性备份 API，在数据库同目录创建 `monitor.db.bak-gpu-quality-v1-*`（自定义库名使用对应前缀），备份含 WAL 中已提交的数据；备份失败则不迁移。随后新增 `gpu_util_avg`，按批回填并记录已完成游标，中断后可继续。迁移尚未完成时以 `migration_pending` 标记并阻止启动采集，避免新样本混入未完成的回填；普通存储不可用则仍允许内存监控降级运行。旧版保存的零值保持原样，因为历史记录无法可靠区分真实零和旧占位值；新的无效指标才明确保存为 `NULL`。

升级前仍建议停止服务并单独保存数据库备份、配置和当前程序版本。若需回退，先停止服务，保留当前数据库及同名 `-wal` / `-shm` 文件，再恢复升级前的数据库快照和对应旧程序；不要在运行中覆盖数据库或只拷贝正在写入的主文件。迁移备份不会自动删除，应按自己的保留策略管理。

---

## 11. 前端说明

- `templates/index.html` 引入资源分析模板，并提供 CSRF / 重试间隔 meta 与静态资源引用；
- `static/monitor.css` 使用 CSS 变量管理色彩、圆角、阴影与字重；固定浅色主题；
- `static/monitor.js` 负责标签切换、轮询、局部 DOM 更新、SVG 图表、告警面板与历史视图；
- 静态资源 URL 带 `?v=<启动时间戳>`，缓存 1 小时，代码更新后自动失效；
- 历史图与 GPU 趋势图的坐标轴、网格、tooltip 均为零依赖 SVG 实现，没有引入 Chart.js 或 CDN；
- 请求统一走 `apiFetch`：自动带 CSRF 头、8 秒超时、401 跳登录、403/429 提示；
- 历史图和 GPU 使用明细校验响应所属节点、时间范围及视图版本，切换后的旧响应不会覆盖当前页面；
- 暂停刷新后，实时指标到期会显示“数据已过期”，已加载的历史趋势和 GPU 使用明细仍可查看。前端用单调时钟计算样本年龄，系统时间回拨不会让过期 GPU 重新变成可分配；收到有效新响应后才可恢复。点击“本页已读”后，页面会重新查询告警，忽略操作前尚未返回的查询结果。
- 常规轮询统一受暂停/页面可见性控制；仅开启选卡提醒且未暂停时，后台标签页保留低频摘要请求。手动刷新、重试、已读操作仍可使用，页面暂停不停止服务端采集；
- 图表按实际 epoch 时间定位，未知点和分段变化处断线；不把 `null` 转为零，单点及全未知序列有独立显示状态；
- 每秒刷新采用“签名比对 + 局部更新”，结构不变时不重建整页，避免闪烁。

---

## 12. 测试

```bash
cd server-monitor

# 安装含哈希的测试依赖
python -m pip install --require-hashes -r requirements-dev.lock.txt
python -m pip check

# 后端 + 静态资源集成测试
python -m pytest tests -q

# 前端 Node 冒烟（需要 Node.js）
node tests/js_smoke.js
node tests/js_reliability.js

# JS 语法检查
node --check static/gpu-advisor.js
node --check static/gpu-analysis.js
node --check static/usage-summary.js
node --check static/monitor.js

# 单独复验主机密钥信任与测试环境隔离
python -m pytest tests/test_ssh_trust.py tests/test_test_isolation.py -q
```

真实 Chromium 测试另行安装浏览器依赖；不需要启动正式服务，夹具会以临时配置、临时 SQLite、合成采样和本机随机 HTTP 端口运行：

```bash
python -m pip install --require-hashes -r requirements-e2e.lock.txt
python -m pip check
python -m playwright install chromium
# Linux CI 需同时安装系统库：python -m playwright install --with-deps chromium
python -m pytest e2e -q
```

后端与浏览器测试使用临时配置、空 `.env`、临时认证文件和数据库；pytest 在测试模块导入前安装真实 SSH 禁止边界，单个测试只能以显式 fake 替换。不会读取开发者真实配置或连接真实 SSH 节点。浏览器测试对未捕获运行错误做失败断言，失败截图和 Playwright trace 默认留在该测试的临时目录；设置 `TELEMETRY_E2E_ARTIFACTS` 可指定持久目录，CI 使用 `test-results` 并上传失败证据。

`.github/workflows/ci.yml` 的后端/Node 矩阵为 Windows Python 3.10 / Node 18、Windows Python 3.14 / Node 22、Ubuntu Python 3.14 / Node 22，均安装开发锁、运行 `pip check`、pytest、JS 语法及两套 Node 回归。独立 Ubuntu Python 3.14 / Node 22 作业从浏览器锁安装依赖和 Chromium，运行真实交互测试。本地测试不能代替 GitHub Actions 上的多平台运行结果。

| 测试文件 | 覆盖内容 |
|---|---|
| `test_parser.py` | `N/A`、管道符、7 列 `w`、GPU/进程/网络解析、指标有效性、网络计数器回退与网卡变化 |
| `test_security.py` | 口令哈希、登录、CSRF、限流、启动策略、CLI 改密 |
| `test_reliability.py` | 请求超时、随机分隔符、调度与配置校验 |
| `test_collection_lifecycle.py` | 非阻塞 202 刷新、任务水位、超时隔离、采样新鲜度和健康检查 |
| `test_ssh_trust.py` | 信任库损坏拒绝、并发首次信任、同主机换钥拒绝、原子替换失败保留原文件 |
| `test_test_isolation.py` | 私有空配置、环境与认证路径隔离、模块导入阶段禁止真实 SSH |
| `test_storage.py` | 节流落盘、事件去重、存储故障与恢复、定期清理、完整窗口 GPU 聚合、数据 API |
| `test_storage_quality.py` | 可空指标、事务与节流预留、旧库备份/断点迁移、极值选择与采样分段 |
| `test_history_storage_queries.py` | 窄列查询、选中行才读取 JSON、点数预算与聚合窗口 |
| `test_persistence_queue.py` | 数据库锁与探测隔离、节点内顺序、队列溢出与关闭、按观测时间计算告警门限 |
| `test_config.py` | 共用配置优先级、无副作用配置摘要、Windows 端口冲突退出、新增告警默认值与参数范围 |
| `test_review_regressions.py` | GPU XML 进程与缺失数据、远程 shell PID 提取、取消任务计时隔离、确认告警失败与重试 |
| `test_resource_alerts.py` | CPU/内存/GPU 利用率/显存/网络告警边界、独立闩锁、连续安全恢复、无效采样及存储故障重试 |
| `test_alert_trigger.py` | 连续超限 5 分钟触发、299/300 秒边界、计时中断、逐节点/卡/方向隔离、失败重试 |
| `test_event_formatting.py` | 新旧资源告警文案精简、历史数据保留、离线等其他事件文案不受影响 |
| `test_frontend.py` | 静态资源、CSP、缓存头、模块拆分、Node 检查 |
| `js_smoke.js` | 关键函数、时间格式化、坐标轴、曲线显隐、40 组请求竞态、按节点复制、截断提示 |
| `js_reliability.js` | 未知值、真实时间轴与分段、迟到响应、暂停/隐藏取消与恢复、202 完成水位 |
| `e2e/test_dashboard.py` | 真实 Chromium 下的资源展示、异步刷新、范围切换、暂停/恢复及运行错误检查 |
| `test_gpu_analysis.py`、`e2e/test_gpu_analysis.py` | 按小时采样、跨日去重、低负载边界与缺口、规则配置与同卡去重、长时进程、用户详情、无进程时的时间轴定位、延迟响应、暂停与移动端适配 |
| `test_gpu_usage_summary.py`、`e2e/test_usage_summary.py` | 卡时去重、真实落盘格式、统计窗口、筛选、延迟加载、暂停与失败重试、单节点窄屏布局 |
| `test_gpu_advisor.py`、`e2e/test_advisor_dashboard.py` | 采样连续性、温度保护、同机选卡、复制、模拟桌面通知及后台轮询 |

---

## 13. 运维与常见问题

### 13.1 日常操作

| 操作 | 方法 |
|---|---|
| 启动 | 双击 `启动服务器监控.bat` 或 `python app.py` |
| 停止 | 控制台按 `Ctrl+C`；或关闭启动窗口 |
| 改端口 | 修改 `config.json` 的 `listen_port` |
| 改网页口令 | `python app.py --set-password 新口令`（需开启鉴权） |
| 查看日志 | 设置 `SERVER_MONITOR_LOG_FILE` 后查看文件 |
| 清空历史 | 停止服务后删除 `monitor.db` 及 `-wal` / `-shm` 文件 |
| 增加节点 | 在 `servers` 中新增一项，重启服务 |

### 13.2 FAQ

**页面一直显示“正在连接服务器…”**
检查监控机能否 SSH 到目标 IP:端口；确认 `.env` 中密码正确或密钥路径有效；查看控制台/日志文件里的 `节点 xxx 转为离线` 信息。

**GPU 显示 `N/A` 或没有进程信息**
被监控机器需安装 NVIDIA 驱动并保证 `nvidia-smi` 在 PATH 中。无 GPU 的机器会显示 `N/A`，属于正常降级。

**“最近 N 次采样”不再增长**
内存历史队列上限是 `history_size`（默认 60）；到 60 后数字自然不再增加。该计数已修复为随每秒采集实时更新，到 60 前会递增。

**1 秒采样，但横轴时间看起来一样**
时间刻度已精确到秒（`HH:MM:SS`）。若仍相同，说明当前采样点不足或前端刷新周期被调到了 3s/5s。

**改了口令但不生效**
`config.json` 中 `auth.password_hash` 若非空，优先级高于 `auth.local.json`。可用 `python app.py --hash-password 新口令` 生成哈希后填入配置，或清空配置里的哈希再重启。

**启动报 `[安全策略] 拒绝启动`**
说明监听地址不是回环但鉴权未开启。按 6.2 节同时设置 `listen_host: "0.0.0.0"` 与 `auth.enabled: true`，或把监听改回 `127.0.0.1`。

**启动报 `[配置错误] ...`**
按提示修正 `config.json` 对应字段；常见原因是端口越界、阈值超出范围、节点缺 `host`。

**端口被占用**
一键启动脚本按实际生效端口检查监听。如果已运行的是本目录的监控实例，再次双击会重启它并在就绪后打开浏览器。脚本会核对 Python 进程的实际工作目录、脚本路径和进程创建时间；只有本项目实例才会被停止。其他程序占用端口、无权读取进程信息或归属无法确认时，会保留错误提示并退出；此时请自行调整端口或处理占用程序。

**“1 秒实时”是严格保证吗**
不是硬实时。它是目标采样周期：每个节点独立调度，慢节点不会拖住其他节点；单次采集超时 15 秒，卡死 45 秒会强制断开重连。

---

## 14. 已知限制与路线图

**尚未实现：**

- 资源异常告警的外部通知渠道：邮件、企业微信、钉钉、独立 Windows 通知。当前浏览器桌面通知仅用于主动订阅的 GPU 空闲提醒，不推送异常告警；
- 移动端适配：窄屏下顶栏按钮较挤，告警面板宽度固定 330px；
- 跨全部浏览器和移动设备的 E2E 覆盖：当前真实浏览器回归使用 Chromium，另有 Node DOM stub 与 pytest；
- 官方 Docker 镜像与 Helm Chart；
- 多进程/多实例部署下的共享状态（当前缓存与历史队列在各进程内存独立）。

**明确不打算做：**

- 引入外部字体或 CDN 脚本（CSP 限制且增加依赖）；
- 把后端重构成组件库或微服务架构——对单人实验室场景收益低于风险。

---

## 15. 推送 GitHub 前检查清单

`.gitignore` 已覆盖所有敏感与运行时文件。推送前建议确认：

```bash
# 这些文件应显示为 ignored
git check-ignore -v server-monitor/config.json \
                    server-monitor/.env \
                    server-monitor/known_hosts \
                    server-monitor/monitor.db \
                    server-monitor/auth.local.json \
                    .workbuddy/ \
                    .idea/

# 暂存区不应包含任何敏感文件
git status --short
git diff --cached --name-only
```

另外建议：

1. 把 `config.example.json` 中的占位用户名、示例 IP 保留为非真实值；
2. 若不想在公开仓库里保留个人路径，可删除 `启动服务器监控.bat` 末尾的 `D:\xuan\Apps\Anaconda\python.exe` 兜底项，它只是最后一级查找顺序；
3. 首次提交后，GitHub 仓库页面需要手动设置默认分支与描述；
4. 如希望别人直接一键运行，确认 `config.example.json` 已提交，仓库里**不应该**有 `config.json`。

---

## 16. 许可证

本项目采用 **MIT License**，详见仓库根目录的 [`LICENSE`](LICENSE) 文件。

---

> 维护提示：配置字段变更请同步更新 `config.example.json` 与相关测试；后端或前端结构调整后运行第 12 节的 pytest、两套 Node 回归及真实 Chromium 测试，依赖变更时同步生成全部含哈希锁。
