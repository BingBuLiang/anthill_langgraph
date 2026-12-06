# Anthill P1 — Legacy Discovery Execution Removal Specification

> - **上位方案**：`Anthill_Core_Execution_Realignment_and_Legacy_Removal_Plan.md`（§3–§7、§9–§11）
> - **源码基线**：`anthill_source_audit_12.06.tar.gz`(git feat/repair 分支基线9034d26b81d470cb572907ea2e86024e3d78d266)，2026-12-06，`src/anthill/`
> - **阶段**：P1 / 旧规则驱动环境调查执行链退出
> - **状态**：P1 实施完成，定向软件验收通过。P1-A 至 P1-D 已完成。验收与后续事项见 [P1 实施报告](Anthill_P1_Legacy_Discovery_Execution_Removal_Implementation_Report.md)。
> - **原则**：删除被替代的完整机制，保留基础设施；不增加兼容层，不借 P1 重构 P2/P3 或 GDA/HVA。
> - **实验约束**：仅免费静态检查、单元/集成测试、Mock SDK 和离线回放；不运行付费模型，不修改真实设备配置。

---

## 1. 问题定义与目标

### 1.1 P1 解决的不是拓扑算法问题，而是调查决策权重复

当前 Anthill 有两条环境调查执行路径：旧 `run_context_discovery()` 根据 Context Need 规划、准入、执行、提交和恢复网络读取；新的 Scoping Agent 使用原生 Function Calling 自主调查。前者仍在后者之前运行，且拥有独立状态、预算记录、事件和恢复入口。两者不是单纯的解析器与 Agent 分工，而是在调查规划层发生重叠。

**P1 的唯一核心目标：让 Scoping 成为当前模型诊断主链中唯一的环境探索决策主体，并完整退出旧规则调查机制。** 确定性解析、证据归档、关系派生、用户授权与工具执行仍由基础设施承担。不能把旧工作流换一个名字继续运行。

### 1.2 不变量

- 网络读取由获授权的 Agent 请求或明确的非诊断基础设施操作触发，而非 Context Need 自动映射成一组调查命令。
- Evidence Pool 是原始观测基础；Topology Pool 是当前已知结构；E–C–H Graph 由 GDA/HVA 基于证据推理产生。Topology Pool 仅作为辅助环境上下文，不是诊断证据的强制中转层。
- 任务解释、用户输入解析、设备目录和初始种子建立不等于旧规则调查，须保留必要能力。
- 权限、只读操作限制、预算、真实归档和必要事务不得退化。
- 一次处理一个 Case；不新增并发调度器、跨 Case 知识机制或历史兼容子系统。

### 1.3 P1 不是完整 Scoping 修复

P1 仅退出旧执行链。`NetworkContextView.discoveries` 与 `relations` 的统一、`FIND_PATH` 的关系消费断层、拓扑简化、Scoping 动态调查边界和终止条件分别属于 P2/P3。即使 P1 所有测试通过，也不得宣称真实拓扑还原能力已经达标。P4 才开展独立真实 Scoping 验收。

## 2. 实施前冻结的决策

用户于 2026-12-06 确认采用下列 D1/D2 推荐方案。两项决策均为 **ACCEPTED / FROZEN**。

| 决策 | 已冻结方案 | 实施约束 |
|---|---|---|
| D1：无模型模式 | 保留任务初始化/预览；移除自动规则调查能力。无模型且无显式验证计划时，只初始化并如实返回 `CREATED`，不执行自动网络调查、不伪造诊断结论、不回退到旧 Discovery 或其他规则调查机制。 | 现有明确提供开发用验证计划的 `_verification_result()` 路径不在删除范围。环境连接、目录获取与实际诊断 CLI 要区分。 |
| D2：旧 SQLite Case | 重构版本面向新 Case / 新数据库；旧数据库和原始回显归档由旧版本及备份保留，不支持旧 Discovery 中断任务继续执行。 | 读写和只读入口均须在 Schema 初始化或数据库写入前显式拒绝不兼容格式。旧库不迁移、不改写、不覆盖、不删除。历史资料由原始数据库文件及对应 Git 版本保留。 |

按 P1-A 至 P1-D 实施。不得为兼容旧库保留旧类型、字段、Repository API、恢复逻辑或执行路径。

## 3. 基线调用路径与删除理由

以下行号相对于 12.06 快照的 `src/anthill/`，用作定位而非永久接口。若当前工作树已经变化，先按符号定位并报告差异。

### 3.1 正常诊断入口

```mermaid
flowchart TD
    I[Application: 任务解释与授权] --> S[初始化 Scope / CaseContext / NetworkContext]
    S --> A[_initial_result]
    A --> P[可选 capability probe]
    P --> DB[持久化 Case / DISCOVERY budget / binding]
    DB --> D[_discover]
    D -->|存在 open_needs| R[run_context_discovery]
    R --> L[规则规划 / 准入 / 读取 / 提交 / progress]
    L --> J[DiscoveryPass]
    D -->|无 open_needs| M{配置了模型?}
    J --> M
    M -->|是| G[run_diagnosis / DiagnosisSession]
    G --> SC[ScopingRunner.initialize_scoping]
    SC --> GD[GDA / HVA]
    M -->|否| O[初始化结果和 ContextPack]
    style D fill:#fce8e6,stroke:#b33
    style R fill:#fce8e6,stroke:#b33
    style L fill:#fce8e6,stroke:#b33
    style J fill:#fce8e6,stroke:#b33
```

已核对的事实：

| 位置 | 基线行为 | P1 处置 |
|---|---|---|
| `case/application.py:385–480` | 建立模型预算、任务解释、授权、Scope、环境种子；无 `_plans` 时进入 `_initial_result` | 保留初始化；修改过时注释 |
| `case/application.py:819–949` | `_initial_result` 先执行可选能力探测、持久化 `DISCOVERY` budget/binding，再调用 `_discover`；将 DiscoveryPass 合并进诊断输入或无模型结果 | 去掉旧调查；直接交付初始化状态 |
| `case/application.py:1181–1268` | `_discover` 依据 `open_needs`，构造旧 persistence、gateway、读取额度并调用 `run_context_discovery` | 完整删除函数及其配置 |
| `case/discovery.py:708` 起 | 旧规则发现循环，含规划、读取、需求解决、提交和进展 | 删除执行链；审查通用功能是否已被其他路径覆盖 |
| `case/orchestration/diagnosis.py:115–188` | 接收 DiscoveryPass，注入 DiagnosisSession，启动 Scoping | 删除参数；保留真实 Scoping 启动 |
| `case/orchestration/session.py:168,489–499` | 保存 `discovery`，从其 observations 初始化会话；创建运行预算和 inventory | 不再接受旧反馈；初始化通用观测和单一实时预算 |

`discovery_reads=0` 不是删除方案。基线 `_discover` 的文档明确说明，0 次物理读取仍然会规划、尝试用已有上下文回答 Need 并更新状态。因此仅把配置设为 0 或在入口加 flag 不满足 P1。

### 3.2 恢复入口（独立生产路径）

`entrypoints/cli.py:166–187,362–392` 中，`resume --execute` 会调用 `VerificationCaseApplication.resume_discovery()`；不带恢复模式时默认调用 `recover_discovery()`。Application 的 `resume_discovery()`（`:526–577`）恢复 attempt、核对 binding/实验环境及授权，再调用 `_discover()`。

此路径必须同步退出。不能仅清理正常 `diagnose`，而留下 CLI 隐式运行旧调查的入口。`resume --diagnosis`、`--project-diagnosis`、`--export-graphs` 是其他真实消费者，应保留其诊断记录读取、投影或图导出能力。

### 3.3 P1 后的唯一执行链

```mermaid
flowchart TD
    I[任务解释 / 授权 / 初始种子] --> S[Case 初始化 / 现有可选能力探测]
    S --> M{执行模式}
    M -->|模型诊断| R[run_diagnosis]
    R --> SC[ScopingRunner / 原生 Function Calling]
    SC -->|获授权的网络读取| N[Host / Network Gateway]
    N -->|归档| E[Evidence Pool]
    E --> SC
    SC -->|现有结构提交接口| T[当前拓扑表示: P2 再统一]
    SC --> G[GDA / HVA: 原有协作契约]
    M -->|无模型且无显式计划| O[CREATED / 初始化结果]
    M -->|显式开发验证计划| V[保留既有验证路径]
    E --> G
    T -.-> G
    G --> H[E–C–H Graph]
```

图中保留当前 P2 前的结构提交接口只是明确阶段边界，并非认可双轨拓扑为最终设计。可选 capability probe 是既有设备能力检测，P1 不将其误判为旧 Discovery；启用时必须在测试记录中单独识别其读取、权限和预算。P1 不添加新的预采集过程。

## 4. 文件与符号级处置契约

处置标识：**DELETE**＝删除定义、入口及全部失效消费者；**EXTRACT → DELETE**＝仅迁出仍被实际使用的通用能力；**REPLACE**＝按目标契约修改现有实现；**RETAIN**＝明确不在本阶段改变。

### 4.1 整文件删除组

| 文件 | 旧职责 / 关键符号 | 处置 |
|---|---|---|
| `case/discovery.py` | `DiscoveryPass`, `DiscoveryExecution`, `DiscoveryIncrement`, `DiscoverySkip`, `DiscoveryResolution`, `DiscoveryPersistence`, `execute_discovery`, `commit_discovery`, `run_context_discovery` | EXTRACT → DELETE；先确认归档/解释/关系派生能力已有通用实现 |
| `case/discovery_planning.py` | Need → 候选操作的映射、规则发现计划 | DELETE |
| `case/discovery_progress.py` | `DiscoveryProgress`, `DiscoveryAttempt` 等旧进展表达 | DELETE |
| `case/discovery_records.py` | `DiscoveryProgressEvent`, `DiscoveryRoundRecord` | DELETE |
| `case/discovery_state.py` | 旧 action、attempt、binding、lease 生命周期 | DELETE |
| `case/discovery_persistence.py` | `SQLiteDiscoveryPersistence` 及旧提交/恢复专用事务 | EXTRACT → DELETE；保留基础事务能力，不迁移旧执行生命周期 |
| `case/discovery_recovery.py` | `DiscoveryRecovery`, `recover_discovery`, `_recover_feedback` | DELETE |
| `case/discovery_events.py` | `consume_discovery_events` 与旧事件消费确认 | DELETE；核对外部消费者 |
| `case/admission.py` | `DiscoveryAdmissionStatus`, `DiscoveryAdmission`, `build_discovery_request`, `admit_discovery` | EXTRACT → DELETE，迁出实际共享的 `reservation_key`（见 §5.2） |
| `contracts/discovery.py` | `DiscoveryIntent`, `DiscoveryPlanStatus`, `DiscoveryCandidate`, `DiscoveryPlan` | DELETE；同步处理能力标签及 ContextPack 消费者（§5.4） |

这些是针对目标架构的删除要求，不是根据文件名推测的死代码判定。不得把旧模块整体搬到其他目录或保留仅供测试调用的生产实现。若完整工作树发现表中符号有未识别的有效消费者，报告具体依赖与拟保留的最小能力；未解决前该项不能宣称完成。

### 4.2 原地修改组

| 文件 | 必须删除 / 替换 | 必须保留 |
|---|---|---|
| `case/application.py` | `_discover`, `resume_discovery`, `discovery_reads`, `discovery_scope`, `_discovery_reads`, `_discovery_scope`, `LAB_QUERY_SCOPE`（确认无其他消费者）；`_persist_initial` 的旧 binding 参数和写入；`_initial_result` 的旧结果拼接 | 任务解释、TaskContract、授权、设备目录、初始化、可选 capability probe、模型与显式验证路径、`_persist_material` |
| `case/orchestration/diagnosis.py` | `DiscoveryPass` import、`run_diagnosis(discovery=...)` | 真实 Scoping 启动、GDA/HVA 装配和既有权限/派发规则 |
| `case/orchestration/session.py` | `discovery` 字段、`self.discovery.observations` 初始化依赖、重复预算创建 | 通用 committed_observations、inventory、EpistemicState、预算持久化及状态推进 |
| `case/context_pack.py` | `RecoveredDiscoveryFeedback`, `_discovery_feedback`, `discovery` 参数、旧 progress 驱动的排序和观测 fallback | 原始证据、观测、关系、Need、ReadFeedback、Hypothesis、Skill 等正常投影 |
| `contracts/context_pack.py` | `DiscoveryFeedback`, 旧专属 `PackGap`（确认唯一消费者后）、`discovery_feedback` 字段、旧 `discovery_intents` 标签 | `CapabilitySummary.operation/required_parameters/parameters`、`PackNetworkContext.discoveries`（P2）、其他契约 |
| `case/orchestration/context_projector.py` | `build_context_pack(discovery=session.discovery...)` 及旧标签构造 | `visible_discoveries`、`current_discovery_refs`、Scoping result 引用、当前拓扑与证据访问投影（P2/P3 前保留） |
| `case/presentation.py` | `render_task_initialization(discovery=...)`, `_discovery_lines` | 初始化范围、约束、能力、结构关系/缺口等正常展示 |
| `case/diagnosis_trace.py` | `discovery_rounds`、`discovery_events` 输出和旧阶段专属 budget 导出 | diagnosis/scoping events、证据、原始观测、失效记录、评估和诊断 checkpoint |
| `entrypoints/cli.py` | `recover_discovery` import、`resume --execute` 旧行为及无选项默认旧恢复 | diagnose 预览/执行、诊断 checkpoint、重新投影、图导出、repair |
| `case/sqlite_store.py`, `case/sqlite_schema.py` | §6 列出的旧 API、索引和表 | Case、观测、证据、inventory、预算、拓扑、diagnosis/repair 持久化 |
| `network/capabilities.py` | 旧 `DiscoveryIntent` import、`discovery_intents` 类属性 | capability 参数、命令、解析、设备操作注册及类型化网络读取 |
| `case/orchestration/diagnosis_read.py` | `reservation_key` 的旧模块 import | 原有网络请求与预算预留/结算语义 |
| `case/orchestration/read_coordinator.py` | 依据旧 Discovery 增量预填的语义读缓存 | 正式读取后的同案复用、证据提交和预算结算 |

### 4.3 明确延期的活跃模块（不得按名称误删）

| 模块或符号 | 真实用途 | P1 处理 |
|---|---|---|
| `case/need_evaluation.py` | `discovery_update.py:497` 使用 `NeedEvaluationContext` / `evaluate_context_need` 检查新 Scoping 的 NEED_ANSWER | RETAIN 仍有消费者的评价逻辑；可删仅旧循环消费的 `resolve_need_if_sufficient` 等入口，需完整引用核验。轻量 Unknowns 迁移到 P2/P3 |
| `case/scoping_seed.py`, `case/scoping_prior.py`, `case/scoping.py` | 初始种子、范围提议、operator prior 合并、任务授权 | RETAIN 这些能力；仅去除已证实仅服务旧规划的无用分支，不修改初始 scope 语义 |
| `contracts/scoping_discovery.py`, `case/orchestration/discovery_update.py`, `network/discovery_projection.py` | 新 Scoping 的结构化提交、读取及引用 | RETAIN 至 P2；不是本阶段的旧规则子系统 |
| `contracts/context.py`, `case/context.py`, `context_needs` | 当前 Context Need 仍有 Scoping、GDA/HVA 消费者 | RETAIN，保留现有状态与提交语义；不新增 Unknowns 管理器 |
| `RequestDiscoveryAction`, `request_discovery`, `VerificationHost._discovery_reads` | HVA 的 scoped discovery 请求或验证相关读取选项，不是 `_discover()` | RETAIN 当前协作；不得以字符串 `discovery` 全局清除 |
| `NetworkRelation`, `project_relations`, `path_reconstruction.py`, `ObservationInterpreter` | 确定性结构关系、原始观测解释与图查询 | RETAIN；P2 再统一拓扑消费 |
| `case.inventories` 对应的 inventory API、`AttestedInventory` | 当前 DiagnosisSession 写入、ContextProjector 读取 | RETAIN；不可随旧 persistence 删除 |
| `BudgetLedger`, `GatekeepingReadGateway`, `ReadPermissionPolicy`, `EvidenceAccess` | 当前生产读取安全与证据管理 | RETAIN，禁止放宽 |

## 5. 核心执行与接口修改细则

### 5.1 Application / Session：直接传递初始化状态

删除 `_initial_result` 中的 `discovery = await self._discover(...)` 及基于 DiscoveryPass 的 context/network_view/scope 替换；将 `_seed_domain` 产生的初始化结果直接传给 `run_diagnosis`。任务中尚未解决的 Need 原样交付 Scoping，不由 Host 在进入 Agent 前自动执行调查计划或标记解决。

`run_diagnosis`、`DiagnosisSession` 删除 DiscoveryPass 类型和字段，不允许以 `discovery=None` 永久兼容。正常新 Case 的 `committed_observations` 初始为空；若完整工作树中有显式导入观测的入口，则使用其真实通用 Observation 来源，不能静默丢弃已归档材料。Scoping 的原有读工具仍通过 `DiagnosisReadCoordinator`、Gateway、ledger、持久化与交付机制执行。

无模型普通分支（D1）：返回现有 `CaseRunResult` 形状，`status=CREATED`，`diagnosis_ref=None`，保留初始上下文、种子、能力和未解缺口，明确没有执行自主诊断。不得新增另一套规则 fallback。现有明确 `_plans` 的验证入口及 scope readiness 保护不变。

### 5.2 共享预算工具的提取

`case/admission.py:163` 的 `reservation_key(case_id, request_id)` 被 `case/orchestration/diagnosis_read.py:7,30` 使用。将该纯函数迁入现有 `case/budget.py`，更新真实消费者，保持键格式 `network-read:{case_id}:{request_id}` 不变。不要新增 admission manager，也不要为了一个函数保留整个旧 admission 模块。其他旧 admission 逻辑只有经消费者核对证明属于通用安全能力才可迁出；不能重新实现旧 planner。

### 5.3 预算：移除旧阶段账本，不改变真实额度

基线模型路径 `_initial_result` 将同一内存 Case budget 的快照以 `DISCOVERY` 持久化；`DiagnosisSession.start()` 再创建 `VERIFICATION` 行，后续 `persist_budget()` 更新后者。这不是独立可追加的两份额度，不能将两者求和。

P1 采用以下最小实现（沿用现有 `VERIFICATION` 存储键，避免跨阶段重命名）：

