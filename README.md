# anthill（证据驱动的网络 RCA 原型）

anthill 从故障症状出发，确定调查范围，通过只读查询收集证据，用 Checker 核验原子命题，
再根据 Finding 修订诊断假设。网络采集支持接入已部署的 Containerlab/FRR 实验。

## 目录和职责

```text
.
├── pyproject.toml                        # Python 版本、CLI 入口和可选 Agent / 开发依赖
├── .env.example                          # 模型与本地 Docker、Colima、远程 Docker 的配置
├── configs/
│   ├── containerlab/                     # 实验拓扑和 FRR 配置
│   └── scenarios/                        # F1 任务输入和开发用验证计划
├── examples/                             # 自然语言诊断任务示例
├── tests/                                # 单元、集成与真实 Containerlab 测试
└── src/anthill/
    ├── __main__.py                       # python -m anthill 的转发入口
    ├── entrypoints/
    │   ├── cli.py                        # doctor、diagnose、resume 命令与 JSON 输出
    │   ├── input.py                      # 读取和校验任务 JSON 与验证计划
    │   └── bootstrap.py                  # 装配实验环境、Case Application、模型和 SQLite
    ├── case/
    │   ├── application.py                # Case 初始化、范围核定及诊断路径装配
    │   ├── discovery*.py                 # 上下文发现、执行租约、持久化和恢复
    │   ├── orchestration/                # Host 准入、验证委派授权、预算和状态提交
    │   ├── policies/                     # 读权限及故障归因范围策略
    │   ├── context_pack.py               # 将可信上下文、Finding 和预算汇总给 Agent
    │   ├── sqlite_store.py               # SQLite 领域状态和事务
    │   └── diagnosis_trace.py            # 诊断轮次、验证报告和停止原因的记录与导出
    ├── contracts/                        # Case、Scope、Claim、Evidence、Finding 等共享契约
    ├── diagnosis/
    │   ├── agents/                       # Agent 角色定义、提示词、注册表及模型接口
    │   ├── scoping/                      # 解释症状并提出范围与上下文需求
    │   ├── general_diagnosis/            # Supervisor 提出、修订假设并直接委派验证
    │   └── hypothesis_verification/      # 将验证目标转成原子命题并返回验证报告
    ├── evidence/                         # 解释观测，管理证据账本、覆盖范围及版本适用性
    ├── infrastructure/agent_backends/    # 线上结构化模型适配器与独立 Agents SDK 工厂
    ├── network/
    │   ├── environment.py                # 加载实验配置并建立会话
    │   ├── containerlab.py               # Docker 传输和实验节点发现
    │   ├── adapters/                     # Containerlab 和测试用假采集实现
    │   ├── gateway.py                    # 只读请求准入与网关
    │   ├── capabilities.py               # 查询能力、参数及回显解释
    │   ├── frr.py                        # FRR 命令模板和回显解析
    │   └── lab_smoke.py                  # 实验连接和只读查询冒烟入口
    ├── verification/
    │   ├── objects.py                    # 可核验对象的类型及规范身份
    │   ├── predicates.py                 # 谓词与 Checker 的注册关系
    │   ├── requirements.py               # 从原子命题推导证据需求
    │   ├── checkers/                     # 确定性命题裁决、Verification Runtime 和 Finding Store
    │   └── semantics/                    # 检查器使用的语义配置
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

### 预览、初始化与 L3 验证

预览只处理任务输入。加 `--execute` 后连接 [.env 配置指向的实验](#接入已部署的-containerlab-实验)。
以下命令分别运行预览、Case 初始化和仓库自带的 L3 验证计划。

```bash
uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json --request-device CE

uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json --request-device CE --execute

uv run anthill diagnose \
  --input configs/scenarios/ebgp_evidence_p0_f1.json \
  --plan configs/scenarios/ebgp_evidence_p0_f1.plan.json \
  --request-device CE --execute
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

`--live-agents` 需要 `--state-db`，与 `--plan` 互斥。重复运行时使用新的 `--case-id`。
可通过 `--dotenv` 换用其他配置文件。每个 `--request-device` 都是一次设备读取范围请求，
由 Host 核定。导出命令离线读取假设状态、验证报告、证据、Finding、预算和停止原因。
`resume --execute` 用于继续未决的上下文发现需求。

Supervisor 直接调用 Verifier。Host 审查目标、约束读取并提交结果，Checker 裁决原子命题。
当前 L4 实时验证覆盖精确 BGP Loc-RIB 前缀和已知邻居会话状态。遇到通告、策略绑定或
策略求值等能力缺口时，诊断可能返回 `ABSTAINED`，并记录已验证的信息和剩余问题。

