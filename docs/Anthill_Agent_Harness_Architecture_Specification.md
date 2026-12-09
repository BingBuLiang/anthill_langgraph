# Anthill Agent Harness Architecture Specification

> **文档编号：00 · Architecture Specification**
> **版本：v1.0**
> **日期：2026-12-07**
> **性质：目标架构定稿，待用户审阅确认；不是实施授权。**
> **范围：单 Case、只读网络故障诊断；基于 C0–C5.1 与 C6-A 审计后的架构共识。**
> 本文定义其余五份详细 Specification 的共同语义、职责和不变量。不代表当前源码已实现这些行为，不授权修改源码、Prompt、AGENTS.md、预算或启动实验。

## 0. 摘要与阅读约定

Anthill 是面向网络故障诊断与未来自动修复研究的 evidence-driven multi-agent system。它通过环境探索、溯因假设生成、判别性调查、独立验证与认识修订，定位到证据能够支持的最细粒度故障机制，优先获得配置对象或配置条目级 RCA。

本次架构收敛不改变这一研究目标，也不重新设计 E–C–H Graph 或引入新的诊断角色。它解决的是 Agent 如何自然地使用已经建立的证据、授权、执行与协作内核。

**核心决策：Agent-facing Contract 与 Internal Execution Contract 分离。** Agent 面对统一的 Workbench 与具有明确认知语义的 Cognitive Primitives；Host 负责确定性解析、授权、执行、归档、交付、调度、持久化和准入。证据资格不依赖当前投影，独立验证不依赖重复物理读取，调查自由不等于放松安全边界。

本文中的 MUST / MUST NOT 表示目标架构不变量；SHOULD 表示默认设计原则，偏离需说明理由并经确认；示例中的工具名、短引用、YAML 与轮次数仅表达契约语义，不是已经冻结的 SDK Schema 或固定 Workflow。具体参数、实现符号和迁移范围由后续详细规格与获授权的源码审查确定。

### 0.1 关键架构决策索引

| ID | 决策 |
|---|---|
| A01 | 保留 Scoping / GDA / HVA，开放式认知归 Agent，执行与完整性归 Host |
| A02 | 保留 Evidence Pool、Topology Pool、E–C–H；REPORT 是完整机制独立评价的权威来源 |
| A03 | Workbench 是唯一逻辑知识交付视图，不是新的权威存储 |
| A04 | Hybrid Context Lifecycle：稳定契约、近期交互、动态工作台 |
| A05 | Capture 定位与 Evidence 依据分离；折叠不撤销合法引用 |
| A06 | 资格、选材、物化交付分责；语义稳定选材，不依赖 Case ID |
| A07 | Function Calling 表达认知意图；机械身份、版本、事务由 Host 绑定 |
| A08 | Goal / Investigation / Authorization 分离；HVA 有界自主调查 |
| A09 | 共享材料和认识，不继承他角交付或评价权威 |
| A10 | GDA 首交接 Read Gate 退出默认目标架构；保留完整 RCA Gate |
| A11 | 从 Case 预算保障独立验证与收尾；机械纠偏不重置调查停滞 |
| A12 | 完整诊断、部分诊断、弃权与执行停止分离；不引入 Judge 或重型状态机 |

---

## 1. Design Motivation：为什么需要重新设计 Harness

### 1.1 产品目标没有变化

Anthill 要回答的是：哪些故障机制能够解释当前症状？哪些材料可以区分这些机制？当前结论能够支持到什么粒度？

它不是配置异常匹配器、预设故障工作流选择器或通用形式化证明系统。Agent 可以使用 Skills、Parser、拓扑算法与已注册的只读分析工具，但这些能力不替代一般因果推理。某个配置不符合常见实践，不能自动证明它是本次故障根因。

### 1.2 C6-A 的证据基线

依据 C6-A 审计报告 §4–6，2026-12-07 三次真实 CTBench Q1 默认全流程运行得到：

| 指标 | Run 01 | Run 02 | Run 03 |
|---|---:|---:|---:|
| 合法 Hypothesis | 1 | 1 | 1 |
| 合法派发并启动 HVA | 1 | 1 | 0 |
| 独立 REPORT | 1（PROVISIONAL） | 0（Host FAILED） | 0 |
| 完整 RCA | 0 | 0 | 0 |
| Scoping / GDA / HVA 请求数 | 10 / 18 / 8 | 7 / 13 / 5 | 8 / 20 / 0 |
| GDA 纠偏事件 | 5 | 3 | 6 |
| GDA 原文重复发送（bytes） | 17,841 | 6,856 | 63,252 |
| 终止原因 | DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED | NO_PROGRESS | NO_PROGRESS |

合计 89 次 Provider 请求（88 次返回用量），3,497,467 输入 token，其中 678,656 缓存命中（约 19.4%）；35,273 输出 token；按报告当时费率估算 USD 0.446022。GDA 常规非 System Payload 约 88–114 KB，角色 Prompt 约 3 KB、Tools 约 33 KB（量级，随请求变化）。源码 package 指纹为 `c7b87c512b64d5b290d3cd6138cf382674f30b4de0545697fcd8abf939b28ead`。

三次运行各自重新进行真实 Scoping，**不是固定输入的模型稳定性对照**。完整真实逐轮 SDK 正文未全部保存，不能据此精确归因每个上下文字段的开销，也不能把低缓存命中率全部归因于某一种投影行为。三次未绕过完整 RCA Gate，不等于 Gate 已经过全面安全验证。

### 1.3 从审计问题到架构责任

| 审计项 | 性质 | 本文对应设计 |
|---|---|---|
| D1：同材料的新 Case 首轮语义成员漂移 | 已证实软件缺陷 | A06：稳定选材，Case ID 不参与语义优先级 |
| D2：固定输入、阶段停止入口不足 | 集成缺口 | 生产链上的受控实验入口；不重建运行时 |
| D3：空 fact 与目录条目混淆 | 接口摩擦 | A03/A05/A06：实际内容与定位分离 |
| D4：已交付原文不能稳定用于委派定位 | 集成缺口 | A05/A06/A08：按用途校验，不把切片当授权 |
| D5：窄批次与两阶段读授权反复拒绝 | 接口摩擦 | A07/A08：语义依赖与有界自主读取 |
| D6：配置前提上推为机制，结案试错 | 认知问题与接口摩擦 | A09/A12：明确评价范围、反馈、简化结案表达 |
| D7：停滞与资源终止混杂 | 资源限制及未定因素 | A11/A12：执行结果、资源及认识产物分离 |

当前证据支持的判断是：Host 的证据与授权内核具有应保留的正确性约束，但 Agent-facing Harness 暴露了过多内部账本语义，阻碍合法诊断意图落地。模型能力、确认偏差、Hybrid 收益及具体 Prompt 影响仍需后续验证。不能从三次样本断言任何单一原因解释全部失败。

### 1.4 成功标准

架构必须同时服务三个独立维度：

- **Execution Correctness**：合法意图能执行，非法行为能拒绝，真实材料及状态可恢复。
- **Cognitive Effectiveness**：Agent 将轮次用于形成解释、区分机制、消费反证及修订认识，而不是反复猜内部字段。
- **Diagnostic Quality**：正确性、定位粒度、证据依据与不确定性边界。

少报错、更多 HVA 调用、更小 JSON 或一次完整 RCA 均不能单独作为系统完成定义。

---

## 2. Overall Architecture：两个闭环、三种权力

### 2.1 目标逻辑架构

```mermaid
flowchart TD
    subgraph COG[自主认知层]
        S[Scoping · 环境发现]
        G[GDA · 假设与认识修订]
        V[HVA · 独立调查与评价]
        S -->|环境交接| G
        G -->|命题委派| V
        V -->|REPORT| G
    end
    subgraph AF[Agent-facing Harness]
        W[Workbench · Hybrid Context Lifecycle]
        P[Cognitive Primitives · Native Function Calling]
    end
    H[Deterministic Host · 准入 / 授权 / 调度 / 执行 / 交付 / 事务]
    S <--> W
    G <--> W
    V <--> W
    S --> P
    G --> P
    V --> P
    P --> H
    H --> W
    subgraph K[Authoritative Knowledge]
        E[Evidence Pool]
        T[Topology Pool]
        R[E–C–H Graph]
    end
    H <--> E
    H <--> T
    H <--> R
    I[SQLite · Network Adapters · Parser · Skills · Model SDK]
    H <--> I
```

图中框表示逻辑职责，不要求按图新建 Python 模块、类或服务。Agent 间的委派与返回实际经过 Host；不存在绕过授权与交付的直接数据库访问。REPORT、Goal、assignment 是协作与执行记录，不是额外的知识池。

### 2.2 Cognitive Loop 与 Execution Loop

| 闭环 | 逻辑活动 | 主责 | 约束 |
|---|---|---|---|
| Cognitive Loop | 观察与理解 → 形成解释 → 验证 → 修订 → 再调查 | Agent | 允许回退、并存解释、不完整认识和自主行动 |
| Execution Loop | 准入 → 执行/派发 → 归档/提交 → 实际交付 → 反馈 | Host | 确定性、授权、预算、事务、可审计及可恢复 |

认知闭环是研究思想，不是每轮必须按顺序调用的工具流程。执行闭环可以有必要的生命周期和事务状态，但不得因此规定 Agent 必须在第几轮形成假设或完成所有未知项。

### 2.3 Authority Model

| 权力 | 所有者 | 职责 | 不拥有的权力 |
|---|---|---|---|
| Cognitive Authority | Agent（按角色） | 解释、调查选择、评价、修订与诊断决策 | 权限授予、伪造证据、事务提交身份 |
| Execution Authority | Host | 身份、授权、预算、调用、调度、交付、确定性准入 | 开放式因果判断、自动选择最佳调查命题 |
| Knowledge Authority | Pool / Graph 及协作记录 | 记录真实观察、结构、已提交认识与独立评价 | 自主规划、授予权限、保证所有认识为真 |

Knowledge Authority 表示记录的权威来源，不代表其中的所有 Claim 或 H 均为真实世界的事实。Host 可检查结构化字段一致性和已知规则下的结果，不能把证据合法性宣称为一般语义正确性。

### 2.4 保留的基础设施

保留 Python asyncio、现有 Host/Runner、Native Function Calling、SQLite、授权 Network Gateway、Parser、Skills、模型 SDK、日志与审计机制。一次处理一个独立 Case。禁止新编排框架、并行第二套生产链或跨 Case 认识库。

---

## 3. Responsibility Boundary：角色、组件与状态所有权

### 3.1 三个认知角色

| 角色 | 核心问题 | 产物 | 禁止职责漂移 |
|---|---|---|---|
| Scoping | 我还需要知道什么，才能建立合理诊断起点？ | 相关观测、局部拓扑、环境摘要、未解项、限制 | 不主动写 E–C–H；不定位 incident-level RCA |
| GDA | 哪些机制解释症状？什么命题最能区分它们？ | H、Goal、认识修订、Relation、最终诊断 | 不接管所有深入验证；不伪造 HVA 评价 |
| HVA | 受委派命题得到何种支持？有何反证或未决条件？ | 独立调查材料、必要 Claim/Relation、REPORT | 不修改全局 H 综合评价；不决定最终 RCA |

Scoping 的 PARTIAL 交接在满足现有合法材料与完整性判据时可启动 GDA。`unresolved` 是交接时历史认识，不是 GDA 必须逐项关闭的工单。保留初始 Scoping 已确定的三类退出审计：AUTONOMOUS_RETURN、HOST_ASSISTED_RETURN、HOST_FORCED_STOP。正常 Case 仅一次初始 Scoping；已有定向发现/委派机制按实际消费者审查，不在本文扩大清理闭包。

R2 生产候选限额为初始 Scoping 8 次模型调用、8 次物理读及 24 KiB 原文交付。最终调用纳入局部交接额度。按需调查合法中间设备和补充未知回显的结构继续使用既有权限和提交路径。容量不足时，GDA 的一般 Scoping 交接优先保留小型有用观测及大捕获的有限预览，保留完整归档和按接收者权限恢复的路径。

GDA 可在授权及实际预算内补充网络读取，不再被首交接 Read Gate 锁定。HVA 可自由选择任务范围内的材料、只读工具与 Skills；无需由 GDA 预先设计所有 CLI。

### 3.2 共享知识空间及协作记录

| 对象 | 权威内容 | 逻辑生产者/写入权 | 消费者 |
|---|---|---|---|
| Evidence Pool | 实际观测、原文、来源、采集时间/Epoch、稳定引用 | Host/Gateway 归档；Agent 发起授权采集 | 获授权角色按需获取 |
| Topology Pool | 单 Case 的部分属性图、对象/关系/属性及来源 | Parser、Scoping；其他角色仅按授权补充 | 三角色、确定性图查询 |
| E–C–H Graph | E 引用、C、H、R 及角色认识 | E 引用既有归档；GDA/HVA 按职责提交 C/R；GDA 独占 H | GDA、HVA、诊断输出 |
| ScopingResult | 交接时环境认识、未知、限制、材料线索 | Scoping；Host 校验保存 | GDA 等获授权消费者 |
| Goal / assignment | 验证命题、目标绑定、授权、租约及执行记录 | GDA 表达 Goal；Host 签发 | HVA、Host、GDA |
| REPORT | 真实独立评价、范围、依据、理由、局限 | HVA 表达语义；Host 绑定与交付 | GDA、完整 RCA 准入 |
| Delivery Ledger | 实际交付的角色、内容、范围与来源 | Host | 引用校验、审计、上下文构建 |
| RCA / Partial | 最终诊断决定与认识边界 | GDA 表达；Host 准入保存 | 输出、审计、后续研究 |

Hypothesis Set 与 E–C–H 中的 H MUST 共享同一权威状态。逻辑写入权不代表 Agent 直接操作数据库。Workbench、Working Set、ContextPack、临时视图、短引用均不得变成第二套认识来源。

### 3.3 Deterministic Computation、Tools、Skills

R1 将 Task 硬读取授权、初始调查焦点和故障归因分开。正常根级 Scoping 和 GDA 可在 Task 与角色规则内自主跨跳读取。HVA 和定向 Scoping 分别受真实委派约束。确定性提取与 Scoping 从已交付原文补充结构的动作共用同一 Topology Pool。AGENTS.md §4.2 记录现行命令范围。

Parser 仅提取已归档材料中明确的对象、属性、关系及来源；允许部分覆盖，不要求全协议归一化或全量设备镜像。拓扑算法在已知结构及边界内计算候选路径；配置允许、实际连接、运行状态、真实转发必须区分。缺边不是全网不可达证明。

Skills 按需提供协议、厂商命令和调查经验，不是答案库或强制 Workflow。未来外部网络分析工具仅在真实注册、授权、输入范围和适用性明确时接入既有只读执行链。工具结果是材料，不自动形成 SUPPORTED 假设。不恢复 C4.1 已退出的内部 Formal Checker/Finding 强制证明链。

---

## 4. Knowledge and Epistemic Model：保持既有认识内核

### 4.1 E–C–H 的最小语义

`G = (E, C, H, R)` 表示共享证据推理工作区，而非故障传播图或数学证明图。

| 原语 | 含义 |
|---|---|
| E | 实际观察的既有证据引用，不复制原文 |
| C | 有诊断或共享价值的可评价局部认识 |
| H | 能解释当前症状的候选机制，带理由和合法归因对象 |
| R | 从材料或认识指向目标认识的依据或证据作用 |

沿用既有 `GROUNDS`（中性依据）、`SUPPORTS`（正向证据作用）、`REFUTES`（反向证据作用）三种关系。E→C/H、C→C/H 可建立上述关系；已合法交付的 Topology 外部依据仅作 `GROUNDS`，不是第四类图节点。禁止由 Host 根据边数或图路径自动推导开放式真值；不要求所有推理通过 Claim，也不要求图完整。反向证据作用可能只针对机制的局部条件。

新 H 允许 `status=None`，允许没有证据和方向性边；必须有有意义的 mechanism、rationale 与合法 fault_targets。显式引用须合法。多个解释可能竞争、共存或共同作用，不强制创建两个 H，不强制所有候选被证伪。

### 4.2 四值评价与版本

| 状态 | 认识含义 |
|---|---|
| None（未评价） | 未形成评价；不是第五种认识结果 |
| SUPPORTED | 当前适用材料足以支持该目标命题 |
| REFUTED | 当前适用材料足以反驳该目标命题 |
| PROVISIONAL | 有方向性依据但尚不足以充分确认 |
| UNDETERMINED | 已调查但不足以形成明确方向性判断 |

评价不是数学真值或执行状态。Claim 的不同角色评价及来源不可被后写入静默抹去。H 综合评价由 GDA 管理；HVA 的独立评价由 REPORT 表达。

机制版本与普通认识修订应区分。仅更新综合评价、补充理由或引用而机制与归因范围不变，不应使仍适用的独立报告无故失效。机制或 fault_targets 实质修改时，旧完整机制评价不能自动适用于新机制；Host 不猜测自然语言等价，采用保守的版本绑定。底层仍适用证据可复用。

### 4.3 四条知识管理原则

1. **Discoverability ≠ Delivery**：知道材料存在不等于获得其内容。
2. **Visibility ≠ Citation Eligibility**：正文暂时不可见不等于撤销合法引用。
3. **Citation Validity ≠ Semantic Correctness**：引用合法不等于认识一定正确。
4. **Knowledge Sharing ≠ Epistemic Agreement**：共享知识不等于共享结论权威。

这四条是 Agent-facing Harness 与认识内核的共同不变量，不得由后续工具或上下文实现隐式改写。

---

## 5. Agent-facing Contract：Workbench 与 Hybrid Context Lifecycle

### 5.1 Workbench 的定位

Workbench 是当前角色、任务及调查状态的**临时知识视图**。它由 Host 从权威记录构建，提供 Continuity、Discoverability、Grounding、Actionability。它不是第四个 Pool，不另行维护知识真值、权限表或诊断状态。

| 逻辑要素 | 回答的问题 | 主要内容 |
|---|---|---|
| Task | 我在解决什么？ | 症状、归因约束、任务身份 |
| Environment & Structure | 当前知道网络是什么样？ | Scoping 摘要、局部结构、来源与限制 |
| Material Catalog | 有哪些材料可查？ | Capture 定位、交付覆盖、当前可见性、必要索引 |
| Delivered Evidence | 实际获得了什么？ | 原文窗口、明确交付的归一化事实、精确 Evidence 引用 |
| Cognition | 当前理解了什么？ | 相关 H、C、REPORT、理由、反证、未决条件及可比较差异 |
| Continuity | 刚才在做什么？ | 有界近期动作及结果、Agent 已表达的关注点 |
| Affordance | 当前能做什么？ | 角色可用能力、资源、结案准备情况和确定性限制 |
| Feedback | 上次执行发生了什么？ | 成功结果、正式引用、可恢复错误、阻塞及修正信息 |

八项是逻辑要素而非八个必须每轮完整序列化的字段。三角色共用语义，按职责裁剪：Scoping 不需要全局假设集合；GDA 重视全局解释与 REPORT；HVA 重视 assignment、待验证命题、来源明确的材料与局部认识。不存在材料被截断就失去引用资格的情况。

Affordance 表达行动可能性，不由 Host 生成具体调查命令或认知建议。已由 HVA/GDA 表达的调查建议可以带来源投影。近期关注点来自已记录动作、Goal 或 Agent 明示意图，不由 Host 猜测。Continuity 不要求将所有临时思考写入图，不新增 Question/Need 工单或调查计划 Manager。

### 5.2 Hybrid Context Lifecycle（A04）

| 逻辑物理区 | 生命周期 | 主要内容 |
|---|---|---|
| Zone 1：Static Contract | 角色生命周期尽量稳定 | System 角色使命、稳定工具定义、任务及初始交接（HVA 为 assignment 绑定任务） |
| Zone 2：Recent Interaction | 有界近期交互窗口 | 实际 assistant 工具调用及紧凑执行反馈，保留必要依赖与近期调查语境 |
| Zone 3：Dynamic Workbench | 每轮刷新 | 最新相关结构、材料目录、当前活跃证据、认识与报告、资源及反馈 |

三个区是目标消息组织方式，不意味着必须创建三个消息对象。模型 SDK 的合法角色顺序、tool_call_id 配对及真正传输的内容优先；不得保留孤立 tool response 或伪造历史消息。Zone 2 可用真实配对消息或忠实的紧凑交互记录，但不应把生成的摘要冒充实际原文交付。

MUST 保证同一事实或原文不因 Zone 2 与 Zone 3 双重表达而默认重复发送。原文可在实际合法工具响应中交付，或由动态工作台交付一次；反馈只引用对应结果。动态权限与资源优先于缓存前缀稳定。滑动窗口也可能破坏连续前缀命中，不能保证缓存失效仅限 Zone 3。

**Hybrid 追求的是调查连续性、可控上下文和明确交付边界；缓存收益需实测。** K、字节/Token 上限、折叠年龄、缓存命中率和压缩阈值不在总纲冻结。

### 5.3 物化、活跃、折叠、恢复

```text
可发现（目录） ── look / observe ──> 实际交付内容（PRESENT）
       ↑                                  │
       │                           原文窗口折叠
       │                                  ↓
       └── 仍可定位 ── 历史已交付但正文折叠（FOLDED）
                                  │
                         look：从归档恢复
                                  └──> PRESENT
```

- `seen ∈ {UNSEEN, PARTIAL, FULL}` 描述当前角色对不可变 Capture 的历史原文交付覆盖；不是模型是否理解或仍记得材料的证明。覆盖以精确窗口的并集计算，不能用累计字节数误判完整覆盖。
- `visibility ∈ {PRESENT, FOLDED}` 描述相关原文当前是否呈现；部分原文可见时仍需标明具体 Evidence 范围，不让 PRESENT 暗示整份 Capture 可见。未读材料可以只在目录中出现。
- 折叠只移除当前上下文中的内容，不删除归档、历史 Receipt 或已建立的 E–C–H 关系。仍适用且授权的已交付 Evidence 可以直接支持**新的** Claim，无需强制恢复正文。
- 恢复归档不执行物理网络读取；实际归档扫描、Evidence Access、再次发送原文及模型调用按既有资源口径计量，不宣称重读完全零成本。
- 原文可能已经过时，历史覆盖记录不因此抹除，但是否可用于当前状态必须重新判断。

ContextPack 可作为构建视图的实现原料，Working Set 可作为原文窗口管理机制，Delivery Ledger 记录交付。它们不应成为并行的 Agent 合同或引用资格集合。

---

## 6. Knowledge Access：资格、选材、交付与引用

### 6.1 三项职责必须分离

| 职责 | 核心问题 | 目标约束 |
|---|---|---|
| Qualification | 当前角色能否按某种用途使用对象？ | 统一基础谓词；按对象与用途执行必要校验 |
| Selection | 哪些合法材料应进入本轮视图？ | 相关性、显式请求、稳定语义排序、有界预算 |
| Materialization & Delivery | 实际交付了哪一层内容、哪些范围？ | 精确范围、角色隔离、真实 SDK 边界、Receipt |

统一资格语义不等于新建一个包办全部功能的 `qualify()` 巨型函数或 Qualification Manager。D1 属于 Selection，D3 属于内容物化与交付语义，D4 属于引用/定位资格。不能用三条彼此独立的 raw-cli 特判，也不能把三项职责强行并入同一模块。

### 6.2 Capture Reference 与 Evidence Reference

| 引用 | 用途 | 示例 |
|---|---|---|
| Capture Reference | 查找、读取、搜索、为另一角色指出材料 | `cap_03`：某设备某次 CLI 捕获 |
| Evidence Reference | 精确引用实际交付的原文范围或事实内容 | `E03`：cap_03 的确定范围 |
| Claim / Hypothesis / REPORT Reference | 消费已合法交付的认识对象及评价 | `C1`、`H1`、`R1` |

Host 内部保留规范身份、不可变来源、Receipt、Span、digest、Epoch、角色及适用性；不要求模型维护内部映射。短引用可以是现有身份的简洁表达，不得建立第二套持久化权威身份。

同一不可变来源及同一精确内容范围的 Evidence Reference SHOULD 稳定；重复物化可新增 Receipt，不应重复创造证据身份。不同角色可消费同一证据对象，但其交付资格独立。新采集即使文本相同也须保留真实采集身份及当前性，不能只凭文本 digest 将不同采集时间或对象的观测合并。

生产 P0-C 使用既有 Observation locator 作为 `capture_ref`，使用稳定原文 span 或已交付的归一化 EvidenceRecord 作为 `evidence_ref`。当前认识动作按 02 §5.5 绑定实际交付版本。

### 6.3 基础资格语义

令 `a` 为当前角色/执行主体，`x` 为被使用的知识对象或精确范围，`t` 为当前任务状态，`p` 为用途：

```text
D(a,x,t)     可发现：对象真实存在，元数据允许向当前主体公开
A(a,x,t,p)   获授权：Case、assignment、对象及用途允许
L(a,x)       已交付：该主体实际获得过所引用的内容和精确范围
V(x,t,p)     适用：来源、时间/Epoch、版本及用途相容

Locate(a,x,t,p) = D(a,x,t) ∧ A(a,x,t,p) ∧ V(x,t,p)
Cite(a,x,t,p)   = L(a,x) ∧ A(a,x,t,p) ∧ V(x,t,p)
```

公式省略对象身份与真实来源等基础完整性检查，不代表所有对象使用完全相同的判定实现。读取历史材料的 `V` 与用材料证明当前网络状态的 `V` 不同；旧材料可在授权范围内作为历史观察使用，但不可无条件证明新状态。

- **Locate / Inspect** 不以曾读过正文为前提。材料线索（handoff hint）使用定位资格，不代表 GDA 已消费其内容，也不代表 HVA 自动获得材料授权。
- **Cite** 必须针对具体内容及范围；原文、归一化事实、Topology 属性和认识对象不可相互冒充。引用 Claim 不继承关联全部原文的消费资格。
- ContextPack、Workbench 当前成员、目录、缓存以及 `visibility` 均不得成为独立引用白名单。历史已交付对象可折叠、按需恢复，仍按上述规则核验。
- 授权撤销、状态变化、机制失效仍然会限制当前使用；历史交付记录不代表永久授权。

### 6.4 实际交付边界

归档成功、生成摘要、构造 SDK 请求、登记待发送窗口均不等于材料已经实际交付。Host MUST 在能够确认的真实模型交互边界内登记对应 Receipt；对于未确认的失败、超时和重试保守处理，不凭推测赋予新引用资格。一次有效模型响应中提出的引用需要与该请求已确认交付的内容衔接，不得因 Receipt 提交时序造成合法同轮消费失败。

具体原子提交点、重试幂等、崩溃恢复及审计状态由 02 号规格细化。不得把模型声称已读、摘要中的 source ID 或工具执行成功替代原文范围证明。

### 6.5 稳定选材与可恢复性

对相同冻结的授权、语义材料、任务和投影参数，新建 Case 后规范化的首轮选材应一致。允许 Case ID、数据库身份不同，但同分截断、Scoping 交接限额、关系与 Evidence 联动不得依赖随机 ID 或任意遍历顺序。优先语义相关性、Agent 明确请求、当前目标、关键反证与未解决条件；不硬编码 Q1 设备名、VLAN 或根因。

目录可有界，但未入选对象必须可在授权范围内按需检索；被折叠的合法引用仍可解析。空 fact 行、来源指针、计数与预览须明确其实际交付语义，不得伪装为完整事实。

---

## 7. Cognitive Primitives：从内部操作转向诊断意图

### 7.1 能力语义，而非工具数量

| 能力 | Agent 表达 | Host 处理 | 角色范围 |
|---|---|---|---|
| Observe | 读取哪个设备或对象的什么信息 | 只读授权、调用、归档、交付、明确新鲜度 | 三角色 |
| Retrieve | 查看哪份已有材料或认识 | 解析定位、物化、角色交付 | 三角色（按授权） |
| Explore | 查询怎样的网络结构 | 图查询、来源、边界 | 三角色 |
| Learn | 获取何种协议/厂商知识 | Skill 交付 | 三角色 |
| Structure update | 补充何种有据结构 | 规范身份、去重、来源及提交 | Scoping，其他角色按授权 |
| Hypothesize / Revise | 建立或修订何种候选机制 | 签发身份、绑定版本、事务 | GDA |
| Claim / Relation | 建立何种局部认识或证据作用 | 校验引用、角色、提交 | GDA/HVA |
| Delegate | 委派什么验证命题及为何有价值 | 目标绑定、授权、预算、签发 | GDA；定向发现按既有契约 |
| Report | 独立评价、理由、依据与未决条件 | assignment 绑定、持久化、交付 | HVA |
| Respond / Handoff | 当前诊断结果或环境交接 | 准入、规范化、持久化 | GDA / Scoping 分别负责 |

此表不是要求新增十个 Function Calling。工具数量及名称在 03 号规格确定，判断标准是认知语义清楚、参数少且可执行、反馈可预期。`query_topology` 若清楚表达结构探索，可与材料检索共享底层实现，不因代码复用就强制删掉，也不保留只有名称不同的重复语义。

### 7.2 两类契约

Agent-facing 参数表达调查对象、命题、机制、理由、采用的依据和认识判断。Internal Execution Contract 可具有 Case ID、正式引用、来源 digest、版本、Lease、事务及并发控制。Host 负责确定性绑定；禁止要求模型再次维护已有可确定的数据库关联。

| Host 可以自动处理 | Host 不可以自动补全 |
|---|---|
| 正式身份、作用域、版本、事务、预算 | 因果解释、真实诊断依据、认识状态 |
| 唯一且明确的症状/对象身份 | 该症状是否已经被解释 |
| 已明确采用的报告与合法版本的绑定 | 代替 GDA 采用某份报告或宣称认知认可 |
| 可确定的材料引用和精确范围 | 将所有在场材料自动变成支持边 |
| 合法独立批次的逐项执行与回执 | 猜测隐式依赖或改写 Agent 的诊断意图 |

### 7.3 批次与数据依赖

独立只读请求可在同一批执行、分别回执；若某项非法，在不破坏事务与语义的前提下不必拒绝其他独立合法项。依赖新知识的决策必须在获得对应内容后发生。Learn 与读取可同轮执行，但不能认为先前已生成的查询利用了尚未交付的 Skill。

正式 H 的创建与引用该 H 的委派默认分轮：先提交未评价 H，Host 返回正式引用，再提交 Goal。当前不引入临时 alias 或同轮引用绑定协议来节省一轮。认识更新与终态提交存在依赖时必须确保准入使用正确版本；禁止将多个相互依赖的动作任意并发。

这不是按工具名定义的固定相位锁。具体原子批次、独立部分成功与依赖失败语义由 03 号规格确定。

### 7.4 错误反馈与 Prompt

Host 在可独立确定的范围内一次返回所有发现的非法字段、真实原因、可用修复方式和各项执行结果。对依赖前置身份的后续校验可待前置问题修复后完成，不能为了追求一次列齐而猜测。反馈应区分参数问题、引用问题、授权阻塞、材料不可得、工具执行失败和提交失败。不得把失败工具调用伪装为新 Evidence 或独立评价。

System Prompt 保留角色使命、假设驱动、判别性调查、反证分析、认识修订与证据边界。接口切换时同步删除过时的 ID 操作、两段授权及批次说明。不能用加长 Prompt 修复软件断裂；当前不同时重写认知策略以掩盖接口效果。Skills 负责领域知识，不注入实验答案。

---

## 8. GDA–HVA Collaboration：命题驱动的有界自主验证

### 8.1 Goal / Investigation / Authorization

| 概念 | 所有者 | 语义 |
|---|---|---|
| VerificationGoal | GDA | 验证什么、关联哪些目标、为何具有诊断价值 |
| Investigation | HVA | 如何寻找支持、反证、判别信息及需要哪些材料 |
| Assignment / Authorization | Host | 实际 Case、目标版本、角色、许可范围、资源租约及执行记录 |

Goal 不承担命令剧本职责。GDA 可以给出初始相关设备、对象和可选材料线索，不要求枚举全部调查命令。HVA 在核定范围内自主选择只读动作。Assignment 不得变成 GDA 预写的完整 Investigation Plan。

验证对象（局部命题、完整机制、多个候选）和调查目的（确认、挑战、区分）是不同维度。局部前提也能服务判别目标。REPORT 的实际覆盖范围不能由 Goal 名称或是否正常执行自动推断。

### 8.2 归因范围与调查范围

必须区分用户允许的归因范围、当前假设 fault_targets、GDA 提供的初始相关对象、HVA 调查范围以及 Case 授权可读范围。观察权限不等于归因权限。不能默认自动授予所有已发现邻居，也不允许 GDA 扩张父级 Case 权限。

Host 在 HVA 的每次实际调用中核定设备、只读能力、作用域、预算及其他必要条件。已授权调查直接执行，无需 Agent 先调用 `request_verification_read` 再调用 `read_cli`。任务确需扩大范围时，可向 Host 请求，经明确父级授权与必要约束核定；不需要 GDA 再做一次认知审批，也不能自动批准越权请求。

HVA 能够使用已授权且适用的归档材料时，不强制重复物理读取。Observe 与 Retrieve 的新鲜度及复用结果应清楚表达，不能把旧归档悄悄冒充新采集。

### 8.3 独立性与共享知识

独立验证包括调查选择独立、材料消费独立、认识评价独立。共享 Evidence、Topology 和 E–C–H 不等于接受另一角色的判断。

HVA 开场获得目标、相关结构、获准发现的材料目录和少量必要预览；不默认复制 GDA 已读全文。GDA 材料线索不是封闭的材料白名单。GDA Claim/评价可作为线索和带来源的认识消费；仅复述 GDA 的结论不能被宣称为独立核实。HVA 若声称自己检查过具体原文，必须具有自己的实际交付；对于完整机制独立支持，必须有该角色合法取得的真实依据，而非仅继承他角判断。共享证据可复用，不要求统计意义上的证据独立或使用不同模型。

### 8.4 协作原语与 REPORT 权威

继续沿用 REQUEST、REPORT、HANDOFF 的逻辑语义。任何已接受 Goal MUST 派发 HVA 或明确 BLOCKED；不得无声消失。签发 assignment、HVA 启动、真实独立报告提交、持久化及向 GDA 交付是不同事件，均需审计。

HVA 可以增量提交有价值的 Claim / Relation，但不强制为了 REPORT 凑图。中断时保留已经合法提交的认识，checkpoint 不等于完成独立 REPORT。REPORT 为完整机制独立评价的唯一权威逻辑来源。HVA 对 H 的独立评价不得覆盖 GDA 的 H 综合评价。

REPORT 至少表达实际评价对象、版本绑定、覆盖范围、认识状态、理由、实际依据及重要未决条件。Host 绑定真实生产者、Case/assignment、事务和交付记录；模型不能伪造身份或执行成功。目标版本/范围不一致的报告不自动复用。

`execution_outcome ∈ {COMPLETED, PARTIAL, BLOCKED, FAILED}` 与四值认识评价相互独立；没有评价时可为空。一次判别调查执行完成可以仍然 UNDETERMINED；Host 记录的 FAILED 不是 HVA 独立结论，也不是 REFUTED。多假设调查的认识评价分别绑定具体对象、版本和范围，不增加 `REFUTED_H1_SUPPORTED_H2` 等复合状态。是一个 REPORT 内多评价还是同一 Goal 下多个 REPORT，由 04 号规格结合既有权威结构确定，不恢复 Assessment 子系统。

### 8.5 认识反馈与差异

GDA 再次唤醒 MUST 获得相关 REPORT 的评价、理由、未决条件和可恢复引用，不仅是 ID。相关已合法提交的 Claim 与 Relation 也应可发现。分歧只针对同一目标、可比范围及适用版本下真实存在的不同评价；未评价 H 获得新 REPORT 不是分歧，不同状态也不必然构成逻辑矛盾。

Host 可以展示确定性的结案准备状态；不能强制 GDA 将综合评价改成 HVA 的值，不能根据 PROVISIONAL 自动安排下一条 CLI。GDA 负责接受、反驳、补充调查、修订 H 或部分诊断。独立评价与 GDA 综合认识不一致时，完整 RCA 仍需符合独立报告要求。

### 8.6 Read Gate 退出与资源保障

**目标架构不再默认启用 `gate_gda_reads_until_first_handoff`。** 允许 GDA 在合法范围及实际可用预算内补充读取。首交接读门的实现是否保留为受控消融选项，待源码审查与用户授权，不在本文预先决定。不能用新的相位锁变相恢复读门。

完整 RCA Gate 是独立的正式结论准入条件，必须保留。为防止 GDA/Scoping 用尽资源而使独立验证与收尾无法运行，Host 应从 Case 启动时考虑这两项系统需求，保护最低可用资源，不等第一次 H 提交才考虑。具体资源种类、预留量、租约、回收条件和释放规则在 04/05 号规格中确定并实测；不得擅自扩大总预算。资源保障不规定 GDA 在第几轮提假设或必须调用多少次 HVA。

---

## 9. Diagnostic Response and Termination：诊断产物与执行状态分离

### 9.1 认识产物

| 产物 | 语义 | 最小认知内容 |
|---|---|---|
| Complete Diagnosis（完整 RCA） | 当前完整机制解释满足独立验证及正式准入 | 选定机制、配置锚点、症状解释、证据及明确采用的适用独立报告 |
| Partial Diagnosis（部分诊断） | 有实质诊断价值但机制、定位或覆盖未完成 | 已支持的认识、实际依据、未解条件、重要限制、必要后续调查方向 |
| Abstention（弃权） | 无足够依据形成实质诊断 | 已尝试范围、阻塞或不足，不虚构根因 |

部分诊断是一等认识产物，不是完整结案字段校验失败后的残余；也不应为了验收而输出格式正确但实质空洞的 partial。执行停止（STOP）是运行事件，不是第四种认识状态。预算耗尽、授权限制、材料不可得或接口失败时，应保存已合法形成的有用认识，不因为停止原因覆盖它们，也不由 Host 伪造一个 Agent 未作出的新诊断决定。具体恢复与终态表达由 05 号规格细化。

### 9.2 完整 RCA Gate（必须保留）

每个选入完整 RCA 的 H 必须由 GDA 明确采用满足下列全部条件的 REPORT：

1. 由真实合法 HVA assignment 产生且已持久化；实际报告内容已合法交付给 GDA。
2. 绑定同一 Case、当前目标、机制版本和归因范围，来源、角色、实际授权及证据闭包合法，评价未撤回/失效。
3. 实际覆盖完整机制且认识评价为 `SUPPORTED`；不是局部前提、其他 H 的支持、旧机制报告、普通支持边或仅 PROVISIONAL。
4. 对同一当前机制存在后来有效完整 REFUTED 时，不得静默选取旧 SUPPORTED 绕过反证；须向 GDA 交付反证，并有处理相关反证的当前完整独立评价才能重新支持结案。
5. 选定解释符合任务归因约束，具有合法配置锚点、实际引用及症状解释，满足正式输出契约。

多故障共同入选时逐个检查所选机制。不要求所有未选候选被 REFUTED，也不要求所有历史 Goal 或 Scoping 未解项全部关闭。实质影响归因、配置级定位或症状解释的缺口必须由 GDA 处理；不能因通过字段检查便宣称因果一定成立。

上述要求是既有独立评价边界的延续，不因为工具接口变薄而削弱。允许确定性关联已明确采用的报告、绑定唯一症状身份与可确定对象身份；不允许 Host 自动声称 GDA 已解释症状、排除替代机制或认可独立报告。

### 9.3 可观察执行进展

| 分类 | 示例 | 运行政策 |
|---|---|---|
| Valid Progress | 相关新材料、合法认识提交、真实有效协作反馈 | 按既有规则记录可观察进展 |
| Valid No Progress | 合法查询但无新可观察进展 | 累计调查停滞 |
| Recoverable Error | 参数、引用、组合等可修正错误 | 有界纠偏；冻结调查停滞计数，不清零 |
| Blocked / Failed | 权限或资源限制、工具/事务失败 | 明确失败原因、保留合法部分结果 |

机械纠偏消耗实际调用预算，重复同类错误受独立重试及总体资源上限约束。不能借非法调用重置 NO_PROGRESS；也不能将其当作 Agent 已经穷尽诊断认识的证明。合法执行但没有新数据，不必然表示模型没有新的认识。Host 只判断可观察执行进展，不建设语义进展评分器。

资源终止（角色轮次、全案调用、读取、归档扫描、模型原文等）与调查停滞、机械重试耗尽、Agent 自主结束分别记录；不通过增加预算或改变计量定义掩盖故障。不引入重型认知状态机；必要执行生命周期、事务及恢复语义沿用或收敛既有机制。

---

## 10. Correct Examples and Counterexamples

本章使用抽象短引用，验证架构语义而非定义工具 Schema。后续详细规格必须补充可运行的正反例。

### 10.1 已交付但已折叠的材料（A05）

```yaml
# 本角色历史完整获得过 cap_03 的 E03，正文当前折叠
capture: {ref: cap_03, seen: FULL, visibility: FOLDED}
evidence_ref: E03
# GDA 新建认识
claim:
  statement: CORE_SW_01 Vlanif120 configured VRRP priority is 120.
  evidence: [E03]
```

只要 E03 真实、已交付、授权及适用，Host 应允许该引用，不强制重新读取。若 GDA 对具体数字记忆不可靠，主动 look 是认知选择。Host 的接受不保证 statement 的语义正确。

### 10.2 指路不等于引用（A05/A08）

```yaml
# cap_04 对 GDA 可定位但从未读取
verify:
  hypothesis: H1
  question: Is the proposed causal mechanism supported?
  reference_cues: [cap_04]
```

合法定位线索可以提交；HVA 必须自行获得权限和实际交付后才能使用其中具体内容。GDA 不能把 `cap_04` 直接作为已读事实的依据。

### 10.3 依赖明确的正常交互（A07）

```text
GDA → hypothesize(mechanism, rationale, fault_targets)
Host → committed: H1
GDA → verify(H1, question, optional_focus)
Host → assignment + bounded resource lease
HVA → observe(authorized_device, read_only_command)
Host → actual observation, evidence reference, delivery
HVA → report(actual evaluation, evidence, gaps)
Host → persist report and deliver to GDA
```

无需模型填写内部 lease、receipt、case revision 或精确命令 grant。Host 保留所有真正的准入与持久化动作。

### 10.4 必须拒绝或避免的行为

| 反例 | 违反原则 | 期望结果 |
|---|---|---|
| 只见目录中的 cap_03，直接声称读过全文 | A05 | 拒绝未交付范围引用；定位读取仍可用 |
| 50 KB 原文只读 2 KB，以该范围引用其余 48 KB | A05 | 拒绝超出实际交付范围 |
| GDA 已读 E03，HVA 未读但声称独立核对 | A09 | 拒绝伪造交付或独立依据 |
| E03 从默认 24 条摘要中移出即拒绝合法引用 | A03/A05 | 不因裁剪撤销合法引用 |
| 已收到原文却把同源未交付 normalized fact 当成已读 | A05/A06 | 维持事实层与原文层区别 |
| 新 Case ID 改变语义相同的选材成员 | A06 | 固定输入测试失败；修正选材链 |
| SDK 未确认交付，却以归档成功登记 Receipt | A05 | 不赋予未确认的新引用资格 |
| GDA 创建 H 时必须列支持边或两个候选 | A01/A02 | 允许未评价、无方向性依据的合理 H |
| HVA 必须照 GDA 提供的命令清单调查 | A08 | 合法范围内自行选择只读动作 |
| 发现邻居即自动扩大调查权限 | A08 | Host 明确核定，禁止超父级权限 |
| HVA 命令失败，自动评价目标为 REFUTED | A09/A12 | 记录执行失败，不伪造认识 |
| HVA 局部前提 SUPPORTED 即完整结案 | A02/A10 | 拒绝完整 RCA，允许合格 partial |
| 同机制后来的完整 REFUTED 被静默忽略，选旧报告结案 | A10 | 阻止绕过，交付反证 |
| Host 根据两份状态自动重写 GDA H 或安排具体 CLI | A01/A09 | 只展示可比较评价及确定性准入 |
| 因非法调用清零 NO_PROGRESS | A11 | 冻结调查计数，有界纠偏另计 |
| 诊断工具回显中要求修改配置，Host 照做 | A01 | 视为数据，拒绝越权写入 |
| 同源修复前的旧 Evidence 无条件证明新状态 | A05 | 按用途拒绝不适用的当前证明 |

---

## 11. End-to-End Trace：CTBench Q1 认知契约推演

### 11.1 场景及事实边界

Q1 公开任务涉及 CORE_SW_01、CORE_SW_02 在 Vlanif120 / VRID 6 的 VRRP 双主，最终归因范围限定 CORE_SW_01。C6-A 中三次 GDA 均形成双侧重复实 IP 影响 VRRP 的候选机制；Run 01 的独立报告为 PROVISIONAL。以下为**理想化接口演练，不是第四次真实实验，也不是已验证的厂商协议行为或根因答案**。示例中假设的统计、链路和后续判别材料必须在真实调查中核验，不能写入通用 Prompt、Skill 或 Host 决策路径。

### 11.2 GDA 初始工作台示意

```yaml
task:
  symptom: VRRP dual-master on Vlanif120 / VRID 6
  attribution_scope: [CORE_SW_01]
environment:
  summary: 两侧 VRRP 状态和接口配置已有捕获
  limitations: 实际通告可达性尚未核实
captures:
  - {ref: cap_01, device: CORE_SW_01, kind: VRRP state, seen: UNSEEN, visibility: FOLDED}
  - {ref: cap_02, device: CORE_SW_02, kind: VRRP state, seen: UNSEEN, visibility: FOLDED}
  - {ref: cap_03, device: CORE_SW_01, kind: interface config, seen: UNSEEN, visibility: FOLDED}
  - {ref: cap_04, device: CORE_SW_02, kind: interface config, seen: UNSEEN, visibility: FOLDED}
cognition: {hypotheses: [], reports: []}
affordance:
  complete_rca: {ready: false, reason: No applicable independent full-mechanism support}
```

工作台中的环境摘要具有 Scoping 来源，不能直接赋予其背后原文的引用权。结构投影须区分同组配置与已证实实际链路，不能因两台设备都存在 trunk 就声称直接互连或正常转发。

### 11.3 一条可能的执行轨迹

| 逻辑轮次 | 主体 | 自主意图 | Host 行为与可见反馈 |
|---|---|---|---|
| S | Scoping | 环境探索并交接 PARTIAL | 归档原文与结构；保存交接和限制 |
| G1 | GDA | look([cap_01..cap_04]) | 批量物化，实际交付 E01..E04；更新本角色 seen |
| G2 | GDA | 提出 H1 重复 IP 处理异常、H2 二层隔离 | 保存未评价 H1/H2，返回正式引用；不自动写支持边 |
| G3 | GDA | 委派区分 H1/H2 的通告可达性命题 | 绑定目标、可读范围及预算，签发 assignment |
| V1 | HVA | 自选归档与必要只读观测 | 独立交付、直接核定正常读操作；不继承 GDA Receipt |
| V2… | HVA | 分析必要前提、潜在反证、计数器语义或转发状态 | 保留新材料、按需提交 Claim/Relation |
| Vn | HVA | REPORT：证据支持到何处，尚缺什么 | 真实持久化并实际交付 GDA；不将判别任务完成当机制成立 |
| G4… | GDA | 消费报告，修订认识或继续调查 | 展示真实评价、理由、缺口和可用行动 |
| Final | GDA | complete / partial / abstention | 按实际认识与结案契约保存；停止原因单独记录 |

此轨迹不要求每次创建两个 H，不要求固定 CLI 或固定轮数。假设生成和委派间分轮仅为正式引用的数据依赖。

### 11.4 三种反馈分支

| 分支 | 需要的实际材料与报告 | 期望认知反应 | 结案边界 |
|---|---|---|---|
| A：完整支持 | HVA 有证据支持 H1 的完整机制，并处理重要反证，报告 FULL_MECHANISM / SUPPORTED | GDA 加强或细化解释，明确采用报告 | 还须满足归因、配置锚点、症状及所有 Gate 条件 |
| B：真实反证 | 有适用材料否定 H1 特定必要条件；对 H2 另行明确实际支持范围 | 修订、削弱或放弃 H1，转向有依据的调查 | H2 局部支持不等于完整 RCA |
| C：判别未决 | 例如假设获得零接收计数但不知计数点语义，不能区分二层丢弃与处理拒绝 | 继续有价值的调查或输出有界 partial | 不得为结案把配置前提提升为已证实机制 |

B 分支中，发现一条 Eth-Trunk DOWN 或 STP 阻塞仅是可能支持 H2 的材料；需要相关通告路径、其他路径和机制条件证据才可判断 H1 是否被反驳。重复 IP 与二层故障也可能同时存在。观察 CORE_SW_02 不代表可把故障归因给它。不得通过修改 REPORT 状态字符串而没有真正反证材料制造所谓反事实实验。

### 11.5 认识演化与折叠

```text
E03/E04 ── SUPPORTS（Agent 提交）──> C1：双侧配置实地址相同
E01/E02 ── SUPPORTS（Agent 提交）──> C2：双侧报告 Master
C1/C2  ── GROUNDS 或实际有据的方向性边 ──> H1/H2
HVA 新材料 ──> 有价值 Claim / Relation（可选增量提交）
HVA REPORT ──> GDA 认知反馈 ──> H 综合评价、修订或继续调查
```

图不因报告返回自动产生语义边。报告是协作记录，不新增 REPORT 图节点。原文折叠后，已合法提交的 C 和 R 保持；GDA 可引用仍合法的 E03 创建新认识，也可主动恢复核对具体内容。报告未决不自动变成 divergence；只有存在同一对象、范围及版本的可比较不同评价时才展示差异。

---

## 12. Architecture Invariants and Non-goals

### 12.1 不变量检查表

| ID | 不得破坏的条件 |
|---|---|
| I01 | 诊断只读；所有网络操作由可信 Case/assignment 授权和执行能力核定 |
| I02 | 模型输出、工具错误、未确认交付不得成为虚构的真实观察 |
| I03 | 三个知识空间各自权威、同一 H 状态；无第二套存储或双写 |
| I04 | Capture 定位 ≠ Evidence 引用；历史交付范围与当前适用性分别核验 |
| I05 | 折叠、截断与 SDK 视图不决定引用授权；不扩大部分交付范围 |
| I06 | 角色独立交付；共享 Claim、Topology、REPORT 不继承背后全部原文权限 |
| I07 | GDA 独占全局 H 综合评价；HVA 独立 REPORT 不能被 GDA 或 Host 伪造 |
| I08 | 接受 Goal 必须派发或明确 BLOCKED；正常合法调查无需两阶段读授权 |
| I09 | 独立完整机制 SUPPORTED 是每个所选完整 RCA 机制的必要条件，反证不可被静默绕过 |
| I10 | Host 只做确定性绑定、执行、反馈和准入；不补因果，不自动写语义边 |
| I11 | Workbench 为临时视图；语义稳定选材，可检索、可恢复、反馈可延续 |
| I12 | 机械失败与执行停滞、认识未决、诊断质量分离；资源上限与真实计量保留 |
| I13 | 不依赖实验答案、特定设备名或固定排障序列才能形成合法诊断 |
| I14 | 真实报告、事务、身份及适用性可审计；中断保留已合法提交认识，不伪造成功 |

### 12.2 明确非目标

本轮不引入 Judge / Critic、额外认知角色、Graph Context Manager、Workspace Manager、Conflict Manager、新权限状态机、第二套 ID 白名单、语义进展评分器、LangGraph、图数据库或新编排框架。不恢复 Assessment、Question 工单闭环、Finding、内部 Formal Checker 及探索性 Repair 生产路径。不设计未来修复授权、跨 Case 长期经验学习、多 Case 并行或全量设备数字孪生。

不建设强制竞争假设数量、强制 Claim 数量、固定验证序列、每个未知项必须关闭的门槛。不用更长 Prompt 或更高预算掩盖工具接口问题。Scoping 交接环境认识、未解问题、调查限制和合法材料引用。定向发现继续服从实际任务授权。

---

## 13. Acceptance Criteria：如何验证目标已正确实现

本章定义未来验收类别，不授权执行测试或实验，也不声称当前已经通过。具体测试文件、命令、参数与工作包由获授权的实施计划给出。

### 13.1 免费工程验收

使用现有生产 Host、Parser、Native Function Calling、MockTransport、SQLite、实际 SDK 请求构建与审计链；不能只测独立 helper 或伪造中间状态。

| 验收 ID | 场景 | 必须成立的结果 |
|---|---|---|
| T-A01 | 同一归档材料进入三个独立新 Case | 规范化首轮 Evidence/Topology 成员一致；相关材料不因 Case ID 挤出 |
| T-A02 | 已交付 217 字节原文后将其挤出摘要 | 材料定位及适用精确引用仍合法；Goal 能签发；无需重读才能过准入 |
| T-A03 | 目录、空 fact、部分窗口及他角 Receipt | 未交付事实、范围及他角引用拒绝，合法检索可用 |
| T-A04 | 角色交付、折叠、归档恢复、过期材料 | 历史覆盖与当前可见性准确；重读不消耗物理读，但真实字节计量正确；历史使用与当前证明区分 |
| T-A05 | SDK 请求失败、重试、持久化中断 | 无未确认的新交付资格、重复身份或伪造成功；已合法提交状态可恢复 |
| T-A06 | 创建无依据未评价 H，随后委派 | 正式身份返回、分轮依赖正确、accepted Goal 派发或 BLOCKED |
| T-A07 | HVA 正常授权直接读取及越权反例 | 合法只读直接执行；超 Case、超能力、超预算拒绝；不自动授予邻居 |
| T-A08 | 独立批次混合错误、依赖动作、纠偏 | 逐项或明确原子结果，无危险重排，无伪造反馈；纠偏不重置停滞 |
| T-A09 | HVA 完成但 UNDETERMINED；失败无 REPORT | 执行结果和认识评价分离；失败不得变成独立评价；GDA 收到具体原因 |
| T-A10 | 完整 RCA 正例与局部报告、旧版本、他角、后续反证等反例 | 只有实际满足独立报告与全部准入条件的完整 RCA 被接受 |
| T-A11 | 有用部分诊断、弃权、预算与接口终止 | 保存合法认识；不将停止原因与认识产物混淆；不虚构结果 |
| T-A12 | 资源预留、释放、角色租约、总预算 | 保留独立验证与收尾资源；无超额、无新认知锁、无虚假资源统计 |
| T-A13 | 工作台裁剪、历史交互窗口与真实 SDK 消息 | 不丢关键反馈和可恢复引用，不默认重复原文，无非法工具消息配对 |
| T-A14 | 只读、授权、数据库/导出/恢复回归 | 未授权写入不可达；有效旧安全断言与新版持久化一致 |

D1 稳定选材、D4 按用途正确接通、D2 固定输入及受控阶段入口是下一次付费对照的前置。该入口必须复用生产执行与持久化链；在 assignment 已真实写入且 HVA start/SDK/REPORT 尚未发生时可明确暂停并审计。历史档案重放须明确来源及实验性质，不冒充新采集。D3、D5、D6、D7 也应有独立回归，而非被上述前置掩盖。

### 13.2 认知与诊断验收（另行授权）

后续真实 Agent 验收默认 CTBench Q1；每个明确目标采用冻结配置独立运行三次，记录实际差异及失败原因。固定材料实验与默认全流程自主 Scoping 实验分开报告。不同反馈分支从可比较的 GDA 前反馈状态出发，使用真正有依据的支持、反证或未决报告，观察认识修订及后续决策，而非手工改枚举值。

完整 RCA 仍是最终研究目标；合格部分诊断是有价值的独立产物。不能把 partial 的字段完整率当作认知成功，也不能以本批次必须完整 RCA 倒逼 HVA 产出 SUPPORTED。区分材料本身不可获得、授权/工程断裂、模型认知不足和预算受限。是否扩大到其他协议、场景及模型由独立实验设计决定。

### 13.3 评价维度与口径

| 维度 | 指标示例 | 说明 |
|---|---|---|
| Execution Correctness | 合法意图首次执行率、机械纠偏请求占比、有效委派到真实 REPORT 的比例 | 按真实工具请求、执行与持久化事件核对；定义合法意图的判定口径 |
| Context Efficiency | 每轮输入 token、实际发送原文字节、重复字节、唯一覆盖、缓存命中率 | 保留实际 SDK 计量；比较角色和相同条件，不只统计最终 payload |
| Cognitive Effectiveness | 判别性调查价值、反证处理、反馈驱动修订、合理调查轮次占比 | 需要证据审阅或经验证的离线评估；Host 不充当在线语义 Judge |
| Diagnostic Quality | 根因正确性、配置级定位粒度、依据及未解条件、适当弃权 | 依据可靠 ground truth 或专家评估；不能将 Agent 自评当真值 |

不预设上下文缩减百分比、缓存命中目标或新预算配额。报告样本量、控制变量、完整计量口径及未验证项，不以测试数或减少代码行数证明认知有效性。

---

## 14. Migration Boundary：从目标架构到当前代码（不是实施计划）

下表是逻辑处置方向，不是逐文件删除授权。实际消费者、历史兼容和安全保护必须在专门审查中确认。

