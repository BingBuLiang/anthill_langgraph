# Anthill Unified Inter-Agent Communication Protocol Specification

**Anthill 统一多智能体通信协议规范**

| 项目 | 内容 |
|---|---|
| 版本 | v1.0 · P2.7 现行通信合同（SQLite v16） |
| 日期 | 2026-12-11 |
| 设计起点（历史） | P2.6，生产包 `6770359b12445adeef95bf6d38d8a3467402525d46ce34548a0bc75e5f496389`（实施报告所记载） |
| 实施分支 | `refactor/unified-agent-communication`；已验收生产包 `4810d14b5f02018c990aca3985f061cb0fa6b69bd5613e1a1205c803c0074236` |
| 范围 | Initial Scoping、Directed Scoping、GDA、HVA；Repair 仅说明未来协议扩展边界 |
| 状态 | T01–T16 已通过离线工程验收；不代表真实模型或设备验收，不授权额外实验 |

> **核心思想：统一通信语义与工程信封，按认知职责定义最小充分载荷；共享知识负责保真，通信负责接续认知，接收者负责独立推理。**

本文中 MUST / MUST NOT 为必须满足的约束；SHOULD 为推荐；MAY 为允许。正文保留原设计与计划记录；与现行实现不一致处以文末“现行实施合同”和最终验收为准。逻辑示例不等于公开 API。

## 1. Design Motivation

### 1.1 为什么共享知识还不够？

Anthill 已有三个互补的知识空间：Evidence Pool 保存真实观测及可引用材料；Topology Pool 保存有来源、带作用域的网络对象和结构关系；E–C–H Graph 保存诊断认识及其依赖。共享知识使不同角色可以复用调查成果，却不能直接说明发送者为什么选择这些材料、哪些认识对当前任务重要、哪些未知会影响后续推理。

例如 Scoping 已获得 CORE 的默认路由和 FW 的接口表，即使 Host 能自动提取节点和地址，也不代表 GDA 能从大量局部结构中立即理解业务背景。Scoping 应将任务相关的网络环境理解、功能依赖和重要未决问题交给 GDA，而不是仅返回拓扑 ID，更不应预先生成 RCA。

P2.5 的 Host-only 正控中，22 次指定 StaticReplay 读取、零 `structure_update`，三个中间段身份绑定由 Host 自动建立；这证明给定材料时的构图能力，不证明自主选择观测的能力。P2.6 将未解析引用与合法地址匹配组织为临时视图，修复版本详情查询，并增加带 `LOOKUP_CONTEXT_UNVERIFIED` 的相邻局部路由段展示。身份绑定仍不等于实际报文路径。11/22/24 读三个同 Case Mock GDA 首轮通过，但 22、24 读分别在第三、第二轮仍遇到 `LLM_INPUT_LIMIT`。因此，交接质量与持续上下文容量是两个相关但不同的工程问题。

现有 `ScopingResult` 把委托身份、执行状态、资源账本、共享知识引用和 `summary/unresolved/limitations` 混在一起。其问题不是记录太多，而是认知载荷没有明确边界，认识与来源缺少逐项对应，接收者不应为审计数据和完整发送者历史支付持续上下文成本。

### 1.2 与 XIHE 的设计启发及区别

以下比较仅依据讨论中提供的 XIHE 原文片段，不是对论文其余部分的全面评价。

| XIHE 机制 | Anthill 借鉴 | 不直接照搬 |
|---|---|---|
| REQ：跨线程请求、路由映射、去重 | 明确委托目标、精确执行身份、请求关联及确定性防重 | 不新增 TMT、线程管理器或强制异步线程模型 |
| CONF：结构化反馈、接收方更新认识 | 有依据的 REPORT、准确路由、认识协调 | 不强制布尔真值，不以最新时间戳覆盖旧评价 |
| BCST：活动及未来线程共享稳定信息 | 让后续角色经共享知识和 SCP 获得合法、适用材料 | 不添加广播原语，不把可变认识注入静态 Prompt，不跨权限推送 |

XIHE 的片段描述跨设备、跨线程依赖验证；Anthill 按认知职责组织协作。Anthill 特别需要无前置点对点请求的阶段交接，因此保留 HANDOFF。REQUEST、REPORT、HANDOFF 是三种通信意图，不是三个知识存储，也不是强制固定排障顺序。

### 1.3 设计目标及非目标

- Reliability：传递认识边界和反证，保证请求、反馈和版本的正确关联，避免把推测升级为事实。
- Interpretability：认知载荷逐项绑定来源，能够恢复其真实生产者、任务及历史材料。
- Scalability：Host 处理机械身份、路由、账本和准入；接收者按任务消费相关知识，不复制完整历史或全图。

非目标：消息中间件、分布式线程框架、通用自然语言证明器、统一所有角色的评价枚举、全网转发求解、恢复已删除的 Assessment / ContextNeed / DiscoveryLead / PathGoal、重新建设 Repair 或更改 RCA 的独立 REPORT 准入。

## 2. Communication Design Principles

| 编号 | 原则 | 不变量 |
|---|---|---|
| CP-1 | Unified Primitives | 正式跨角色通信仅以 REQUEST、REPORT、HANDOFF 表达其语义；工具名与原语名无需一一对应 |
| CP-2 | Host-owned Envelope | 身份、路由、任务关联、版本、执行范围、账本及确认事实由 Host 维护，Agent 不伪造 |
| CP-3 | Role-specific Payload | 不同职责使用不同类型化认知载荷，不用巨型可选字段对象或任意 dict |
| CP-4 | Knowledge-grounded Communication | 有据陈述具备真实、可追溯、适用的依据；线索与依据的权威明确区分 |
| CP-5 | Epistemic Boundary Preservation | 观测、解释、候选、未知、执行结果及认识评价互不偷换；通信不自动改变事实真值 |
| CP-6 | Receiver-side Authorization | 接收者独立核定获知、交付及引用资格，不继承发送者 Receipt |
| CP-7 | Cognitive Reconciliation | 接收者依据反馈继续、补充或修订认识；Host 不替代开放式语义决策 |
| CP-8 | Minimal Structural Burden | 只结构化具有通信价值的内容；单一权威记录，复用现有调度、知识及事务；不新增任务工单式生命周期 |

### 2.1 角色与权限矩阵

| 角色 | 核心问题 | 可生产的通信 | 不承担 |
|---|---|---|---|
| Initial Scoping | 需要知道哪些环境认识才能支持诊断？ | HANDOFF → GDA | 故障 Hypothesis、因果裁决、RCA |
| GDA | 哪些机制解释症状，何种证据能够区分它们？ | REQUEST → HVA / Directed Scoping | 替 HVA 签署独立评价 |
| HVA | 委托命题在现有证据下成立到什么程度？ | REQUEST → Directed Scoping；REPORT → GDA | 接管全局 H、决定最终 RCA |
| Directed Scoping | 受托的局部环境问题能回答到什么程度？ | REPORT → 原委托方 | 自行启动下一诊断阶段、写 E–C–H |
| RSA / RAA（未来） | 方案如何满足约束；影响和风险是什么？ | 未来 Diagnosis HANDOFF、REQUEST、REPORT | 本轮不实现，不赋予写权限 |

```mermaid
flowchart LR
    U[Original User Task] --> S[Initial Scoping]
    S -->|HANDOFF| G[GDA]
    G -->|REQUEST| V[HVA]
    V -->|REPORT| G
    G -->|REQUEST| D[Directed Scoping]
    V -->|REQUEST| D
    D -->|REPORT to original requester| G
    D -->|REPORT to original requester| V
    S -.-> K[(Shared Knowledge)]
    G -.-> K
    V -.-> K
    D -.-> K
    K --- E[Evidence Pool]
    K --- T[Topology Pool]
    K --- C[E-C-H Graph]
```

虚线表示按角色权限读写共享知识，不表示 Scoping 可写 E–C–H。Directed Scoping 的两条返回箭头是互斥的路由选择，不是广播。当前保留 GDA 在首份 HVA REPORT 之前合法读取的能力，不恢复首交接 Read Gate。

## 3. Unified CommunicationEnvelope

### 3.1 信封与载荷的职责

正式引入统一 `CommunicationEnvelope`。它是已接受通信的权威记录，不是 Agent 必须填写的工具参数，不是执行 Assignment，不是模型完整上下文。

