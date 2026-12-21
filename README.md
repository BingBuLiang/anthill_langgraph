# anthill（证据驱动的网络 RCA 原型）

anthill 从故障症状出发，确定调查范围，通过只读查询收集证据，委派 HVA 独立调查，
再根据 REPORT 修订诊断假设。使用 CTBench 回放网络观测。

## 导出本次运行的 Topology Pool

默认不导出。运行时加 `--topology-show`，程序返回时从 SQLite 读取该 Case 的已提交拓扑，保存 `topology_pool.json`。CTBench 输出到本次运行目录。命令会在标准错误中打印文件的路径，标准输出格式不变。

```bash
.venv/bin/python -u scripts/run_ctbench.py --question 37 --topology-show
```

JSON 保留结构、属性和来源引用，不包含原始命令回显。拓扑中的边不代表经验证的实际转发路径。文件可能包含设备名、接口、地址等网络信息，请按内部材料保存。

## 目录和职责

```text
.
├── pyproject.toml                        # Python 版本、CLI 入口和可选 Agent / 开发依赖
├── .env.example                          # 模型与 CTBench 配置
├── configs/
│   └── scenarios/                        # F1 任务输入
├── examples/                             # 自然语言诊断任务示例
├── tests/                                # 单元与集成测试
└── src/anthill/
    ├── __main__.py                       # python -m anthill 的转发入口
    ├── entrypoints/
    │   ├── cli.py                        # doctor、diagnose、resume 命令与 JSON 输出
    │   ├── input.py                      # 读取和校验任务 JSON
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
    ├── evidence/                         # 保存原始观测与证据片段，校验归档、锚点和覆盖范围
    ├── gns3/                             # GNS3 v3 只读适配：客户端、策略、控制台与环境
    ├── infrastructure/agent_backends/    # 线上结构化模型适配器与独立 Agents SDK 工厂
    ├── network/
    │   ├── environment.py                # 只读网络会话契约和采集版本
    │   ├── adapters/                     # 离线测试适配器
    │   ├── gateway.py                    # 只读请求准入与网关
    │   ├── objects.py                    # 网络对象的类型及规范身份
    │   ├── capabilities.py               # 查询能力、参数及回显解释
    │   └── frr.py                        # FRR 命令模板和回显解析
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

### 任务预览与结果恢复

```bash
uv run anthill diagnose --input configs/scenarios/ebgp_evidence_p0_f1.json
uv run anthill resume --state-db <数据库路径> --case-id <Case编号> --diagnosis
uv run anthill resume --state-db <数据库路径> --case-id <Case编号> --export-graphs
```

预览只处理场景输入，恢复和导出只读取已有 SQLite 记录。`--export-graphs` 输出 `cognition_graph.json` 与 `multi_agent_trace.json`，供外部分析工具使用。CTBench 诊断使用 `scripts/run_ctbench.py`。

### Case 初始化与 Scoping 调查

入口只做“解析 → 校验 → 调用应用 → 展示”，不判断 RCA 语义、不读设备、不拼最终答案。

一次 `diagnose` 的初始化顺序是固定的：

```text
Question u
  -> DraftInterpretation  u -> (ĝ?, π̂_u, ω̂, η̂)    # 确定性规则，允许症状为空
  -> 载入回放环境                                   # 可信节点清单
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
节点清单不会变成边：清单中有五台设备，也只得到一个空视图。$\eta$ 里只有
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
通过 Gateway 执行读取并归档原始回显。读取原文窗口时登记可复用的证据片段。Scoping 可引用
已交付的材料提交结构记录，后续诊断按自身权限读取原始证据。初始种子用于提示调查起点，
Case 授权决定可读取设备，实际读取形成调查足迹。Scoping 通过 `query_topology`
查询已有的设备、接口、地址和关系，结合观测调查候选路径，并在 HANDOFF 中说明依据和
未确认的前提。拓扑关系本身不能证明实际转发。