## 从注册表创建独立 Agents SDK 实例

安装可选依赖 `uv sync --extra agents`。使用仓库根目录的 `.env` 时，设置
`OPENAI_API_KEY` 和 `OPENAI_BASE_URL`，再运行下面的代码。三种角色默认使用
`deepseek-flash`。切换模型时可传入 `registry.blueprint(role_id, model="模型 ID")`。

```python
from dotenv import load_dotenv

from anthill.diagnosis.agents.registry import AgentRoleRegistry
from anthill.infrastructure.agent_backends.openai_agents import OpenAIAgentsFactory

load_dotenv(".env")
registry = AgentRoleRegistry.from_package()
factory = OpenAIAgentsFactory()
scoping = factory.build(registry.blueprint("diagnosis.scoping"))
general = factory.build(registry.blueprint("diagnosis.general"))
verifier = factory.build(registry.blueprint("diagnosis.verifier"))
```

注册表读取 `src/anthill/diagnosis/agents/definitions/` 顶层的 TOML，每份配置通过
`prompt_file` 引用同目录的 Markdown 全文。子目录发布后可通过
`AgentRoleRegistry.from_package(subdirectory="proposed_repair")` 单独加载。
这段代码只构造 SDK 实例。角色预算保存在蓝图中，供执行层设置运行限制。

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

### Case 初始化与上下文发现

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
  -> CaseContext          N_0 提议 -> 带身份的 PENDING 需求
```

自然语言 Question **不要求确定性规则全部解释完**。规则只负责有明确标记的部分
（症状词、字段列表、原因闭集、`exclude / 不要查找故障`），剩下的缺口
（缺症状、对象名绑定不到实验设备、提到格式但没给字段、有约束措辞但没对象、
推断不出协议域、规则给不出症状类型）由 `detect_gaps()` 报告：

- 缺症状是**阻塞**缺口：没有配置 Agent 时直接拒绝，并给出缺口码；
- 其余是提示性缺口：没有 Agent 时只写进 `notes`，不阻止初始化。

Agent 的输出只能补候选，不能扩大授权：`ScopingAgentProposal` 里没有
`readable_devices` / `allowed_operations` 字段；合并规则对禁止项取并集、
对“只查哪些设备”取交集，所以它无法撤销用户已经声明的排除。
补齐后 Host 会**重新核定**一次策略，不会沿用 Agent 参与前的授权。

端口、缺口判定与合并规则都在 `src/anthill/diagnosis/scoping/`；Host 侧的
调查范围 $\rho_t$ 构造仍在 `src/anthill/case/scoping.py`，两者不共用状态。

Agent 还能给出三类**调查建议**，它们都只是候选，不是结论：

- `symptom_type`：症状的语义标签（可达性失败、邻接断开、双主等）。确定性规则
  优先，Agent 只能补 `UNCLASSIFIED`；它不证明协议事实，也不证明根因。
- `candidate_domains`：值得优先调查的机制领域（$\Phi$），必须带理由与症状下标。
- `context_need_proposals`：还缺哪类对象、关系或意图上下文（$N$），只有问题与
  目的，没有 `PENDING/RESOLVED` 生命周期，也没有 Evidence 引用。

协议未知、症状 `UNCLASSIFIED` 都不阻塞初始化；范围可以 `READY` 而
`protocol-domains` 为空。Agent 提议的片段由 Host 核定（`src/anthill/case/scoping_prior.py`）：
症状下标越界、重复需求、没有理由的协议域都会被拒绝并记入 `rationale`。

**上下文需求在进入 Case 后才有身份与状态**（`src/anthill/case/context.py`）。
范围里的 `context_need_seeds` 只是不可变的初始提议快照；`CaseContext` 才是唯一
权威记录，每条需求有 `need:<case_id>:<n>` 身份、`PENDING/ACTIVE/RESOLVED/BLOCKED/
SUPERSEDED` 状态与自己的修订号：

```text
scope.context_need_seeds  --seed-->  CaseContext.needs
                                     └─ resolve/block/supersede -> revision + 1