1. 模型路径的 `_persist_initial` 创建唯一有效 `VERIFICATION` budget 行，包含截至该时刻的任务解释和可选能力探测用量；保留现有 Case 全局 `NETWORK_READ`、`LLM_CALL`、证据访问及 scope 等限额和 reserve/commit/release 语义。
2. `DiagnosisSession.start()` 不再重复创建 budget 行；在既有启动事务中推进 Case 为 RUNNING、写入 attested inventory，并校验已有预算身份与初始 revision。`persist_budget()` 继续使用既有 revision CAS。无持久化模式仍复用同一内存 ledger。不得在创建与启动之间重置已消耗用量。
3. 无模型普通初始化路径使用零诊断读取额度的 `INITIALIZATION` budget（如保留初始化 ContextPack 所需的预算快照）；不建立虚假的可执行调查阶段。`budget_stage` 的现有 Literal 和恢复导出调整为 `INITIALIZATION` / `VERIFICATION`。显式验证计划的 `VERIFICATION` 路径保留。
4. 去掉 `DISCOVERY` budget 创建及恢复入口；`recover_diagnosis_trace` 导出新 Case 的真实阶段预算。删除旧账本不等于免除已经发生的读和模型消耗。

Scoping 的 `max_reads`、`max_turns` 等初始限额本阶段不变。可选 capability probe 不应被当作旧 discovery 读数；P1 验收同时测试 probe 关闭和开启的情况，后者必须按实际调用计费，不得额外引入调查。

### 5.4 ContextPack 和能力描述：移除过时反馈，而非移除证据

- 从 `build_context_pack`、`_select_needs` 等内部函数删除 `discovery` 参数与旧一致性校验；删除 `RecoveredDiscoveryFeedback`、`_discovery_feedback`、`DiscoveryFeedback`，核对并删除其唯一专用 `PackGap`。移除仅基于旧 progress 的 new_relation/new_evidence/changed_need 排序分支；正常的 focus、recent read、授权、可见性和额度限制保持。若排序 helper 的额外参数只为旧反馈存在，也同步删除，不传永久空集合占位。
- 不再从 DiscoveryPass 补充 observations；使用调用方明确交付的已提交 Observation 集合。保持合法的证据摘要、原文按需访问、现有 ReadFeedback 与 Scoping Result。
- `DiscoveryIntent` 的现有消费者是旧 planner 以及能力标签声明/投影（`network/capabilities.py:218` 等，`case/context_pack.py:453`，`contracts/context_pack.py:217`，`context_projector.py:1063`）。P1 删除专门为规则规划提供的 `discovery_intents` 元数据，同时保留 operation 名、参数 schema、工具描述及解析器，不新增替代分类体系。更新所有真实构造者和 schema 测试。
- 不删当前 `PackNetworkContext.discoveries`，不删除新的 Agent discovery 引用，不改变其权威等级或路径消费；这是 P2 的问题。

### 5.5 CLI 与恢复

根据 D1/D2，删除 `resume --execute`（旧 open-needs 重新执行语义）；将 `resume` 的恢复模式设为显式互斥且必选，保留 `--diagnosis`、`--project-diagnosis`、`--export-graphs`。不带模式时返回参数错误及使用提示，不再隐式恢复旧 workflow。CLI help、模块注释、示例和外部脚本同步修改。不得借机实现新的 Agent 自动续跑功能。

`case/diagnosis_trace.py` 删除旧 discovery rounds/events 的输出字段及 SQL 调用；保留诊断事件中真实的 `scoping_*` 记录、新 topology discovery 数据和 E–C–H 相关事件。已有诊断 checkpoint 投影、图导出、repair 输入读取等仍需回归验证。

## 6. SQLite 专属机制退出

### 6.1 删除表、索引和 API

基线 `case/sqlite_schema.py:71–138` 中包含以下七张旧工作流专用表；其中穿插的 `case_inventories` **不是**删除对象。

| 表 / 索引 | 对应 DomainTransaction API（`sqlite_store.py`） |
|---|---|
| `discovery_executions` | `executions`, `append_execution`, `execution`，模块级 `_discovery_execution` |
| `discovery_rounds` | `append_discovery_round`, `discovery_rounds` |
| `discovery_progress_events` | `append_discovery_event`, `discovery_events`, `pending_discovery_events` |
| `discovery_actions` | `register_action` |
| `discovery_attempts` / `discovery_one_in_flight` | `create_discovery_attempt`, `discovery_attempt`, `discovery_attempts`, `transition_discovery_attempt` |
| `discovery_bindings` | `create_discovery_binding`, `discovery_binding` |
| `discovery_event_receipts` | `acknowledge_discovery_event`；同时移除旧 pending 查询对它的依赖 |