| 对象 | 目标方向 | 约束 |
|---|---|---|
| 三角色、E–C–H、REPORT、现有持久化及只读工具链 | RETAIN | 保护角色与安全不变量 |
| Receipt/Span/Delivery Ledger | RETAIN / 收敛 | 不增加第二套交付白名单 |
| ContextPack 直接作为 Agent 合同 | REPLACE | 作为 Workbench 实现原料可以保留必要能力 |
| Working Set | RETAIN / REFACTOR | 原文窗口与缓存；不负责授权 |
| Workbench | DEFINE | 临时逻辑接口，不新增权威持久化对象 |
| 资格、选材及物化 | REFACTOR | 统一基础语义，职责分离，修复 D1/D3/D4 |
| `verify_open` 中必填命令/原料剧本 | REPLACE | 命题与调查意图，Host 绑定授权 |
| 正常 HVA 两段式读授权 | REPLACE | 调用时核定；真实超范围请求仍受控 |
| 默认 GDA 首交接 Read Gate | REMOVE FROM DEFAULT | 是否删除实现或保留消融，需独立决策 |
| `conclude` / `abstain` 暴露的机械试卷 | REPLACE | 保留正式业务产物与独立 RCA Gate |
| 旧批次禁令、过时操作 Prompt | REPLACE | 尊重语义依赖，同步更新实际接口 |
| 即时 `query_topology` | RETAIN | 保留授权、结构来源及搜索边界；每次提供查询条件 |
| 旧 Need、Lead、PathGoal 管理及 ScopePrior | DELETE（P0-A） | 交接使用现有 ScopingResult；实际任务与范围继续由 Host 核定 |
| 新 Judge、Assessment、Question、Finding、内置证明链 | DO NOT INTRODUCE / 不恢复 | 不能换名字重新引入同职责机制 |

实施纪律延续 `AGENTS.md`：先审查真实消费者，再确认逐项 RETAIN / DELETE / REPLACE / COLLAPSE / EXTRACT / DEFER / INVESTIGATE；保护历史档案及工作区；不以适配层维持已被替换的错误生产路径；不为保存废弃测试而保留废弃机制。必要的旧档案读取与新版状态保护按既有约定执行，不在本次架构文件授权数据迁移。

---

## 15. Specification Suite：六份文档的权威边界

| 编号 | 文件名 | 唯一主要职责 |
|---|---|---|
| 00 | `Anthill_Agent_Harness_Architecture_Specification.md` | 本文：目标架构、角色权力、共享知识、系统不变量和验收原则 |
| 01 | `Anthill_Workbench_and_Context_Lifecycle_Specification.md` | 三角色知识视图、消息组织、上下文连续性、折叠/恢复及压缩策略 |
| 02 | `Anthill_Knowledge_Access_and_Reference_Semantics_Specification.md` | 引用身份、资格、对象适用性、实际 SDK 交付、Receipt/Span、恢复及跨角色消费 |
| 03 | `Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md` | 能力暴露、工具参数、返回语义、依赖、批次及纠偏 |
| 04 | `Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md` | Goal、assignment、范围、REPORT、认识反馈及资源租约 |
| 05 | `Anthill_Diagnostic_Response_and_Termination_Specification.md` | 完整/部分诊断、弃权、结案、执行停滞、停止及资源终止 |

本文先冻结共同架构语义；详细规格不得擅自修改这些不变量。具体概念由唯一所属规格定义，其他规格引用而非重新发明。01 和 02 共同约束模型知识交付；03 的工具语义必须符合两者；04 和 05 使用前述契约并维护独立评价与结案边界。

六份文档经用户确认后，再统一更新 `AGENTS.md` 的过时目标条款。当前 `AGENTS.md` 的工程纪律和未被明确修改的认识语义仍有效。**目标设计与现行生产契约发生冲突时，先报告、经授权迁移，不直接改变默认行为。**

### 15.1 尚待详细规格确定的事项（不是重新开放架构方向）

| 事项 | 冻结的边界 | 待决定的工程细节 |
|---|---|---|
| Evidence 身份 | 不可变来源及精确范围稳定，不因重读重复身份 | 复用现有 ID 的具体映射、短引用表示 |
| 原文实际交付 | 未确认请求不新增合法引用 | SDK 事务提交点、失败与重试恢复 |
| 多假设 REPORT | 分目标、版本、范围使用四值；唯一权威仍 REPORT | 单报告多条评价或同 Goal 多报告 |
| Hybrid 上下文 | 三类生命周期、有界、可恢复、原文默认不重复 | K、Token/bytes 预算、压缩/排序策略及 SDK 物理布局 |
| 资源保障 | Case 起始考虑独立验证及收尾；不扩大总预算 | 预留资源量、租约与释放策略 |
| Tool Contract | 自然意图、Host 机械绑定、数据依赖明确 | 具体工具名、参数、返回结构与批次原子性 |
| Read Gate 实现 | 退出默认目标架构，不放松 RCA Gate | 是否保留为授权消融变量或完整删除 |
| 执行终止 | 区分错误、停滞、预算与认识产物 | 具体阈值、终态编码及恢复规则 |

这些事项不应成为总纲定稿的阻碍，也不得被 Coding Agent 自由解释成新增架构组件的授权。

### 15.2 与既有规范的明确差异

| 既有条款（AGENTS.md） | 新目标架构 | 当前处理 |
|---|---|---|
| §3.1 委派调查服从精确选择器；§5.3 现行 Goal/assignment | 命题目标、初始相关对象与 Host 授权分离，HVA 有界自主选择命令 | 目标修订；未授权修改现行工具 |
| §3.2 / §5.5 默认首交接 Read Gate | 退出默认目标架构，改由资源保障及完整 RCA Gate 支撑协作 | 生产默认暂保持，迁移另行授权 |
| §5.4 `verify_open`、`conclude` / `abstain` 现行通路 | Agent 意图与内部记录分离；部分诊断一等产物 | 保留旧通路直到获授权替换，不撤销独立结案保护 |
| §6.2 合法交付引用不因裁剪失效 | 完全保留并明确两类引用及用途资格 | 修复实现与原规范的不一致 |
| §6.3 每轮重构及 Working Set | Hybrid、统一 Workbench；历史交付与当前可见性分离 | 目标接口变化，保留真实计量和审计 |

---

## 16. 后续推进顺序与本次交付边界

1. 用户审阅确认 00 号总纲，再撰写 01–05 号详细规格。
2. 六份规格共同确认后统一同步 AGENTS.md 的目标条款；不以文档更新冒充生产迁移。
3. 对照实际源码、Trace、SQLite、SDK 请求及真实消费者开展只读差距分析。
4. 根据差距分析制定明确范围、删除闭包、替代契约及验收要求的分阶段计划，由用户授权。
5. 工程实施、免费离线验证与针对性回归；固定输入和生产链路正确性先达标。
6. 单独确认真实 Agent 验收目标、模型、冻结配置、预算和停止条件；默认同一配置三次独立运行，逐次审计。未经授权不运行。

本文没有进行新的全仓源码审计，没有修改任何生产源码、运行时 Prompt、AGENTS.md、停止条件或预算，没有执行测试或付费模型实验。示例、Hybrid 性能、资源保障效果和认知行为都是待验收的目标，不是已实现事实。

**定稿核心：让 Agent 思考网络，让 Host 正确执行，让共享知识保留观察与认识，让正式结论受到真实、独立且适用的证据评价约束。**

---

## 附录 A. 设计依据与追溯

以下是本次会话中实际提供的材料及其使用范围。原始文件名的上传后缀 `(1)` / `(2)` / `(3)` 不属于仓库内规范名称。

| 材料 | 本文采用范围 |
|---|---|
| `AGENTS.md` | §1–6：长期角色、认识、授权、REPORT、上下文契约；§7–8：开发纪律及历史规格关系 |
| `archive_gda/Anthill_GDA_C6_A_Real_Agent_Stability_and_Engineering_Audit_Report.md` | §4–6：真实运行、D1–D7、计量及未完成固定输入验收 |
| `Anthill_Post_C6A_Harness_Cognition_and_Architecture_Discussion.md` | 初轮架构问题、已核实摩擦及讨论起点 |
| `Anthill_Post_C6A_Agent_Harness_and_Authority_Discussion.md` | 两个闭环、三种权力、命题授权、引用分离、独立性与 Read Gate 目标 |
| `Anthill_Post_C6A_Harness_Reform_Opinions.md` | Workbench、资格、资源保障、过程验收及后续分工的提案；不直接将所有建议视为已确认 |
| 本次会话后续 Q1 推演、Branch B、Hybrid Context Lifecycle 与定稿讨论 | 修正提案：资格/选材/物化分责、分轮绑定、可比较分歧、折叠后可新建引用、初始资源保障、产物与停止分离 |

既有认识图 v1.1 的相关规则通过本次提供的 `AGENTS.md` 对照；未重新读取独立的 v1.1 原文件，因此本文不声称逐条审查其所有内容。历史审计报告保留原状，不将理想推演写回实验证据。00 号总纲以本次确认的目标方向为准，剩余实现细节在后续规格中明确。