```

两个版本号刻意独立：回答一条需求**不会**产生新的 $\rho_t$（$\Delta N_t
\not\Rightarrow \Delta\rho_t$），扩域也**不会**清空或重置需求历史。`RESOLVED`
必须带可信材料引用，`BLOCKED` 必须说明原因，`SUPERSEDED` 必须指向后继，
互相冲突的答案不会被悄悄覆盖。

**局部网络关系是投影，不是第二个事实账本**（P2-B：`src/anthill/contracts/relations.py`
与 `src/anthill/network/context.py`）。一条关系记录由四个要素构成：

```text
NetworkRelation = Typed Relation + Object Identity + Provenance + Validity Context
```

| 要素 | 字段 | 缺了会怎样 |
| --- | --- | --- |
| 类型化关系 | `kind` + `relation_type` | 只剩“两点之间有事”，方向与语义丢失 |
| 对象身份 | `source_object` / `target_object` | 关系挂在自由文本上，无法与 Claim 对齐 |
| 来源 | `origin` + `source_refs` | 推断与观测混为一谈，无法追溯 |
| 有效期 | `version_anchor` | 不同网络状态版本的关系被拼成一条“路径” |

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

`NetworkContextView` 只做登记（append-only）、查询（按对象 / 设备 / 类型 / 版本）
与按语义键聚合：同一语义关系的多条来源记录并存，聚合不会丢掉 Provenance。两条
约束写在接口上，而不是写在注释里：

- $(u,v)\notin\widehat T_t \not\Rightarrow (u,v)\notin T$：查询返回空元组只是
  “本视图没有记录”，因此没有 `exists()` / `absent()` 接口；
- `co_temporal()` / `relations_at_epoch()`：跨 `config_epoch` / `state_epoch` 的
  关系不能被当作同时成立，`None` 是“版本未知”而非通配符。

新增关系不产生新的范围版本，也不会自动把某条 `ContextNeed` 标成 `RESOLVED`
（Context Need Evaluation 属于 P2-C/P3）。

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
接口级观测（`device` + `name`）得到的是 `PHYSICAL_LINK` 与另一个语义键，两条记录
不会被合并成“同一条边”。用户报告没有网络版本，`epoch: none` 表示未知，不能与某个
版本切片的观测直接组合成“当前已验证路径”。观测侧同理：非 `SUCCEEDED` 的执行结果
只留缺口，不产生“没有邻接”的结论；载荷条目解析失败逐条留痕。观测的版本锚点保留
观测时间与已知的那一维 Epoch，`None` 只表示该维度未知；`co_temporal()` 仍然拒绝
把半锚点当作“版本一致”。

**候选机制领域随范围版本演进，但不被关系自动改写**（P2-C1：`revise_scope()`）。
一次范围修订可以只提议新的调查方向（`candidate_domains`），也可以同时提议新设备；
两者都通过审查才提交新版本，而且只有内容真的变化才 `revision + 1`（重复提议返回
原范围）。就绪状态不被方向改变：只增补 $\Phi_t$ 时，`DISCOVERY_REQUIRED` 与
`BLOCKED` 都保持原状——多一个方向不等于多一个可调查对象。请求必须带
`base_revision`，避免两份基于旧版本的提议互相覆盖。新增一条网络关系只增长视图
版本，不会自动把某个机制领域塞进 $\Phi_t$。

**需求是否被回答要单独评估**（P2-C2：`src/anthill/case/need_evaluation.py`）。
评估分三步：找相关关系 → 按来源与版本筛适用 → 判断关系类型是否足以回答。只有
“适用 + 观测来源 + 两端身份完整 + 至少一条真实 Evidence”才判 `SUFFICIENT`；
`USER_REPORTED` / `LAB_DECLARED` / `AGENT_PROPOSED` 一律停在 `PARTIAL`。
`supporting_refs` 只写 Evidence Ledger 里的 `evidence_id`，不写关系记录 ID。
评估本身不改状态，只有 `resolve_need_if_sufficient()` 才会提交 `RESOLVED`。

**三个版本并列展示，不合成统一版本**（P2-C3：`src/anthill/case/coordination.py`）。
`revisions: scope=rev R | network-view=rev T | case-context=rev C` 每次从三个真实记录
读取，`context-gaps` 只统计仍未回答的需求（`BLOCKED` 也算未回答）。它们不是新的
权威状态仓储，也不保证跨仓储原子性——那属于持久化阶段。

**回答条件与需求类型分开**（P3-A：`src/anthill/case/need_evaluation.py`）。
`resolve_answer_requirement()` 给出每类需求“什么材料才算回答”：

```text
OBJECT_IDENTITY    -> 设备目录（带来源），或端点身份完整的观测关系
PHYSICAL_ADJACENCY -> 只有 PHYSICAL_LINK（REPORTED_CONNECTIVITY 只算相关）
LOGICAL_RELATION   -> VRRP_INSTANCE_ON_INTERFACE / BGP_PEER_CONFIGURED
CONFIG_DEPENDENCY  -> ROUTE_MAP_BOUND_TO_PEER
PROTOCOL_CONTEXT   -> 无确定性条件（需要实例运行状态）
INTENT_CLARIFICATION -> 无确定性条件（需要设计意图）
```

没有确定性条件的需求一律停在 `PARTIAL`（`NO_DETERMINISTIC_ANSWER_CRITERION`），
不会被类型匹配强行判成已回答。设备身份可以只靠 `AttestedInventory` 回答——它是
接入时固定的设备清单，带 `source_ref`，因此“哪台设备是 CE”不必先产生一条关系；
但它只覆盖设备级身份，线索里带接口名（`{CE, eth1}`）时不会作答。

**需求到发现方向的匹配只认能力声明**（P3-A：`src/anthill/case/discovery_planning.py`）。
`plan_context_discovery()` 先问“是否已被回答”，再按 `ReadCapability.discovery_intents`
匹配能力，最后用足迹与可读授权过滤：

```text
已能回答            -> ALREADY_ANSWERED
没有这种观测能力    -> NO_SUPPORTED_CAPABILITY（需要注册能力，重试无用）
没有确定性条件      -> NO_DETERMINISTIC_NEED
设备身份不明        -> MISSING_OBJECT_IDENTITY
除设备外参数缺失    -> MISSING_PARAMETERS（不猜 peer / prefix）
目标不在足迹        -> OUT_OF_SCOPE_TARGET（先扩域）
目标不可读          -> UNAUTHORIZED_TARGET（需要改任务契约）
```

`READ_BGP_ROUTE` 的 `discovery_intents` 是空集合：它需要精确前缀，是检验工具而不是
发现工具，因此永远不会被用来回答“CE 上有哪些邻居”。规划只读：不构造
`ReadRequest`、不预留预算、不改需求状态，也不把 `BLOCKED` 自动判定提前到这里。

**第一项真实发现能力：BGP 邻居枚举**（P3-B1：`src/anthill/network/capabilities.py`）。
`READ_BGP_PEER_STATUS` 读的是邻居摘要（全部邻居），不需要 `peer` 参数，因此能用于
*发现*；它声明 `LOGICAL_BINDING_LISTING` 与 `PROTOCOL_STATE_LISTING` 两种观测，
`required_parameters` 为空。它的作用域 `BgpPeerScope`（设备 / VRF / AFI）刻意
**不带 `table`**：邻居视图不按 RIB/Loc-RIB 划分，硬塞一个不存在的维度会把同一份
邻居证据拆成互不相认的域。回显的 VRF 与 AFI-SAFI 必须与请求一致，状态取值封闭在
`BgpPeerState`；空邻居表只有在计数一致（`COMPLETE`）且闭域声明成立时，才由
`can_prove_absence` 允许解释为"没有邻居"。注册这项能力**不等于**应当调查 BGP——
查不查仍由 Case Context 里的需求决定。

**准入只保证合法且付得起，不替规划决定查什么**（P3-B2：`src/anthill/case/admission.py`）。
`admit_discovery()` 把可执行候选变成一次合法 `ReadRequest`，按"显式拒绝 → 查询作用域 →
设备足迹 → 可读授权 → Schema → 幂等键 → 预算"的顺序判定，先授权后付费，被拒绝的准入不
预留任何额度。两条边界分开记录："足迹外"由 Host 扩域即可解决，"未授权"必须改任务契约；
缺 `ReadScope` 报 `MISSING_QUERY_SCOPE` 而不去猜设备默认值。预算按**尝试**预留：超时、
权限拒绝、回显不可识别都算一次真实网络动作，失败重试不免费；重复的请求身份被翻译成
`ALREADY_REQUESTED`，避免重复扣费。

**一次受准入的只读，和一轮有上限的发现**（P3-B3：`src/anthill/case/discovery.py`）。
`run_context_discovery()` 逐条规划未终态需求，在 `max_reads` 上限内准入并执行。
需要设备读取但超过上限的需求记为 `deferred`，被规划或准入拦下的需求记在
`skips` 并附带原因。已有可信上下文足以回答的需求可以零读取提交。

**观测提交与需求评估**（P3-C）。网关记录观测后提交本次读取费用。解释器按能力
契约校验回显并将证据追加到本轮账本。每个已列出的 BGP 邻居可以派生一条指向
宿主设备的 `BGP_PEER_ON_DEVICE` 关系，关系引用证据 ID 和版本锚点。Host 用
更新后的视图和账本评估需求，只在结果为 `SUFFICIENT` 时提交 `RESOLVED` 和
来源引用。关系视图和 Case Context 分别维护修订号，调查范围由 Host 单独修订。

部分回显仍能证明已列出的具体邻居存在。只给出设备等作用域线索的枚举需求需要
完整覆盖，覆盖不足时保留 `PENDING` 或 `ACTIVE`。覆盖仅适用于本次查询的设备、
VRF 和地址族。超时、无有效回显和缺少闭域证据的空列表都会保留上下文缺口。

`CaseApplication.start()` 使用运行时设备目录和读模板中的查询作用域。
`context-discovery` 输出记录观测引用、计费、证据、派生关系、评估和需求处理结果。

**阻塞与发现进展**（P3-D）。Host 为当前无法推进的需求记录阻塞码，例如
`NO_SUPPORTED_CAPABILITY`、`MISSING_OBJECT_IDENTITY`、`BUDGET_EXHAUSTED`
或 `NO_PROGRESS`。单轮读取上限只会延后需求；临时读取失败仍保留重试或替代查询的
机会。等价查询在同轮只执行一次。续轮沿用上一轮结果时，Host 会优先尝试新候选，
并在同一查询重复返回相同结果且没有新材料时停止该路径。若缺目标设备身份，
发现运行时会登记一条引用原需求的身份确认需求。

`DiscoveryPass.progress` 记录新证据事实、新关系、需求变化、范围变化与剩余缺口。
同一版本的重复采集保留来源记录。对于空足迹的调查范围，Host 在确认当前需求
均已阻塞，且缺少可读的候选目标、可用上下文和扩域路径时，才提交
`ScopeReadiness.BLOCKED`。仍可调查的范围保持 `READY`。

**诊断上下文包与发现反馈**（P3-E）。`diagnose --execute` 的 `context_pack` 提供
目标、任务约束、调查范围、候选机制领域、相关关系、需求状态、证据与 Finding 摘要，
以及当前阶段的可用能力和剩余预算。关系保留来源、端点和 Epoch，证据保留覆盖情况
与归一化事实。历史来源可以继续追溯，过期或无法确认的 Epoch 会单独标注。
Host 的 `build_context_pack()` 可按需求身份或对象线索进一步收窄，条目达到上限
时会报告省略数。

`discovery_feedback` 把本轮的新关系、新证据、已解决需求及剩余关键缺口关联到
上述摘要。使用开发用 `--plan` 时，包中会给出已提交 Finding 对应的规范化命题与
证据。CLI 预览继续只输出启动请求和确定性解释。

**发现结果持久化**（P3-F1/F2）。给诊断执行命令加上
`--state-db .anthill/state.sqlite3` 可启用 SQLite。每次设备读取结束后，Host 在一个事务中
写入观测、证据、关系、Need 变更、预算结算和发现进展事件。设备读取在事务之外执行。
如果本次写入失败，本次领域变更整体回滚，已经提交的发现结果仍可读回。
轮末提交其余的上下文变化、范围修订和整轮摘要。

**发现恢复**（P3-F3）。Host 在派发前保存预算预留和执行租约。同一逻辑行动可有多次
读取尝试，每次尝试使用独立的请求身份。重放已提交尝试时，可以读回原执行结果及
进展事件。过期的 `RESERVED` 释放额度，过期的 `RUNNING` 转为 `UNCERTAIN`，
按原预留额结算一笔可能已发生的读取费用，并保留结果未知的状态。

```bash
uv run python -m anthill resume --case-id 'case:example' --state-db .anthill/state.sqlite3
```

该命令仅访问 SQLite。加 `--execute` 后，Host 会核对原实验和当前权限，并用剩余预算
继续处理未决需求。有未过期的租约时，继续执行会被拒绝。F1/F2 旧库也可以离线读取；
继续派发需要 F3 创建 Case 时保存的实验绑定。

**恢复后的 Context Pack 与事件消费**（P3-F4）。`resume` 会从 SQLite 重建
`context_pack`。最近一轮尚未结束时，反馈来自该轮已提交的读取。恢复结果保留
Need、关系、证据和观测的引用，已失效的证据仍可沿来源链查阅。Epoch 匹配以最后
持久化的会话标记为基准；缺少标记时显示 `UNKNOWN`。

领域消费者可用 `consume_discovery_events()` 按 Case 和消费者身份处理读取事件。
处理函数使用传入的 SQLite 事务更新领域状态，消费确认随状态一起提交。进程中断时，
未提交的处理可以重试；同一消费者的已确认事件仍可审计，并从待处理列表中移除。

常规初始化遇到未决需求时，最多执行 `discovery_reads` 次受控只读（默认 1）并提交可信
上下文增量。开发时可用 `--scoping-agent module:factory` 注入返回 `ScopingAgent` 的工厂，
为确定性解释补充候选。模型驱动的完整流程使用 `--live-agents`。

预览输出里 `effective_policy` 固定是 `PENDING_HOST_RESOLUTION`：$\pi$ 只能在连接实验、
取得可信节点清单后核定，预览阶段不会假装已经授权。`interpretation_state` 固定是
`DETERMINISTIC_ONLY`，`gaps` 列出预览阶段可判定的缺口。

`examples/vrrp_dual_master.json` 只是 **Question 写作示例**，目前没有配套的仿真环境：
它适合用来看任务解释与缺口判定，`--execute` 必须换成一个真有这些节点的实验，
否则 Host 会按“请求了未部署设备”拒绝。


`--exclude-fault-target Core_SW_02` 表示“可以读它作对照，但不能把故障归因到它”。
它与禁止读取是两个维度：`excluded_fault_targets` 只影响故障归因，
`denied_read_devices` 才影响读取。

`--plan` 是验证提案文件（单个提案对象或提案数组），形状等于 `VerificationTurnProposal`：

```json
{"action": {"kind": "EVALUATE",
 "claims": [{"role": "DECISIVE", "relevance": "…",
   "claim": {"predicate": "EXISTS",
     "subject": {"object_type": "BGP_ROUTE",
       "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4",
                    "table": "loc_rib", "prefix": "10.10.10.0/24"}},
     "scope": {"device": "CE"}}}]}}