推荐以三个判别分支实现公共字段及合法载荷组合；可以使用 Pydantic discriminated union，逻辑等价于统一 Envelope。下列 `str` 表示现有规范身份或引用类型的占位；实际实现 MUST 复用现有身份与引用核定器，不另造平行标识体系。

```python
class AgentEndpoint(StrictModel):
    role: AgentRole
    execution_ref: str

class EnvelopeBase(StrictModel):
    message_id: str
    sender: AgentEndpoint
    receiver: AgentEndpoint
    case_ref: str
    task_ref: str
    correlation_ref: str | None = None
    case_revision: int
    scope_revision: int

class RequestEnvelope(EnvelopeBase):
    primitive: Literal["REQUEST"]
    payload: RequestPayload

class ReportEnvelope(EnvelopeBase):
    primitive: Literal["REPORT"]
    correlation_ref: str
    payload: ReportPayload

class HandoffEnvelope(EnvelopeBase):
    primitive: Literal["HANDOFF"]
    payload: ScopingHandoffPayload

CommunicationEnvelope = Annotated[
    Union[RequestEnvelope, ReportEnvelope, HandoffEnvelope],
    Field(discriminator="primitive"),
]
```

`RequestPayload` / `ReportPayload` 分别是本规范第 5 节的角色载荷联合，以载荷种类判别（或等价的严格类型路由）。该种类由工具入口和 Host 确定，不增加模型必须填写的路由字段。未来 Repair 扩展合法分支时再修改联合，本轮不加占位 payload。

| 字段 | 语义与生产规则 |
|---|---|
| message_id | Host 分配稳定身份；同一已提交动作重放恢复同一消息，不生成第二份权威通信 |
| sender / receiver | 实际 Case 内角色执行身份；同角色不同 Assignment 不可互换 |
| case_ref / task_ref | Case 与任务上下文；始终保留原始用户任务的独立权威 |
| correlation_ref | REQUEST 可关联直接父 Assignment；REPORT 必须绑定其规范原 REQUEST 消息；HANDOFF 无点对点请求，使用现有阶段任务关联（无额外关联则 null） |
| case_revision / scope_revision | 接受时的真实快照版本，用于历史审计及核定，不单独作为所有知识当前性的判据 |
| payload | Agent 的认知内容；Host 验证结构及来源，不签发自然语言真值证明 |

对于尚未启动的接收者，Host 在接受通信时使用其已有的预留执行/Assignment 身份绑定目标；不要求 Agent 猜测未来 session ID。若无法形成合法执行身份，则明确拒绝或记录已接受委托的 BLOCKED 执行结果，不能向虚构执行者派发。具体预留方式以现有 Host 合同核定。

### 3.2 与 Assignment、Goal、Result 的关系

REQUEST 表达认知委托；VerificationGoal / ScopingGoal 表达具体目标；Assignment 是 Host 对实际执行身份、父授权、范围及预算租约的绑定。它们不是同一对象。已接受 Goal 必须派发或明确 BLOCKED，不能静默丢失。

REPORT Envelope 承载角色的正式认识评价或调查回答。对 HVA，原 `VerificationReport` 的认识权威及可引用条目仍必须保留；实现应将其认知内容作为唯一权威 REPORT payload（或由 Envelope 持有该唯一记录的规范关联，物理布局需在 A 阶段确认），绝不产生两份可独立更新的评价。Assignment 的执行状态和目标不因 REPORT 投影而重写。

HANDOFF Envelope 承载 Initial Scoping 的阶段认识。ScopingResult 只记录实际执行及材料关联，引用通信，不再复制认知载荷。

```mermaid
flowchart TD
    P[Agent cognitive payload] --> A[Host admission]
    A --> M[CommunicationEnvelope]
    M -->|REQUEST binds| X[Assignment / Goal]
    X --> R[Execution result and accounting]
    M -->|REPORT or HANDOFF ref| R
    M --> V[Receiver projection]
    K[(Shared Knowledge)] --> V
    V --> B[Receiver Agent]
```

### 3.3 单一权威、事务和恢复

MUST 在现有 Case 持久化和事务机制内建立统一通信权威；本轮允许增加必要的规范记录类型或 SQLite 表，不能新增独立消息总线、Manager、第二数据库或同步镜像。A 阶段确定唯一物理存储方案及 ref 解析。若新增 Envelope 表，应明确其为权威载荷、既有执行记录仅持 ref；若复用现有记录，需证明唯一性和等价查询能力。不可长期同时维护旧 summary 与新 payload 或两份 REPORT 正文。

执行动作接受、通信提交、Assignment 签发、实际启动、报告保存、向接收者发送、可信响应确认、Agent 采用是不同事实。原子提交与现有幂等恢复沿用：提交失败无正式消息；提交成功但展示/交付失败恢复同一消息，不重做调查；失败的发送尝试不产生 Receipt。时间戳只用于事件顺序审计，不作为认识裁决优先级。

精确重复提交的身份键须基于现有真实动作身份及绑定执行上下文，而不是模型自己填的 idempotency key。相同目标的请求语义近似不等于重复；不进行通用自然语言等价判定。已适用的正式 REPORT 可以按现有权威规则复用；首版不合并不同执行主体的在途委托为一个共享 Assignment，不引入多订阅路由。复用既有报告时记录真实引用和消费关联，不伪造新的独立 REPORT 或改变原报告收件人。若日后确有跨主体并发合并需求，另行冻结语义。

## 4. Communication Primitives：五维协议契约

### 4.1 REQUEST — Delegation

定义：向另一个角色委托一个有界认识问题。不是广播线索，不是调用任意工具的代名词，也不转移全局诊断所有权。

| 维度 | MUST |
|---|---|
| Invocation | 发送者有具体需要补充的结构认识、待评价命题或区分候选机制的目标。开放式环境问题不要求预先创建 Hypothesis 或未解析引用；禁止无目标盲目派发。 |
| Routing | Host 从已注册的角色入口确定合法接收者，绑定父级任务、真实 Assignment、调查范围及资源；精确重复恢复同一提交。 |
| Payload | 委托目标和目的、必要的目标引用、可选上下文线索；HVA 验证另保留已有 target revision、coverage、purpose 等合同；不提供强制命令序列。 |
| Admission | 校验主体、目标版本、必要依据、当前授权及可用资源；必要条件不能静默删减；可选线索失败按 Locate 语义单独反馈。已接受而无法执行须显式 BLOCKED。 |
| Reconciliation | 接收者在独立执行上下文中获得目标、相关合法结构与材料，自主调查，最终向原委托者 REPORT；不继承发起方历史或 Receipt。 |

**开放问题与命题验证必须区分。** “还有哪些公网出口？” 可以没有现成拓扑 ref；“H1@v2 的某个机制是否成立？” 则必须绑定现行有效、已交付的正式目标版本。不能让前者为了满足 Schema 而创建虚构节点或 H。

父级 readable scope、角色局部调查范围、初始 focus、归因范围和 fault_targets 分离。GDA/HVA 建议的设备只是线索，不能自动扩权；局部 scope 扩展沿用现行合法 request_scope 与父级核定。HVA 不恢复逐命令 grant，不因未获某个命令而直接判定机制为假。

### 4.2 REPORT — Feedback

定义：完成或有界终止一个定向认识委托后，向原请求方交付该委托的独立结果。Directed Scoping、HVA 的 REPORT 不使用同一种认识评价枚举。

| 维度 | MUST |
|---|---|
| Invocation | 发送者已有针对委托的回答、评价或明确未决边界，合理结束调查；Host 强制停止时保留真实执行结果，不冒签 Agent 报告。 |
| Routing | Host 根据 Assignment 与原 REQUEST 关联确定唯一父级执行上下文；REPORT 绑定真实执行者、目标和已实际覆盖范围。 |
| Payload | Directed Scoping 返回环境调查认识、回答程度及未知；HVA 返回现有独立评价、依据、理由、实质反证及未决条件/限制。允许不确定。 |
| Admission | 核对发送者实际交付、来源、版本及范围；校验角色、目标、评价条目及已接受的 Assignment。Host 不裁决任意推理的语义充分性，不要求接收者提前拥有新证据。 |
| Reconciliation | 接收者依据实际目标版本、覆盖、证据适用性和反馈内容继续调查或修订认识；无变化也须有合理认识基础。不得最新覆盖、自动改写 GDA 的 H 或强制调用 revise。 |

HVA 的 `execution_outcome ∈ {COMPLETED, PARTIAL, BLOCKED, FAILED}` 与 `epistemic ∈ {SUPPORTED, REFUTED, PROVISIONAL, UNDETERMINED}` 保持独立。执行完成并不意味着 SUPPORTED；无法观测也不意味着 REFUTED。FULL_MECHANISM 评价不能用仅局部前提的支持替代，实质未决条件与反证须由 HVA 在评价中正视。Host 核定现有结构与来源合同，不判断自由文本是否真正处理了反证，不新增语义 Judge。

保持现行完整 RCA 的独立 REPORT 准入：被采纳的故障 H 必须有实际交付、当前适用且覆盖对应目标版本与完整机制的合法独立支持记录，以及现有要求的真实配置锚点。不能用不相关 REPORT、旧版本支持、Scoping REPORT 或 HANDOFF 替代；不因 Envelope 统一而放松。合法已交付的独立 REPORT 本身可按现有规则被引用，GDA 不需要重读 HVA 全部底层原文来证明其报告存在；若 GDA 自行以某个底层 Evidence 为直接依据，则仍需自己的消费资格。

### 4.3 HANDOFF — Cognitive Continuation

定义：将一个阶段已形成的任务相关认识交给下一阶段。Initial Scoping → GDA 无须 GDA 预先发起 REQUEST。它不是对某个故障命题的独立裁决。

| 维度 | MUST |
|---|---|
| Invocation | 发送者认为已有足以支撑下一阶段工作的环境认识，或合理调查后只能提供部分认识，且满足现有阶段交接准入。无需完整拓扑、全部未知归零或任何指定建边数。 |
| Routing | Host 将当前阶段与接收角色真实执行身份绑定；原用户任务不被交接摘要替换。 |
| Payload | 任务相关环境认识、功能依赖、具有诊断意义的未决前提、整体限制、发送者的 readiness；逐项绑定必要来源。 |
| Admission | 核对真实发送者、角色路径、当前合法来源及版本，禁止空内容冒充充分交接；Host 不做通用语义充分性证明。执行账本由 Host 产生。 |
| Reconciliation | GDA 使用交接形成诊断起点，复用合法结构、定位材料，在关键前提尚未核定时保留条件性；根据新证据独立修订。未决项不是固定待办。 |

SUFFICIENT 是“足以启动下一阶段”的 Agent 判断，不表示所有网络关系已知，也不表示故障已确定。Host 的实际执行 outcome 和 return_trigger 不因此改变。若只剩 Closing/RETURN_ONLY 机会，保留合法提交这一载荷的机会和现行容量边界；Closing 本身不触发原文淘汰。

## 5. Role-specific Cognitive Payloads

### 5.1 基础表达单元：有来源的环境陈述

```python
class ContextStatement(StrictModel):
    statement: str
    epistemic_status: Literal["OBSERVED", "INFERRED", "CANDIDATE"]
    source_refs: tuple[str, ...]

class UnresolvedPremise(StrictModel):
    premise: str
    impact_on_diagnosis: str
    source_refs: tuple[str, ...] = ()
```

这两个是内嵌值类型，不拥有独立 ID、图节点、版本、Manager、评价状态或任务生命周期。不恢复已删除的 Finding、Question、Lead 或 ContextNeed。字符串须非空且具有实际内容；ContextStatement 的 `source_refs` 至少一项，引用类型和解析复用现行可引用认识/原文合同。纯题面内容可以作为已有任务背景，不伪造网络依据；尚未取得依据的未知可以进入 unresolved 或 limitations，不作为有据事实。`source_refs` 可为空的 UnresolvedPremise 用于尚未观察的具体问题；如果其中声称某项已有事实，则仍需对应依据。

| epistemic_status | 发送者承诺 | 例子 | 不允许的理解 |
|---|---|---|---|
| OBSERVED | 报告实际观测/配置材料的内容，或明确引用合法已建立的结构报告 | CORE 的 RIB 报告 default via .5 | 已证明报文使用这条路由 |
| INFERRED | 基于已有材料形成的环境解释，应说明相关依据与条件 | 出口有 NAT 配置，回程分析需要考虑地址转换 | NAT 实际执行或已证明是根因 |
| CANDIDATE | 有依据的可能关联/解释，尚未核定 | FW02 接口为 .5 的地址匹配候选 | 已解析为唯一下一跳所有者 |

标签是 Agent 自述，不是 Host 真值认证。若混合多种认识承诺，应拆为少量语义完整的条目。不要按每行 CLI 切分，不重复抄写整个 Topology Pool。Host 可验证结构化引用及已知枚举，不尝试证明自然语言蕴含。只有来源存在不代表来源支持陈述。

对于 Host 已生成的 `REFERENCE_BINDING`，应准确陈述其作用域内身份解析并引用当前合法原报告和绑定；不能以 OBSERVED 把身份解析升级为实际转发。原报告、弱匹配与正式绑定的语义继续由 Topology Pool 合同决定，不由此处认识标签覆盖。

### 5.2 Initial Scoping → GDA：ScopingHandoffPayload（本轮核心）

```python
class ScopingHandoffPayload(StrictModel):
    network_context: tuple[ContextStatement, ...] = ()
    functional_dependencies: tuple[ContextStatement, ...] = ()
    unresolved_premises: tuple[UnresolvedPremise, ...] = ()
    limitations: tuple[str, ...] = ()
    handoff_readiness: Literal["SUFFICIENT", "PARTIAL"]
```

| 字段 | 核心问题 | 内容边界 |
|---|---|---|
| network_context | 当前任务发生在怎样的网络环境？ | 端点、设备角色、相关区域、局部结构、重要观察/冲突/阴性结果、候选关联。不复制全图。 |
| functional_dependencies | 当前业务依赖或可能涉及哪些功能？ | 网关、冗余、路由实例、安全策略、NAT 等已获依据的开放式功能依赖。不要求枚举协议，不提前判 RCA。 |
| unresolved_premises | 哪些未知可能影响诊断，为什么？ | 具体问题、对诊断的影响、已知依据。不是待办清单，不指定下一步命令。 |
| limitations | 当前认识能承诺到何种程度？ | 实际材料覆盖、权限、不可观测性、已知调查限制；不是执行停止原因。 |
| handoff_readiness | 是否已足以让 GDA 开始诊断？ | 发送者自己的判断；PARTIAL 合法，不要求完全解决所有未知。 |

不独立设置 `key_observations`（归入 network_context 或 functional_dependencies）、`suggested_next_cues`、`suspected_root_causes`、`recommended_commands`、`topology_objects`、`paths`。不要求填满每个列表，不要求固定条数。SUFFICIENT 至少有一项有依据的环境或功能陈述，全部空、只有限制或纯执行统计不能冒充充分交接；保持现行合法交接完整性与材料准入。PARTIAL 如有具体未知但缺少可支撑的环境认识，应保留真实部分结果，并按现有可启动条件处理；不自动强制 GDA 启动。Host 不计算 readiness，不设置 LLM 评分门槛。

**零 `structure_update` 也是有效交接。** Scoping 可以完全复用 Host 自动产生的图知识与合法原文，并用这些字段交付其环境理解。评价 HANDOFF 不以新增边数或输出字数为标准。

#### Q37 的最小有价值交接示例

以下取 P2.6 Cut B（F1/F2 已交付，`.5` 尚未绑定）的局部认识。符号引用只用于规范示例；不允许在真实工具调用中提交这些占位符。不是实际模型输出，亦不注入后续获得的证据。

```yaml
network_context:
  - statement: "CORE_SW_01 的本地 default RIB 报告 0.0.0.0/0 via 10.1.200.5, Vlanif202。"
    epistemic_status: OBSERVED
    source_refs: ["<CORE_RIB_REF>"]
  - statement: "FW_02.Eth-Trunk3 报告 10.1.200.5/30，远端路由实例未声明。"
    epistemic_status: OBSERVED
    source_refs: ["<FW02_INTERFACE_REF>"]
  - statement: "FW_02.Eth-Trunk3 是该下一跳的已见同地址匹配候选，身份及适用网络域尚未核定。"
    epistemic_status: CANDIDATE
    source_refs: ["<CORE_RIB_REF>", "<FW02_INTERFACE_REF>"]
functional_dependencies:
  - statement: "CORE 的局部默认路由被报告为 OSPF 外部路由；该报告不证明指定业务的实际查表及转发。"
    epistemic_status: OBSERVED
    source_refs: ["<CORE_RIB_REF>"]
unresolved_premises:
  - premise: "10.1.200.5 在 CORE 所报告的相关路由上下文中对应哪个远端接口？"
    impact_on_diagnosis: "决定哪些设备可作为有据的后续结构候选；未核定时不能断言故障流量已到达 FW_02。"
    source_refs: ["<CORE_RIB_REF>", "<FW02_INTERFACE_REF>"]
limitations:
  - "本段只有局部 RIB 与接口地址材料；无充分独立身份佐证，不构成实际数据面路径。"
handoff_readiness: PARTIAL
```

