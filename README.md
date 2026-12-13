# anthill（证据驱动的网络 RCA 原型）

anthill 从故障症状出发，确定调查范围，通过只读查询收集证据，委派 HVA 独立调查，
再根据 REPORT 修订诊断假设。网络采集支持接入已部署的 Containerlab/FRR 实验。

## 导出本次运行的 Topology Pool

默认不导出。运行时加 `--topology-show`，程序返回时从 SQLite 读取该 Case 的已提交拓扑，保存 `topology_pool.json` 和 `topology_pool.svg`。CTBench 输出到本次运行目录；`anthill` 默认输出到数据库所在目录，也可用 `--graph-dir` 指定。命令会在标准错误中打印两个文件的路径，标准输出格式不变。

```bash
.venv/bin/python -u scripts/run_ctbench.py --question 37 --topology-show
anthill --input scenario.json --execute --live-agents --state-db .anthill/diagnosis/state.sqlite3 --topology-show
```

JSON 保留结构、属性和来源引用，不包含原始命令回显。SVG 用虚线区分报送端点，单独显示已有的身份绑定；图中的边不代表经验证的实际转发路径。文件可能包含设备名、接口、地址等网络信息，请按内部材料保存。

## 目录和职责

```text
.
├── pyproject.toml                        # Python 版本、CLI 入口和可选 Agent / 开发依赖
├── .env.example                          # 模型与本地 Docker、Colima、远程 Docker 的配置
├── configs/
│   ├── containerlab/                     # 实验拓扑和 FRR 配置
│   └── scenarios/                        # F1 任务输入
├── examples/                             # 自然语言诊断任务示例
├── tests/                                # 单元、集成与真实 Containerlab 测试
└── src/anthill/
    ├── __main__.py                       # python -m anthill 的转发入口
    ├── entrypoints/
    │   ├── cli.py                        # doctor、diagnose、resume 命令与 JSON 输出
    │   ├── input.py                      # 读取和校验任务 JSON
    │   └── bootstrap.py                  # 装配实验环境、Case Application、模型和 SQLite
    ├── case/
    │   ├── application.py                # Case 初始化、范围核定及诊断路径装配
    │   ├── orchestration/                # Host 准入、验证委派授权、预算和状态提交
    │   ├── policies/                     # 读权限及故障归因范围策略
    │   ├── context_pack.py               # 将可信上下文、认识和预算汇总给 Agent
    │   ├── sqlite_store.py               # SQLite 领域状态和事务
    │   └── diagnosis_trace.py            # 诊断轮次、验证报告和停止原因的记录与导出
    ├── contracts/                        # Case、Scope、Claim、Evidence、REPORT 等共享契约
    ├── agents/                           # Agent 角色定义、配置校验、提示词与注册表
    ├── diagnosis/
    │   ├── agents/                       # 诊断共用的运行与模型接口
    │   ├── scoping/                      # 解释症状并提出范围与上下文需求
    │   ├── general_diagnosis/            # Supervisor 提出、修订假设并直接委派验证
    │   └── hypothesis_verification/      # 独立调查目标并返回验证报告
    ├── evidence/                         # 解释观测，管理证据账本、覆盖范围及版本适用性
    ├── infrastructure/agent_backends/    # 线上结构化模型适配器与独立 Agents SDK 工厂
    ├── network/
    │   ├── environment.py                # 加载实验配置并建立会话
    │   ├── containerlab.py               # Docker 传输和实验节点发现
    │   ├── adapters/                     # Containerlab 和测试用假采集实现
    │   ├── gateway.py                    # 只读请求准入与网关
    │   ├── objects.py                    # 网络对象的类型及规范身份
    │   ├── capabilities.py               # 查询能力、参数及回显解释
    │   ├── frr.py                        # FRR 命令模板和回显解析
    │   └── lab_smoke.py                  # 实验连接和只读查询冒烟入口
    └── ctbench/                          # CTBench 任务、HTTP 客户端与静态回放会话
```

## 从命令行启动

从仓库根目录执行。项目要求 Python 3.13 或更高版本。

```bash
uv sync
uv run anthill doctor
uv run anthill diagnose --help
uv run anthill resume --help
```

`uv run anthill` 通过 `pyproject.toml` 注册的脚本调用 `entrypoints/cli.py:main`。
`uv run python -m anthill` 和 `uv run python -m anthill.entrypoints.cli` 调用同一个入口。
`input.py` 先校验外部 JSON，执行模式再由 `bootstrap.py` 装配 Case Application。

### 预览与初始化

预览只处理任务输入。加 `--execute` 后连接 [.env 配置指向的实验](#接入已部署的-containerlab-实验)。
以下命令分别运行预览和 Case 初始化。

```bash
uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json --request-device CE

uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json --request-device CE --execute
```

### 启动 L4 模型诊断

安装模型依赖，在 `.env` 中填写 `OPENAI_API_KEY`、提供商所需的 `OPENAI_BASE_URL`
及已部署实验的 Docker 配置。运行时默认使用角色配置中的模型，可用 `--model` 覆盖。

```bash
uv sync --extra agents

uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json \
  --request-device CE --request-device ISP --request-device ORIGIN \
  --protocol-domain bgp --live-agents --execute \
  --case-id case:f1-live --state-db .anthill/f1-live.sqlite3

uv run anthill resume --diagnosis \
  --case-id case:f1-live --state-db .anthill/f1-live.sqlite3 > .anthill/f1-live-trace.json
```

`--live-agents` 需要 `--state-db`。重复运行时使用新的 `--case-id`。
可通过 `--dotenv` 换用其他配置文件。每个 `--request-device` 都是一次设备读取范围请求，
由 Host 核定。导出命令离线读取假设状态、验证报告、证据、预算和停止原因。
`resume` 需要显式指定 `--diagnosis`、`--project-diagnosis` 或 `--export-graphs`。

GDA 通过 `verify_open` 委派 HVA。Host 审查目标并签发精确读取权限。HVA 直接
使用授权并实际交付的材料调查、按需更新 Claim 和 Relation，并返回独立 REPORT。
GDA 结合报告与配置锚点决定完整 RCA 或部分诊断。

## 模型后端

使用 `uv sync --extra agents` 安装 OpenAI SDK。在 `.env` 中设置
`OPENAI_API_KEY` 和 `OPENAI_BASE_URL` 后，通过 `diagnose --live-agents` 启动。
角色定义由 `AgentRoleRegistry` 从 `src/anthill/agents/definitions/`
加载，三个角色和模型后端共享同一个注册表。调查阶段通过 SDK 发送原生工具定义，Scoping 的任务解释使用单次结构化输出。

## 接入已部署的 Containerlab 实验

诊断侧**不部署、不重建、不销毁**拓扑。顺序必须是：先在目标 Engine 上部署实验，
再让诊断入口连接到同一个 Engine。

```bash
# 1. 部署（拓扑由 Containerlab 负责；本仓库不执行这一步）
containerlab deploy -t configs/containerlab/ebgp-evidence-p0/topology_f1.clab.yml

# 2. 首次配置诊断侧
test -f .env || cp .env.example .env
# 编辑 .env：实验名、endpoint、可选的 Engine ID

# 3. 只读冒烟：核对 Engine / 实验名 / 节点清单
uv run python -m anthill.network.lab_smoke

# 4. 读取 BGP 邻居摘要（可选）
uv run python -m anthill.network.lab_smoke --summary
uv run python -m anthill.network.lab_smoke --device CE --route 10.10.10.0/24
```

### `.env` 与代码的对应关系

| 环境变量 | 代码 | 说明 |
| --- | --- | --- |
| `ANTHILL_NETWORK_MODE` | `LabEnvironment.from_env` | 目前只接受 `containerlab`，其他值明确报错 |
| `ANTHILL_CONTAINERLAB_NAME` | 同上 | 必须等于拓扑 YAML 顶层的 `name`，用于匹配 `containerlab=<实验名>` 标签 |
| `ANTHILL_DOCKER_ENDPOINT` | `DockerExecTransport` | `unix:///绝对路径`（含 Colima socket）或 `ssh://server4` |
| `ANTHILL_DOCKER_ENGINE_ID` | `LabEnvironment.connect` | 可选；设置后先 `docker info --format '{{json .ID}}'` 核对，不一致直接失败 |
| `ANTHILL_DOCKER_CLI` | `DockerExecTransport` | 可选；Docker CLI 路径，默认走 `PATH` |

启动时先读取仓库根目录 `.env`，再由进程环境变量覆盖同名键；不需要 `--env-file`。
解析交给 `python-dotenv`（支持 `export`、引号、`${VAR}` 展开）。

### Case 初始化与 Scoping 调查

入口只做“解析 → 校验 → 调用应用 → 展示”，不判断 RCA 语义、不读设备、不拼最终答案。

一次 `diagnose` 的初始化顺序是固定的：

```text
Question u
  -> DraftInterpretation  u -> (ĝ?, π̂_u, ω̂, η̂)    # 确定性规则，允许症状为空
  -> 连接已部署实验                                   # 可信节点清单
  -> ResolvePolicy        π = f(π_host, π̂_u, C_t)   # 真实授权，用户限制只能收窄
  -> [有缺口] ScopingAgent.interpret                 # 自然语言兜底（可选）
  -> TaskContract         K_core = (g, π, ω, η)
  -> InitializeScope      ρ_0 = f(g, η, π)           # 症状驱动，不读 Claim Plan
  -> CaseRecord                                      # 权威外壳
```

自然语言 Question **不要求确定性规则全部解释完**。规则只负责有明确标记的部分
（症状词、字段列表、原因闭集、`exclude / 不要查找故障`），剩下的缺口
（缺症状、对象名绑定不到实验设备、提到格式但没给字段、有约束措辞但没对象、
推断不出协议域、规则给不出症状类型）由 `detect_gaps()` 报告：

- 缺症状是**阻塞**缺口：没有配置 Agent 时直接拒绝，并给出缺口码；
- 其余是提示性缺口：没有 Agent 时只写进 `notes`，不阻止初始化。

Agent 的输出只能补候选，不能扩大授权：`TaskInterpretationProposal` 里没有
`readable_devices` / `allowed_operations` 字段；合并规则对禁止项取并集、
对“只查哪些设备”取交集，所以它无法撤销用户已经声明的排除。
补齐后 Host 会**重新核定**一次策略，不会沿用 Agent 参与前的授权。

端口、缺口判定与合并规则都在 `src/anthill/diagnosis/scoping/`；Host 侧的
调查范围 $\rho_t$ 构造仍在 `src/anthill/case/scoping.py`，两者不共用状态。

任务解释可补充症状标签和经过核定的设备种子。协议未知或症状为 `UNCLASSIFIED` 时，
仍可初始化。Host 将操作者明确指定的协议域与任务推断的协议域合并后写入范围。

**当前拓扑**保存在单一 Topology Pool（`src/anthill/network/context.py`）。`TopologyNode`
保存规范对象身份及当前属性，`TopologyEdge` 通过规范节点 ID 表达类型化连接。对象、关系和属性
各自保留材料来源。图查询投影节点、边和当前适用性，路径搜索使用同一图。

局部视图目前支持六种关系：`REPORTED_CONNECTIVITY`（设备—设备，无向，连接层次未定）、
`PHYSICAL_LINK`（接口—接口，无向）、`VRRP_INSTANCE_ON_INTERFACE`、
`BGP_PEER_CONFIGURED`、`BGP_PEER_ON_DEVICE`、`ROUTE_MAP_BOUND_TO_PEER`（后四种有向）。每种类型的端点
对象类型与方向由 `RELATION_SPECS` 强制，`caveat` 写明它**不**证明什么——报告连接
不证明直连或链路 UP，物理邻接不证明链路 UP，配置邻居不证明会话 `Established`，
策略绑定不证明前缀被拒绝。

**能力边界是透明的四层投影（P0-3）**：知识语义模型能表达的关系类型固定于
`RELATION_SPECS`（含 `VRRP_INSTANCE_ON_INTERFACE` 等），但适配器只注册了
BGP 路由 / 邻居 / 设备配置四类只读操作，**没有** VRRP 或策略求值采集操作。因此
“模型能表达” ≠ “适配器能读” ≠ “策略允许” ≠ “本案例已观察到”。`ContextPack.
capability_transparency` 把这四个面并列呈现（L1 初始化输出同样渲染）：未被列为
`adapter_can_read` 的操作请求在读取授权层被显式 `UNSUPPORTED` 拒绝，被策略拒绝的
以 `PermissionDenied` 拒绝——两者都不会伪装成“查询结果为空”。所以“检测不到
VRRP / 策略”绝不等于“VRRP / 策略不存在”。

`TopologyPool` 保存当前 Case 的一张属性图。节点按规范对象身份去重，边按关系类型和
规范端点去重。同一节点或边可以有多项材料来源，属性各自保留来源。Scoping 经
`submit_topology_update` 提交材料和结构，确定性解析把派生关系写入同一张图。
`query_topology` 使用当前授权和 Evidence 的有效性过滤结果，结构路径的运行状态为
`UNVERIFIED`。尚需核实的线索由 Case Leads 承接。

**关系只从明确的连接陈述与观测派生**（P2-B3：`src/anthill/network/derivation.py`）。
节点清单不会变成边：Containerlab 发现五台设备，也只得到一个空视图。$\eta$ 里只有
`TOPOLOGY_HINT` 参与派生，而且必须能在已发现设备清单里对上：

```text
"A is connected to B"                    -> 1 条 USER_REPORTED 关系
"A, B and C are connected in that order" -> A—B、B—C 两条
"CE, ISP, ORIGIN are all connected"      -> 缺口 AMBIGUOUS_ENDPOINT（不猜配对）
```

设备级陈述的端点是完整的 `DEVICE` 身份（键只有 `device`），关系类型是
`REPORTED_CONNECTIVITY`（`kind=UNSPECIFIED`）——“CE 与 ISP 相连”没有说明是直连、
经交换机还是二层邻接，因此既不是 `PHYSICAL_LINK`，也不是“缺接口名的 `INTERFACE`”。
接口级物理连接使用 `PHYSICAL_LINK`。单侧 LLDP 使用有方向的 `NEIGHBOR_REPORTED`，
保留报告设备和远端局部身份。查询从原始观测和 Evidence 检查采集时间、Epoch 及关系
前提。执行失败、解析缺口或单侧报告的含义分别保留。

范围修订使用 `revise_scope()`。Host 核对 `base_revision` 与 Task 读取授权，
实际扩大调查足迹时保存新版本。故障归因范围仍服从用户排除项。拓扑写入在同一 SQLite
事务内核对 Case、调查范围、当前图和材料依据。

**Scoping 调查与证据交付。** 模型诊断把初始范围和已知关系交给 Scoping。
Scoping 通过原生 Function Calling 请求只读操作。Host 校验范围、权限、参数和预算，
通过 Gateway 执行读取并归档原始回显。解释器保留覆盖声明和证据来源。Scoping 可引用
已交付的材料提交结构记录，后续诊断按自身权限读取原始证据。初始种子用于提示调查起点，
Case 授权决定可读取设备，实际读取形成调查足迹。Scoping 通过 `summary`、`unresolved`
与 `limitations` 交接，保留合法材料和拓扑引用。即时路径查询使用 `query_topology`
的 `FIND_PATH` 模式和 `path_query` 参数。

**上下文包与持久化。** `context_pack` 提供目标、授权、调查范围、关系、
证据摘要、可用能力与剩余预算。初始化模式返回 `CREATED`。
模型诊断使用 `--live-agents`。
任务解释有缺口时，Application 使用独立的结构化模型调用补充任务候选。
`--live-agents --scoping-only` 通过相同的生产管线运行初始 Scoping，持久化交接后结束 Case。

使用 `--state-db` 持久化 Case。查询历史时显式指定模式。

```bash
uv run anthill resume --diagnosis --case-id case:example --state-db .anthill/state.sqlite3
uv run anthill resume --project-diagnosis --case-id case:example --state-db .anthill/state.sqlite3
uv run anthill resume --export-graphs --case-id case:example --state-db .anthill/state.sqlite3
```

请用新路径创建新版 Case。历史 SQLite 及其原始回显使用创建它们的 Anthill 版本查阅。

预览输出里 `effective_policy` 固定是 `PENDING_HOST_RESOLUTION`：$\pi$ 只能在连接实验、
取得可信节点清单后核定，预览阶段不会假装已经授权。`interpretation_state` 固定是
`DETERMINISTIC_ONLY`，`gaps` 列出预览阶段可判定的缺口。

`examples/vrrp_dual_master.json` 只是 **Question 写作示例**，目前没有配套的仿真环境：
它适合用来看任务解释与缺口判定，`--execute` 必须换成一个真有这些节点的实验，
否则 Host 会按“请求了未部署设备”拒绝。


`--exclude-fault-target Core_SW_02` 表示“可以读它作对照，但不能把故障归因到它”。
它与禁止读取是两个维度：`excluded_fault_targets` 只影响故障归因，
`denied_read_devices` 才影响读取。

`--execute` 输出 `CaseRunResult`，包括 Case ID、状态、诊断引用和 ContextPack。
初始化返回 `CREATED`，并给出任务契约与初始范围摘要。模型诊断在
`diagnosis_trace` 中记录假设修订、委派反馈、证据交付、预算与停止原因。

#### 观测快照（config / state epoch）

`connect()` 会固定一个 `LabSnapshot`：`config_epoch = clab:<实验名>:<Engine>`，
`state_epoch = 上述值@<接入时刻>`，成功回显会带上这两个标签。它们让同一个 Case 内的
证据通过 L2 适用性检查，并让不同接入之间的证据因 epoch 不同而不可复用。
它们**不是**从设备读出的配置版本——真实环境若能从设备读到版本，应替换为设备侧版本。

### 三种 endpoint 的部署位置

```bash
# 本机 Linux
ANTHILL_DOCKER_ENDPOINT=unix:///var/run/docker.sock

# 本机 Colima
ANTHILL_DOCKER_ENDPOINT=unix:///Users/YOUR_USER/.colima/default/docker.sock

# 远端：先在 server4 上部署实验，再用 Docker 原生 SSH 传输接入
ANTHILL_DOCKER_ENDPOINT=ssh://server4
```

## 执行链路

```text
ReadRequest
  -> 设备必须在 docker ps 的 containerlab 标签清单中
  -> 固定模板编译 FRR 命令（不接受任意 CLI 文本）
  -> docker inspect：核对实验标签、节点标签、运行状态 -> 容器 ID
  -> docker --host <endpoint> exec <容器 ID> vtysh -d bgpd -c '<固定命令>'
  -> 回显归一化 -> ObservationRecord -> 现有能力解释 / 证据链路
```

FRR 适配层的只读命令模板位于 `src/anthill/network/frr.py`。每条诊断路径还要经过 Host
的能力和范围审查。

| operation | 容器内命令 |
| --- | --- |
| `READ_BGP_PEER_STATUS` | `show bgp vrf default ipv4 unicast summary json` |
| `READ_BGP_ROUTE` | `show bgp vrf default ipv4 unicast <prefix> longer-prefixes json` |
| `READ_BGP_PEER` | `show bgp neighbors <peer> json`（默认 VRF） |
| `READ_DEVICE_CONFIG` | `show running-config bgp` 或 `show running-config`，由 `section` 决定 |

超时、连接失败、命令失败、回显不可识别都记录为执行层失败（`TIMED_OUT` / `FAILED`），
不会被解释为“没有该路由”或“邻居不存在”。

## 测试

```bash
uv sync --extra dev

# 单元测试：endpoint 校验、argv 组装、inspect 身份核对、FRR 回显解析
uv run pytest tests/unit/test_containerlab_transport.py

# 入口层：doctor / 预览 / 输入校验（不需要 Docker 与模型）
uv run pytest tests/unit/test_entrypoints.py

# 集成测试：假 Docker CLI 驱动完整链路（.env -> 发现 -> inspect -> exec -> 证据）
uv run pytest tests/integration/test_containerlab_gateway.py

# 诊断入口端到端：CLI -> Case Application -> GDA → HVA → E–C–H / REPORT → 诊断
uv run pytest tests/integration/test_diagnose_entry.py

# 真实环境：默认跳过，需先部署实验并配置 .env
ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_live_containerlab.py
```

假 Docker CLI 只替换 `docker` 进程本身，argv 组装、超时、状态分类和解析仍然走真实代码。