**证据与持久化。** 原始观测和证据片段在 Case 内分别使用 `O1`、`E1` 等稳定编号。搜索只返回定位信息。读取原文后，Host 按实际交付给每个角色的字节范围记录引用权限。版本变化不会删除归档。

请用新路径创建新版 Case。历史 SQLite 及其原始回显使用创建它们的 Anthill 版本查阅。

预览输出里 `effective_policy` 固定是 `PENDING_HOST_RESOLUTION`：$\pi$ 只能在连接实验、
取得可信节点清单后核定，预览阶段不会假装已经授权。`interpretation_state` 固定是
`DETERMINISTIC_ONLY`，`gaps` 列出预览阶段可判定的缺口。

`examples/vrrp_dual_master.json` 只是 **Question 写作示例**，目前没有配套的仿真环境：
它适合用来看任务解释与缺口判定。

`--exclude-fault-target Core_SW_02` 表示“可以读它作对照，但不能把故障归因到它”。
它与禁止读取是两个维度：`excluded_fault_targets` 只影响故障归因，
`denied_read_devices` 才影响读取。

## GNS3 适配、用例实例化与命令下发

`src/anthill/gns3/` 是只读的 GNS3 v3 适配层（`client`、`policy`、`console`、`environment`）：
发现和认证只发 GET，设备命令只经已核定的节点 telnet 控制台发送白名单命令
（VPCS 仅 `show` 系列），原始回显可归档到 `--run-dir`。账号配置写在 `.env`
（参考 `.env.example` 的 `GNS3_*` 与 `ANTHILL_GNS3_*` 变量）。

脚本与只读层分离，写路径使用独立的 provision 客户端：

```bash
# 只读检查与探测（需 GNS3 项目处于 opened 状态）
uv run python scripts/run_gns3.py --check --project <项目名>
uv run python scripts/run_gns3.py --probe <节点名> "show ip" --run-dir <归档目录>

# 从 CTBench 捕获推断拓扑，生成 lab.json（接口描述、LLDP 等）
uv run python scripts/ctbench_to_lab.py --question 37 --output .anthill/gns3/lab.json

# 新建占位骨架项目（不启动设备）
uv run python scripts/provision_gns3.py --lab .anthill/gns3/lab.json --project <项目名> --apply

# 用例实例化：建项目/节点/链路 -> 启动主机 -> 经控制台下发捕获配置 -> 读回校验
uv run python scripts/gns3_case.py instantiate --lab .anthill/gns3/lab.json \
  --project <项目名> --run-dir .anthill/gns3/<实例目录> --apply

# 在已实例化项目里下发只读命令（默认每台主机 show ip，也可显式 DEVICE=COMMAND）
uv run python scripts/gns3_case.py dispatch \
  --instance .anthill/gns3/<实例目录>/instance.json [--command DEVICE=COMMAND]
```

- 实例化把结果写入 `<run-dir>/instance.json`（节点状态、下发命令、观测和归档引用）；
  有节点下发失败或观测未成功时退出码为 2。
- Linux 主机先建为内置 `vpcs` 占位节点，按 `ip_addr.txt` / `ip_route.txt` 生成
  `set pcname`、`ip`、`save` 并通过控制台下发；VPCS 主机名上限 12 字符，超长时跳过改名并记录 warning，提示符仍为 `VPCS>`。
- 网络设备当前只能建为内置 `ethernet_switch` 占位（无 CLI、`console_type=none`），捕获的配置不会假装下发，报告里标记 `not_deployable` / `placeholder_has_no_os` 并保留 `config_source`，待接入真实厂商模板或镜像后扩展。
- 归档依赖 POSIX 目录语义：无法建归档时用 `--no-archive` 只返回观测元数据（不含回显原文）；需要归档时在 WSL/Linux 下用 `--run-dir` 指向 Linux 本机目录。

## 离线检查

```bash
uv run pytest tests/unit/test_entrypoints.py tests/unit/test_evidence_pool.py
```