若实际调查后合法取得 VRRP 或 NAT 配置，可补充这些功能认识，例如“CSR 存在地址转换配置；分析公网返回方向不能未经核定就使用原客户端私网地址”。此为 INFERRED，需引用真实配置材料；不能写成“NAT 已发生”或“NAT 配置错误导致故障”。没有实际取得材料时不得以 Q37 参考答案补齐。

### 5.3 Directed Scoping：REQUEST 与 REPORT

定向 Scoping 的问题可以是开放式问题或特定结构核验；无需绑定 Hypothesis 才能提出。用现有 ScopingGoal 承载调查目标，建议对外认知载荷收敛为：

```python
class ScopingRequestPayload(StrictModel):
    question: str
    purpose: str
    context_cues: tuple[str, ...] = ()

class ScopingReportPayload(StrictModel):
    answer_status: Literal["ANSWERED", "PARTIAL", "UNANSWERED"]
    network_context: tuple[ContextStatement, ...] = ()
    functional_dependencies: tuple[ContextStatement, ...] = ()
    unresolved_premises: tuple[UnresolvedPremise, ...] = ()
    limitations: tuple[str, ...] = ()
```

`context_cues` 为现有合法定位引用（不是任意设备授权或直接证据权），可不提供；具体范围/资源由 Host 从请求及父级授权核定，复用已有必要范围参数，不强制增加 `target_ref` 或 coverage。实际需要某个必备版本化目标时，必须使用现有目标绑定字段而非将其降为可丢弃线索。A 阶段列出现有 ScopingGoal 的必要字段映射，避免为适配示意代码丢掉授权/目标约束。

ANSWERED 表示完成本次委托的认识回答，包括有依据地排除候选；PARTIAL 表示取得部分答案且仍有重要缺口；UNANSWERED 表示没有获得该问题的实质回答。它不是 HVA 的 SUPPORTED/REFUTED，也不是 Host 执行状态。若被强制停止且没有合法 Agent REPORT，不合成 UNANSWERED 的认知评价；由实际执行结果通知请求者。REPORT 不设置 handoff_readiness，不启动下一阶段。

定向返回应围绕原问题，不重新复制整个初始网络背景。例如回答“.5 的归属”只返回核定结果、来源、剩余边界；若证据只足以支持匹配，不返回“已解析”。对于没有显式命题的开放问题（如“有哪些互联网出口”），可以返回有据的已见出口和覆盖未知，不得因当前只见两个出口便宣布全网只有两个。

### 5.4 HVA：Verification REQUEST / REPORT

保持现行 GDA–HVA 验证语义，避免为统一信封重做认识评价协议。目标逻辑映射如下，不是凭本文另行引入替代类：

| 载荷 | 复用的现行权威 | 必保留的语义 |
|---|---|---|
| VerificationRequestPayload | 已有 VerificationGoal 的合法 Agent 认知提交类型 | 明确目标问题、实际 H/命题版本、验证目的、覆盖范围、已有材料线索、所需归因/调查约束；Host 绑定实际 Assignment 和预算 |
| VerificationReportPayload | 已有 VerificationReport 的 Agent 评价内容及正式条目合同 | 绑定目标版本和实际覆盖，epistemic、理由、真实依据、反证、未决条件及限制，保留已存在的条目引用和权威闭包 |

不得将 FULL_MECHANISM 与局部 premise、实际因果贡献与配置异常等现行评价维度折叠成一个宽泛 verdict。A 阶段直接从实际源码列出 Goal、Assignment、Report 的精确枚举、字段及工具入口，保留当前合理合同。若已有字段被重复存储，选择唯一权威；不得创建新旧 VerificationReport 并行消费者。

HVA 以 REPORT 反馈独立认识，并可在其合法职责下写已有 Claim/Relation；报告不是把整个 E–C–H Graph 序列化传回 GDA。GDA 保有全局 H 的综合修订权。现行结案依据是独立 REPORT 的实际评价条目，不以父信封 ID 自动取得未交付子条目或底层原文的引用资格。

### 5.5 ScopingResult：Host 执行信封之外的执行记录

保留真实执行、知识关联及审计，不重复持久化认知载荷。拟议目标（现有类型定义以实际源码核定）：

```python
class ScopingResult(StrictModel):
    delegation_id: str
    parent_assignment_ref: str | None = None
    goal: ScopingGoal
    outcome: Literal["ANSWERED", "PARTIAL", "BLOCKED"]
    stop_reason: str
    return_trigger: ScopingReturnTrigger | None = None
    case_revision: int
    scope_revision: int
    communication_ref: str | None = None
    model_calls: int
    physical_reads: int
    evidence_accesses: int
    budget_used: dict[str, int] = Field(default_factory=dict)
    topology_refs: tuple[str, ...] = ()
    observation_refs: tuple[str, ...] = ()
    scoping_raw_coverage: tuple[ScopingRawCoverage, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
```

此处保留 P2.6 当前已知字段，`communication_ref` 是唯一正式认知通信引用：Initial 指向 HANDOFF，Directed 指向 REPORT；Host 强制退出且没有合法 Agent 交付则为 null。`summary` 删除；`unresolved`、`limitations`、`agent_sufficiency` 由新载荷替换，不再作为并行权威。若消费方需要便捷访问，应从规范通信解析或投影，不创建同步字段。知识引用集合与实际原文覆盖是 Host 的记录，不由模型填数；它们不能替代认知条目自己的引用，也不自动成为接收者 Receipt。

ScopingResult.outcome 不等于 readiness 或 answer_status。前者保留现行执行合同；后两者是 Agent 认识判断。现有失败/强停的真实记录必须保留（不得为了上面的枚举把真实 FAILED 记录改写为 Agent 结论）。若实际执行合同存在更多状态或专门停止快照，须映射并保留，而非擅自裁剪。历史档案按原版本留存，不做自动兼容迁移；新测试 Case 按新合同启动，旧运行不能被静默解释为新 Envelope。

### 5.6 Repair：未来协议扩展

保留 Diagnosis → RSA 的 HANDOFF 及 RSA → RAA REQUEST / REPORT 的逻辑扩展点。其载荷应围绕正式 RCA、配置锚点、证据依赖、修复约束及影响分析另行设计。本轮不新增 Repair 类型、工具、角色、工作流、写权限或占位 stub，不复活探索性 Repair 生产入口。

## 6. Communication Admission：确定性准入与来源权威

### 6.1 三个时点不能混淆

| 时点 | 核定对象 | 成功后得到什么 |
|---|---|---|
| Sender admission | 发送者的角色、真实执行上下文、目标、版本及引用资格 | 合法通信提交资格；不证明文本命题为真 |
| Receiver projection | 接收者的当前授权、任务范围、版本和内容适用性 | 可向该接收者呈现的认知内容及合法定位信息 |
| Delivery confirmation | 接收者实际收到的具体内容及范围 | 按既有机制确认交付与引用资格；原文须由接收者独立取得 Receipt |

必须维持“发现权 ≠ 消费权”。发送者合法访问某项材料，不表示所有角色均能访问；接收者有权读取某设备，不表示其已看到设备的某段配置。引用、定位、原文交付与正式认识权威不能互相替代。

```mermaid
sequenceDiagram
    participant S as Sending Agent
    participant H as Host
    participant K as Shared Knowledge
    participant R as Receiving Agent
    S->>H: Typed cognitive payload + refs
    H->>K: Validate sender authority, scope, versions
    K-->>H: Eligible basis / precise rejection
    H->>H: Commit immutable Envelope
    H->>K: Recheck receiver visibility and applicability
    H-->>R: Authorized payload and material locators
    opt Receiver needs underlying evidence
        R->>H: Existing look / explore / observe
        H-->>R: Independently authorized delivery
        Note over H,R: Receipt only after trusted confirmation
    end
    R->>R: Independent cognitive reconciliation
```