```

提案里的设备与目标只是**请求**：Host 先把它和运行时发现的节点清单求交，
再冻结 `TaskContract` 与 `InvestigationScope`，随后才签发 `VerificationAssignment`。
设备不在已部署实验中会直接报错，不会探测任何容器。

计划里的精确目标只能落在已初始化的活动范围 $\rho_t$ 内：如果计划的设备不在症状指向的
范围内，或者检查器不可用，Host 会拒绝签发委派，而不是悄悄扩大范围。

`--execute` 输出 `CaseRunResult`，包括 Case ID、状态、诊断引用和 ContextPack。
常规初始化返回 `CREATED`，并给出任务契约与初始范围摘要。L3 验证计划返回
`ABSTAINED`，保留 Finding 和未决条件。L4 模型诊断还在 `diagnosis_trace` 中记录
假设修订、委派反馈、预算与停止原因。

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

# 入口层：doctor / 预览 / 输入校验 / 提案解析（不需要 Docker 与模型）
uv run pytest tests/unit/test_entrypoints.py

# 集成测试：假 Docker CLI 驱动完整链路（.env -> 发现 -> inspect -> exec -> 证据）
uv run pytest tests/integration/test_containerlab_gateway.py

# 诊断入口端到端：CLI -> Case Application -> Verification Agent -> 证据 -> Finding
uv run pytest tests/integration/test_diagnose_entry.py

# 真实环境：默认跳过，需先部署实验并配置 .env
ANTHILL_LIVE_LAB=1 uv run pytest tests/e2e/test_live_containerlab.py
```

假 Docker CLI 只替换 `docker` 进程本身，argv 组装、超时、状态分类和解析仍然走真实代码。

---

## ADAPT �Ա�ʵ�֣�CTBench Q1��

���ֿ�ͬʱ�й��˽������� [Cisco ADAPT](https://github.com/cisco-ie/adapt)
��LangGraph + PydanticAI �� agent �������ϣ����䵽ͬ��׼ [CTBench Q1](./CTBench_question/) �������Ķ��渱����
������ anthill ��ͬ��ʽ��ƽ�Աȡ����� dapt_ctbench/��������˵���������ܣ���

- ʹ��˵����[adapt_ctbench/README.md](./adapt_ctbench/README.md)
- ʵ����ܣ�[adapt_ctbench/results/SUMMARY.md](./adapt_ctbench/results/SUMMARY.md)
- ���ݹ��òֿ� [CTBench_question/](./CTBench_question/)��ģ���� + �ط� + ��ɣ�

