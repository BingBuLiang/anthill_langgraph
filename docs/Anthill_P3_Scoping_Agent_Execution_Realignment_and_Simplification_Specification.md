# Anthill P3 — Scoping Agent Execution Realignment and Simplification Specification

> **文档类型**：专项架构与工程实施规格
>
> **日期**：2026-12-06
>
> **状态**　D-P3-1 至 D-P3-8、§12.1 A1–A8 均为 ACCEPTED / FROZEN。P3-A 至 P3-E 均为 COMPLETED。
>
> **Software Acceptance**　PASSED
>
> **Live Agent Acceptance**　DEFERRED TO P4
>
> **P3 输入基线**　P2 代码 `9fc746f4d9279f338a0e4d6a11894480e0a5b2f7`，文档归档 `8299a32c44d948bd8fc26a4b4026bcb4f811f5b9`。
>
> **P3 实施提交**　`adb9d2959f83c0a24c8c4397c5b9ab2028518ade`。P4 唯一基线为归档本规格与实施报告的 P3 收尾提交。
>
> **回归**　全量与补充合并覆盖为 2,181 passed / 7 failed / 1 skipped，新增失败 0。T03 中历史 FRR AWAITING_ATTESTATION 正例失败继续保留，详见实施报告。

上位契约为仓库根 `AGENTS.md`、`Anthill_Core_Execution_Realignment_and_Legacy_Removal_Plan.md`、P1 Specification 的 D1/D2，以及已冻结的 P2 Specification。§2 的前期源码观察来自 P1 之前的快照。§12.1 记录 P3-A 对 P2 冻结代码的复核，实施与收尾结果见 [P3 实施报告](Anthill_P3_Scoping_Agent_Execution_Realignment_and_Simplification_Implementation_Report.md)。

---

## 1. 背景、目标与非目标

### 1.1 当前阶段的位置

P1 退出旧规则驱动 Discovery 执行链，产品源码净减少 4,002 行；P2 统一当前 Topology Pool，产品源码净减少 934 行。累计净减少 4,936 行。P2-T01–T20 全部通过；冻结软件基线为 **2187 passed / 7 failed / 1 skipped**，新增失败 0，SQLite v10，付费模型调用 0。用户确认收尾专项复核 56 项通过，工作区仅保留原有 `.gitignore` 修改。README 第 217 行旧 `NetworkRelation` 描述已登记。

P2 的 Mock SDK 轨迹证明 Agent 写入的边能够被 GET_RELATIONS、GET_NEIGHBORS、FIND_PATH 直接消费；路径为 `COMPLETE / UNVERIFIED`。这证明数据链路成立，不证明模型能自主发现正确物理关系，也不证明业务可达。尤其不能把 P2-T01 的脚本化接口回显与边提交当作真实 LLDP 互证或因果证据。P3 应使用语义匹配的回显构造软件轨迹；P4 再评价真实模型是否正确理解材料。

### 1.2 P3 核心问题

> 给定故障症状、用户授权、网络工具和部分已知材料，系统能否让 Scoping 自主选择调查动作、获得并理解观测、逐步构建相关局部拓扑，并在合理边界内交付当前环境知识？

P3 的目标是消除妨碍这种行为的工程障碍，不是通过 Host 工作流、专用提示或固定命令序列代替 Agent 解决题目。

- 入口：正常模型诊断存在一次明确的初始 Scoping；任务解释不提前承担网络探索。
- 权限：授权与调查足迹分离，支持相关已授权邻居的增量探索，不扩大用户或父 Assignment 授权。
- 交互：简洁、可执行的 Function Calling；原始回显归档后得到可消费窗口及合法引用；拓扑增量提交直接进入 P2 的图。
- 运行：一个明确的调查循环、一套资源账本、可理解的反馈、有界停止与部分结果交接。
- 减法：退出被替代的控制逻辑、字段、开关、无消费者的投影与测试，不新增第二套 Scoping 运行时。

### 1.3 非目标与不可变约束

不重新设计 Evidence Pool、Topology Pool、E–C–H Graph 的职责；不新增拓扑版本、第二张图或历史表；不重做 GDA/HVA 协作、四态评价、Finding 或结案条件；不设计修复流程；不引入 LangGraph、Manager、Registry、Resolver、新 Agent 或新调度框架。保留 native Function Calling、asyncio、SQLite、网络安全与原始材料真实性。

D1（无模型且无显式验证计划返回 CREATED、零调查）和 D2（拒绝不兼容旧库，不迁移/改写）保持冻结。P3 原则上维持 v10 数据库契约；若实际必须改变持久化语义或 schema，P3-A 提交具体冲突与决策，禁止自行升级或悄悄扩大兼容范围。P3 不运行付费 LLM，不改变其他实验环境；P4 的真实 CTBench Q1 需独立授权。

## 2. 源码审查起点与已知问题

下表行号来自 P1 前快照，仅用于定位机制；P2 已改动其中部分工具、图类型和消费者，不能将旧名称当作新基线实际符号。P3-A 必须附当前文件、函数、准确行号、调用者和测试。

| ID | 旧快照事实 / P2 交接 | 待核查及目标 |
|---|---|---|
| S1 | `case/application.py::_interpret`、`diagnosis/scoping/agent.py::ModelScopingAgent.interpret` 在解释缺口时用模型提议任务解释 | 保留必要的意图解析，但不产生环境调查计划或新认知角色；明确与自主 Scoping 的 prompt/调用/计费边界 |
| S2 | `bootstrap.py` 曾默认 `probe_capabilities=live_agents`；`application.py::_probe_live_capabilities` 有独立物理探测与时限；P1/P2 报告仍保留可选 probe | 检查哪些是静态/已知能力、哪些是实际网络读取、哪些是安全必须的 attestation；退出常规自动预探测 |
| S3 | `scoping_runner.py::initialize_scoping` 旧版可因 limits=None、无设备、归档失败、无可用读取/材料而跳过；CLI 曾有 `--no-initial-scoping` | 禁止正常模型诊断静默跳过；无读权限但有可用材料时仍可调查；客观阻断显式返回 |
| S4 | 同方法最多选 12 台；`_ScopingPass.run` 固定 boundary 并清空 frontier；`read_operations`、`permits_observation`、`child_read` 均依赖该集合 | 解除初始种子冻结，复用合法范围扩展及读取权限；保持 scoped 委派上限 |
| S5 | `case/scoping.py::revise_scope` 可扩展 observation_targets，同时可能扩展 fault_search_targets；`grant_exact_targets` 收窄 Assignment | 区分结构调查与归因权限，不能直接复用扩展函数导致隐式故障归因扩大 |
| S6 | `dynamic_scoping.py::investigate_structure` 同时处理 native wire、窗口交付、重试、预算、closing、两套进展计数 | 识别真正必需的事务/交付逻辑，合并重复循环控制；保留实际 SDK delivery confirmation |
| S7 | 旧默认 4 reads / 6 turns / 8 accesses / 8192 raw bytes / 60 s，另有 3 次模型、2 次读取 reserve、access 四分之一 reserve、模型特判时限 | 统一有效额度计算，显式而可配置；不再靠隐蔽多重扣减限制 Agent |
| S8 | `build_scoping_result` 旧版以 SUFFICIENT 与任意材料判 ANSWERED；`_ScopingPass.run` 旧版可因路径 COMPLETE 覆盖 outcome | 充分性由 Agent 语义判断，Host 校验可交付条件；结构完整不自动满足其他目标或证明转发 |
| S9 | P2 已替换 `submit_discovery_update`，引入 `submit_topology_update`、规范图 ID 与轻量来源 | 保留 P2 数据契约；审查其 wire schema、增量提交及错误反馈，不把 P3 变成第二次拓扑改造 |

P3-A 应逐项列出：目前是否仍存在、入口与调用链、模型实际看到的内容、权限判定来源、是否可重现、处置建议、消费者闭包。不存在的机制标 `ALREADY REMOVED`，不得重新实现来满足本文措辞。

## 3. 目标角色、执行链与数据归属

Scoping 属于 Cognitive Agent，其问题始终为：**当前网络环境中，我还需要知道什么，才能让后续诊断有一个合理起点？** 它不做全局 RCA，不写 E–C–H Claim/Hypothesis，不替 HVA 验证因果，不执行配置变更。Host 执行授权、资源计量、工具调用、原始归档、数据校验和交接；Parser 只执行明确规则的结构提取。Skill 提供网络领域知识，不为具体 Case 指定答案。

```mermaid
flowchart TD
    I[Case 初始化: 症状、授权、初始种子] --> S[Scoping Agent]
    S -->|自主选择| A[现有 Function Calling]
    A --> H[Host: 权限、预算、执行]
    H -->|物理读取结果先归档| E[Evidence Pool]
    E -->|有界交付、按需查询| S
    E -->|确定性 Parser| T[Topology Pool]
    S -->|理解材料、提交结构| T
    S --> U[Case Unknowns / Leads]
    T -->|按需读取当前图| S
    U -->|环境缺口| S
    S -->|return_result 或有界停止| R[ScopingResult / HANDOFF]
    R --> G[GDA 或原委派方]
    E -->|诊断材料| G
    T -.->|辅助环境上下文| G
    G --> C[E–C–H Graph: GDA/HVA 推理]
```

图为能力关系而非固定步骤。Agent 可先读已有 Evidence、查图、加载 Skill，也可多次读取与提交；不要求每个模型轮次都读设备或写图。不能把箭头实现成每轮强制流水线。所有物理网络结果先归档；纯查询、Skill 加载和提交回执不伪装为原始观测。

| 内容 | 权威存储 / 责任 |
|---|---|
| 原始回显及稳定引用 | Evidence Pool；Host/Gateway |
| 当前节点、属性、边 | P2 TopologyPool；Parser/Agent 提议，Host 提交 |
| 未知环境问题 / 候选关系 / 调查线索 | 现有 CaseContext Need / Leads |
| 授权 | TaskContract、已授权 Scope/Assignment 与真实工具权限；Host |
| 调查动作与充分性语义 | Scoping Agent |
| 已调查足迹及资源消耗 | 从现有读记录、当前图、运行计量派生；不新增独立持久化子系统 |
| 诊断假设与因果评价 | GDA/HVA，P5 边界保持不变 |

## 4. P3-B：执行入口与自主探索

### 4.1 Task Interpretation 与任务初始化

保留 `draft_interpretation`、必要的用户意图解析、任务契约、授权及初始种子构造。文本解释模型仅在真实解释缺口时使用，输入为用户问题、目录/已授权元数据及解析缺口；输出仅为任务解释和受核定的范围/种子建议，不请求网络工具、不产生拓扑事实、不输出诊断假设。其输出不授予访问权限，不将用户未明确的 intent 当事实。

原 `ModelScopingAgent.interpret()` 如仍有消费者，优先在现有解释模块收敛为语义解析 helper/现有模型调用方法；不再定义第二个环境探索型 Scoping，不新建 Interpreter Agent 或独立运行时。保留真实用户澄清与 D1/D2，模型不可用时不得启用规则调查 fallback。P3-A 列清构造参数、Protocol、role prompt 和实际消费者后冻结具体删除/迁移方式。

### 4.2 Capability Probe：静态能力与物理读取分离

建议正常模型路径删除自动的全局/逐设备主动前置 probe；能力目录、已证明的平台能力、Gateway 的只读命令白名单及安全 attestation 必须保留。区分：

| 类型 | 处理 |
|---|---|
| 注册能力、平台、已有可信 inventory | 初始化交付，不消耗物理读取 |
| 已明确不支持的操作 | 不向该设备派发，提供原因 |
| 能力未知但策略允许安全执行 | 由 Agent 选择调用，现有 Gateway 决定能否执行 |
| 必须先验证能力/attestation 才允许的操作 | 使用已有合法探测能力按需获取，真实派发计费并审计；若无安全途径，明确 BLOCKED |

按需探测不是自动排查流程，不能在启动时枚举设备，也不允许把被拒绝命令转换成另一条未经授权的命令。P3-A 必须检查 BGP pre-policy、FRR、厂商命令适配等真实消费者；如果删除 probe 会导致必需的安全前置丢失，报告具体依赖，冻结安全替代后再删除自动入口。不得直接将 UNKNOWN capability 当作 SUPPORTED，不得为解决七项失败放宽默认读取策略。

### 4.3 Scoping 启动与跳过

| 路径 | 目标行为 |
|---|---|
| 正常模型诊断、存在授权调查目标或可用材料 | 明确启动一次 initial Scoping；零物理读取预算但仍有可消费材料时可执行 evidence-only Scoping |
| 无初始种子，但有授权 inventory | Agent 根据症状选择相关的已授权设备；不默认选前 N 台或全网轮询 |
| 完全无可用授权/材料，或没有可用模型/时间额度 | 记录真实阻断，返回现有适用的 BLOCKED/PARTIAL 状态或 Case 阻断；不伪造 Scoping 成功 |
| 归档或安全完整性失效 | 停止相关读取与提交；不能以跳过 Scoping 的方式绕过保护 |
| 无模型且无显式计划 | D1：仅初始化，CREATED |
| 显式确定性验证计划、只读离线恢复/图导出 | 不启动初始 Scoping；维持既有合法模式 |

正常生产诊断不再使用 `None`/零值/`--no-initial-scoping` 作为静默跳过开关。若实际基线存在用于开发比较的 skip 开关，推荐删除产品入口及配置；测试可使用明确的测试 fixture 直接进入被测 GDA/HVA，不保留第二套生产路径。独立 Scoping 实验入口只复用相同 Runner、Host、SDK、Gateway 和持久化，在交接后停止，而不是重新实现一套调查循环。对被阻断的正常 Case 是否继续既有 GDA 路径，按已冻结 Case 安全规则执行，必须交付真实阻断原因；不得通过降级绕过归档/权限故障。P3-A 冻结具体调用契约。

### 4.4 四个概念及权限不变量

| 概念 | 含义 | 来源与变化 |
|---|---|---|
| Authorization Boundary A | 用户/Host 实际批准的设备、操作、精确对象、数据可见性和排除项 | TaskContract 与当前授权；Agent 不得扩大 |
| Initial Seeds S | 症状、报告上下文指向的起点 | 初始化建议；不等同全部授权 |
| Investigation Footprint F | 实际获得或尝试调查的设备/对象，可区分成功与失败 | 从读记录及现有活动范围派生；增量 |
| Exploration Frontier | 当前可考虑继续调查的相关对象、未确认邻接和未解问题 | 现有图、Leads、Need、inventory；不另建持久化图/队列 |

所有真实读取请求 r 必须满足 `r ∈ A_effective`。对于 scoped Scoping，`A_effective = A_case ∩ A_parent ∩ A_goal ∩ A_tool`，父级的精确目标、命令、协议、对象和窗口约束全部保留。初始 Scoping 在 Case 授权和真实工具约束内选择目标；初始 seeds 与已有 footprint 不是额外的设备访问上限。父委派范围不是可自由增长的 footprint。

建议采用**逐跳相关性探索**：以症状相关种子/已知对象为起点，每次根据当前材料选择一个相关邻居或明确相关对象；发现下一跳后可继续，直到目标充分、无进一步价值或资源耗尽。不要求只能距离初始种子一跳，也不允许无目标扫描全网。已有拓扑能直接定位远端相关设备时可以直接读取；不强制先读所有中间设备。Host 不用 LLM 或固定拓扑规则判定开放式相关性，Agent 在 `purpose` 中解释即可；对未授权/未知身份/不可用工具的请求，Host 确定性拒绝。

### 4.5 实际读取与足迹更新契约