### 6.2 引用的语义分工

- `ContextStatement.source_refs` 是发送者陈述的依据；`UnresolvedPremise.source_refs` 是该未知的已有背景依据。其成员必须满足现有可引用类型、版本、交付与范围规则。仅有 Observation 定位权时，不得伪装成精确原文 Span 的引用权。
- `context_cues` 是可选的材料定位线索，不是已成立的知识命题，也不授予 scope。合法但尚未交付正文的 locator 可以作为线索；不能拿它直接支持有据陈述。必要目标引用与可选线索的准入不同。
- `REFERENCE_BINDING`、拓扑属性、REPORT 条目、Evidence 原文各有自己的权威合同；通信不创造新的通用 Evidence 类型。Host 临时候选视图没有独立权威 ID，应引用构成它的合法原报告及地址材料，不允许把临时 view 的 ID 当作新证据。
- Receipt、原文窗口和执行版本由 Host 记录。Agent 不手工构造 Receipt 或填报实际读取覆盖；现有工具要求精确引用的地方继续使用既有正式引用。
- 接收方若已经合法收到 REPORT 本身及其评价条目，可按现有认识引用合同直接引用该 REPORT；若将底层 Evidence 作为自己的直接依据，仍须独立获得对应材料。不得把“可以引用报告”变成“已读其全部原文”。

### 6.3 准入顺序与失败反馈

推荐在现有执行事务中按以下顺序完成核定；这不是新增 Agent 状态机：

1. 解析工具入口及类型化 payload，拒绝额外字段、错误载荷种类、空必要陈述。
2. 核定真实执行身份、角色允许的通信路径、Case/task、REQUEST/Assignment 关联和执行是否仍可接受终态动作。
3. 核定必要目标版本、发送者有权引用的来源及其适用性；分开处理可选 locator。对过期、越权或未交付引用返回既有精确错误语义及所属字段/条目。
4. 对 REQUEST 检查父授权、实际委托范围和资源；对 REPORT 检查目标、实际覆盖及合法终态；对 HANDOFF 检查阶段交接与现有合法最低条件。
5. 在真实事务边界内提交通信并绑定执行记录；不允许失败提交残留一份看似可消费的正式消息。跨操作无法原子执行时，必须沿用已有可恢复记录，区分未派发、已派发、已保存和已交付。
6. 向接收者发送前再次核定。接收权限改变不篡改历史 Envelope，而改变其当前可消费投影。

Host 不自动改写命题、补齐证据、重标 epistemic_status、替 Agent 删除必要前提或修改调查目标。可恢复失败返回现有错误合同及具体失败位置；禁止用宽泛“格式不合法”吞掉可定位原因，也不为了本规范创建另一套错误枚举。

不应新增“全量 Handoff 文本逻辑验证器”。对明确结构化引用、身份、版本、权限、空内容及枚举冲突可以确定性拒绝；自由文本的网络语义是否正确由 Agent 在后续推理中判断。合法引用不证明逻辑蕴含，合法标签不保证校准正确。

### 6.4 失效、撤权、部分可见与历史保真

正式 Envelope 记录的是发送时被接受的真实认知，不随新配置、Scope revision 或 Hypothesis revision 覆写。后续投影必须区别：历史存在、当前适用、当前获准、实际交付。Case revision 增加本身不使所有旧知识失效；应通过现有逐对象/逐证据版本、Epoch、适用域及权威检查判断。

对于 `ContextStatement`，不能仅删掉一个不可见的必要来源，然后照常呈现完整自然语言陈述（其中可能包含受限设备或事实）。若无法安全确定当前条目的披露范围和依据，整条不进入当前有据投影；不让 Host 自由改写语义以强行保留。可保留不泄漏内容的省略/不可用状态。`unresolved_premises` 与 limitations 同样接受披露边界核定，不能借自由文本绕开设备授权。

对 HVA REPORT 沿用现有报告条目级权威和授权核定；不可见的条目、支持来源与反证不得因父报告 ID 已知而整体暴露。不能把经过省略的投影宣称为完整独立支持。具体跨角色披露检查应复用现行 `history_authority`、Citation/Locate 与出站核定器；如当前自由文本缺少可判定披露边界，须在实施前报告这一限制并设计保守拒绝/有界投影，不能声称任意文本已通过语义保密验证。

## 7. Receiver-side Knowledge Projection & SCP

### 7.1 接收者实际需要的内容

GDA 初始输入应同时包含：原始用户任务、当前授权与约束、合法 HANDOFF 认知载荷、任务相关 Topology Pool 视图、当前相关的原文与恢复入口。不能以 Scoping 自述替换原始症状或约束。Directed Scoping / HVA 的入口同理，但以真实委托目标及其上下文为中心。

| 内容 | 接收方默认消费方式 |
|---|---|
| 原始用户任务 / Assignment | 独立、权威地呈现；不从发送者摘要重建 |
| HANDOFF / REPORT | 相关认知内容、必要关联、可定位依据及适用性 |
| Topology Pool | 当前角色的合法局部结构、正式绑定、匹配候选与未知断点；按需查询 |
| Evidence Pool | 当前合法相关原文；独立确认实际交付，按需恢复其余材料 |
| E–C–H Graph | 只向获准角色投影当前相关认识；不自动把通信条目写成 Claim |
| 执行审计 | 仅在影响当前任务、可行动性或限制时呈现必要状态，不复制全部计量账本 |
| 发送者 Native History | 不跨角色整体传递；可通过既有授权知识恢复具体相关材料 |

正式消息保存在通信权威记录中，接收者看到的是当前合法视图，不是另一个可写副本。`CommunicationEnvelope` 的存在不意味着每轮完整 JSON 原样重复注入模型。保持共享知识 K、执行状态 X、角色私有交互历史 H 的逻辑分离；不新增 History Pool。Host 记录真实工具名、参数、结果、错误与重复动作；不记录或伪造隐藏思维链。

### 7.2 Handoff 与原文工作集

SCP v2 的 Default-Retain, Conditional Eviction 保持有效。对接收者先建立合法、适用的初始工作集：发送者的活跃材料是潜在候选，不是接收者无条件继承的全部原文。选择受任务范围、当前授权、来源版本、实际上下文/渲染容量约束。真实确认后，按接收者自己的活动窗口与 Receipt 管理。

认识生产不改变原文生命周期：提交 ContextStatement、HANDOFF、REPORT、Claim 或 Relation，本身均不是原文退出理由。Closing、曾被引用、曾被总结、同一材料已经被其他角色阅读，也不单独触发折叠。只有真实容量压力、适用范围改变、版本/权限失效等合法约束允许退出；记录原因，并允许在合法条件下恢复。不得借统一通信引入固定 4 KiB 终态裁剪、固定无关条数上限或新的强制记忆折叠。

### 7.3 容量验收与 P2.6 的残留问题

P2.6 已在 11/22/24 读的参考环境中验证 GDA 首轮生产消费；较大两个 Case 后续仍出现 `LLM_INPUT_LIMIT`。首轮成功不能视为多轮 GDA 消费问题已解决。新的通信载荷可能减少重复信息，也可能增加结构化字段的开销，必须测量而非假定收益。

本轮须验证实际生产 SDK Wire：分别报告系统提示、工具、任务/委托、通信载荷、结构、原文及 Native History 的实际占用；同源材料重复位置应可定位。容量拟合以实际后端安全门及 provider 上下文限制为准，保留输出空间和收尾机会。不静默修改预算、不提高硬门以掩盖问题、不以淘汰合法活跃原文作为默认优化。

必须有一个冻结的、合法有界的参考 GDA 环境能够完成至少三个连续 Mock 请求（初始输入、读取/恢复/查询后的反馈、下一次合法动作或正式有界返回），证明消息不是仅在首轮可见。对 22/24 读大 Case 另复跑真实已知阻塞点并记录实际停止位置：若仍失败，明确限定其不适合直接作真实 GDA 多轮基线，保留真实容量限制，提出后续专项；不得把容量安全拒绝冒充成功。若短参考环境亦无法完成上述连续消费，则 P2.7 的 GDA 入口验收不通过。

## 8. Cognitive Reconciliation：接收者如何继续推理

### 8.1 HANDOFF 之后

GDA 利用 Scoping 的环境理解建立初始诊断起点，而不是把 HANDOFF 当成故障原因或必须逐项完成的清单。已建立的局部结构可复用；候选只允许用于条件性探索；未决认识在其成为某条故障机制的必要前提时必须被保留、调查或体现在结论边界中。无需因为每项未知而中断其他合理调查。