删除对应的旧模型 imports、SQL、专用 payload 反序列化和 DDL。不能只停止写入而让新库继续创建空的旧表。新库实际 `sqlite_master` 必须不含上述七表及专用索引。

### 6.2 必须保留

保留 `cases`, `scopes`, `case_contexts`, `context_needs`, `observations`, `evidence`, `evidence_invalidations`, `findings`, `network_views`, `network_relations`, `budget_ledgers`, `case_inventories`, `diagnosis_events`, `evidence_spans`, `repair_runs`, `repair_events`, `topology_discoveries` 等现有非旧工作流专用表。P2 才处理 `topology_discoveries`。原始回显 sidecar、证据引用、CAS、事务及修复安全记录不能误删。

尤其 `DiagnosisSession.start()` 仍调用 `append_inventory`，`context_projector.py:134` 仍读取 `inventories`；不能因为 inventory API 位于旧 discovery API 之间就删除整段 `sqlite_store.py:890–1107`。

### 6.3 新库与旧库策略（D2）

采用新 schema 基线及与旧版不冲突的明确版本标识。基线 `SQLiteDomainStore.__init__` 按 `PRAGMA user_version` 和 `MIGRATIONS[version:]` 自动迁移；仅删历史 DDL 会使旧版本号与新 migration 序列错配，必须同步修改初始化版本识别。新版本空库创建完整的必要 schema；已属于新格式的库正常重开。旧版非空数据库在任何写入、自动迁移或 WAL 切换之前拒绝，提示使用旧版/备份或新路径。只读入口也应明确识别并拒绝不支持的旧格式。不得仅依靠缩短 `MIGRATIONS` 或重用旧 `user_version` 识别。

用临时库测试旧格式拒绝，校验文件内容和原始归档未被修改。不操作用户真实历史库，不添加旧工作流恢复 adapter；如用户另行要求兼容，先停止本节实施并制定独立一次性数据迁移规格。

## 7. 实施顺序（一个 P1 变更集，四个可核验步骤）

| 步骤 | 操作 | 完成门槛 |
|---|---|---|
| P1-A：消费者闭包 | 在当前完整仓库核对本文件的所有 symbol、import、SQL、CLI、配置、外部脚本和测试。记录 D1/D2 冻结结果、基线测试和未提交改动。 | 无未决有效消费者被隐瞒；输出处置矩阵与实际基线差异 |
| P1-B：入口切换 | 修改 Application、Session、诊断入口、预算；移除旧 CLI 恢复；迁移 `reservation_key`。 | 生产入口直接走 Scoping；无旧自动调查，即使有 open needs |
| P1-C：删除闭包 | 清理 ContextPack、展示、trace、capability metadata、SQLite 专属 API/DDL；删除 §4.1 的整文件；处理过时测试和文档。 | 不存在旧实现或 fallback；新库不建七张旧表；P2/P3 当前接口仍可运行 |
| P1-D：验收与报告 | 执行 §8 的免费测试和运行轨迹核验，报告 diff、消费者与残留扫描。 | 全部适用硬门槛通过；失败不得标记为已完成 |

A 是只读核验。B/C 应在同一个协调变更集完成，避免把临时 `None` 参数、旧表、空壳类或双路径变成可发布状态。不要求各中间编辑步骤单独可发布，但最终变更必须可导入、可运行、可回退。不要为了通过测试而先恢复旧执行流程。

## 8. 验收规范

所有测试使用生产 Application / Gateway / Session / SQLite 契约与免费 Mock 或受控回放；不需要付费 LLM。测试名由完整仓库约定决定，以下是行为契约，不是假设已存在同名测试。