1. 目标选择使用已授权 inventory 的规范设备 ID；LLDP 报告方的局部远端标识不能凭名字自动转成已授权设备，复用 P2 attested alias；无法解析时保存 Lead。
2. 授权读取不因设备不在 seeds 或初始 footprint 而被拒绝。沿用现有准入、规范对象、Case revision、预算与事务。在实际派发/提交的已有记录中反映调查足迹，不另设独立 revision/lifecycle。
3. 如果下游 `InvestigationScope.admits` 等依赖活动 scope，复用现有 scope 更新/核定能力，使合法新目标可读并让后续消费者获得相应结构上下文；不得因增加 observation_targets 自动增加原本排除的 fault_search_targets，或获得新的操作、配置段和精确对象权限。P3-A 必须核对 `revise_scope`、`grant_exact_targets` 和读协调器的真实语义。不可用现有契约时提交最小修改方案待冻结，不使用绕过校验的临时 scope。
4. 未授权邻居可作为允许披露的当前材料中的局部线索被记录；不可访问该设备、读取其独立证据或提交其未经观测的状态。当前 P2 节点/边身份与来源校验仍生效。
5. 拒绝请求零网络派发、零物理读取计费，不增加成功足迹；实际超时/失败派发计费一次并记录尝试；复用已归档材料不重复计物理读取。
6. GDA 委派的 scoped Scoping 与 HVA `RequestDiscoveryAction` 继续使用原委派约束、父预算、原接收方和 GDA 首次 HVA handoff gate。不得通过 Scoping 间接绕过这些规则。父级明确授权范围外的目标由原委派方处理，不自行申请扩大权限或生成新 Assignment。

## 5. P3-C：工具、证据交付与上下文简化

### 5.1 保持七种语义工具

下列是目标 wire 职责，不是要求重命名全部参数。P3-A 先抽取 P2 最终 SDK 实际 schema，再提出精确删改字段及消费者；所有示例为推荐契约，需与冻结的 P2 参数兼容语义核对，不引入旧工具 alias。

| 工具 | 模型需要决定的内容 | Host 自动维护 / 保留校验 |
|---|---|---|
| `read_network` | device, operation, 必需 scope/args, purpose；仅有需要时 refresh reason | 真实能力、设备/精确对象权限、命令映射、预算、请求 ID、归档 |
| `read_cli` | device, command, purpose；必要 refresh reason | 白名单、厂商/配置段权限、执行超时、缓存适用性 |
| `inspect_evidence` | 查询操作、材料 ID、需要的窗口/范围或关键词 | 同 Case/角色交付、引用归一、访问预算、截断 |
| `query_topology` | 已有 mode、node_ref/选择器/关系类型/路径目标及必要边界 | P2 统一图查询、可见性、语义类型、有限搜索 |
| `submit_topology_update` | 增量 objects/relations、必要属性和 basis_refs、Need/Lead 更新 | P2 身份、来源、冲突处理、批次事务与变更回执 |
| `load_skill` | skill/section 或查询目的 | 可用 Skill、边界、按需交付 |
| `return_result` | 当前调查摘要、充分性意见、未解问题、限制 | 收集已提交引用、计量、真实停止原因、合法交接 |

不向模型暴露 Case CAS、epoch 构造、全量内部 ledger、全部已有来源、稳定 ID 的生成逻辑。已有节点更新使用 `node_ref`、变化属性及其依据；已有边用规范端点和类型。保留 P2 批次原子拒绝、材料真实性和逐属性依据。模型不能填写 Host 决定的 outcome、scope grant 或任意 provenance。

### 5.2 证据交付的最小闭环

```text
read_cli / read_network → Host admission → Gateway
→ 原始回显完整归档（或明确失败/采集截断）→ Observation / Evidence
→ 在下一模型请求中交付有界可用窗口 + 合法引用
→ Agent 理解材料 → submit_topology_update → COMMITTED / NO_CHANGE / REJECTED
```

- 归档先于可用材料交付。完整归档不等于模型已读；采集截断与模型窗口截断分别表达。失败不能生成伪 Evidence。
- 小回显在现有 raw-output 授权、上下文和资源允许时直接交付；大回显只交付有界窗口、总字节及未读区间，使用 `inspect_evidence` 按需继续。不要求为了小回显的同一窗口反复调用 inspect 以制造形式合法性。
- 保持 P2 的 `obs:` → 已确认交付范围 `receipt:`/`span:` 归一。只在当前角色、当前有效材料和真实确认的窗口内由 Host 自动绑定；多义或未交付时明确反馈需要哪个窗口，不默认扩大到整份原文。已归档不等于已交付，网络结果不可授权跨角色读取。
- SDK 实际模型请求完成其现有确认流程后，才登记交付；发送前准备、重试、上下文裁剪、模型异常不得虚构已读材料。保留原有预算、事务和归档完整性保护。使用现有 delivery primitives，合并仅重复包装的 Scoping 逻辑，不重写全局 Evidence Access。
- 允许读取和提交同批独立调用；同批调用不能引用本批尚未返回给模型的新数据。新材料须在下一轮确认交付后使用。按现有 tool_call_id 关联，不能丢弃合法独立调用或伪造执行反馈。返回结束与提交同批的处理应先完成已合法派发的提交，再按真实结果结束；不得在 return 后继续新物理读取。

示例（仅说明 P2 兼容的最小增量；占位 ID 不代表真实材料）：

```json
{"objects":[{"node_ref":"topology:node:…","attributes":{"oper_status":"DOWN"},"attribute_basis":{"oper_status":["receipt:…"]}}]}
```

### 5.3 错误反馈与恢复

复用现有错误 code、stage、字段路径及简短原因。建议每个拒绝返回：操作、是否实际派发、是否可修正、具体字段/权限/材料问题、合法下一步（若确定）。禁止用泛化 `INVALID_ARGUMENT` 掩盖已知字段错误，也不返回设备密码、完整未授权回显或内部栈。不得由 Host 猜测/补齐网络事实或把非法引用改成任意合法引用。

模型可以根据错误自行修正或转向其他合法调查；重复相同的无效调用、未变更提交不得延长无进展计数。重试受同一总预算和时限约束，不另开无限 repair-only 循环。保留真实独立工具调用及幂等结算。

### 5.4 上下文工作集与模型可见性

Scoping 模型主要看到：症状与目标、授权操作/设备及关键排除、初始种子、当前相关拓扑摘要、待解 Need/Lead、必要材料引用和本轮已交付窗口、当前有效额度、上轮工具反馈。已有拓扑分页查询和 Evidence 按需读取仍可用；不要每轮重发所有回显或全图。授权 inventory 与 `LIST_DEVICES`（已知图设备）明确区分。

删除 Scoping 专用的冗余镜像字段、重复摘要及无消费者投影；不把 GDA 假设历史、E–C–H 完整图、Assessment/Repair 全量状态注入 initial Scoping。委派 Scoping 只获得相关目标及必要已授权上下文。复用现有 ContextPack 与投影接口的必要部分，不增加新的共享知识层；如果最小 Scoping 视图可直接由现有 projector 产生，就不创建额外 Manager。P3-A 给出真实发送前/后 system+tools+initial payload 字节数（分别计量），典型调用的必填字段数、重复内容和最大窗口；若可可靠取得 tokenizer 则同时报告 token，否则不伪造。P3-E 使用相同输入对照，解释未减少部分；不以削弱授权或网络语义换取体积下降。

## 6. P3-D：资源、认知进展与终止

### 6.1 统一资源预算，显式保留交接余量

沿用唯一 Case 预算账本（P1 的 VERIFICATION）和当前 Assignment 预算，不另建 Scoping 持久化 ledger。局部额度仅是对现有账本增量的上界。各资源按以下原则计算：

`effective_remaining = max(0, min(local_remaining, case_remaining - explicit_case_reserve, parent_remaining - explicit_parent_reserve))`

无父任务时忽略 parent 项；仅对确有下游需求的资源保留 reserve，每项只扣一次。initial 和 delegated 使用同一计算逻辑；保留父委派回传所需余量。独立 Scoping-only 验收不需 GDA/HVA 后续额度，但仍保留本阶段最终交付所需资源。时限为已有 Case/Assignment deadline 与局部 deadline 的最小值；真实 SDK 重试、超时与派发计量继续遵守现有规则，必须注明逻辑轮次与实际计费调用之间的差别。若现有 LLM 计费契约不一致，P3-A 冻结口径，不能另建计费系统。

**冻结的初始配置（P4 付费验收另行核定）**：正常 initial Scoping 局部上限 12 次物理读取、18 次模型调用额度、24 次 Evidence 访问、64 KiB 累计模型 raw bytes、180 s；正常 Case 下游保留 3 次模型和 2 次物理读取，保持原保护量但只在一处计算；证据资源的下游保留量由 P3-A 核对实际总配额后提出明确值，不沿用隐式四分之一扣减。局部值不得超过 Case/父级总额；允许显式配置更小值或按阶段授权调整。若总额度太低，模型可见实际可用资源及原因，不伪装成局部配置足额。180 s 不取代更短的真实父 deadline；不按厂商名称在多个层重复覆盖时限。委派额度由父级现有契约和显式局部上限决定，P3-A 冻结其数值及 reserve，不放宽父预算。

保留最后一次可用模型机会用于提交已经交付材料和 `return_result`（计入同一额度，不额外赠送调用）。Host 在无模型/时间余额时可以直接交付已提交部分结果，不再强行请求模型总结。不引入独立 CLOSING runner；必要的“仅可使用已有材料结束”通过剩余额度/现有工具可用性表达，移除重复 closing 与 repair-only 计数和控制分支（若仍在基线）。物理读耗尽不等于证据查询/提交耗尽。

### 6.2 有效进展：区分认知产物与材料获取

建议使用一个有界连续停滞计数，另保留观测统计用于审计，不另建 tracker。按完整模型轮次（模型响应及本批合法动作结算）观察实际变化：

| 行为 | 判定 |
|---|---|
| 新增/更新具有有效来源的相关节点、属性或边；真正解决 Need；产生/关闭具有新材料或新具体对象的相关 Lead | 结构/环境认知进展 |
| 新的、与当前调查目的相联系且已交付的有效观测或此前未读材料窗口；必要新 Skill 首次交付 | 获取进展；允许随后进行提取/解释，不能据此声称任务完成 |
| 重复读、相同窗口、相同图更新、仅重复来源/无实质变化、空 COMMITTED、无关 Case revision 变化 | 不算新进展 |
| 参数错误、权限拒绝、缓存命中无新材料、模型仅重复说明、无结果工具失败 | 不算新进展 |

新材料的机械新颖性使用现有规范 ID、实际交付范围、当前语义变化回执；新 obs ID 本身不是进展证明（同请求同内容的重复刷新除非有实际新变化/填补明确范围）。Host 只判断确定性变化，不判定开放式网络语义的价值；Agent 负责关联目标，不能靠任意新 ID 或反复生成文本重置计数。新 Skill 只给首次有界机会，不因重复加载延长任务。有效获取进展可重置停滞计数，防止刚读到材料便被终止；同时全部行为受硬预算约束，不允许读新材料无限延长。

建议连续 2 个完整轮次既无认知进展也无有效获取进展时停止继续探索；若尚有已交付但未提交的材料且有合法模型额度，最多使用已预留的最后一次结束机会。不是连续两次工具失败就结束；同批内合法成功不得被错误调用覆盖。取消重复的 `no_progress`/`rounds_without_discovery` 控制语义（保留一个停滞判定及必要的审计统计）；不能用图 revision 或单纯 COMMITTED 替代实际变化。完整轮次内新合法读取应在下轮可被理解与提交。

### 6.3 充分性与停止原因

Scoping 的充分性依赖 Case 症状和调查目标，不要求所有 Case 完整端到端拓扑或固定图节点数量。Agent 说明已建立的环境知识及尚未知内容；Host 检查声明与真实已提交产物/目标契约是否一致，不充当语义裁判。

| 场景 | 可交付条件 |
|---|---|
| 局部设备/协议对象问题 | 相关对象/属性或依赖及真实来源；允许单对象，不能仅凭一个通用 Observation 就宣称充分 |
| 涉及跨设备连接/路径的调查 | 提交/复用相关关系、路径查询结果及缺口；若关键关系仍未知则部分交付，不以孤立节点代替 |
| 显式 path_goal | 使用 P2 当前图算法验证该结构路径的完整性；`COMPLETE / UNVERIFIED` 只能说明结构路径，不自动满足其他目标或证明转发 |
| 已有材料足够 | 允许零物理读取，从已实际消费的材料及可用图得到充分环境知识 |
| 权限、能力、材料或预算限制 | 交付已有部分知识和限制；无可用结果时 BLOCKED |

推荐复用现有 `ANSWERED / PARTIAL / BLOCKED`、agent sufficiency 与 stop_reason。`ANSWERED` 需要 Agent 明确选择充分、具备实际可交付的目标相关结构/环境产物、无与目标直接冲突的未解必要条件，且未将显式不完整路径称为完整；允许无关/非必要环境缺口仍存在并明确交接。Host 仅核对明确的目标字段、引用有效性和结构事实，不从症状文本硬编码故障分类或实现语义充分性裁决器。对未显式结构化目标，依据 Agent 的目标关联和未解项声明，Host 不宣称语义已验证。裸 Evidence、任意 Span 或一句 SUFFICIENT 不足以满足；不强制新增图边来装饰结果。有效旧图和已解 Need 同样可满足相关目标。

停止原因建议映射到现有可用字段：Agent return sufficient/partial、no progress、resource exhausted（注明资源）、authorization/capability blocked、archive/integrity failure、model unavailable/timeout/cancelled。停止原因与 outcome 分开；资源耗尽不能自动升为 ANSWERED，实际有已交付且提交的有效部分产物返回 PARTIAL，完全无可用环境结果返回 BLOCKED。已在正常 return 时达到目标的情况不因恰好用尽额度而降级。显式完整路径不能覆盖其他未满足条件。不得伪造 Agent summary 或使用模型没有给出的充分性。

## 7. HANDOFF、审计及安全不变量

复用 P2 的 ScopingResult、`topology_refs`、`lead_refs`、Need 引用、Observation/Evidence/Span 引用及已有交接协议。Host 从当前已提交且可见的实际数据收集有界引用，保留摘要、未解条件、限制、真实 outcome/stop_reason、计量；不重复复制整张图或原始回显。GDA 通过共享池按需读取，保持其独立材料交付；委派 Scoping 回原委派方，HVA Assessment 规则和父权限不变。空结果、部分结果、超时、取消和异常需保留已经合法提交的材料；事务失败的批次不进入 handoff。不可把拓扑属性当作方向性因果依据。

审计复用现有事件/日志，至少能够还原：启动或真实阻断、有效授权/种子、每轮模型输入的摘要及真实工具 schema、工具调用与拒绝/派发/复用、归档及交付窗口、图变化、实际预算、停滞判定、最终结果与接收方。复用既有 `scoping_started`、`scoping_input`、`scoping_read_admitted`、`scoping_tool_result`、`scoping_turn`、`scoping_result` 等实际存在的事件；名称以 P3-A 核对为准，不新增重复事件体系。审计内容脱敏，不记录秘密。已有 Case CAS、材料适用性、原子提交、角色/跨 Case 隔离和修复失效保护不得删除。保护历史数据库、归档和用户工作区。

## 8. 文件与符号处置矩阵（P3-A 核验后冻结）

以下均相对 `src/anthill/`；外部脚本/测试为仓库根路径。REPLACE 表示替换现有职责中的错误行为；EXTRACT 表示移出仍有消费者的通用能力再删除旧机制，不意味着新增包。禁止机械按名称删除。