例如：Scoping 表达 `.5` 与 FW_02.Eth-Trunk3 地址相同但未解析，GDA 可以调查 FW_02 的相关配置，也可以沿其他解释探索；不能直接将 FW_02 视为实际业务必经设备。若该依赖对某个 H 的实际因果贡献是必要前提，GDA 须核定它或保留相应不确定性。该行为是认知原则，不新增固定逐跳调查流程、OpenPremise 生命周期、强制命令或 Host 语义门控。

Scoping 交接中的 `INFERRED` 不自动进入 E–C–H；GDA 需要时按自身合法材料建立 Claim/Hypothesis。Host 不将 `OBSERVED` 自动转换为 SUPPORTED Claim，不把 `CANDIDATE` 自动写成拓扑关系。

### 8.2 REQUEST–REPORT 闭环之后

收到反馈后，接收者考虑三方面：目标与版本是否仍适用；调查覆盖及证据能承诺什么；该认识是否改变现有候选或后续行动。REPORT 不直接覆盖 H 状态，HVA 不接管 GDA 的综合评价。

- 同目标、同版本、适用的支持报告：可采纳相应认识，并按现行 RCA 准入继续；无需机械再派发验证。
- 反证：评价它究竟反驳局部前提、完整机制还是实际因果贡献；据此修订/排除 H、补充材料或有依据地解释为何不改变。
- PROVISIONAL / UNDETERMINED：保留具体未知和已有依据；不能把执行受限推为机制不成立，也不能升级为充分支持。
- 旧版本报告：保留历史及可合法复用的底层材料；不得把旧目标的评价直接提升为新 H 的当前独立评价。
- 冲突报告：保留各自范围、版本、证据和理由，由 Agent 进行认识比较；不设置机械证据分数，也不使用最新时间戳覆盖。

接收者未改变 H 并不必然等于失败；适用性不足、无新增判别价值、已有认识仍有充分依据，都可能合理。真实认知评价应使用反事实反馈对照，观察接收者实际选择的 H/版本、材料、调查行为和结案依据，而不是仅检查其在文字中说“已阅读报告”。

### 8.3 与现有结案契约的关系

保持 GDA 完整 RCA 的独立 HVA REPORT 准入及配置锚点要求。HANDOFF、Directed Scoping 的 ANSWERED、某条环境陈述的 OBSERVED、合法发送的原文或无关 H 的独立评价均不能单独满足完整机制支持。现有 Claim/Hypothesis/Relation、报告条目和终态原子性继续生效。本轮仅统一通信与交付，不重新定义 RCA、诊断认识图或修复授权。

## 9. Exceptional Execution and Termination

| 场景 | Host 必须保留的行为 |
|---|---|
| Initial Scoping 正常/部分返回 | 合法 HANDOFF Envelope；真实 readiness 与执行 outcome 分别保存 |
| Directed Scoping 正常/部分返回 | 关联原 REQUEST 的 REPORT；不启动 GDA 的全新阶段 |
| HVA 不确定评价 | 合法 REPORT，保留实际 execution_outcome、epistemic 及依据限制 |
| REQUEST 已接受但无法派发 | 明确 BLOCKED 执行结果关联原 REQUEST；不冒签 HVA/Scoping REPORT |
| 预算、NO_PROGRESS、后端容量或服务失败 | 记录真实 trigger、stop_reason、足迹与现有权威；无合法 Agent 提交则 communication_ref 为空，不合成自主认识 |
| 提交成功但 ACK/发送失败 | 恢复同一已提交 Envelope；确认之前不制造接收者 Receipt，不重复派发 |
| 发送途中撤权或版本失效 | 保留历史记录，拒绝/收缩当前投影，不静默替换新版或披露受限材料 |
| 重复工具响应或恢复 | 幂等核定；不重复生成消息、Assignment、账本副作用或终态 |
| GDA/HVA 并行、嵌套委托 | 每个返回关联自己的实际父请求与执行身份；同一角色名不能作为唯一收件地址 |

Host 异常停止通知不是第四个认知通信原语。它是现有执行控制/结果记录，经真实请求关联通知需要获知的角色。若 Host 允许在部分材料条件下继续下一阶段，须按现行合法阶段切换规则投影真实共享知识、限制及停止状态；不得伪造 Scoping 的总结、SOURCE refs 或 SUFFICIENT。已有合法的早期认识/报告可依法保留，不改写其生产者及时间。保留 `AUTONOMOUS_RETURN`、`HOST_ASSISTED_RETURN`、`HOST_FORCED_STOP` 等真实退出审计语义，不能仅根据某条终态消息反推模型自主行为。

## 10. Complete Interaction Traces：协议压力测试

本节是规范推演及待验收测试序列，不是已执行的 P2.7 真实轨迹。Q37 的 `.5` 匹配与绑定取自已有 P2.5/P2.6 工程报告；其他版本竞争、异常及报告内容是明确标注的合成控制。`m1`、`a1`、`H1@v1` 等是逻辑符号，不是可用于生产的真实引用。

### Trace 1 — Initial Scoping 正常有界交接

起点：合法用户任务，Scoping 获得 CORE RIB 与 FW_02 接口观察；Host 自动组织同地址匹配，未形成 REFERENCE_BINDING。

| 步骤 | 通信 / 执行 | 知识变化及约束 |
|---|---|---|
| 1 | Scoping 自主 observe | Host 持久化真实 Evidence 与局部结构；没有故障 H |
| 2 | Scoping 提交 §5.2 payload | OBSERVED 局部报告、CANDIDATE 地址匹配、未决身份及诊断影响 |
| 3 | Host 接受 HANDOFF m1 | 核定来源、创建 Envelope、ScopingResult 引用 m1；不增加拓扑边 |
| 4 | Host 投影至 GDA 执行上下文 | 原题面、候选/未决及合法材料，GDA 独立 Receipt |
| 5 | GDA 自主继续 | 可条件性探索 FW_02；不能断言业务必经它；不要求重做 Scoping 全部读取 |

验收：没有 `structure_update` 也能完成合法交接；ScopingResult 不复制 payload；实际 GDA Wire 有 `.5` 候选、UNKNOWN scope 与未决前提，且不携带未授权材料或发送者 Receipt。

### Trace 2 — GDA → HVA → GDA，独立机制评价

合成测试：GDA 正式建立 H1@v1，提出一个完整机制验证。REQUEST m2 被 Host 绑定为 Assignment a1；HVA 自选调查，取得新证据 Enew（GDA 当时尚未见过）。HVA 合法提交 REPORT m3，`correlation_ref=m2`，绑定 a1 与 H1@v1，给出真实依据、实际 coverage、epistemic 及理由。

```mermaid
sequenceDiagram
    participant G as GDA
    participant H as Host
    participant V as HVA
    G->>H: verify (goal for H1@v1)
    H->>V: REQUEST m2 / Assignment a1
    V->>H: observe or restore Enew
    H-->>V: Own authorized evidence
    V->>H: report (evaluation for a1)
    H->>H: Commit REPORT m3 linked to m2
    H-->>G: Current eligible report and locators
    G->>G: Adopt or revise H1 independently
```

验收：REQUEST 接受/派发/REPORT 保存/实际交付/采用分开；新证据无需 GDA 提前拥有 Receipt；GDA 可合法引用已交付报告条目，直接引用 Enew 时需自身资格。旧报告门控与完整 RCA 条件不变。

### Trace 3 — GDA → HVA → Directed Scoping 嵌套委托

合成序列：GDA 发 m4（验证 H1@v1），Host 签发 a2 给 HVA。HVA 发现 `.5` 的身份未决，发送 Scoping REQUEST m5，Host 核定其局部父授权后签发 a3。Directed Scoping 获得足够的对端身份材料；Host 自动形成合法绑定。它提交 REPORT m6（ANSWERED，带现有正式原报告及绑定依据）。m6 的唯一收件人是 a2 的 HVA 执行上下文，而非 GDA 或同角色的其他执行者。HVA 结合合法交付继续评价 H1，再以 REPORT m7 响应 m4。