| ID | 测试场景 | 必须观察的结果 |
|---|---|---|
| P1-T01 | 正常模型诊断，有真实 open_needs，关闭 capability probe；通过生产入口驱动 Mock SDK 到 Scoping 第一轮 | Case 初始化后直接启动 Scoping；第一轮前没有规则调查 CLI；未解 Need 未被旧 planner 自动解决 |
| P1-T02 | 无 open_needs 的模型诊断 | 不依赖空 DiscoveryPass；Scoping 既有条件与运行入口正常，不因移除旧参数崩溃 |
| P1-T03 | Scoping 发出合法网络读取，读取后提交一条现有 discovery 记录 | 原始结果归档，证据能按需读取，当前新提交与查询接口可用；无 `discovery_executions` 写入；不要求本阶段修复 FIND_PATH 双轨问题 |
| P1-T04 | Scoping 请求未授权设备/操作、工具超时或归档失败 | 既有拒绝、预算结算、失败回执和证据完整性不退化，不伪造成功 |
| P1-T05 | 启用现有 capability probe；随后 Scoping 读取 | probe 调用与诊断读取分别可辨识并正确计入同一有效预算；无旧工作流预读，无额度重置或重复创建 budget |
| P1-T06 | 无模型普通运行（D1） | `CREATED`、无诊断结论、无自动调查命令；初始化目录/种子/权限/缺口仍可见 |
| P1-T07 | 显式开发验证计划入口 | 不被新无模型规则意外禁用；既有 scope readiness / 安全边界仍有效 |
| P1-T08 | CLI `resume --execute`、无模式调用 | 参数层明确拒绝已删除模式；不连接设备、不调用旧恢复。三种保留模式正常解析并走正确消费者 |
| P1-T09 | 新库创建、重新打开、完成一次 Case 的诊断记录读取 | 七张旧表/专用索引不存在，必要表存在，inventory、证据、预算、诊断事件与新 Scoping 数据可读；外键检查通过 |
| P1-T10 | 临时旧格式库（D2），包括只读/读写入口 | 显式拒绝；旧库文件内容、原始材料不变，无自动迁移或 DROP |
| P1-T11 | ContextPack 与 Tool schema | 无旧 DiscoveryFeedback、discovery_intents、旧 discovery 参数；保留 focus、证据、读反馈、真实拓扑引用、操作参数与现有 Need |
| P1-T12 | 诊断 checkpoint / projection / 图导出与 Repair 输入读取消费者 | 不依赖旧执行表；现有有效字段和证据引用仍可用，不构造伪造历史 |
| P1-T13 | HVA 请求 scoped discovery 的受控软件回归 | 既有 `RequestDiscoveryAction` / 新 Scoping 协作没有被字符串式清理误删；不在本阶段重做其调度 |
| P1-T14 | 删除闭包（全仓静态 + 动态注册 + 实际执行） | §4.1 文件删除；无旧函数定义、调用、动态注册、旧预算配置、旧表 API、旧事件恢复入口和执行 fallback |
| P1-T15 | 预算错误路径 / Case 状态推进 | 单一有效运行账本的已消耗额度及 reservation 一致；失败不重置、不重复收费、不伪造结案 |

T01/T03/T05 必须提供简短调用序列、tool dispatch 与 budget before/after；不能仅 mock 掉整个 `_initial_result` 或 ScopingRunner 再声称生产路径已验证。T09 应直接检查 SQLite schema 与真实读写。T14 不能只证明 `run_context_discovery` 没被调用，还要证明其定义及依赖已经退出。若保留任何历史名字（例如新 Scoping 的 `submit_discovery_update`），报告其独立职责与延期阶段。

### 8.1 建议的免费检查命令（按实际仓库适配）

```bash
git status --short
git diff --stat
git diff --numstat
rg -n 'run_context_discovery|resume_discovery|recover_discovery|DiscoveryPass|SQLiteDiscoveryPersistence|discovery_reads|discovery_scope|DiscoveryFeedback|discovery_intents' src tests
rg -n 'discovery_executions|discovery_rounds|discovery_progress_events|discovery_actions|discovery_attempts|discovery_bindings|discovery_event_receipts' src tests
python -m compileall -q src/anthill
# 再执行项目既定 pytest 命令：优先 P1 定向测试，再全量免费回归。
```

搜索中仍可能出现当前有效的 `VerificationHost._discovery_reads` 或用于断言旧机制不存在的负向测试。这些不等于 P1 失败，必须逐项解释而非改名逃避扫描。`compileall` 不是完整 import / runtime 验证。检查 SQLite 时使用新建临时库，不对用户数据库执行任何删除语句。

### 8.2 测试处置原则

- 删除只要求旧规则 workflow、旧 attempt 恢复、旧 feedback 或旧 CLI 语义成立的测试；以 T01–T15 中对应的新行为替换。
- 保留并迁移验证通用权限、预算预留、证据归档、失败处理、SQLite 完整性、设备解析和 HVA 协作的测试。不能因引用旧 fixture 就把仍有效的行为测试一并删除。
- 记录全量基线失败与新增失败，逐项区分。不得用跳过、放松有效断言、伪造回执或恢复 legacy 代码掩盖失败。
- 若当前完整仓库缺少某些外部集成条件，明确标注 BLOCKED 及原因，不将未运行测试计为通过。

## 9. Coding Agent 实施约束

在可回退 Git 分支中实施，不覆盖用户未提交修改。先按需阅读本阶段源码及其消费者，不需要无目的地阅读全部项目。本文与已冻结的上位方案优先于历史注释和旧测试。

禁止事项：