| 文件 / 符号起点 | 处置 | 目标及消费者核查 |
|---|---|---|
| `case/application.py::_interpret`、`_probe_live_capabilities`（若仍存在） | RETAIN / REPLACE / DELETE | 保留任务解释与初始化，退出自动前置物理 probe；核对 inventory、预算、能力 attestation、CLI 和显式计划 |
| `diagnosis/scoping/agent.py::ModelScopingAgent.interpret`、解释请求/提议、Protocol | EXTRACT / SIMPLIFY | 解释为既有初始化 helper，调查模型只承担环境认知；检查公开 import、测试注入、prompt 注册 |
| `entrypoints/bootstrap.py`、`entrypoints/cli.py` | REPLACE / DELETE | 正常 Scoping 启动、显式统一额度配置；退出生产 skip 和自动 probe 的失效开关，更新脚本/README |
| `case/scoping.py`、`scoping_seed.py`、`scoping_prior.py` | RETAIN / REPLACE | 保留种子、权限与用户约束；删除仍存在的错误范围耦合，不扩大归因；检查 scope readiness 及精确授权 |
| `case/orchestration/scoping_runner.py::initialize_scoping`、`_ScopingPass.run/child_read/read_operations/permits_observation/child_pack` | REPLACE / SIMPLIFY | 种子不再冻结为读边界；统一当前授权、交付、预算和 handoff；保留 scoped parent 约束与既有事务 |
| `case/orchestration/dynamic_scoping.py::investigate_structure/build_scoping_result/InitialScopingLimits` | REPLACE / DELETE | 一个有界认知循环与明确资源计算，退出重复 closing、隐蔽 reserve、过宽充分性、重复控制状态 |
| `diagnosis/scoping/native_tools.py`、`contracts/scoping.py` | SIMPLIFY / DELETE | 七类语义工具，删除无消费者的重复机械字段与旧控制参数；保留必要区分及父委派引用 |
| `case/orchestration/context_projector.py`、`case/context_pack.py`、`contracts/context_pack.py` | SIMPLIFY | 仅收敛 Scoping 视图，去重与裁剪；不改写 GDA/HVA 的认识模型 |
| `case/evidence_access.py`、`case/orchestration/read_coordinator.py`、`diagnosis_read.py`、SDK delivery hooks | RETAIN / SIMPLIFY | 复用现有授权、实际确认、缓存、归档、事务与计费；删除仅 Scoping 重复包装而非全局安全契约 |
| `case/orchestration/topology_update.py`、`network/context.py`、`network/topology_query.py`、`path_reconstruction.py` | RETAIN | P2 单图与语义冻结；仅必要 wire/调用适配，不增加第二套模型 |
| `case/need_evaluation.py`、Case Leads | RETAIN / SIMPLIFY | 保留 P2 Need/Lead 数据契约；不重新创建旧 Context Discovery planner |
| `diagnosis/agents/definitions/scoping.md` | REPLACE / SIMPLIFY | 认知目标、逐跳相关探索、证据与结构分离、必要工具指导；不写具体 Q1 答案、固定命令或重复所有 Host 规则 |
| `case/orchestration/diagnosis.py`、`session.py`、`coordination.py`、`verification_host.py` | RETAIN / ADAPT | 仅迁移必要的 Scoping 入口、预算和结果接口，保留 GDA/HVA gate、Assignment/Assessment 和结案条件 |
| `tests/integration/run_scoping_experiment.py` 及实际 CLI/实验脚本 | ADAPT | 相同生产链、独立结束、脱敏轨迹、免费 Mock；真实运行仍须 P4 授权 |
| README 已登记旧 `NetworkRelation` 描述 | REPLACE | 同步 P2 当前图表达；只做已有偏差修正，不恢复旧模型 |

P3-A 交付逐符号 RETAIN/DELETE/REPLACE/EXTRACT/INVESTIGATE 清单：原职责、当前实际消费者、修改后唯一去向、拟删除测试、必须保留的安全断言。P3-E 验证 import、动态注册、配置、事件、SQLite、恢复、测试、脚本及公开入口闭包；不得仅通过 feature flag 停用已替代逻辑。

## 9. 分阶段实施与授权边界

P3-A、P3-B、P3-C、P3-D、P3-E 均已完成，用户已接受其软件实施和验收结果。下表保留实施任务及退出门槛。

| 阶段 | 实施任务 | 退出门槛 |
|---|---|---|
| P3-A 只读审查与冻结 | 在唯一代码基线复核 §2，绘制调用链，抓取真实 wire schema，检查权限与预算、基线失败、所有消费者；提交具体 §12.1 细则 | 用户冻结 D-P3 与新增细则前不改源码、不运行真实网络/付费模型 |
| P3-B 入口与探索 | 任务解释分离、自动 probe/skip 处置、合法动态调查足迹、授权与父委派测试 | 正常入口启动，已授权新邻居可读，未授权/父范围外零派发；旧重复入口退出 |
| P3-C 工具与数据交付 | 简化七类工具/Scoping 视图、归档后直接窗口、错误反馈、P2 拓扑增量提交 | 原生 SDK 轨迹完成读取→归档→真实交付→提交→查询；未交付/越权拒绝 |
| P3-D 预算与终止 | 统一额度计算、停滞判定、充分性、部分结果及真实 handoff；删重复控制机制 | 小预算、无进展、超时、错误与有效进展均有确定性结果，无假成功 |
| P3-E 清理与验收 | 退出替代逻辑及消费者；专项、P1/P2 安全回归、全量免费回归、代码与 wire 增删统计 | §10 全部通过或明确 BLOCKED，不伪造完成；P4 准入报告 |

实施中遇到超出冻结决策的真实冲突，报告具体代码、消费者、可选方案及影响，等待用户决定；不自行增加 fallback、管理器或新架构角色。不要求分阶段重复请求确认已经授权的细则。保留用户原有 `.gitignore` 修改，P3 最终单独提交。

## 10. P3 专项软件验收（P3-T01–T24）

### 10.1 共同要求

使用完整仓库的现有 pytest、Mock SDK/MockTransport、受控 Gateway 或本地回放、临时 v10 SQLite，执行实际 Application/Runner/原生 Function Calling/Host 准入、工具分派、归档、真实 wire 交付确认、P2 图操作与事务。允许模拟模型输出和设备回显，不允许 mock 掉被测的权限、预算、交付、拓扑搜索或停止决策。不得启动真实实验设备或付费模型。所有验收记录注明具体 fixture、事件、断言与测试 node ID。

主轨迹使用中性的三设备 SW1—SW2—SW3 合成案例（不是 Q1 答案）：初始种子 SW1，用户授权三台设备；初始图没有预置关系，模型回放根据 SW1 的 LLDP 报告选择 SW2，再根据 SW2 的新报告选择 SW3。使用实际匹配的 LLDP/接口材料与规范别名建立关系，区分单侧报告、互证及运行状态。准备另一台未授权设备作为对照；不要把所有目标、关系及命令答案预先注入 Scoping prompt。该轨迹仅证明工程支持能力，模型动作仍为脚本化输入。

| 编号 | 用例 | 必须验证的结果 |
|---|---|---|
| T01 | 正常模型诊断启动 | 从 Application 到 initial Scoping，正常路径恰好一次；首轮前无自动调查物理读；有真实症状、种子、授权及初始账本 |
| T02 | 任务解释缺口 | 解释只提议文本任务/种子，不能读设备、写拓扑、扩大授权；计费进入同一账本；D1 与用户意图澄清保留 |
| T03 | Capability 与必要 attestation | 常规启动无自动物理探测；静态已知、UNSUPPORTED、UNKNOWN、安全前置分别验证；必要探测真实计费且有明确来源；非法调用零派发 |
| T04 | 启动边界与旧 skip | 普通 Case 不因旧 skip 或空 seeds 静默跳过；空 seeds 但有授权 inventory 可开始；无安全目标/材料明确阻断；独立合法计划、离线模式及 D1 不受影响 |
| T05 | 新邻居增量探索 | 三设备主轨迹真实 wire：读取 SW1 后读取原始 footprint 外的 SW2，再读 SW3；真实归档、图写入与交接可追踪；授权集合不变 |
| T06 | 发现未授权邻居 | 可记录合法来源的局部线索，不解析为无授权可读设备；物理读取、独立材料查询、未经观测的远端状态提交拒绝；零派发/零读计费 |
| T07 | 身份与归因权限 | 未 attested LLDP 远端、同名设备/接口不错误合并；读取排除归因的设备不扩大 fault_search 权限；操作与精确对象约束保留 |
| T08 | scoped Scoping | HVA/GDA 委派的父范围、精确对象/命令和父预算生效；超出父权限的已获 Case 授权目标仍拒绝；合法子任务回原接收方；GDA gate 不被绕过 |
| T09 | 无新物理读取仍可调查 | 已有适用图/原始材料且读预算为零，可查询、复用、提取、提交和交接；没有材料时不能假成功 |
| T10 | 小回显直接交付 | 归档先于 wire；模型确实收到有界原文及引用；已确认窗口可直接支持提交，无需额外同窗 inspect；SQLite 重开可核对来源 |
| T11 | 大回显与窗口 | 模型截断和采集截断区分；未读范围可按需获取；引用仅限确认窗口；不能把部分回显当完整否定证据 |
| T12 | 交付边界攻击 | 未交付、未授权、跨 Case、跨角色或失效材料均拒绝；SDK 失败、上下文裁剪、重试未确认的窗口不得成为已读；真实已确认窗口不被无故拒绝 |
| T13 | 工具 Schema 与反馈 | SDK 实际七类工具语义正确；缺字段/错误端点/非法引用的字段级反馈可供下一轮修正；Host 自动维护机械信息；合法独立调用不被同批错误吞掉 |
| T14 | 统一图消费 | 语义匹配的邻接材料进入 P2 图；GET_NODE/GET_NEIGHBORS/GET_RELATIONS/FIND_PATH 使用相同规范 ID；缺边 UNKNOWN、物理路径 UNVERIFIED；无旧双轨 |
| T15 | 原子提交与幂等 | 一批非法成员零图/Need/Lead 写入；事务失败回滚；重试同更新不产生假进展；保留此前合法证据和一次派发计费 |
| T16 | 单账本及显式 reserve | 局部与 Case/父额度取最小值；正常与独立模式 reserve 差别；不同预算边界、重试、复用、失败派发、deadline；不重复收费或赠送结束调用 |
| T17 | 资源耗尽后的交付 | 物理读耗尽仍可利用材料；保留末次模型机会；模型/时间耗尽直接交付已有提交；无完整产物不标 ANSWERED；不得额外派发 |
| T18 | 停滞与真正进展 | 重复同内容刷新、同窗查询、空 COMMITTED、无关 revision、重复 Skill、无效请求均不重置；新有效窗口或结构变化重置；连续停滞达到阈值有界结束 |
| T19 | 获取与提取的轮次边界 | 新观察成功后允许下一轮理解和提交；同批错误不抹掉有效获取进展；新材料未交付前不能被同批提交引用 |
| T20 | 充分性与结构语义 | 单设备目标可合理 ANSWERED；跨设备必要关系未知则 PARTIAL；裸 Evidence + SUFFICIENT 不足；显式 COMPLETE 不覆盖其他未解条件；路径状态不等于实际业务可达 |
| T21 | Handoff 与恢复 | 初始结果交 GDA，委派结果交原调用方；实际引用、未解项、限制、预算和停止原因完整；GDA 独立获取原材料；v10 重开及已有 checkpoint/export 合法 |
| T22 | 超时、归档失败、取消 | 真实派发计费一次；失败不得生成虚假 Evidence/结构；已合法提交数据仍在，未提交批次回滚；不能通过 skip/fallback 绕过失败 |
| T23 | 职责与上下文 | Scoping 不写 Claim/Hypothesis/Assessment，不提供 RCA；未注入无关完整诊断状态；wire 前后统计；P1/P2 安全与数据契约不变；旧控制路径无生产消费者 |
| T24 | 回归与退出 | 全量免费回归对照冻结 2187/7/1 的 node ID，新增失败 0；七项历史失败有明确去向；旧库拒绝、静态检查、脚本入口、源码减法与报告完整 |

### 10.2 主轨迹必须提供的证据

记录各轮真实 SDK 调用参数和脱敏结果（可使用测试中的实际生成 ID），至少展示：

1. 初始种子只有 SW1；Case 授权允许 SW1/SW2/SW3，另一台设备拒绝。
2. 第一轮合法 SW1 读取 → 原始归档 → Scoping 交付窗口；尚未给出下一跳读取前，不预置完整图或脚本化 Host 扩展动作。
3. 回放模型引用已交付的材料提交 SW1 对象和邻接/Lead，再选择新的已授权目标；Host 记录足迹增长但授权不变。
4. SW2/SW3 的真实受控回显及来源形成可消费的当前图；关系类型与方向正确，不把接口描述当已证明物理关系。
5. 末尾 GET_RELATIONS、GET_NEIGHBORS、FIND_PATH 引用实际图 ID；结构可达与运行可达明确区分。
6. return_result 后 Host 持久化部分或充分环境知识并交接；GDA 输入包含实际拓扑引用，可独立读取原始材料；Scoping 不写 E–C–H。
7. 对照轨迹：未授权设备、父委派范围外目标、重复无进展、资源耗尽和无关系可用各走真实拒绝/停止路径。

## 11. 回归基线、交付报告与 P4 准入

### 11.1 七项历史失败不得按测试名称猜测修复

以下为 P2 实施报告中记录的完整 pytest node ID；P3-A 在实际基线复现或确认其现有状态，记录精确断言与失败原因。报告所述原因不是本次独立源码结论。

| 基线失败 node ID | 建议去向 |
|---|---|
| `tests/diagnosis/test_agent_roles.py::test_packaged_role_uses_full_prompt[diagnosis.verifier]` | P5：Verifier prompt 契约 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[False]` | P5：报告称 fixture 缺 read_feedback |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[True]` | 同上 |
| `tests/unit/test_device_config_capability.py::test_permission_policy_allows_bgp_by_default` | P3-A 核查真实授权及安全前置；不得直接放宽策略 |
| `tests/unit/test_p4_a_1_open_goal_and_assessments.py::test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | P3-A 核查读取授权；协作逻辑归 P5 |
| `tests/unit/test_raw_outputs.py::test_committed_case_authority_and_legacy_observations` | P3-A 核查材料访问与当前授权 |
| `tests/verification/test_plan_admission.py::test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | P3-A 核查 probe/attestation 依赖；计划准入专项不越界 |

只修复已冻结 P3 契约范围内、经证据确认的错误活跃逻辑；不得以基线失败名义更改安全策略或全量重写 GDA/HVA。对测试删除或替换说明旧契约失效依据和有效安全断言的新覆盖。按 node ID 比较而非只比较数字，确保无新增失败；报告真实未运行项，不以删除失败测试冒充修复缺陷。可复用 P2 的相同环境、免费 fixture、pytest 分片、ruff/compileall 与 git diff --check。

### 11.2 实施报告模板

交付 `Anthill_P3_Scoping_Agent_Execution_Realignment_and_Simplification_Implementation_Report.md`，至少包含：

- 基线与冻结决策：实际 Git hash、最新 AGENTS.md、P3-A 最终 §12.1、实施范围、冲突与用户裁决。
- 入口及角色：实际调用链前后对照；任务解释、probe、skip、独立入口和 scoped 路径的最终行为。
- 权限与探索：实际授权来源、scope/footprint 更新、父任务保护、拒绝轨迹及未扩权证明。
- 工具与交付：真实 SDK wire 示例、参数与错误、原始材料及确认窗口、拓扑提交和查询同 ID；模型输入体积、必填字段与调用次数对照。
- 资源与停止：实际配置、有效剩余额度、真实计量口径、停滞/终止/部分结果轨迹、正常与独立模式对照。
- 删除闭包：文件/符号级清单、原消费者、新去向，旧路径扫描、动态注册与测试证明。产品源码、运行时 prompt、测试、脚本分别统计新增/删除/净变化；不设人为删行配额，解释必要保留复杂性。
- T01–T24 逐项结果、全量免费回归 node ID 差异、历史失败与未执行项目；SQLite v10/D2 检查、工作区及历史材料保护。
- P4 准入状态、仍存在的工程风险、真实模型能力尚未验证。保存独立 Git 提交并记录最终代码基线；仅更新 AGENTS.md 中新增且已冻结的长期职责，不写入实验专用参数。