```mermaid
sequenceDiagram
    participant G as GDA
    participant H as Host
    participant V as HVA(a2)
    participant S as Directed Scoping(a3)
    G->>H: Verification REQUEST m4
    H->>V: Assignment a2
    V->>H: Scoping REQUEST m5
    H->>S: Assignment a3 within parent scope
    S->>H: Observe / REPORT m6
    H-->>V: m6 linked to m5
    V->>H: Verification REPORT m7
    H-->>G: m7 linked to m4
```

验收：a3 不扩大 a2 的父授权；m6 不可直接替代 m7 的独立评价；返回不会新启动诊断；GDA 可通过合法共享知识另行取得结构绑定，但不能无条件消费 HVA 的私有报告；未决前提若无法解析，应返回 PARTIAL/UNANSWERED 或真实阻塞结果。

### Trace 4 — 反证驱动的认识修订

合成控制：冻结相同 GDA 前缀、H1@v1、任务、工具及知识快照。A 分支接收充分、适用的 SUPPORTED REPORT；B 分支接收有真实反证支撑的 REFUTED REPORT；C 分支接收明确缺少必要材料的 UNDETERMINED REPORT。每分支独立 Case 或冻结可隔离快照，不互相污染。

工程正控检查三种真实反馈均可被合法送达，目标/覆盖与来源可恢复，GDA H 状态在 REPORT 交付前后不被 Host 自动改写。未来真实模型实验才评价 GDA 是否根据报告改变认识与实际选择，不能以 Mock 的预编程 revise 证明模型能力。不能将 C 的缺材料当作反证，不能用 A 的完整支持为 B/C 自动结案。

### Trace 5 — 旧目标版本反馈及并发返回

合成控制：GDA 对 H1@v1 发起 m8/a4，随后合法修订 H1@v2。若当前调度允许 a4 的迟到反馈，REPORT m9 必须仍绑定 v1；若现行执行策略取消 a4，则按真实取消结果保存，不伪造 REPORT。对 v2 的新请求 m10/a5 与 m8 不等价。即使 m9 时间较晚，也不能作为 v2 的当前完整独立支持。

同时构造两项同角色不同执行身份的合法委托；以交错到达顺序验证返回精确路由、重复提交幂等、无最新消息覆盖。材料可能仍可合法复用，但评价目标不能静默改写。接收者若当前无权限获知旧报告，不能通过错误消息探测其内容或存在性。

### Trace 6 — 重复提交、保存后交付失败与恢复

合成控制：同一实际工具响应被 Host 重放两次；只有一份已接受 REQUEST/REPORT/HANDOFF 及相应真实执行副作用。模拟 REPORT 已提交但接收者 SDK 发送失败，接收者 Receipt 不新增；恢复时交付同一权威报告，不重新执行 HVA、不新建另一报告 ID。若保存本身失败，则没有正式报告，不能用模型公开正文替代已接受载荷。

### Trace 7 — 强制终止与部分交接

合成控制：Scoping 已采集有用材料，但未形成合法 HANDOFF。Host 触发 NO_PROGRESS / 容量停止，保存真实执行及合法共享知识，`communication_ref=null`，不将其变为 Agent 的 PARTIAL HANDOFF。若现行合法启动规则允许后继 GDA 使用这些材料，明确标注 Host 停止及缺少 Agent 交接；否则记录阻塞。再测试 Agent 自主合法 PARTIAL 与 HOST_ASSISTED_RETURN，二者实际提交内容可以进入正式通信，但退出审计必须反映真实触发路径。三者不得混作一次自主成功。

### Trace 8 — 权限变化与跨主体引用负控

合成控制：发送者有资格引用 E1/E2；接收者只能合法访问 E1。不能将需要 E2 的完整陈述与 E1 单独组合后披露，也不能借 limitations 或未决问题泄漏受限设备。撤权后重放旧 Envelope 仍保留原历史，不获得新 Receipt。对未授权主体的隐藏真实 ID 与不存在 ID 避免提供可用于存在性探测的区别。测试有权定位、已合法投影认识、直接原文消费三种情形；合法投影报告不意味着底层 E2 被授予。

## 11. DELETE / RETAIN / REPLACE / DEFER

| 类别 | 范围 | 实施要求 |
|---|---|---|
| DELETE | `ScopingResult.summary` 旧认知字段及相关旧消费者；旧 `unresolved/limitations/agent_sufficiency` 的重复持久化；Directed Scoping 被当成阶段 HANDOFF 的错误语义；Agent 自填实际执行统计的入口（若存在） | 先列真实生产者/消费者，再按新合同移除；无兼容镜像、无双写、无旧运行自动升级 |
| RETAIN | P2.6 单图、原始报告与 REFERENCE_BINDING、临时候选 DTO、相关局部段及断点；共享知识权威、版本、授权、Receipt、SCP、预算/安全硬门、NO_PROGRESS；现有 HVA 验证认识合同、独立 REPORT 结案、合法工具和 Host 调度 | 不因通信统一改变诊断语义或削弱已有保护；现有合理记录/工具通过新的通信合同继续消费 |
| REPLACE | 跨角色通信身份和关联机制；Initial 的认知 Handoff payload；Directed 的 REQUEST–REPORT 角色语义；ScopingResult 对正式通信的引用；接收者投影与持久化消费者 | 单一规范 Envelope；强类型角色载荷；Host 按真实身份核定，实际生产 Wire 可验证 |
| DEFER | Repair 实现与载荷冻结；全网数据面/路径求解；任意自然语言语义去重/自动验证；多订阅并发委托合并；Scoping Prompt 优化、Thinking 对照；全面 GDA/HVA 认知重构；超出本轮有界基线的长时程容量优化 | 不新增占位对象或并行架构；单独立项并根据实际问题重新授权 |

执行字段不是因“不需要发送给模型”就删除。先审查实际审计、恢复、预算和状态消费者；有价值的 Host 字段保留在执行记录，只从不必要的活动认知投影中移除。历史文档、SQLite 和原始 SDK 档案不修改；新分支的新 Case 使用新合同。若需 SQLite 版本调整，按当前持久化版本规则显式处理并冻结，不偷偷兼容旧结构。

## 12. Implementation and Acceptance Plan

### 12.1 P2.7-A — Protocol Foundation

目标：把本文目标逻辑合同落实为精确类型、合法路径和唯一持久化/事务方案。在编码之前核对 P2.6 当前源码及真实引用合同，并输出短的字段/消费者映射与 DELETE/RETAIN/REPLACE 清单。不是再做一次全仓无目标审查。

必须确认：现行 ScopingGoal/Result、Assignment、VerificationGoal/Report、Agent 执行身份、Citation/Locate、授权检查、SQLite schema、实际工具入口及出站/确认、结案消费者。本文没有获得 P2.6 最终生产源码的完整快照，不能凭早期文件名推断精确位置；由实际引用追踪确定。每个 Envelope 字段明确生产者、来源、唯一存储位置和读取者。若已有报告条目权威或目标引用无法被示意类型无损表达，先报告具体冲突并保留权威，不做隐式降级。

交付：`CommunicationEnvelope` 强类型合同及合法路径矩阵、绑定/幂等/准入/恢复单测。现有生产路线若需分批切换，可以在隔离测试期间保留未切换入口，但不得以双权威作为最终方案；进入 D 前所有目标路线必须统一。

### 12.2 P2.7-B — Initial Scoping → GDA

实现 §5.2、§5.5：模型只提交认知载荷；Host 生成 Envelope 和真实 ScopingResult。同步修改 handoff 工具 schema、与交接直接相关的 Scoping Prompt、正式记录和实际 GDA 投影。Prompt 只解释新的载荷职责、来源和认识边界，不引入 P2.3 未证实的泛化指令或针对 Q37 的调查模板。保留原有合法工具、开放调查及硬门。

使用冻结历史前缀和 Host-only 参考轨迹，经生产 Host、真实 SQLite、StaticReplay 和 SDK MockTransport 验证新旧行为差异。Mock Agent 的认知提交标明研究者构造，不宣称真实模型已经学会新格式。至少一例零 structure_update 的正常有据交接、一例 PARTIAL、一例合法来源不足或非法引用、一例强停无通信。验证同案 GDA 真实首轮及至少三次连续请求的有界正控。

### 12.3 P2.7-C — REQUEST–REPORT Alignment

将 GDA/HVA → Directed Scoping 及 GDA → HVA 的现有委托/返回接入规范 Envelope。Initial 与 Directed 的对外行为按 HANDOFF/REPORT 区分，允许共享内部执行器，不强制新增同义工具或改变实际合法工具能力。定向 Scoping 的返回不承担 HVA 的故障评价；HVA 原有评价字段、覆盖、版本、条目引用及 RCA gate 保留。