1. 仅禁用 `_discover`，保留旧 workflow、旧 CLI 或旧恢复体系。
2. 新增 `DiscoveryManager`、`LegacyAdapter`、`TopologyManager`、代理调度框架或另一套调查规划器。
3. 以 `None`、feature flag、空方法、废弃 alias、双读/双写或 `legacy/` 目录永久保留被替代机制。
4. 在 P1 实现统一图、调整 `FIND_PATH` 边策略、改写 Scoping 工具 schema 主体、放宽调查授权、重设模型/网络读取额度或重新设计 GDA/HVA。
5. 删除当前 Scoping 的新 discovery 数据及其实际消费者；把名称相似当作职责相同。
6. 擅自迁移、删除用户历史 SQLite 或原始回显；擅自运行付费实验。

发现契约冲突时，提交 `file:line / symbol → caller → impact → proposed minimal disposition`。只有用户确认的范围内才能实施替代。无效旧机制应删除，不能因为存在未知消费者就永久留着；未知消费者必须调查并得到处置结论。禁止以净 LOC 下降替代功能正确性，但本阶段应呈现可解释的真实减法。

## 10. 实施报告模板与退出条件

交付文件建议：`Anthill_P1_Legacy_Discovery_Execution_Removal_Implementation_Report.md`。

```markdown
# Anthill P1 Implementation Report
## 1. 基线、分支、D1/D2 冻结结果及实际完成范围
## 2. 旧路径 → 新路径（含 CLI 和预算）
## 3. 删除清单及消费者闭包
| file:symbol | DELETE/REPLACE/EXTRACT/RETAIN | 原消费者 | 新去向 | 验证证据 |
## 4. SQLite schema / 新旧库策略 / budget 一致性
## 5. P1-T01~T15 逐项结果（PASS/FAIL/BLOCKED/不适用及依据）
## 6. 全量免费回归、基线差异、命令与 Trace 摘要
## 7. git diff 统计（新增/删除/净行数；相关机制重构前后对比）
## 8. 残留 discovery 标识、保留理由与 P2/P3 移交清单
## 9. 未完成项、冲突及是否满足全部退出条件
```

**P1 退出必须同时满足：**

- 正常模型诊断从初始化直接进入现有 Scoping，旧规则调查不再存在任何生产入口。
- §4.1 指定机制退出，保留的共享能力具有明确当前消费者；没有旧执行 fallback 或专属恢复入口。
- 不再创建旧工作流七张表、专用索引、旧 budget 和 feedback；现有新 Scoping、证据、权限、Case、诊断/修复持久化仍可消费。
- D1/D2 行为符合用户冻结的策略；旧历史资料没有被破坏。
- 关键测试 T01–T15 均有实际验证结果，适用硬门槛全部通过；遗留问题有明确归属，未完成不得报告为 COMPLETE。
- 提供实际增删清单与运行证据，不以新增 adapter 或兼容层换取旧测试通过。

## 11. P2/P3 移交（明确不在 P1 解决）

| 待处理问题 | 后续阶段 | P1 结束时允许的状态 |
|---|---|---|
| `relations` / `discoveries` 双轨和路径索引断点 | P2 | 保留现有合法读写接口及存储，不新建适配层；如实记录已知断点 |
| `DiscoveryRecord` 多种知识类型、复杂版本及来源治理 | P2 | 保留当前新 Scoping 的活跃类型；待统一图、轻量来源、候选归属冻结后替换 |
| Context Need 复杂生命周期与 Need Answer 评价 | P2/P3 | 保留仍被使用的接口；仅移除确认属于旧执行的入口，不构建第二套 Unknowns |
| 固定 boundary / 空 frontier、读取预算、进展及结束条件 | P3 | 保留现有设置，不声称拓扑探索已达标 |
| Capability probe 的职责和授权边界 | P3 | 保留 P1 已验证的探测入口、计费和事件。审查探测的适用范围、能力结论和对 Scoping 的影响。 |
| Initial Scoping 启动与 skip 条件 | P3 | 保留现有启动条件和回执。审查配置禁用、可读目标、归档状态、预算和材料复用在启动决策中的作用。 |
| Scoping 独立真实能力 | P4 | 软件路径验收，不进行真实付费调用 |
| GDA–HVA 假设、验证及反馈闭环 | P5 | 保留现有协作与安全契约，不因 P1 清理而重写 |

## 12. 依据与限制

本规格直接对照上位总体方案及 12.06 源码的 Application、CLI、Discovery 系列、ContextPack、Session、能力声明、SQLite 与新 Scoping 的消费者。D1/D2 的冻结记录见 §2。完整仓库的消费者核验、代码差异和验收结果见实施报告。

**P1 的完成标准不是写出了更好的 Discovery，而是旧 Discovery 执行子系统已经不存在，Scoping 可以在原有安全运行时中直接承担环境探索职责。**