### 11.3 P4 真实 Scoping 验收准入（仅规划，不授权）

只有 P3 软件链路通过、无新增回归、必要权限和归档不变量成立后，才可单独申请 P4。使用真实 CTBench Q1、真实模型、生产 Application/Runner/SDK、真实网络工具、Evidence 交付和 v10 持久化，在 Scoping 交接时停止，不启动真实 GDA/HVA。独立入口不能替换模型 prompt、预置正确答案/拓扑或 bypass Host；可用与正式运行相同的工具能力与只读授权。

P4 前独立冻结 Q1 输入、合法拓扑与任务相关期望的评估规则（评估材料不注入模型）、真实模型/provider、实际可用网络环境、调用/读取/token/费用上限及截止条件。默认只申请一次真实独立运行，不擅自重复完整实验或跨协议消融。记录自主选择的动作、实际已交付原始证据、正确/错误/遗漏的对象与关系、局部路径和不确定性、权限/资源失败以及 handoff 质量；不能用图数量或软件测试通过替代语义正确性。若运行失败，先用轨迹区分模型选择、工具可用性、工程准入、交付、图语义和预算问题；不自动重试付费实验。CE/FRR 保留免费软件回归用途，不替代 Q1 真实验收。

## 12. 总体架构决策、实施细则与退出标准

用户已接受并冻结下列八项总体架构决策。§12.1 A1–A8 均为 ACCEPTED / FROZEN，P3-A 至 P3-E 均为 COMPLETED。本阶段付费模型调用为零。

| 决策 | 已冻结总体契约 | 状态 |
|---|---|---|
| D-P3-1 入口与解释 | 任务解释回归初始化 helper；正常模型诊断一次 initial Scoping；删除自动常规 probe 与生产 skip，保留安全 attestation、显式验证/离线/D1 及真实阻断 | ACCEPTED / FROZEN |
| D-P3-2 自主探索与授权 | Case 授权、种子、足迹和 frontier 分离；逐跳相关性探索，初始 seed 不限制已授权读取；父 Assignment/精确权限、归因排除与 GDA gate 不变 | ACCEPTED / FROZEN |
| D-P3-3 七类工具与交付 | 保持七类语义工具；Host 自动维护机械字段；小回显归档后直接有界交付；大回显按需窗口；P2 引用/原子契约及真实 SDK 确认保留 | ACCEPTED / FROZEN |
| D-P3-4 Context 与错误 | 现有 projector 生成轻量 Scoping 工作集；明确字段级错误；清理重复投影及无关状态；不增加知识层与运行时管理器 | ACCEPTED / FROZEN |
| D-P3-5 预算 | 单账本、显式局部上限/下游 reserve、父级最小约束、统一 deadline；推荐 12/18/24/64KiB/180s（§6.1），独立模式无下游 reserve；P3-A 补齐准确配置/计费口径及父级保护 | ACCEPTED / FROZEN |
| D-P3-6 进展与终止 | 单一停滞计数；新有效材料和实际认知变化均允许继续但不等于充分；连续 2 轮停滞停止，使用现有额度的一次结束机会；复用 outcome/stop_reason，真实部分交接 | ACCEPTED / FROZEN |
| D-P3-7 充分性与交接 | 目标相关可交付结构/环境知识+Agent 充分性；显式路径检查不替代因果；不要求全网或固定边数；复用 P2 结果与既有协议，GDA/HVA 契约不变 | ACCEPTED / FROZEN |
| D-P3-8 范围、清理及实验 | 保持 v10 与 P1/P2 冻结契约；消费者闭包清理；T01–T24 与全量免费回归；独立 P4 另行授权，无付费实验 | ACCEPTED / FROZEN |

### 12.1 P3-A 源码复核与实施细则（A1–A8 ACCEPTED / FROZEN）

本节的「基线」均指 `9fc746f4d9279f338a0e4d6a11894480e0a5b2f7`。已读取仓库根 `AGENTS.md` 和本规格，核对基线与工作区的产品源码、测试、脚本、配置及依赖锁一致。`8299a32` 相对基线只增加 P2 报告内容。§2 和文末依据保留原草案的历史来源说明，当前事实以本节为准。以下源码链接相对本规格，行号对应基线。标有 RETAIN / DELETE / REPLACE / EXTRACT / INVESTIGATE 的处置均为 A1–A8 中已冻结的处置。

#### A1 · 执行入口、解释与显式阻断（D-P3-1，T01–T04、T21）

**基线调用链**