采用同案生产 Mock 验证正常及嵌套委托、交错回复、执行阻塞、证据新发现、版本失效、重复恢复、接收者独立核权。不得恢复旧 GDA 首交接读取限制，不把 REQUEST–REPORT 统一变成强制派发流程。

### 12.4 P2.7-D — Protocol Acceptance & Freeze

清理被替换的生产字段、序列化路径及所有消费者；更新 AGENTS.md 中旧通信合同和相关测试说明；保留历史报告原文。全仓回归与专项实际 Wire 验收在同一冻结版本完成。记录 HEAD、dirty diff、最终包指纹、测试清单与实际失败/跳过、历史工件 SHA；不合并、不推送，不用改断言来制造通过。所有阶段默认免费离线，禁真实设备、真实模型和配置写入。

### 12.5 验收矩阵（工程与认知分别记账）

| ID | 必测行为 | 通过条件 |
|---|---|---|
| T01 | 合法 HANDOFF（含零补图） | Envelope 唯一、来源正确、GDA 实际 Wire 有任务相关认识及独立交付 |
| T02 | PARTIAL / SUFFICIENT 边界 | 重要未知仍可合法交接；空内容不能冒充充分；执行与 readiness 分离 |
| T03 | 正常 REQUEST–REPORT | 精确匹配请求、Assignment、发送者和收件者，实际反馈合法可消费 |
| T04 | Directed 开放问题 | 无 H/既有目标 ref 时仍可合法委托；不生成占位对象；返回 REPORT |
| T05 | 嵌套/交错委托 | GDA/HVA 的 Directed 请求无串扰，父权限不被扩大 |
| T06 | 重复提交及复用 | 同一已提交动作幂等；不同认识问题不因同目标强行合并；复用不伪造 REPORT |
| T07 | 目标版本变化 | 旧反馈不冒充当前独立评价；保留历史，不最新覆盖 |
| T08 | 发送者非法引用 | 不存在、未交付、过期、越权或错类型的必要引用均拒绝，无非法正式记录 |
| T09 | 接收者独立核权 | 新材料可合法反馈；无继承 Receipt；撤权、隐藏对象及部分可见不泄漏 |
| T10 | 失败与强制退出 | 真实状态可追溯；无虚假自主 HANDOFF/REPORT；失败保存无正式消息 |
| T11 | 提交后交付恢复 | 恢复原 Envelope，不重复调查、记账或终态提交；可信确认前无 Receipt |
| T12 | 认识权威边界 | 标签不自动生成 Claim/拓扑边；REPORT 不自动覆盖 H；完整 RCA gate 负控通过 |
| T13 | 实际 SDK 容量/连续消费 | 短有界正控连续至少三次请求；大 Case 如仍失败如实报告；不改硬门或非法裁剪 |
| T14 | 旧合同清理与回归 | 新执行无旧 summary 镜像/双权威；全仓实际结果及同版身份清楚，历史工件不变 |

以上 T01–T14 是工程验收，不等于真实认知验收。下一阶段真实 Agent 专项应测：Scoping 是否能形成有价值且有据的环境认识，GDA 是否真正利用交接而非重复调查、是否保留未决前提，HVA 反馈是否影响实际假设修订及最终依据。真实运行费用、数据出站、模型/模式、次数及参考环境单独冻结授权；若采用既定研究偏好，每个冻结条件默认独立三次，不因本规范自动触发。

### 12.6 阶段退出条件与 GDA 研究入口

P2.7 退出需要：规范 Envelope 成为目标路线的唯一正式通信权威；Initial/Directed 的语义正确；认知载荷及来源可合法交付；原执行审计与完整 RCA gate 未退化；短参考环境支持真实生产形态下连续 GDA Mock 消费；专项与默认回归结果明确；P2.6 知识合同不变。大 Case 的未解决容量限制必须列为明确边界，而非被首轮通过掩盖。

**进入 GDA 研究不要求 Scoping 自主完美还原全网。** 允许通过 Host-only 的研究者指定观测序列产生冻结、可追溯、有界的参考环境，形成正式合法交接；若其中的认知 payload 由研究者/Mock 构造，需明确标注。它用于隔离 GDA 的推理能力，不用于证明真实 Scoping 质量。参考环境不能注入专家 RCA、固定调查命令或错误历史报告。后续观察假设生成、判别证据选择、因果贡献、HVA 反馈和结案，不为方便运行而放松证据权威。

### 12.7 输出与实施限制

建议阶段输出：

- `Anthill_Unified_Communication_Protocol_Contract_Mapping.md`：精确源码映射、物理存储决策及必要的待冻结冲突；
- `Anthill_Unified_Inter_Agent_Communication_Protocol_Implementation_Report.md`：最终合同、真实生产路径、T01–T14 结果、实际 Wire、容量、回归、旧消费者清理及未解决问题。

不要新增 Communication Manager、消息总线、线程框架、候选池或认识工单；允许必要的统一通信类型和规范持久化记录。不得自行扩大到 Repair、全面 Prompt 重写、数据面建模或真实付费实验。完成报告后停止，等待下一阶段 GDA 研究授权。

---

## Appendix A. Source Basis and Design Status

本规范以当前会话中讨论的三个原语及五维契约、用户给出的 XIHE 原文片段、ScopingResult 定义、P2.5/P2.6 相关工程报告为基础。工程事实与目标设计区分：P2.6 实际建立了候选视图、版本化查询及有界局部结构组织，并验证了 Mock GDA 入口；本规范中的 Envelope、角色认知载荷、通信路由迁移与 T01–T14 是待实施目标，不是已经验证的生产能力。

参考内部文档：

- `Anthill_Topology_Pool_Semantic_Model_and_Knowledge_Contract.md`
- `Anthill_Topology_Structural_Association_and_Reconstruction_Audit_Report.md`
- `Anthill_Structural_Association_and_Partial_Topology_Reconstruction_Implementation_Report.md`
- `Anthill_Relation_Driven_Structural_Investigation_Isolation_Evaluation_Report.md`
- `Anthill_Relational_Knowledge_Presentation_Isolation_Evaluation_Report.md`

仍需 A 阶段核定的事项：真实身份类型、报告条目引用与唯一持久化位置、现行 ScopingGoal 及 VerificationGoal/Report 精确字段映射、自由文本接收者披露边界的实现可行性。本文选择将 Directed Scoping 的回答程度独立于 HVA epistemic，选择不合并跨主体的在途委托，选择逐条保守接收投影；这些是为减少语义歧义提出的目标合同，应在源码映射中验证可行性，而不是声称用户已经逐字段审定或实现已经完成。

> **最终准则：通信格式必须服务于认知协作。Host 负责真实身份、合法材料、版本、执行和交付；Agent 负责提出有意义的问题、形成有依据的认识，并据新证据继续或修订推理。统一协议不应成为新的认知负担。**


## 现行实施合同（2026-12-11）

本节不改写原设计历史。§7.3、§11、§12.5、§12.6 的实际工程验收由实施计划 D1–D12 及后续冻结裁决补充：默认 Anthill 输入字节门为 2,000,000 B；只有可信 Token 计数才在出站前核算 Provider Token 容量，否则保留实际供应商拒绝及真实费用控制。不是放宽 Provider 容量。

新 Case 正式 HANDOFF / REQUEST / REPORT 共享 SQLite 权威。Scoping-only 本地产物与正式引用互斥。REPORT 来源证明持久化于现有 checkpoint，不等于 Agent 的 basis_refs；覆盖真实确认输入、被淘汰历史以及递归上游通信；不引出第二份原文或第二种权限。收件人当前权限或来源版本无法核定时仅返回 Host STATUS，不确认送达，不给予 RCA 引用权。HVA 对实际父可委托的只读权限自主调查；派发焦点不是授权、扩权或故障归因结论。研究配置不应用角色独立固定 HVA 调用和规划轮次；实际 Case、Provider、时间、权限和父接续机会仍强制有效。

[最终离线验收](Anthill_P2_7_Unified_Communication_Final_Acceptance_Report.md) 记录 T01–T16、T14 与 T16 关闭、同版回归和保留项。历史归档保持只读，不自动获得 v16 引用资格。后续工作转入 Cognitive Reasoning Reassessment，不自动开启 P3 或新实验。