| 入口与实际消费者 | 执行行为 | 处置 |
|---|---|---|
| CLI `_diagnose` → `build_application` → `VerificationCaseApplication.start/_start` | CLI 预览只解释输入。执行时先做纯文本 draft，再接入 inventory、创建模型和 Case 账本、核定解释、建立 Task/scope/seed graph，最后在无显式计划时进入 `_initial_result`。bootstrap 的 live 模式要求凭据及 SQLite。 [CLI](../src/anthill/entrypoints/cli.py#L284) · [bootstrap](../src/anthill/entrypoints/bootstrap.py#L30) · [Application](../src/anthill/case/application.py#L316) | RETAIN |
| `_initial_result` → `run_diagnosis` → `ScopingRunner.initialize_scoping` → `_ScopingPass.run` → `investigate_structure` | 模型路径持久化初始化，再启动 session 并调用 initial 入口一次。实际进入模型调查受 skip 条件限制。随后创建 GDA 自己的 EvidenceAccess，调用 `GeneralDiagnosisAgent.run`。 [Application](../src/anthill/case/application.py#L730) · [run_diagnosis](../src/anthill/case/orchestration/diagnosis.py#L169) · [ScopingRunner](../src/anthill/case/orchestration/scoping_runner.py#L128) | RETAIN 单链，REPLACE skip/终止回传 |
| GDA `delegate_scoping` → `TurnAdmissionService` → `pending_scoping` → `ScopingRunner.delegate_scoping` | 准入验证 Case/引用/已提交动作，要求留 GDA follow-up 额度，检查相同任务快照并派发同一 Pass。GDA 委派没有 HVA Assignment 对象。子 Pass 在首个适用 HVA handoff gate 生效时拒绝网络读。 [准入](../src/anthill/case/orchestration/turn_admission.py#L1650) · [派发](../src/anthill/case/orchestration/scoping_runner.py#L201) · [gate](../src/anthill/case/orchestration/session.py#L475) | RETAIN |
| HVA `RequestDiscoveryAction` → `discover_verifier_structure` → `discover_for_verification` → 同一 Pass | 检查 Case、父租约/有效期、边界及 anchor、模型余量，回传原 HVA，并由 HVA 自己准备交付。 [HVA 消费者](../src/anthill/case/orchestration/verification_runner.py#L1043) · [子任务准入](../src/anthill/case/orchestration/scoping_runner.py#L248) | RETAIN，补齐父原文限制见 A3 |
| 无模型无计划、显式计划、checkpoint/recover/export | D1 返回 `CREATED`，有 inventory 接入和初始化、零调查。有显式计划时走 `_verification_result`，先检查 scope ready。恢复调用 `recover_diagnosis` / SQLite 投影，图导出是只读入口。 [Application 分支](../src/anthill/case/application.py#L404) · [CREATED](../src/anthill/case/application.py#L806) · [resume/export](../src/anthill/entrypoints/cli.py#L346) | RETAIN D1/D2 和既有模式 |

**解释**。基线 `_interpret` 在安全核定后检测缺口，移除单纯 `NO_PROTOCOL_DOMAIN`。真实模型用 `ModelScopingAgent.interpret` 走同一 MeteredStructuredModel 的结构化 `propose`，独立 `_INTERPRET_SCOPE`，role 字符串仍为 `diagnosis.scoping`，无工具。它目前可输出整个 `ScopePrior`（含候选域、Need、fault targets 等），调用方还将全部 inventory 名称作为 `known_devices` 发出。已存在原文 constraint quote、阻断澄清、merge 后重新核定策略，遇解释模型超时、预算不足或失败时，已能确定的任务继续初始化，关键缺口仍由 `require_goal` 或澄清拒绝。 [解释与核定](../src/anthill/case/application.py#L529) · [请求/提议/模型](../src/anthill/diagnosis/scoping/agent.py#L64) · [merge](../src/anthill/diagnosis/scoping/merge.py#L33)

- **EXTRACT** 至现有解释模块。使用纯结构化调用和独立文本解释 prompt。为减少 Telemetry 与 SDK 消费者变动，建议保留现有 role 字符串，按结构化调用及现有 `scoping_proposal` 事件内容区分初始化与 native 调查。请求保留 `question`、去重后的 `draft`、`gaps` 和核定的设备名目录，删除模型请求 `case_id`、`known_devices`、`allowed_operations`、`device_platforms`、`device_capabilities`。Host 侧仍用完整目录检测缺口。提议保留 `goal`、`symptom_types`、`requested_constraints`、两类约束引文、`output_spec`、`reported_context`、`confidence_notes`。以 `seed_hints` 取代整个模型 `scope_prior`，按已授权规范名称核定，用于初始化范围并与确定性 seeds 去重。初始 seed 最终进入 `TaskContract.scope_seeds`。删除解释 wire 的 `scope_prior.fault_search_targets/protocol_domains/candidate_domains/context_need_proposals/rationale` 和 `scope_prior.observation_targets` 旧嵌套入口。`ScopePrior` 类型、操作者的显式协议提示、仍有消费者的种子和 Need 核定逻辑继续使用现有职责。解释中的报告只作为报告材料。
- **DELETE** 解释端口的旧 `ScopingAgent` Protocol、`ModelScopingAgent.interpret` 以及 application/bootstrap 的 `scoping_agent` 参数、CLI `--scoping-agent` / `_load_scoping_agent`。同步迁移 `diagnosis/scoping/__init__.py` 的解释导出、`merge.py`、`test_scoping_agent.py`、`test_agent_roles.py` 的解释测试、`test_diagnose_entry.py` 的动态导入 fixture、各 `propose` 脚本响应与 README 解释链。用 Mock 结构化模型覆盖已有安全断言；纯初始化测试走真实确定性解释。调查模型保留 native SDK、角色定义与 prompt。删除生产注入端口前记录任何已知仓外调用，仓内没有据此保证仓外兼容。
- **REPLACE** 正常 Case 中 `initial_limits=None` 无事件返回、`[:12]`、无当前足迹直接 skip、`can_read/reusable` 推断后的 skip，以及 CLI `--no-initial-scoping` 和 bootstrap `initial_scoping: bool`。初始 Pass 可以没有 seed/anchor。初始 `ScopingGoal.known_objects/boundary_devices` 允许空并容纳所有合法起点，不受委派 12 项限制；使用 mode 约束，委派长度和 anchor 校验保留。初始 goal 的起点集合与 A3 运行授权分开。无任何可用模式时用现有 `scoping_result` 写零调用的 `BLOCKED`，有先前已提交产物走 A7；记录实际原因。初始化若因用户限制未明确或政策核定拒绝而抛错，保留该真实外部阻断。`initialize_scope` 的无可读设备保护维持，空 seeds 且有授权 inventory 正常启动。 [初始化拒绝与空种子](../src/anthill/case/scoping.py#L169)
- **REPLACE** `initialize_scoping` 返回该 Pass 的 `ScopingResult`；正常缺少可用物理读但存在授权可用材料时启动；无目标/可用材料等局部阻断时，仅在原 Case 限制允许下把真实结果交下游 GDA。无模型工具支持、Case 调用/时间已经耗尽或归档/CAS/完整性硬失败时进入现有 Case 停止处理，不启动新的调查或借 GDA 重试。保留原允许的 GDA 独立取证和首个 HVA gate。配套测试使用直接 GDA/HVA fixture，删除仅验证生产 skip 开关的断言。

#### A2 · 能力探测、attestation 与独立入口（D-P3-1、8，T03–T04、T16、T21–T22）

- **DELETE 常规自动 probe**。bootstrap 将 `probe_capabilities=live_agents` 传入 Application，独立构造默认 False。仅 model + `ContainerlabSession` + 可用 BGP peer status 触发。按授权设备优先走 seed、最多 2 次真实派发、最多 20 s、余读必须大于 2；每次在 `exec_read_only` 前扣同一 Case 账本 1。底层先 inspect container，检查运行及 FRR 镜像，再查 default IPv4 BGP summary，由退出成功将三类 BGP 操作标 SUPPORTED。它不走普通 read coordinator/evidence commit，也不证明特定 peer/table 的可用性。 `capability_probe` / `capability_probe_dispatched` 证据仅为 audit。 [应用探测](../src/anthill/case/application.py#L1007) · [物理探测](../src/anthill/network/environment.py#L234)
- **RETAIN** Engine/inventory 连接、静态 capability registry、平台适配、命令安全策略、`AttestedInventory.device_capabilities` 与 `EndpointAlias`。已明确 UNSUPPORTED 的操作零派发；UNKNOWN 仅表示尚未证明，运行时仍须通过 Task、adapter、能力参数、CLI 白名单及对象检查。现有 `READ_BGP_PEER_STATUS` 通过合法读取按需获得可归档观测，不因一次成功替其他操作、peer 或表签发 attestation。 `probe_gw` 的既有消费者用它做准入、平台/CLI capability 和目标枚举，应保留这一 Gateway 装配。 [连接](../src/anthill/network/environment.py#L179) · [网关](../src/anthill/network/gateway.py#L185) · [Inventory](../src/anthill/case/inventory.py#L72)
- **RETAIN 精确 view 与语义 profile 前置**。`pre_policy_view_status` 从当前且获准的非截断观测按 device/VRF/AFI/peer 派生，只有有效归一结果可证明 SUPPORTED，特定不支持错误可证明 UNSUPPORTED。未知可按现有准入安全执行该只读请求；已不支持则拒绝同一 pre-policy 视图，反馈既有可选方向，由 Agent 自行选择获授权操作。FRR verification profile 的 `AWAITING_ATTESTATION` 是验证物料/语义契约，依赖经授权的对应配置和语义适用性检查。目录、通用 BGP daemon 成功或 CLI 安全检查均不授予该语义。另有必要安全前置且无合法采集能力时明确 BLOCKED。 [view 准入](../src/anthill/case/orchestration/session.py#L317) · [adapter 错误](../src/anthill/network/adapters/containerlab.py#L242) · [profile 与 query-option 准入](../src/anthill/case/orchestration/verification_admission.py#L1225)
- **DELETE 闭包**。`_probe_live_capabilities`、`probe_capabilities` 构造参数/私有位、无其他生产派发消费者的 `ContainerlabSession.probe_device_capabilities`、`capability_probe_issues` 的 Containerlab/CTBench session、Protocol → Application → `run_diagnosis` → projector → ContextPack 投影。保留既有历史事件数据与读取。部署标识脱敏目前意外挂在两个开关上，改由模型 Case 装配直接启用，保持 `MeteredStructuredModel.project_payload`。迁移 `scripts/run_plan01_verifier.py:179`、`test_initial_scoping_handoff.py` 的 probe/toggle/缓存及预算 fixture、实验脚本的 probe 事件筛选，保留真正的读限制、脱敏、计费、unsupported/unknown 正负断言。 [构造与脱敏](../src/anthill/case/application.py#L356) · [projector 消费者](../src/anthill/case/orchestration/context_projector.py#L1064)
- **REPLACE 独立模式停止点**。现有 `tests/integration/run_scoping_experiment.py:78–208` 调用真正的 application/runner/SDK/SQLite，借 monkeypatch 抓初态、替换额度、截住 GDA 并取 handoff。这验证可共用链路，也表明当前还没有正式支持的 Scoping-only 停止入口。建议复用 `start → run_diagnosis → initialize_scoping`，在现有 Application/Runner 接线增加显式仅 Scoping 执行模式，持久化 `scoping_result` 和最终 Case 后在创建/执行 GDA 前停止。只读交接 Case 用现有 `ABSTAINED` 表达未做诊断结案，Scoping 的 ANSWERED/PARTIAL/BLOCKED 独立呈现；完整性失败沿用 Case FAILED。脚本继续使用捕获/MockTransport 边界，退出注入流程控制与额度 monkeypatch，真实网络运行仍需 P4 授权。 [实验脚本](../tests/integration/run_scoping_experiment.py#L78)

#### A3 · 实际授权、动态调查与父委派（D-P3-2，T05–T09、T12、T15）

| 基线权威及消费者 | 冻结后的行为 |
|---|---|
| Application `_resolve_policy/_contract` 以操作者限制、HostPolicy、inventory 及已核定解释构造 Task。Case/Gateway 和 SQLite Evidence 都按当前 Task 检查设备、操作、配置段，CLI 检查规范命令和白名单。 [Task 装配](../src/anthill/case/application.py#L655) · [策略](../src/anthill/case/policies/permissions.py#L127) · [归档读取](../src/anthill/case/sqlite_store.py#L101) | **RETAIN** Case 授权 (A_case) 为有效 Task 的设备/操作范围与真实工具权限交集。初始模式可选择任一已授权 canonical inventory target，并向模型显示 seeds 与授权各自含义。无授权邻居的原始名称作为可披露的本地 Lead；无远端独立读取、原文披露或远端状态写入。 |
| `initialize_scope` 的 `observation_targets` 是由 seed/prior 初始化的足迹，`InvestigationScope.admits` 同时用它做授权前置，targets 非空再做精确匹配。现有 child 固定取 goal boundary 与 authority.scope 交集、清空 frontier。与此同时 `read_operations`/native device enum 与 Evidence/Topology 都使用固定 boundary。 [范围](../src/anthill/case/scoping.py#L162) · [admits](../src/anthill/contracts/scopes.py#L713) · [child](../src/anthill/case/orchestration/scoping_runner.py#L302) · [操作](../src/anthill/case/orchestration/scoping_runner.py#L712) | **REPLACE** 初始目标准入以 Task 授权核定，而非 seed/旧足迹；物理调用保留 gateway、规范参数、Case CAS、能力检查。GDA 子任务取 Case、当前活动允许范围和已提交子 goal 边界交集，精确 targets 存在时校验规范请求匹配，不仅校验 device enum。HVA 子任务另取 Assignment 的 granted/active scope、观察操作、CLI grant、leases 交集。HVA 仍走 `authorize_turn/permits_acquisition/permits_observation`，包括受限的 normalized config 及已授权 CLI 特例。所有模式的投影与写入使用同一份有效边界。 |
| 现有 `child_read` 检查 boundary/op 和 GDA gate，调用 coordinator、分派/复用、写 Case/账本/Observation/P2 graph；不增长初始活动 scope。GDA 的结构和原始材料读取随后仍限于 `session.scope.observation_targets`。 [child read](../src/anthill/case/orchestration/scoping_runner.py#L764) · [提交](../src/anthill/case/orchestration/read_coordinator.py#L369) · [GDA 可见性](../src/anthill/case/orchestration/diagnosis.py#L184) | **REPLACE** 初始模式用已有读提交事务扩展观察足迹。真实尝试由 dispatch/Observation 记录派生；已授权的新设备只有在成功且适用的 Observation 事务完成时，或已有合法适用材料经角色消费并提交相应结构时，才加入下游观察范围。同事务确定 Case/context/epoch 合法性、`replace_scope`、图/材料及预算，更新内存 scope 在提交之后；撤掉该设备的旧 frontier 提示。复用仅补此前没有的成功足迹，零物理读计费；重复读取、拒绝、失败、截断或仅报告的邻居不产生成功范围晋级。对已有已授权、可用材料的 evidence-only 模式同样成立。委派期间无活动 scope 扩张。 |
| `revise_scope` 会增加 `fault_search_targets`，活动 scope 有 exact targets 时还会合并请求 targets；由 GDA `review_scope` 消费并维护 Assignment 状态。`grant_exact_targets` 依赖 Ready 和活动 `admits` 再收窄。 [扩展](../src/anthill/case/scoping.py#L416) · [GDA 消费者](../src/anthill/case/orchestration/action_executor.py#L67) · [收窄](../src/anthill/case/scoping.py#L278) | **RETAIN** GDA 已冻结的 scope review/exact grant。初始观察用途采用同一 `InvestigationScope` 校验与 CAS，最小增量仅更新 `observation_targets/frontier_targets/revision`，按已定位可调查对象更新 readiness/detail。原 `fault_search_targets` 与 `targets` 原值显式带入，避免默认派生出权限；不会消耗 GDA 的 `SCOPE_PIVOT`，不会创建额外 scope 或新 Assignment。运行仅初始化时增长，先于 GDA/Assignment。已有 exact scope 不以设备足迹替代 exact 权限。 |
| HVA 的自己取证另有 `permits_raw/observation_is_fresh`，限制设备级、授予的 CLI stdout、或 exact capture stdout；基线 Scoping child 的 `local_access` 只绑定父 `permits_observation`，没有传该原文/freshness predicate。 [HVA 原文限制](../src/anthill/case/orchestration/verification_runner.py#L1211) · [child access](../src/anthill/case/orchestration/scoping_runner.py#L311) · [正交校验](../src/anthill/case/evidence_access.py#L227) | **REPLACE** 委派接线传入 HVA 现有原文与 freshness predicate，覆盖直接窗口、inspect、graph 的 root/receipt 适用性、topology commit。原文授权按 stream；观察/归一化可见不隐含整份 raw capture 可见。保持 HVA 独立接收窗口。T08/T12 包含同设备非精确 capture、旧 epoch、重用以及父范围外已获 Case 授权的反例。 |

**INVESTIGATE · LLDP 身份依赖**。P2 `select_topology` 只使用观察 ID、reporter、远端报值/端口匹配且 epoch、有效期正确的 `EndpointAlias` 解析局部端点；同名无 attestation 不自动合并。基线生产 Application 创建 inventory 时没有提供 `endpoint_aliases`，P2 类型/SQLite/图消费者可用，普通 Containerlab 接入没有发现生成可信映射的生产入口。P3 Mock 主轨迹通过现有 inventory 接缝提供可信 fixture，在对应观测真实提交后才可使用该 alias，不将链路预注入 prompt，也可由已独立规范确认的两个端点提交有来源的结构。若真实环境只能提供未核定局部别名，保留 NEIGHBOR_REPORTED / Lead 与 UNKNOWN，不把报告升为物理互证。P4 需验证其可信 inventory 来源；若需生产导入/签发能力，另行决策。 [Application inventory](../src/anthill/case/application.py#L760) · [alias 解析](../src/anthill/network/topology_query.py#L182) · [P2 正负测试](../tests/unit/test_topology_query.py#L111)

#### A4 · 实际 native wire、P2 增量提交与证据交付（D-P3-3、4，T10–T15、T19、T22）

基线 `ModelScopingAgent.propose_tools` 取包内角色 prompt，`scoping_native_tools` 动态注册，`scoping_native_action` 绑定 Host action；`kind` 的外层枚举已从 wire 去掉。下表来自实际 OpenAI SDK 的 MockTransport 请求，必填项指 SDK JSON Schema 的 `required`，有条件的 validator 要求另列。P3 保留七类名称和共享契约。 [角色调用](../src/anthill/diagnosis/scoping/agent.py#L221) · [注册/解析](../src/anthill/diagnosis/scoping/native_tools.py#L77) · [Schema 生成](../src/anthill/diagnosis/agents/native_tools.py#L300)

| 工具 · 基线 wire | 冻结建议 |
|---|---|
| `read_network` 必填 `device,operation,purpose`，可选 `scope{vrf,afi_safi,table},args,refresh_reason`。device/operation enum 分别下发，并非成对授权；Host 另查设备和操作的组合、capability 参数。 | **RETAIN** 这些字段。按现有 operation schema 约束条件参数，例如配置读取必有 `args.section`，BGP route 按 scope/table 约束 prefix/peer；不得自动选整机配置、VRF 或未知业务事实。Host 绑定内部请求引用和可确定的 AFI。 |
| `read_cli` 必填 `device,command`，可选 `purpose,refresh_reason`。省略 purpose 时基线填固定句。 | **REPLACE** CLI `purpose` 为必填（3 个必填），删除固定目的句；refresh_reason 只在有明确再采集目的时给出。审计与脚本使用真实 purpose。 |
| `inspect_evidence` 顶层必填 `request`。其 `operation` 为判别器，虽然各分支的 JSON Schema 用 const+default 未列入 required，实际判别必须明确给出。 `list_observations` 可选 `device,capability,vrf,afi_safi,table,section,archive_status,stream,cursor`。 `inspect` 必填 `ref`，可选 `stream,byte_range`。 `read` 必填单项 `observation_ids`，可选 `stream,byte_range,line,before,after`。 `search` 必填 `observation_ids,query`，可选 `stream,byte_range,cursor`。 `select_structure` 必填单项 `observation_ids,kind,anchor_byte`，可选 `stream,cursor`。 | **RETAIN** 操作与选择器，明确在实际 schema 标出 `request.operation` 为各分支必填。read 的行/区间互斥，before/after 仅用于 line，cursor 绑定角色及原查询；不支持 GDA reasoning / Assessment inspect。这里的内层 `kind` 是选择配置块或 JSON 对象的真实语义字段。 [Evidence contracts](../src/anthill/contracts/evidence_access.py#L33) |
| `query_topology` 必填 `mode`，可选 `device,relation_type,relation_ref,path_goal,cursor,node_ref`。`LIST_DEVICES/GET_RELATIONS/GET_DEPENDENCIES` 支持各自过滤；`GET_NEIGHBORS` 要 device，`GET_RELATION_DETAIL` 要 relation_ref，`GET_NODE` 要 node_ref，`FIND_PATH` 要 path_goal。 | **RETAIN** 现有选择器与 P2 path goal（`kind,start` 必填，`target` / `target_prefix_list` 二选一，保留 `policy_stage,investigation_topic,max_hops,max_paths`）。SDK 不发固定的 `operation=query_topology`。有查看权限且尚有相应访问额度时可用；体现在同图查询语义和同一 EvidenceAccess 计费。 [选择器](../src/anthill/diagnosis/agents/native_tools.py#L391) · [路径契约](../src/anthill/contracts/paths.py#L20) |
| `submit_topology_update` 顶层无必填。`basis_refs,objects,relations,removals,leads,close_leads,context_need_updates`。对象为 `ref,node_ref,object_type,identity,basis_refs,attributes,attribute_basis`，已有 node_ref 与新身份互斥。关系必填 `source,target,relation_type`，可选 `ref,basis_refs,attributes,attribute_basis`。删除必填 `ref,reason,basis_refs`，可选 `attribute`。Lead 必填 `statement`，可选 `ref,object_refs,objects,basis_refs`。Need 提议必填 `kind,question`，可选 `purpose,related_object_hints,related_symptom_indices,answer_target,ref,object_refs`；答复必填 `need_ref,answer,topology_refs`，可选 `completeness`。 | **RETAIN** 这些 P2 输入及约束，`ref` 是批内 alias 或已有目标，不能生成或替代稳定 ID。可确定的唯一 owner/单症状索引仍由 Host 补齐，有歧义由模型选择；不删逐属性依据、移除/失效字段及真实 Need 目标。无已确认来源的新建/修订拒绝。空更新或幂等提交回执表达 `NO_CHANGE`，无新 journal commit/无进展。 [拓扑契约](../src/anthill/contracts/topology_update.py#L17) · [项目与事务](../src/anthill/case/orchestration/topology_update.py#L181) |
| `load_skill` 顶层无必填，`skill_id,section,query` 可选，复用 SkillLoadProposal 判定选择。 `return_result` 顶层无必填，`summary,sufficiency,unresolved,limitations` 可选，默认 PARTIAL。 | **RETAIN** 按需 Skill 与现有自然语言字段。结束只接受这四类参数，无 outcome/stop_reason、授权、理由真实性或 IDs 的模型自填。引用由 Host 从确认的当前图/提交/查询结果收集。 [Scoping contracts](../src/anthill/contracts/scoping.py#L43) |

**交付基线与变更**

1. **RETAIN 正常链**。`child_read → DiagnosisReadCoordinator.commit_read` 经 Gateway 执行、验证和归档原始 capture，事务提交 Observation/Evidence/Parser 拓扑，再给 Agent。已经存在小回显自动窗口：`investigate_structure:790–821` 用 stdout hint / `access.execute` / detached feedback 取首窗，下一轮 `ModelDelivery.prepare` 复核并按最终 SDK 容量选 `evidence_working_set`。无 raw 权限/访问额度时只给合法的归档状态或归一化事实。**REPLACE** 仅收敛重复包装（`prepared/pending hints/detached` 分支的共同复核与投影），复用 `EvidenceAccess` 已有窗口和计费。未取完的大回显给已捕获长度、实际已读及 `unread_ranges`，按需查询。区分采集截断、窗口碰到限制、失真的文本与模型上下文省略。逐窗最大 **4096 B**，Scoping 每次请求 raw/projection 总计 **8192 B**，原始 capture 最大 **1,048,576 B**；一个大回显不会因已归档或其首窗送达而变成已读全文。 [自动交付](../src/anthill/case/orchestration/dynamic_scoping.py#L790) · [选择/计量](../src/anthill/case/evidence_access.py#L820) · [上限](../src/anthill/network/raw_outputs.py#L18)
2. **RETAIN** SDK 在裁剪、验证当前 Case/角色、准备并扣实际请求字节后才派发。只有可信 ChatCompletion envelope 才确认该调用真实发出的 tool/user 内容；确认在解析返回工具调用前，故答复参数格式错仍可能有已确认输入，HTTP/SDK 异常、未确认、被省略窗口不成立。重试重新做授权/epoch/裁剪、消耗额度，不依据准备阶段生成 receipt。归一化事实需要该角色确已收到有内容的 current fact；保留 archive digest、角色/窗口与来源的真实性检查。 [SDK prepare/dispatch](../src/anthill/infrastructure/agent_backends/structured_openai.py#L328) · [envelope](../src/anthill/infrastructure/agent_backends/structured_openai.py#L481) · [Evidence 确认](../src/anthill/case/evidence_access.py#L1116)
3. **REPLACE** 引用含糊处理。基线 `delivered_answer_receipts` 可将一个 `obs:` 展开至最多 8 个符合条件的同 actor 窗口。冻结为：当前角色实际确认的有效 substantive stdout 窗口唯一时自动绑定该 receipt；多窗口时要求明确 `receipt:` 或已交付确认的 `span:`。重叠但定位不同视为不同窗口，同一 locator 去重。`receipt_id` 出现在 wire 时可提示合法前缀格式。对提交验证，继续使用 `commit_topology_update.delivered` 的角色确认、当前 observation/active evidence、epoch、archive digest 和 owner 检查，不用图投影回查历史 receipt 来替代本次角色交付。历史 receipt 可在授权与适用性复核后支持读取已提交结构，GDA/HVA 必须另外取得原文。验证范围仅限已交付；依赖「整份未出现」的删除或否定陈述不得把 capture_complete 当作模型读完。保留 P2 原子事务和失效检查。 [归一](../src/anthill/case/evidence_access.py#L439) · [提交准入](../src/anthill/case/orchestration/topology_update.py#L56) · [P2 CAS](../src/anthill/case/orchestration/topology_update.py#L381)
4. **REPLACE 批次错误反馈**。保持合法窗口/cursor 的响应前快照、唯一 call ID、最多一更新、一结束、最多四普通动作的界限。基线在 `require_exposed` 处整批拒绝，也在带 return 时拒绝全部普通动作。冻结为结构性错误（重复/无法归属 call ID、超批容量、多个 update/return）拒绝批次；普通 schema、越权、未暴露工具按 ID 拒绝单项并继续独立合法项。提交在 return 之前，更新拒绝时给 return 明确 `TOPOLOGY_CORRECTION_REQUIRED`；结束同批只消费更新、结束，其它动作明确拒绝且无物理派发。已发出的物理动作照常结算。提交只能使用响应前已经交付的材料，查询/读取结果在下一轮确认后才可引用。 [整批校验](../src/anthill/case/orchestration/dynamic_scoping.py#L520) · [逐调用与快照](../src/anthill/case/orchestration/dynamic_scoping.py#L576)
5. **反馈格式**。保留 `stage/code/reason`、现有 field/path/detail 和 `tool_call_id`。例如 `TOPOLOGY_SOURCE_UNAVAILABLE` 指向 `objects[0].basis_refs[0]`，已归档却未送达则提示 inspect；两份已确认窗口时提示提供明确 receipt；无授权的设备指 `device`、未派发且无泄露；错误关系端点指 `relations[0].source` 或 `target`，提示可见 node ID/批内 alias。预算反馈指具体资源和剩余量，失败/参数纠正不伪造一次观测。无需额外模型修复循环。

#### A5 · 上下文投影与实际 SDK 体积（D-P3-4，T01、T12–T14、T23）

**基线**。`_ScopingPass.prepare_model_pack/child_pack` → `DiagnosisContextProjector.pack(goal,…)` → `build_context_pack` → `_scoping_context_view` → `MeteredStructuredModel.project_payload` → SDK。Projector 已在 goal 模式清空发现/认识历史的输入并筛当前材料，但仍构造共享 ContextPack，再由 Scoping 去掉 `hypothesis_lineage/epistemic_state/finding_summary/task_constraints.readable_devices/allowed_operations/budget_stage`。其余仍有能力参数表、重复预算/设备集合、Case/scope/revision/epoch、旧路径提示、读摘要和其他内部上下文。真实工具/工作集加在该视图外。 `_ScopingPass.child_read`、`investigate_structure.confirm/retry` 仍使用内部 ContextPack 的授权、来源及 CAS，GDA/HVA、导出和恢复有独立消费者。 [child pack](../src/anthill/case/orchestration/scoping_runner.py#L741) · [共享投影](../src/anthill/case/orchestration/context_projector.py#L806) · [Scoping view](../src/anthill/case/orchestration/dynamic_scoping.py#L54)

- **REPLACE** 把实际 wire 的 allowlist 收敛在现有 projector，删除外层 `_scoping_context_view` 二次投影。初始与委派共用以下选择，委派只保留与已核定 goal 有关且父级可见的条目。问题/症状与目标各提供一次。分别提供合法 seeds、授权 inventory 及按设备许可操作和有用的适用性/平台信息、配置段/关键排除、足迹摘要、当前相关节点和关系、Need/Lead、可用的引用与有内容的必要归一事实、已确认工作集/覆盖、需要时的 Skill 查询/加载结果、有效预算及上一轮 tool result。操作参数说明只保留一份精炼的 operation-specific binding（例如 `args.section`、view/peer 条件及来自父 Assignment 的精确选择器）。不能删掉只存在于 capability schema 的必需参数说明。static replay 命令清单在 replay 适配器只允许已捕获命令时仍是有效可用性提示。
- **DELETE Scoping wire 字段**。外层 `delegation_id`、`phase`、`progress.rounds_without_discovery/closing_guidance/guidance/remaining_evidence_resources`、重复 `admission_feedback`（逐项工具反馈归还给原 call ID，整轮协议错误只提供一份简短纠正提示）。`authorized_boundary_devices` 的旧固定边界由一处授权设备表与独立 seeds 替代。去除重复 `remaining_model_turns/remaining_network_reads/remaining_evidence_accesses/remaining_raw_bytes/remaining_seconds` 的多处表达，以一个可用额度块呈现。删除全量 `prior_raw_coverage` 重发，保留当轮/相关未读覆盖与结果中的 `scoping_raw_coverage`。内部视图移除 `case_id`、scope ID/revision、task/Need revision、`target_epochs` 的实现标识、`remaining_budget/budget_stage`、`read_feedback` 的重复镜像、`capability_transparency` 的重复授权、`prior_path_goals`、`scoping_result` 旧重复、`evidence_lineage/evidence_source_groups/hypothesis_lineage/finding_summary/epistemic_state/reasoning_graph/question_result` 和 `evidence_access_options.get_reasoning_graph`。保留 current/stale/authorized 的可操作含义。默认已省略的字段也不进入 allowlist。Skill catalog 缩为筛后的入口，不重发已交付的同一 KnowledgeSlice。裁掉附带原文或语义细节时必须同步裁掉其引用的角色已交付资格。
- **RETAIN 内部与其他角色闭包**。检查 `ContextPack/PackScope/ReadFeedback`、`compact_model_context`、`context_projector.pack/model_input/decision_input`、`verification_runner.verifier_pack` 和 `sqlite_store.scoping_results`。按实际消费者更改 Scoping 的确认/重试和角色 prompt 及脚本 fixture，保留 Case/Scope CAS 和证据 epoch 检查，不全局删除共享模型属性。`scoping.md/.toml` 的角色/工具能力仍在包内。脚本、断言及审计改读实际工具结果，GDA/HVA 的 `read_feedback`、`scoping_raw_coverage`、path/result/问答字段继续供各自消费者使用。 [投影消费者](../src/anthill/case/orchestration/context_projector.py#L1128) · [GDA prompt](../src/anthill/diagnosis/agents/definitions/diagnosis.md#L33)

**测量**。用仓内 `test_runtime_p01.run_case`（OpenAI Async SDK + httpx MockTransport、fake Docker、临时 v10），对仅获 CE 授权的合成案例抓实际请求体。解释请求为 JSON object 7,713 B。首轮 native 的 system 文本 UTF-8 为 **1,820 B**，tools 紧凑 JSON 为 **19,807 B**，user 初态文本 **6,918 B**，完整 HTTP body **29,469 B**。第二轮直接收到 CE 的 **259 B** 原文 stdout 窗口，完整 body **35,743 B**，user **11,206 B**，tool 文本 **1,028 B**。`scoping_result` 为 RETURN_RESULT/PARTIAL，账本为 2 LLM、1 physical read、1 Evidence access、518 B archive scan、259 B model raw。样例提高了 fixture 的 archive scan 与 access 额度以越过现有的隐式 reserve；未调整产品默认策略。动态时间和 IDs 会轻微改变字节数。P3-E 从 MockTransport 的 `request.content` 同时记录原始 body 字节数、system/user 字符串 UTF-8、仅 tools 的紧凑 JSON 及每工具 required；保持同一输入、网关数据、模型脚本、SDK 设置和批准的有效预算对比，报告计量口径与动态差值。此次没有可靠 token 测量。 [可复用 fixture](../tests/integration/test_runtime_p01.py#L77) · [已确认窗口测试](../tests/integration/test_runtime_p01.py#L549)

#### A6 · 单账本、限额、reserve 与派发计量（D-P3-5，T09、T16–T18、T22）

| 项目 | 基线真实行为 | 冻结细则 |
|---|---|---|
| Case `VERIFICATION` 配额与时间 | 默认 LLM 36（CLI 可选 28）、NETWORK_READ 24、VERIFY_STEP 32、SCOPE_PIVOT 2。有 SQLite 才注入 Evidence 64 accesses / 64 MiB archive scan / 128 KiB raw。调用者 quotas 可覆盖默认。Case 起点在连接前，`min(wall_time_seconds=600, CASE_MODEL_SECONDS=480)`。连接存在独立传输 timeout，一般不会计网络调查读，但 baseline 未把整个 connect await 包在 Case 剩余时限内。 [默认额度](../src/anthill/case/application.py#L167) · [启动](../src/anthill/case/application.py#L344) · [Evidence 额度](../src/anthill/case/evidence_access.py#L53) · [SDK 默认](../src/anthill/diagnosis/agents/structured.py#L19) | **RETAIN** 现有 Case 额度、旧 CLI Case 调用控制、SQLite 账本。统一局部 deadline，解释、连接后的初始检查、工具、SDK retry 都消耗同一个 Case 时限；连接至多使用现有传输 timeout 和 Case 剩余时间的较小者。 |
| initial 局部与 reserve | 默认 4 reads / 6 模型循环计数 / 8 accesses / 8192 raw B / 60 s，DeepSeek thinking 放大至 180 s。循环保留 3 model、2 read，另从全局硬编码 ACCESS_LIMITS 扣 16 accesses / 16 MiB scan / 32 KiB raw，与 fixture 覆盖值无关，容易把低额度整项扣成零。 [Limits](../src/anthill/case/orchestration/dynamic_scoping.py#L68) · [reserve](../src/anthill/case/orchestration/scoping_runner.py#L678) · [provider 特判](../src/anthill/entrypoints/bootstrap.py#L26) | **REPLACE** 局部 12 read / 18 LLM dispatch / 24 access / 64 KiB raw / 180 s。archive scan 由 Case/lease 的有效余额与工具逐窗限制控制，正常初始明确为下游留 3 LLM、2 read、16 access、16 MiB scan、32 KiB raw；保留旧默认保护量并可独立显式调整。小 Case quota 仍按公式钳制，允许测试和实际授权配置明确设置相应 reserve；没有隐式比例或自动扩大额度。独立模式同初始局部额度、无外部 reserve。 |
| delegated 与父任务 | GDA/HVA 无 InitialScopingLimits 时以 role max_turns 12、全局 4 reads/12 accesses 默认值、60 s（provider 可能改 180 s），留 1 LLM；HVA `remaining_reads` 分支直接用父余额并绕过局部 4。Case 中已预留父 lease，`VerificationHost.remaining_budget/access_budget` 是该 lease 内的余额与计量，不能和 Case 未预留余额直接取最小。 [循环](../src/anthill/case/orchestration/dynamic_scoping.py#L218) · [父额度](../src/anthill/case/orchestration/verification_host.py#L1119) · [父访问预算](../src/anthill/case/orchestration/verification_host.py#L508) | **REPLACE** 两种委派共用显式局部上限 4 read / 12 LLM dispatch / 12 access / 64 KiB raw / 60 s，受实际父额度及时间限制。GDA 直委派 Case 留 1 LLM 给父后续处理，其他 reserve 为 0，保留 Case/GDA gate。HVA 在父 lease 内留 1 LLM、1 access、4 KiB raw 和 2 MiB scan 供父接收/报告（后两项容许一窗与现有至多两次 1 MiB archive 校验，具体可配置），父 physical-read reserve 为 0。费用或预算不够时子任务可交引用和部分结果，父接收原文仍按自己的额度与授权。保留现有 Verification 租约，避免对整个父 lease 和 Case 重复计费。 |

- **统一计算点**。各模式驻留在现有 Runner/Pass 的配置与可用量计算，Application 传入显式限额和 reserve；bootstrap 默认装配同一配置，CLI 暂沿用 Case 级配置入口，有确切用例的局部配置由 Application/bootstrap 的显式参数传入，脚本直接传参数。退出现有 provider-based `scoping_seconds_for_model`、`delegated_scoping_seconds` 与重复局部计数配置。无父任务采用 `effective = max(0,min(local_limit − local_charged, case.available(resource) − case_reserve))`。有父 lease 的 Case 项采用 `case.available + 本父 lease 当前已预留金额 − 本父 lease 已用`，后两项使 Case 比较保留已划归本父的额度，其他 lease 仍扣除；再与 `parent.remaining − parent_reserve` 和局部余额取最小。父 lease 中已隔离的用量由其既有 Host 结算，Case reserve 只在相应边界保留一次。SDK 有额外 backend 限制时同样取小。时限取 local deadline、Case/SDK 剩余、父 Assignment expires_at/budget deadline/wall cap 的最小值。每项在派发/交付前重新核验。 [Case available](../src/anthill/case/budget.py#L259) · [父 deadline](../src/anthill/case/orchestration/verification_host.py#L281)
- **物理读取**。准入对照当前 authority，在决定新读或适用复用之后才检查物理额度，解决基线在 `_enabled`/循环预算检查直接隐藏/跳过 read、使缓存分支无法使用零物理余量的冲突。若工具未暴露 read，原样可在 inspect/query 取得已归档材料。真实派发成功、失败、超时各 1；权限/参数拒绝及 adapter 预检未派发为 0；cache/Observation reuse 为 0。读回执优先用 `feedback.physical_reads`，否则 adapter 计数；租约失败退款/回滚沿用 coordinator。取消/超时边界以 adapter 的实际 dispatch 事实结算；已有 transport 取消反馈须验证。如果外层取消发生在 dispatch 后、观察提交前，A7 规定仍走现有结算/清理边界，不用 CASE revision 或原始 blob 存在推断派发。 [coordinator 结算](../src/anthill/case/orchestration/read_coordinator.py#L369) · [admitted read](../src/anthill/case/orchestration/diagnosis_read.py#L22)
- **Evidence 费用**。归档首窗与显式 access 均由现有 `EvidenceAccess.execute` 路径一次结算，自动小回显保留基线一次 access（不是额外一次模型 tool call），现有 access 拒绝收费语义仍由 EvidenceAccess 决定。图查询目前也用这套 access 额度。archive scan 按实际校验/读取字节，raw 按每次派发真实窗口及已收费归一投影字节（重复投影/HTTP 重试实际发送则再次扣字节，也不增加已确认覆盖）。不得拿原始文件大小冒充模型字节；同步删除本地额外 `accesses` 硬计数。 [访问计费](../src/anthill/case/evidence_access.py#L1901) · [发送字节计费](../src/anthill/case/evidence_access.py#L1060)
- **模型费用与最后机会**。解释请求在 Case 账本计费，不从后续已经开始的局部额度重复扣。逻辑轮次用于审计和停滞计算；每一次真正 SDK dispatch（包括 transport retry）由 Case 或所属父租约扣 1，使用量/手册指标以账本为准。基线 `calls` 在准备请求前加，retry 也再加，因此可能大于实际派发；不得拿它当物理计量。非 SDK Mock 由已存在的 MeteredModel 边界扣，与 SDK 双计禁止。保留 SDK `max_retries=0` 和 Scoping 有界一次 transport retry，沿用发送前校验和 Case/lease 检查。局部或上游有效 LLM 余 1 时只允许已交付材料的提交与 return，当前请求可携带待确认但合法的本轮窗口；该机会使用同一可用调用，已消费则 Host 直接结束。失败重试消耗实际额度，不能在最后机会之外额外调用。 [meter](../src/anthill/diagnosis/agents/structured.py#L174) · [重试与派发](../src/anthill/infrastructure/agent_backends/structured_openai.py#L233)

#### A7 · 进展、停止、充分性与交接（D-P3-6、7，T15、T17–T23）

**基线**。`investigate_structure` 的 `batch_progress/no_progress` 按 read、EvidenceAccess、Skill 或 topology receipt 的真值更新。`rounds_without_discovery` 是第二个连续计数，当前只供进展投影；`repair_only`、`closing_turns`、`closing_available` 和 raw turn cap 再改变模型工具与终止。物理新 Observation 或查档成功可在实际 SDK 确认前抵消停滞。`child_load` 把首次出现的搜索字符串视为进展，拓扑回执把任意变更 ID（含来源/答复文本累积）纳入。`build_scoping_result` 允许 evidence/spans/usable obs/Lead 与 SUFFICIENT 组成 ANSWERED，并检查所有未解决 Need。Runner 又在 path COMPLETE 时将结果覆盖为 ANSWERED。 [两套计数与结束分支](../src/anthill/case/orchestration/dynamic_scoping.py#L835) · [Skill](../src/anthill/case/orchestration/scoping_runner.py#L905) · [结果构造](../src/anthill/case/orchestration/dynamic_scoping.py#L877) · [路径覆盖](../src/anthill/case/orchestration/scoping_runner.py#L481)

- **REPLACE 进展判定**。一轮是接受 SDK 返回并逐项结算的一次逻辑交互；同一逻辑轮次 transport retry 从账本计费但不自成停滞轮。一个连续停滞计数。认知变化使用真实提交的新/变更节点身份、有效属性值、关系、删除、Need 解决状态、有新材料或新具体对象的 Lead/实质状态变化。Parser 真实写图同样可计；仅增加等价来源、attrs 相同、空或重复 update、同义重复文字、无关 Case/epoch revision 不计。获取变化只用本角色 SDK 确认的新 substantive window/未读范围、确认的当前新事实或首次有用 Skill section。去重按规范请求、来源/epoch、内容 digest 与实际覆盖对照，刷新同内容不因新 obs ID 重置；仅目录搜索字符串变化或已有图的同样内容不重置。合法独立成功不被同批其他错误覆盖。Host 校验确定性差异，Agent 说明与目标的关联。复用 Evidence 的确认与 Topology/Need 变更比较，只在当前 Pass 用轻量内存集合，无新持久层。
- **REPLACE 停滞与关闭**。删 `rounds_without_discovery`、`repair_only`、`closing_turns/MAX_CLOSING_TURNS`、`closing_available`、`phase` 及旧进展指令分支，留下单一停滞计数与每轮简短审计。实际新抓取待交付时，在现有预算下留下一轮供确认和理解；待交付仅使 Host 有机会发送，不提前重置停滞。连续 2 个已结算轮无实质变化后结束探索；若还有可合法交付/已送达但待提交的材料且仍有模型余量，最多进一次同账本的结束机会，仅使用已有材料。无读量、无 raw 量或一次拒绝不独立触发 closing，仍可按现有额度使用图、非 raw Evidence、提交和 return。已有 GDA 父流程的 `ProgressAndStallTracker`、`previous_delegations/scoping_snapshot` 同目标防重复准入和首个 HVA gate 有独立消费者，继续使用，不能被本计数替代。 [GDA 同目标 gate](../src/anthill/case/orchestration/turn_admission.py#L1678) · [历史快照](../src/anthill/case/orchestration/scoping_runner.py#L94)
- **REPLACE 结果充分性**。统一以 Agent 明确 `SUFFICIENT`、真实已提交或已消费复用的适用结构/已解环境 Need、与该 goal 相关并覆盖确定性必需条件为 `ANSWERED`。Host 从本次确认送达的图查询、当前投影、本次提交和 P2 Need 评估收集可证产物，不使用未经送达的候选或任意 Case 全局 refs。无结构化条件时让 Agent 在摘要说明目标、关系与已知缺口，Host 检查可交付产物，无法独立验证开放语义。必要的未解项保留，允许非必要环境缺口；对当前目标活跃的明确 Need/anchor 按 P2 契约核对。裸回显、只有 Span/Evidence、孤立 Lead、重复来源及固定节点数量均不能直接充当充分性。局部问题允许单个目标相关、已提交/已消费到的结构对象及适用属性；显式跨设备路径或必需关系以同一 P2 图检查，`COMPLETE / UNVERIFIED` 只满足该结构条件，无路径时保留 UNKNOWN 与差距。有明确 path_goal 使用其约束，本文不改变 GDA 已有 `derive_path_goal` 的兼容入口，也不以路径结果覆盖其它未解项、Agent 未声明或 PARTIAL。 [Need 评估与提交](../src/anthill/case/orchestration/topology_update.py#L338) · [现有 path 推导](../src/anthill/case/orchestration/dynamic_scoping.py#L124)
- **RETAIN 结果载体，REPLACE 结束原因选择**。原 `ScopingResult`、审计事件和实际引用保留。正常接受 return 为 `RETURN_RESULT`，即使计量恰好耗尽也依实际充分性。有合法可交付环境产物但未充分为 PARTIAL，无可交付产物为 BLOCKED，仍可附合法的采集/缺口引用供下游自行读取。局部停滞用 `SCOPING_NO_PROGRESS`，模型预算耗尽用 `SCOPING_MODEL_BUDGET` 并说明局部额度或 reserve；单维工具耗尽保留现有具体资源反馈，只在无其它合法动作时用相应资源的现有停止/阻断码，deadline 用 `SCOPING_DEADLINE`；权限/能力无安全途径用现有具体错误码或 `NO_SAFE_READ_SCOPE`，模型故障用 SDK 既有 code，归档和事务完整性保留 `RAW_OUTPUT_ARCHIVE_FAILED`、`SCOPING_READ_COMMIT_FAILED` 或现有 CAS 错误。停止原因不再取最后一个次要工具报错覆盖停滞。现有 `scoping_started/input/read_admitted/read/read_reused/tool_result/turn/topology_committed/result/interrupted/diagnosis_context` 及 Evidence/LLM 审计足以还原，保留角色、调用/交付/账本关联。
- **RETAIN 事务、取消与接收方**。基线 `_ScopingPass` 见 CancelledError 写 `scoping_interrupted` 再传播，会跳过常规 result 和 working set 释放；本次建议在现有清理边界保证释放临时交付计划和处理物理派发的预留/已用。取消继续传播，正常接收方不接收虚构的完成回执，SQLite 已提交数据与中断审计可恢复；对未提交批次回滚。超时或归档/读提交失败在已有可持久化结果时结算此前合法产物，完整性失败不足以安全写报告时沿用 Case 失败处理。初始结果和 GDA 委派回 GDA（后者反馈 question link），HVA 委派的 REPORT 回原 Assignment，接收者各自确认原始窗口。使用 CAS 与现有 trace 结果持久化，禁止 Scoping 写 Claim/Hypothesis/Assessment。 [取消](../src/anthill/case/orchestration/scoping_runner.py#L378) · [结果事务](../src/anthill/case/orchestration/scoping_runner.py#L539) · [GDA handoff](../src/anthill/case/orchestration/turn_admission.py#L2232) · [HVA handoff](../src/anthill/case/orchestration/verification_runner.py#L1050)

#### A8 · 基线失败独立复核、退出闭包与剩余核定项（D-P3-8，T23–T24）

使用工作区 `.venv` 的 Python 3.13.16、pytest 9.2.0，禁用 pytest cache，单次精确运行 §11.1 七个 node ID，**全部复现**。以下简称用文件和参数唯一对应 §11.1 的完整 node ID。

| 基线 node ID（见 §11.1） | 实际失败与原因 | 建议去向 |
|---|---|---|
| `test_packaged_role_uses_full_prompt[diagnosis.verifier]` | 测试断言 definition_version 为 25，真实 verifier TOML 为 27，在 prompt 内容断言前失败。 [断言](../tests/diagnosis/test_agent_roles.py#L74) · [角色版本](../src/anthill/diagnosis/agents/definitions/verifier.toml#L1) | **INVESTIGATE P5**。核定 version 27 生效契约后同步 fixture，保留角色 prompt 的内容断言。 |
| `test_shared_claims_drive_next_goal_and_configuration_rca[False]` | 期望 ABSTAINED，实际 FAILED。双方共用 fixture 的 HostPolicy 允许 READ_CLI，但未授权 `bgp` 配置段；第 3 次 HVA 请求 `show running-config bgpd` 被规范映射为 bgp 段并拒绝。第 4 次 scripted HVA 直接索引 `context["read_feedback"]` 抛 KeyError。额外 trace 观察到先 `verification_read_rejected`，原因 `config section not allowed by task: bgp`，再 `diagnosis_failed`。 [fixture](../tests/integration/test_p4_a_1_vertical_slices.py#L101) · [两步脚本](../tests/integration/test_p4_a_5_epistemic_recovery.py#L513) | **INVESTIGATE P5**。显式授权正例 fixture 的 bgp 段，拒绝用例继续验证零派发。脚本应处理回执；在能走过第一个失败点后再复核协作和结案断言。 |
| `test_shared_claims_drive_next_goal_and_configuration_rca[True]` | 相同前置拒绝和 KeyError，期望 COMPLETED，实际 FAILED；也单独观察到前置拒绝。两参数尚不能抵达各自的 RCA/ABSTAINED 断言。 [失败断言](../tests/integration/test_p4_a_5_epistemic_recovery.py#L699) | **INVESTIGATE P5**。相同 fixture 核定，无结案 gate 改动。 |
| `test_permission_policy_allows_bgp_by_default` | Task 明确允许 bgp，但 `ReadPermissionPolicy(supported_operations=…)` 的策略段白名单默认空。`permissions.py:209` 拒绝 `config section not allowed by policy: bgp`。 [测试](../tests/unit/test_device_config_capability.py#L226) · [两层检查](../src/anthill/case/policies/permissions.py#L188) | **REPLACE 后续测试契约**。默认拒绝与双层显式允许正例分测，保留 all/denied/config scope 安全断言。 |
| `test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | Task 的 bgp 段及 normalized config 设备 grant 都已设置；fixture `_host_env` 构造 policy 时只转交两项 operation 集，没转交配置段。`VerificationHost.permits_observation` 在 normalized-config 特例之前的 `permissions.check` 返回 False，实际 False vs 预期 True。 [fixture](../tests/unit/test_p4_a_1_open_goal_and_assessments.py#L140) · [断言](../tests/unit/test_p4_a_1_open_goal_and_assessments.py#L773) · [Host](../src/anthill/case/orchestration/verification_host.py#L331) | **INVESTIGATE P5**。在 fixture 启用双层明确授权，同时保留窄 scope / 未批准切片反例；不改变协作派发。 |
| `test_committed_case_authority_and_legacy_observations` | 第 143 行 SQLite 重开后首个合法读取断言失败。Observation 已落盘，但 fixture 的当前 Task 仅授权 READ_DEVICE_CONFIG，未授权 bgp 段；`authorized_raw_ref` 用当前 Task 复核，`permissions.py:205` 拒绝。重开并未丢失文件。 [fixture 与断言](../tests/unit/test_raw_outputs.py#L102) · [SQLite 准入](../src/anthill/case/sqlite_store.py#L101) | **REPLACE 后续 fixture 的正例授权**。保留未提交/回滚/跨 Case/旧材料不可用断言，另验证当前授权撤销后仍不可读取。 |
| `test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | 模型已给 1 个 verification_plan 且 AWAITING_ATTESTATION 的断言已通过；adapter 收到 0 次，report 的 formal_stop_reason 是 READ_NOT_AUTHORIZED。fixture 的 Task 与本测试生成的 policy 都未明确授权 bgp 段。计划准入 `_option_issue` 在本地验证 option 时先走配置权限检查，无采集可建立 profile 前置。 [Task](../tests/verification/test_plan_admission.py#L113) · [policy 与断言](../tests/verification/test_plan_admission.py#L639) · [准入](../src/anthill/case/orchestration/verification_admission.py#L1235) | **INVESTIGATE 验证计划专项**。正例显式核定 Task/policy 配置段后再验证严格 FRR 适用性；保留未获授权零派发，不用恢复启动 probe 来修。 |

本阶段历史七项改动为零。前述五个测试文件的后续处理建议不自动授权 P3 修改 GDA/HVA/Verifier。P3-E 对照七个 node ID；若冻结范围内做 fixture 迁移，必须说明变化及保留安全断言。P3-E 已执行当前全量免费回归，按 §12.2 对照历史 2187/7/1 的失败 node ID。

| 闭包检查 | 冻结前结论与后续实证 |
|---|---|
| 产品入口 / 公共导入 / 配置 / 脚本 | **DELETE/EXTRACT** A1、A2、A6 的旧开关、解释端口和 provider 时间 helper。真实消费者包括 CLI/Bootstrap、`scripts/run_ctbench.py`、`scripts/run_plan01_verifier.py`、`tests/integration/run_scoping_experiment.py` 和 README；迁移测试 fixture 直进 GDA/HVA。检查 `test_initial_scoping_handoff`、`test_diagnose_entry`、`test_p0b_scoping_handoff`、`test_runtime_p01`、`test_scoping_topology_update`、`test_unified_topology_acceptance`、`test_verifier_action_backend`、角色及 native controlled 测试。迁移仅保旧控制行为的 skip/probe/closing 默认值断言；保留权限、预算、角色、原子、回滚和实际确认断言。 [实验装配](../tests/integration/run_scoping_experiment.py#L160) · [CTBench wiring](../scripts/run_ctbench.py#L223) |
| 动态工具、prompt 与状态字段 | **RETAIN** 原七类函数、既有 P2 来源/属性、当前授权与有效读取。 `submit_discovery_update`、独立 `DiscoveryRecord` 在基线的 src/tests/scripts 已无活跃符号（ALREADY REMOVED）。**DELETE/REPLACE** A4–A7 的 Scoping 专用 wire 镜像和控制字段。Runtime prompt 不引入具体实验排查序列。README 旧 `NetworkRelation` 据 §8 在 P3-E 修正。 |
| DB、序列化、恢复与下游 | **RETAIN** SQLite v10、D2、现有 Evidence 原文、Topology 的单一当前图（`topology_nodes/topology_edges`）及 Case/Context/Scope/账本 CAS。方案使用原 `InvestigationScope`、`ScopingResult` 及诊断事件；添加/删减的 payload 字段限 wire 或现有事件的可选审计数据。`DomainTransaction.scoping_results` 仍用 Pydantic 解码已有 v10 `scoping_result` 事件，历史 payload 要能打开；保留只读恢复、导出和 `repair/handoff` 的共享可见性与失效约束。核验新旧 v10 重开以及 D2 拒绝旧库，不迁移、不改写历史。 [schema](../src/anthill/case/sqlite_schema.py#L3) · [事件反序列化](../src/anthill/case/sqlite_store.py#L740) |
| 已冻结，实网能力待验证 | A2 的 Scoping-only 共用生产链，A3 的可信 alias 与父级原文边界，A6 的预留，A7 的足迹和停止规则均已冻结。P3-E 的三设备轨迹使用独立确认的规范接口和双端回显。别名 attestation 的正负例沿用 P2 图查询测试。真实环境的 LLDP、可信绑定与 Agent 自主能力由 P4 核对。 |

免费基线交叉检查通过 **101 项**（`tests/integration/{test_initial_scoping_handoff,test_scoping_topology_update,test_unified_topology_acceptance}.py`、`tests/diagnosis/scoping/test_native_controlled.py`、`tests/unit/test_sqlite_domain_store.py`）；另通过 A5 的单个临时 Mock SDK 抓包验证。产品源码、运行时 prompt、测试和脚本增删均 **0/0 行**。仓内只编辑本节，用户原有 `.gitignore` 改动保留。未连接真实设备或调用付费模型。规格文件当前匹配 `docs/.gitignore` 的 Markdown 忽略规则，变更已写入本地文件。D-P3-1 至 D-P3-8 已冻结。用户随后正式冻结 §12.1 A1–A8，完成 P3-A 并授权 P3-B 至 P3-E。

#### A9 · Verification 职责与生产消费者补充审查（仅作 P5 交接记录）

本项沿用 `9fc746f4d9279f338a0e4d6a11894480e0a5b2f7`，仅做只读源码追踪。按 AGENTS.md §2、§3.2–3.3 和 §5 划分职责。下列内容仅作为 P5 交接记录，不纳入本次 A1–A8 的冻结与 P3 实施范围。

| 机制 | 负责什么 | 真实落点 |
|---|---|---|
| HVA 开放式验证（认知） | 独立评价委派命题，提出必要条件和反证、选择获授权调查、给出四态 Assessment 和未解条件，经 REPORT 交 GDA。GDA 管竞争假设、修订及 RCA。 | `HypothesisVerificationAgent` + `ModelVerificationPlanner` + 包内 `diagnosis.verifier` prompt。 [角色](../src/anthill/diagnosis/agents/definitions/verifier.toml#L1) · [认知契约](../src/anthill/diagnosis/agents/definitions/verifier.md#L1) |
| Parser / Checker / 有限形式化分析（确定性计算） | Parser 将真实采集转为规范观测。Checker 在已注册谓词及有覆盖的证据、语义模型内评价一个 typed AtomicClaim，可返回 TRUE、FALSE、INCONSISTENT 或带原因的 UNKNOWN。对象规范化、图查询、来源适用性、命令策略与 CAS 各自服务实际消费者。 | `ObservationInterpreter`、adapter/parser、`verification/{objects,predicates,args,checkers,semantics}` 等。Finding 是 Checker 的有来源结果记录，四态 Assessment 是 HVA 的证据判断。 [解释器](../src/anthill/evidence/interpreter.py#L87) · [Checker 能力与适用边界](../src/anthill/verification/checkers/runtime.py#L444) |
| 历史 Verification 执行与编排（Host/Runtime） | 将模型或显式脚本提交的 typed Claim 准入为 Obligation，用 RequirementPlan 判缺口、产生 query options、调度获准读取、调用 Checker，并按决定性 Obligation/当前 Finding 判形式化子任务完成。保留其中的确定性安全校验。 | `admit_verification_plan`、`VerificationHost.admit/refresh/next_authorized_read/verify/goal_answered`、`HypothesisVerificationAgent` 的 formal 分支及报告状态。 [计划准入](../src/anthill/case/orchestration/verification_host.py#L710) · [取证调度](../src/anthill/case/orchestration/verification_host.py#L1302) · [结算](../src/anthill/case/orchestration/verification_host.py#L1437) |

**注册与真实生产路径**

- `diagnosis.verifier` 是 HVA 沿用的注册 ID，也是模型 dispatch/计费、Evidence actor、事件、脚本的当前关联标签。包内角色目录中唯一验证角色的显示名为 Hypothesis Verification Agent，两个模型验证模式装配相同的 Planner 和 HVA 类。显式脚本计划也实例化同一个 HVA 类，只替换 Planner。仓内注册和执行入口未发现第二个独立 Verifier Agent。 `VerificationHost`、`VerificationRunner`、`VerificationWork` 负责准入、派发和结算。 [角色加载](../src/anthill/diagnosis/agents/registry.py#L29) · [活跃装配](../src/anthill/case/orchestration/verification_runner.py#L982) · [显式计划装配](../src/anthill/case/application.py#L854)
- 正常路径为 `Application._initial_result → run_diagnosis → GeneralDiagnosisAgent`。GDA native `verify_open` 提交 premise 或已提交的单个 full mechanism。 `TurnAdmissionService` 绑定实际送达的命题、来源和 targets，提交已接受的诊断动作。 `VerificationRunner.execute_verification` 复核已提交动作与当前 scope/Case 后绑定 Goal、写 REQUEST；`authorize` 签发精确 Assignment 与预算 lease，或返回 BLOCKED，也可复用仍适用的已提交结果。 `VerificationWork.run` 调 HVA 并持久化结果/中断。 [GDA 装配](../src/anthill/case/orchestration/diagnosis.py#L203) · [Goal 绑定](../src/anthill/case/orchestration/turn_admission.py#L1270) · [REQUEST/REPORT](../src/anthill/case/orchestration/verification_runner.py#L766) · [结算](../src/anthill/diagnosis/hypothesis_verification/tool.py#L10)
- HVA 经 native SDK 使用获准的网络读取、Evidence、Topology、Skill 或委派 Scoping，自行选择调查。 `submit_verification_update` 经 `stage_verification_update` 验对应 Assignment、已真实交付的当前来源、引用和原子提交；`report` 选择当前适用 Assessment。Host 汇总和校验投影，分别表达 Assessment、执行结果和旧形式化状态。`_VerificationAssignmentSession.commit` 持久化证据/报告与 checkpoint，准备 HANDOFF，GDA 再独立获取原文、更新假设。完整 RCA 仍要求与所选机制绑定、适用、已交付且明确引用的 SUPPORTED HVA Assessment；可见 Finding 可作证据材料，无法单独满足该 gate。 [工具](../src/anthill/diagnosis/hypothesis_verification/native_tools.py#L39) · [Assessment 提交](../src/anthill/case/orchestration/verification_runner.py#L1410) · [checkpoint 与 handoff](../src/anthill/case/orchestration/verification_runner.py#L2514) · [RCA 准入](../src/anthill/case/orchestration/decision_admission.py#L66)

**历史工作流实际参与的位置**

1. **`verify_open` 的主认知链**。 `requested_operation=None`，Planner 和 HVA 进入 OPEN，Assignment 不允许决定性 typed Claim，wire 移除 `check_claims/retry_obligation`。有效独立 Assessment 及显式 `report` 可完成执行，无需创建 Obligation 或 Finding。基线的 `VerificationProgress` 仍调用 `obligations/planning_requirements` 并含 Finding/formal 字段，通常为空；CLI-only 投影才特判省略一部分空字段。GDA 准备上下文时仍 `refresh_obligations`，可见的适用 Finding 仍能作为后续输入、可执行性判据或可引来源。已存在的形式化产物消费者必须迁移后才可删字段。 [OPEN 绑定](../src/anthill/case/orchestration/turn_admission.py#L1365) · [Assignment](../src/anthill/case/application.py#L1187) · [OPEN wire](../src/anthill/diagnosis/hypothesis_verification/native_tools.py#L95) · [进展与停止](../src/anthill/diagnosis/hypothesis_verification/agent.py#L479) · [材料判据](../src/anthill/case/orchestration/verification_runner.py#L1177)
2. **OPEN 仍可触及旧调度**。 `discover_binding` 受已授予的 READ_DEVICE_CONFIG 与匹配的精确 peer/方向 selector 控制，工具注册不依赖 `formal=True`。HVA 显式选择后，经 `policy_binding_discovery → VerificationHost.discover_binding → _schedule_read → acquire_formal_read` 执行既有只读取证、解析和发布。`request_discovery` 才是委派 Scoping，两者消费者和结果不同。 [工具注册](../src/anthill/diagnosis/hypothesis_verification/native_tools.py#L104) · [绑定选项](../src/anthill/case/orchestration/verification_admission.py#L1288) · [调度](../src/anthill/case/orchestration/verification_host.py#L1253) · [HVA 调用](../src/anthill/diagnosis/hypothesis_verification/agent.py#L835)
3. **模型诊断中仍可显式执行 `verify_formal`**。GDA native 在有已安装且获授权的形式化操作、并通过可用性 gate 时暴露该工具。GDA 明确选用后仍由同一 Runner 和 HVA 执行，FORMAL 且有 VERIFY_STEP 才暴露 `check_claims/retry_obligation`。 `check_claims` 转 `EvaluateAction`；Host 根据已准入的 Claim/Requirement 选可执行 query、运行 Checker，产出 Finding 并推进 Obligation，允许形式化子任务按 discharge 完成。此分支仍是生产能力。仓内 Mock SDK 测试源码已有 FORMAL 菜单、真实受控读和 `PROOF_INSUFFICIENT` Finding 的断言。 [GDA 工具](../src/anthill/diagnosis/general_diagnosis/native_tools.py#L71) · [HVA 菜单](../src/anthill/diagnosis/hypothesis_verification/planner.py#L327) · [Checker 调用](../src/anthill/case/orchestration/verification_host.py#L1139) · [受控轨迹测试](../tests/integration/test_verify_open_controlled.py#L150)
4. **显式开发验证计划**。 `diagnose --plan → read_verification_plans → Application._verification_result → FakeVerificationPlanner → HVA → VerificationHost` 是无需模型的合法入口。脚本消费 `VerificationTurnProposal`、旧 `EvaluateAction/StopAction`、Requirement/Obligation/Finding，形成功能独立于 GDA 结案的格式化报告。Application 持久化其材料并返回 Case ABSTAINED。 [CLI 装配](../src/anthill/entrypoints/cli.py#L308) · [计划加载](../src/anthill/entrypoints/input.py#L122) · [无模型执行](../src/anthill/case/application.py#L833)

**P5 初步处置矩阵**

| 建议 | 对象与生产消费者 | P5 边界 |
|---|---|---|
| **RETAIN** | `diagnosis.verifier`、HVA、`VerificationGoal/Assignment`、Assessment/Cognition 更新、`VerificationWork`、REQUEST/REPORT/HANDOFF、GDA gate。 | 保留 HVA 独立调查和评价，无论 Checker 能力是否存在。Host 保留权限、父级范围、预算、真实交付、引用适用性和事务检查。 |
| **RETAIN** | `verification/checkers/{core,policy,runtime}` 的 typed Checker、`predicates/args` 和语义 profile/attestation；显式计划和 `verify_formal` 当前消费。 `requirements.py` 的 typed 证据覆盖/前提也限制 Checker 何时可判定。 | 将依据限定在支持的物料/语义/对象/覆盖。无 Checker、失败或证据不足保留 UNKNOWN。纯覆盖判定可以继续使用，适用性和安全证据不能因退出自动调度一同删除。 |
| **RETAIN** | Parser/归一化、`verification/objects.py`、P2 图和出处校验。 `ObjectSchemaRegistry/validate_object` 同时服务 Scoping native、Topology Pool 和 Need 评估。 [Scoping](../src/anthill/diagnosis/scoping/native_tools.py#L95) · [Topology](../src/anthill/network/context.py#L25) · [Needs](../src/anthill/case/need_evaluation.py#L143) | 确定性数据处理及安全边界独立保留，包名不决定架构归属。 |
| **REPLACE** | HVA 循环中的 `formal_pending/termination`、`next_authorized_read` 和 `discover_binding` 的旧调度接线；分别有 FORMAL 和条件式 OPEN 消费者。 | HVA 选调查、评价、报告；Host 可执行有边界的 typed 检查。把「匹配谓词→派发缺失材料→Obligation discharge」限制在明确授权的脚本或窄确定性用途。由这条链替开放 HVA 选择调查或用 Finding discharge 决定因果充分性会违反 AGENTS.md；真实主链已支持独立开放评估。 |
| **DELETE CANDIDATE** | OPEN wire 中的空 `progress.obligations/requirements/formal_answered/goal_analysis` 等历史编排镜像，以及 OPEN 对 plan-specific 状态的无实质读写。旧 `VerificationTurnProposal/StopAction` 仍有 `--plan` 消费者。 | 在分清活跃 Finding 引用、状态和可执行性依赖后，仅退出 OPEN 的历史装饰/重复控制。从 OPEN 移除字段不等于删除共享 v10 schema、协议或显式计划。 |
| **INVESTIGATE** | 模型侧 `verify_formal`、`check_claims`、`retry_obligation`，以及 Finding 的持久化、按适用性复用、GDA/HVA 上下文、结案引用、graph/export/recovery。 [读侧恢复](../src/anthill/case/application.py#L453) · [结案引用](../src/anthill/case/orchestration/decision_admission.py#L299) | P5 先决定是否保留模型侧 FORMAL 编排、如何将 Checker 作为可选确定性工具交给认知主体，并审查现有活跃及历史消费者闭包。该分支当前可执行，Finding 现阶段仍有消费者。 |
| **RETAIN** | 修复安全边界。`repair/handoff.load_handoff` 要求已完成诊断并复核 Case、版本、RCA anchor、当前可见性、配置/输出 digest；`RepairReader` 复核授权、epoch/基线、command，复用 Gateway 和 Parser。修复间接消费终态 explanation graph 的已提交证据/关系。 [交接](../src/anthill/repair/handoff.py#L208) · [读取](../src/anthill/repair/reading.py#L40) · [建议模式](../src/anthill/repair/workflow.py#L440) | 仓内修复生产入口未见调用 `VerificationRuntime.verify` 来验证候选，运行审计标记 `ADVISORY_ONLY`、`formal_verification=false`。保留适用性、来源、失效、授权与报表校验；不把现有 HVA Checker 推定为修复形式化安全门。 |

此项只读源文件与现有测试源码，未执行测试或模型。未修改产品源码、测试、权限与持久化协议。对仓外调用者没有作结论。

### 12.2 P3 最终退出标准

1. 正常模型路径真实支持自主环境调查，不存在自动重复调查、静默 skip 或初始种子冻结导致的非法限制；真实授权、父级约束不变。
2. 原生工具、Evidence、Topology 和 Handoff 形成一条连续、可追溯且简洁的执行链；所有合法消费者使用 P2 当前图。
3. 资源受控、进展有效、终止诚实，失败和资源耗尽不丢弃合法部分结果、不产生假成功。
4. 被替代机制及消费者彻底退出；没有新兼容层、额外管理子系统或架构职责漂移。
5. 对照 P3-T01–T24 核定软件退出，通过范围与保留项见实施报告。全量运行 2,178 passed / 7 failed / 1 skipped，另三项新增用例通过补充执行，总计 2,181 passed / 7 failed / 1 skipped，新增失败 0。T03 保留历史 FRR AWAITING_ATTESTATION 正例失败，现有配置权限规则继续适用。
6. 软件验收与真实能力验收分开标记：P3 `Software Acceptance: PASSED`；`Live Agent Acceptance: DEFERRED TO P4`。不声称真实模型已经能够完成拓扑还原。

**最终目标：Scoping 的工程职责不是让 Agent 完成固定的排障工作流，而是让它在明确授权和资源范围内真正自主地理解网络环境，并将实际获得的结构知识交给后续诊断。**

---

### 依据与复核范围

- `anthill_source_audit_12.06.tar.gz`：P1 前源码，已检查 Application、bootstrap、Scoping Agent/Runner、dynamic_scoping、Scope 与 prompt 等关键路径。
- `Anthill_Core_Execution_Realignment_and_Legacy_Removal_Plan.md`、`AGENTS.md`（本会话提供版本）：总体与长期职责约束；仓库最终版本由 P3-A 核对。
- `Anthill_P1_Legacy_Discovery_Execution_Removal_Implementation_Report.md`：旧执行链退出及单账本基线。
- `Anthill_P2_Unified_Topology_Pool_and_Legacy_Representation_Removal_Implementation_Report.md`，§1–7：图数据流、工具、v10、测试、权限基线与 P3 交接；用户另提供 P2 收尾结果和唯一 Git hash。

当前未取得 `9fc746f…` 的源码树、实际 P2-A/P3-A Git checkout、完整最新测试或真实 Q1 Trace。本文的 P3 推荐契约不是现有代码事实或已通过的验收；具体删除与接口细则必须由 P3-A 复核。此次未修改产品源码、未运行真实网络实验、未调用付费 LLM。
