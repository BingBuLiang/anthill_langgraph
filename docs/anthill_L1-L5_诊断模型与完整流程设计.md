# anthill：L1–L5 诊断模型与端到端流程设计

> **版本**：v1.0（理论与职责契约整理稿）  
> **主题**：Symptom-Driven, Evidence-Grounded, Repair-Oriented Root Cause Analysis  
> **适用范围**：从用户报告网络故障症状，到自主诊断、配置级因果定位与诊断决策；**不包含修复方案生成、修复准入和配置执行**。  
> **文档性质**：将已经讨论形成的目标设计整理成一份独立、可评审的系统说明。涉及的数据结构、接口和图关系，除非明确注明“现有实现”，均为**建议的目标契约**，不表示当前 anthill 代码已完整实现。

---

## 阅读导航

- [0. 执行摘要与整体闭环](#0-执行摘要我们究竟在设计什么)
- [1. 全局符号与时间约定](#1-全局符号对象与时间约定)
- [L1 · Task & Network Context](#l1--task--network-context-model)
- [L2 · Observation & Evidence](#l2--observation--evidence-model)
- [L3 · Atomic Claim & Verification](#l3--atomic-claim--verification-model)
- [L4 · Causal Explanation & Assessment](#l4--causal-explanation--hypothesis-assessment-model)
- [L5 · Diagnosis Decision](#l5--diagnosis-decision-model)
- [7. VRRP 案例贯穿五层](#7-端到端演练vrrp-dual-master-如何贯穿-l1l5)
- [8. 跨层接口与状态](#8-跨层契约每一轮到底交付什么)
- [9. 不变量与设计边界](#9-不变量设计边界与研究定位)
- [10. 总结](#10-结语完整闭环最终交付什么)

---

## 0. 执行摘要：我们究竟在设计什么？

### 0.1 研究目标与一句话方案

**要解决的问题**：用户通常只知道“网络出了什么异常”，不知道根因位于哪台设备、哪个协议阶段、哪一项配置，也不会声明希望诊断到什么粒度。传统的“LLM 读日志—猜测原因”容易停留在设备级或协议级，或者把一个看似异常的配置直接当作根因。另一方面，对所有潜在原因进行穷举式形式化验证又不现实，容易造成过度验证。

**一句话方案**：**anthill 以用户报告的故障症状为起点，由 General Diagnosis 主导动态范围探索与因果假设推理，由 Hypothesis Verification Subagent 组织必要的主动取证，由确定性 Runtime/Checker 对局部 Atomic Claim 提供受证据契约约束的真值判断，最后依据配置级因果定位是否充分决定继续、结案或弃权。**

默认内部目标是：

\[
\boxed{G_{\mathrm{RCA}}=\text{Evidence-Grounded Configuration-Level Causal Localization}}
\]

这意味着：

- **用户只需描述故障症状**。如果任务还附有设备排除、权限或输出格式，那些是附加约束，不是用户必须掌握的诊断知识。
- **系统默认追求配置级根因**。对配置故障，尽可能找到具体设备、配置对象、条目或缺失配置及其作用机制；对已确定的非配置故障，追求该类型下最具体的可信根因，**不能虚构配置错误**。
- **不要求完美证明、不要求全量验证**。局部网络事实由受支持的 Checker 确证；根因解释、竞争假设比较和下一步行动由 General Diagnosis 进行有依据的推理。
- **诊断完成不代表修复准入**。L5 交付可用于后续修复分析的诊断工件；修复方案、保护约束、What-if、审批与执行由后续修复体系负责。

### 0.2 L1–L5 的一句话概览

| 层次 | 首先回答的问题 | 一句话解决方案 | 核心输出 |
|---|---|---|---|
| **L1 · Task & Network Context** | 用户报告了什么症状？允许调查哪里？ | 解释任务约束，并按需发现局部拓扑、协议和依赖 | `TaskContract`、动态 `Scope`、网络上下文 |
| **L2 · Observation & Evidence** | 查询返回的内容究竟能说明什么？ | 将原始观测转换为带来源、版本、覆盖范围和有效性条件的可信引用 | `ObservationRecord`、`EvidenceRef/Span`、`ObservationContext` |
| **L3 · Claim Verification** | 哪些具体命题能可靠判真、判假或保持未知？ | 通过类型化 Predicate Registry 和确定性 Checker，按证据契约形成 Finding | `AtomicClaim`、`VerificationFinding`、`EvidenceNeed` |
| **L4 · Causal Explanation & Assessment** | 什么故障机制最能解释症状？缺口在哪里？ | 在 E–C–H 图上构建因果解释子图，比较候选根因，提出关键验证目标 | `Hypothesis`、`Explanation`、`Assessment`、`VerificationGoal` |
| **L5 · Diagnosis Decision** | 继续查、结案，还是在当前边界下弃权？ | 以配置级因果定位充分性和下一步调查价值决策 | `CONTINUE / CONCLUDE / ABSTAIN` |

### 0.3 整体工作流：五层并非一次性的线性流水线

```mermaid
flowchart TB
    U["用户报告故障症状 u"] --> L1["L1 · Task & Network Context\n任务约束、初始范围、局部网络上下文"]
    L1 --> L4["L4 · General Diagnosis\n提出候选假设与解释机制"]
    L4 --> VG["关键 Verification Goal\n或 Exploratory Goal"]
    VG --> VA["Hypothesis Verification Subagent\n分解命题、规划与主动取证"]
    VA --> L2["L2 · Observation & Evidence\n获取、解析、锚定与证据复用"]
    L2 --> L3["L3 · Verification Runtime\nRegistry + Checker + Finding"]
    L3 --> REP["Verification Report\n可信结论、缺口、阻塞、反证"]
    REP --> L4
    L4 --> L5["L5 · Diagnosis Decision"]
    L5 -->|"CONTINUE：扩大/缩小调查范围"| L1
    L5 -->|"CONTINUE：新验证或复查"| VG
    L5 -->|"CONCLUDE：提交结案提议"| H["Host · 审核、记录与结果投影"]
    L5 -->|"ABSTAIN：保留可信部分定位"| H
    H --> Z["诊断工件\n配置锚点、因果解释、证据、未决条件"]
    Z -. "供后续修复分析使用，另行准入" .-> R["Repair domain · 不属于 L1–L5"]
```

**读图方式**：L1–L5 是逻辑责任层，不是五个必须新增的 Agent，也不表示执行只能按照 L1→L2→L3→L4→L5 各运行一次。实际过程经常先由 L1 发现线索，L4 形成假设，再由 L2/L3 针对性取证；新的证据随时可能推动 L4 修订假设，或使 L1 扩大、缩小调查范围。

### 0.4 角色与权威边界

| 参与者 | 主要职责 | **不能越过的边界** |
|---|---|---|
| **General Diagnosis Agent** | 主导 RCA；提出、修订和比较 Hypothesis；构建 Causal Explanation；提出 Verification Goal；建议决策 | 不能伪造 Evidence/Finding，不能把推理关系冒充 Checker 已证明的因果关系 |
| **Scoping Agent / Scoping 能力** | 发现相关设备、接口、局部物理/逻辑拓扑及协议依赖；提供范围调整建议 | 不能自行扩大授权或把候选调查域当成已确定根因；是否独立成 Subagent 是工程选择 |
| **Hypothesis Verification Subagent** | 接收 Verification Goal；分解 Atomic Claim；规划和组织授权只读取证；根据反馈决定验证任务是否继续 | 不负责最终 RCA 结案；不能直接写入权威真值 |
| **Verification Runtime + Predicate Registry + Checker** | 协议无关地校验 Schema、解析证据需求、选择 Checker、执行局部确定性检查、生成可信 Finding | Runtime 不硬编码协议逻辑；Checker 不自行修改网络或绕过 Gateway 主动取证 |
| **Evidence Gateway / L2** | 执行授权只读查询，记录原始观测与可追溯的 Evidence 引用 | 查询成功不等于 Claim 已证实；部分回显不能无条件证明对象不存在 |
| **Host / Case Runtime** | 持有授权、预算和任务状态；调度 Agent；校验决策提议并提交权威状态；连接后续修复流程 | 不应仅凭字段引用校验就宣称已形式化证明根因 |

现有 `diagnosis.md` 对 General Diagnosis 已有相近约束：渐进定位、证据与原始回显区分、不可伪造配置锚点、保留反证及未决条件、Host 掌握权威决策；本文件是对这些原则进行系统建模，而不是声称当前 Prompt 已经拥有全部结构化输出接口。

---

## 1. 全局符号、对象与时间约定

在逐层介绍前，先统一符号，避免 `Question`、`Query`、`Claim`、`Config` 和 `Context` 互相混淆。

### 1.1 基础符号表

| 符号 | 名称 | 严格含义 |
|---|---|---|
| \(u\) | User Question / Incident Narrative | 用户提交的故障症状描述；可附示例、输出格式或限制；**不是已验证网络证据** |
| \(g\) | Incident Diagnosis Goal | 本次需要解释的故障症状及关联问题，不表示用户要求的定位粒度 |
| \(G_{\mathrm{RCA}}\) | Default RCA Objective | anthill 默认的配置级因果定位目标 |
| \(K_t\) | Task Contract at step \(t\) | 核心任务约束与当前调查范围共同形成的任务视图 |
| \(\rho_t\) | Investigation Scope | 当前设备、接口、协议、路径和配置对象的调查范围，可动态调整 |
| \(S\) | True Network State Space | 真实网络所有可能状态的集合 |
| \(s_\tau\in S\) | True Network State | 物理时间 \(\tau\) 的真实网络状态；Agent 不自动拥有其完整副本 |
| \(\widehat T_t\) | Partial Topology | 当前已发现的物理、逻辑和配置依赖拓扑视图 |
| \(M_t\) | Available Network Model | 当前协议知识、部分网络模型以及可用的确定性检查语义 |
| \(\widehat I_t\) | Available Intent Knowledge | 明确意图、推断意图和未知预期行为的任务相关信息 |
| \(\Phi_t\) | Relevant Fault Domains | 当前认为可能相关的协议、功能或故障域 |
| \(\mathcal C_t\) | Tool Capability Set | 系统注册的工具/读操作能力 |
| \(\mathcal Q_t\) | Admissible Query Set | 符合工具能力、授权与任务约束的当前候选只读查询 |
| \(q_i\) | Query | 一次具体的设备读操作，包含目标、操作、范围和参数 |
| \(o_i\) | Observation Record | 一次查询对应的原始回显、执行信息及其记录；查询失败也可形成记录 |
| \(\mathcal E_t\) | Applicable Evidence | 当前诊断目标下可供使用的 Evidence 引用集合，不等于全部历史原始数据 |
| \(e_j\) | Evidence / EvidenceSpan | 指向观测中相关内容的可信、受上下文约束的逻辑引用 |
| \(\kappa_j\) | Observation Context | Evidence 的来源、版本锚、覆盖和有效性元数据 |
| \(\mathcal P_t\) | Claim Set | 当前 Case 中声明的命题集合，包括可验证命题及高层推理命题 |
| \(p_i\) | Atomic Claim | 具有类型化谓词和明确判断语义的局部命题 |
| \(\mathcal H_t\subseteq\mathcal P_t\) | Hypothesis Set | General Diagnosis 提出的根因解释候选；Hypothesis 是高层 Claim 的一种 |
| \(h\) | Hypothesis | 一个候选故障机制，不因子 Claim 为 TRUE 而自动成为已证实根因 |
| \(\mathcal F_t\) | Applicable Findings | 当前适用 Evaluation Context 的 Verification Finding 集合 |
| \(f_i\) | Verification Finding | Checker 对特定 Claim 在特定条件下的判断及其依据 |
| \(\mathcal U_t\) | Unresolved Conditions | 当前仍未决定的事实、前提、语义或证据缺口 |
| \(\mathcal U_t^{critical}\) | Decision-Critical Unknowns | 一旦答案不同，就可能改变根因、定位范围或结案决策的未知条件 |
| \(B_t\) | Remaining Budget | 可用的工具调用、时间、模型资源等预算 |
| \(G_t^D\) | E–C–H Diagnostic Graph | Case 级证据—Finding—Claim—Hypothesis 逻辑投影视图 |
| \(D_t\) | Diagnosis State | 当前用于推理和决策的诊断状态视图 |
| \(\delta_t\) | Diagnosis Decision Proposal | General Diagnosis 提出的继续、结案或弃权的结构化决策 |

**时间约定**：\(t\) 表示诊断流程中的逻辑迭代序号；\(\tau\) 表示真实网络物理时间。一轮诊断可能消耗多个不同时间的查询，故 \(t\) 不能替代观测时间或网络状态版本。

**标识约定**：`claim_id` 是 Case 内稳定命题身份；`semantic_key` 用于可结构化命题的语义去重；`predicate_id` 是某次验证计划内别名；`obligation_id` 是验证任务节点；`finding_id` 是一次可信验证结果；`evidence_id` 指向受控 Evidence。上述身份**不可混用**。

### 1.2 全局诊断状态与更新

为了描述整个流程，可抽象定义：

\[
D_t=(\mathcal H_t,\mathcal P_t,\mathcal E_t,\mathcal F_t,
\mathcal U_t,G_t^D,\rho_t,B_t)
\]

这是一种**逻辑状态视图**，不是要求工程上维护一个囊括所有内容的巨型对象。各组成部分可以由 Case Runtime、Evidence Ledger、Reasoning State 和图投影分别维护。

一次新观测或验证结果将推动状态更新：

\[
D_{t+1}=\operatorname{Update}(D_t,\Delta \mathcal E,
\Delta \mathcal F,\Delta\mathcal H,\Delta\rho,\Delta B)
\]

需要注意：新增证据可能支持、削弱或推翻旧解释；证据过期也可能使一个旧 Finding 不再适用于当前决策。更新不是仅添加越来越多的“支持票数”。

---

# L1 · Task & Network Context Model

## 2. L1 总述：首先解决什么问题？

**问题**：用户只报告症状，系统如何知道要解释什么、允许访问哪里、从哪里开始调查，以及目前掌握哪些网络结构和协议知识？

**一句话方案**：**将故障叙述转化为受约束的诊断任务，再由 Scoping 通过按需只读观测构建可扩展的局部网络上下文，而不是提前假定完整拓扑或真实根因。**

L1 要解决的是**调查问题的定义和上下文建立**，不是提前完成 RCA。它既为 General Diagnosis 提供出发点，也为后续所有工具调用限定权限与资源边界。

## 2.1 为什么需要区分用户症状与系统目标？

举例，用户报告：

> `Core_SW_01` 与 `Core_SW_02` 的 `Vlanif120` 出现 VRRP Dual-Master。

这里直接提供的是**故障线索**。它不自动证明设备在当前时间确实都处于 Master，也没有告诉系统故障发生在哪里。

用户通常不会说“请定位到第 5 条 Route-map”或“请排查 VLAN Trunk 配置”。相反，anthill 自身承担这一职责：

\[
\boxed{g=\text{解释本次症状},\qquad
G_{\mathrm{RCA}}=\text{默认配置级因果定位}}
\]

这两者是不同概念：\(g\) 与具体 Case 相关，\(G_{\mathrm{RCA}}\) 是系统级能力目标。若故障已被充分确认是物理链路或硬件损坏，则转向该故障类型的具体根因定位，不能强行归因为配置。

## 2.2 Task Contract 的组成

将当前 Task Contract 表示为：

\[
\boxed{K_t=(K^{core},\rho_t)}
\]

其中：

\[
K^{core}=(g,\pi,\omega,\eta)
\]

| 符号 | 含义 | 说明 |
|---|---|---|
| \(g\) | 症状性诊断目标 | 需要解释哪个网络异常，可能包含多个症状 |
| \(\pi\) | Investigation Policy | 授权、设备排除、操作限制及系统安全约束 |
| \(\omega\) | Output Specification | 如果 Host 或任务指定对外答案格式，记录于此；不决定内部 RCA 粒度 |
| \(\eta\) | Reported Context & Assumptions | 用户给出的线索、设计前提及其可信来源，不自动成为 Verified Fact |
| \(\rho_t\) | Current Investigation Scope | 经 Scoping 调整后的设备、接口、协议及依赖调查范围 |

**为何区分核心契约与动态范围？** 初始线索可能只指向两台 Core Switch；后续发现 VLAN 的承载依赖位于另一台交换设备，\(\rho_t\) 应该允许扩大。而 `\pi` 中的设备访问限制不能被 Agent 因为“调查需要”而自行取消。

还需区分：

- `ExcludedFaultTarget`：禁止将某设备作为故障定位目标；
- `DeniedReadTarget`：禁止读取该设备；
- `DeniedOperation`：禁止某项工具能力。

例如 “Do not look for faults on Core_SW_02” **不应被机械地等同于禁止该设备上的一切只读查询**；应由任务解释与 Host 授权策略给出实际约束。语义不明确时采取保守执行策略。

## 2.3 从 Question 到初始调查范围：第一阶段的 Scoping

Scoping 首先提取**种子对象**，再调查其网络依赖：

1. **识别异常对象**：例如 `Core_SW_01`、`Core_SW_02`、`Vlanif120`、VRRP Dual-Master。
2. **建立初始故障域 \(\Phi_0\)**：VRRP、相关 VLAN/L2 转发、可能的端口/接口或控制报文通信问题。这些只是候选调查方向。
3. **发现局部拓扑 \(\widehat T_0\)**：物理链路、二层承载、协议邻接和配置引用，按需获取，不要求一次性扫描全网。
4. **形成首轮上下文与缺口**：记录目前哪些关系已观察、哪些只是推断、下一步需要了解什么。

将这项能力抽象为：

\[
\operatorname{Scope}(K_t,\widehat T_t,\mathcal E_t,\mathcal Q_t)
\rightarrow(\rho_{t+1},\widehat T_{t+1},\Phi_{t+1},N_{t+1})
\]

其中 \(N_{t+1}\) 表示新的上下文需求，**不必预先对应一个 Atomic Claim**。

### 局部拓扑不是单一的“设备连接表”

```mermaid
flowchart LR
    A["已知症状\nCore_SW_01 / Core_SW_02\nVlanif120 VRRP"] --> P["物理连接\n设备、端口、链路"]
    A --> L["逻辑与协议关系\nVLAN、VRRP、三层邻接"]
    A --> C["配置与行为依赖\nTrunk 承载、策略绑定、协议条件"]
    P --> T["部分拓扑视图 T_hat"]
    L --> T
    C --> T
    T --> S["动态调查范围 rho_t"]
```

物理连接存在不代表目标 VLAN 能正常传递报文；VRRP 实例位于两台设备上，也不自动证明它们处于相同的有效广播域。因此 Scoping 必须保留不同关系的语义与来源。

## 2.4 真实状态 \(s_\tau\)、观测与网络模型 \(M_t\)

真实网络状态 \(s_\tau\) 可以包含设备配置、协议状态、转发表、物理拓扑和流量。但即使 Agent 具有全网授权只读访问能力，也不意味着已经知道所有设备在同一时刻的状态：

\[
\text{Read Access}\not\Rightarrow\text{Complete, Synchronized Knowledge of }s_\tau
\]

建议采用：

\[
\boxed{M_t=(M^{protocol},\widehat M_t^{network},M_t^{checker})}
\]

- \(M^{protocol}\)：协议规则及一般网络知识，可辅助 LLM 提出解释；它不自动是当前设备事实。
- \(\widehat M_t^{network}\)：当前已观察/推断的局部拓扑、配置和依赖；必须标识事实与推断来源。
- \(M_t^{checker}\)：受支持的确定性网络语义检查能力，例如具体协议/策略模型或专业分析 Backend。

**所谓“配置语义”**，是指配置项在给定绑定、上下文、匹配顺序和输入条件下会产生怎样的网络行为。例如，看到 `route-map FROM-ISP deny 5` 并不能直接证明目标路由被拒绝；还需知道是否实际绑定、如何匹配、规则顺序和输入路由属性。

## 2.5 Query Set、网络权限与预算

定义系统已注册的工具能力为 \(\mathcal C_t\)，当前合法的只读查询为：

\[
\boxed{\mathcal Q_t=\{q\mid q\text{ 可由工具实现，并满足当前授权与任务约束}\}}
\]

一项具体查询可表示为：

\[
q=(\mathrm{target},\mathrm{operation},\mathrm{scope},\mathrm{params})
\]

anthill 的研究环境应**尽可能开放授权的只读查询**，以保留自主调查能力；但不得把“只读”理解为无条件调用任意命令。工具契约仍需限定目标、参数、影响、权限和结果语义。查询失败、权限不足或缺参都不能被包装成正常网络状态。

预算：

\[
\boxed{B_t=(b_t^{calls},b_t^{time},b_t^{tokens},\ldots)}
\]

预算不是 Scoping 的替代品。Scoping 回答“哪里值得查”；预算与后续行动选择回答“还能用多少资源、继续查是否有实质收益”。

## 2.6 网络意图 \(\widehat I_t\) 如何处理？

用户的故障叙述通常**不是完整的网络意图说明书**。建议将当前意图知识分为：

\[
\widehat I_t=(I^{explicit},I_t^{inferred},I_t^{unknown})
\]

- `Explicit`：已有可信设计约束，例如明确“不计划部署 NAT”；
- `Inferred`：从周边网络配置、设备角色和协议依赖推断的预期行为；
- `Unknown`：尚无法确定的意图条件。

“其他设备都采用相似配置”只能支持意图假设，不能自动成为正确意图的权威证据。判断某个配置**确实错误**，通常还需说明它违反了什么预期，以及它为什么会引起报告的症状。

## 2.7 L1 输入、输出与成功边界

| 项目 | 内容 |
|---|---|
| **输入** | 用户症状 \(u\)、Host 授权和工具能力、已有网络线索、既有 Evidence/拓扑视图 |
| **输出** | \(K_t\)、\(\rho_t\)、\(\widehat T_t\)、\(\Phi_t\)、\(M_t\) 的任务相关上下文、\(\widehat I_t\) 与探索需求 |
| **不负责** | 直接认定配置根因、给 Atomic Claim 签发 TRUE/FALSE、擅自突破权限 |
| **可以再次触发的情况** | 新 Evidence 揭示上游/下游依赖、当前故障域不足以解释症状、需要更精细的配置锚点 |

**L1 的完成标准**不是“找到根因”，而是**形成足够明确、受授权且可持续更新的调查起点**。

---

# L2 · Observation & Evidence Model

## 3. L2 总述：首先解决什么问题？

**问题**：工具返回一段 CLI、JSON 或设备状态后，哪些内容真的可用？能否证明目标状态不存在？能否和不同时间、不同设备的观测组合？

**一句话方案**：**将原始查询记录与可用于推理的 Evidence 分开，为 Evidence 绑定来源、版本、覆盖和有效性契约，使其只在适用范围内成为 L3 验证的可靠材料。**

L2 处理的是“**观察到了什么、这些观察能够在什么条件下被使用**”，而不是“某个配置是否构成根因”。

## 3.1 原始观测并不直接等于可信 Evidence

一次查询在时间 \(\tau_i\) 附近得到观测，可概念化为：

\[
o_i=\operatorname{Observe}(s_{\tau_i},q_i)
\]

这个公式仅表达观测与真实网络状态及查询有关，并不假定查询没有延迟、没有错误、结果必然完整或跨设备同步。

建议把过程拆为：

\[
\operatorname{Acquire}(q_i)\rightarrow o_i
\]

\[
\operatorname{InterpretObservation}(o_i,q_i,M_t)
\rightarrow(\mathcal E_i,\mathcal K_i,r_i)
\]

其中：

- \(o_i\)：包括原始内容、执行状态、采集时间的观测记录；
- \(\mathcal E_i\)：本次观测可以形成的零个或多个逻辑 Evidence 引用；
- \(\mathcal K_i\)：这些 Evidence 对应的上下文元数据；
- \(r_i\)：执行、解析和完整性诊断结果。

**执行失败也必须记录**，例如 `Syntax Error`、`Timeout`、`Permission Denied`。但这种记录只能说明“这次调查未获得预期结果”，不能直接充当“路由不存在”或“邻居 Down”的网络状态证据。

## 3.2 Observation 解释的四个关口

1. **Execution & Parsing Integrity**：确认工具是否成功、解析器是否正确、目标和参数是否匹配；错误回显不得冒充状态数据。
2. **Intent-Specific Completeness**：确认获取结果是否满足查询语义。分页截断可能使“未见目标路由”无法证明不存在，但其中明确出现的目标路由仍可能构成有效正向见证。
3. **Effective State Normalization**：对显式配置、真实运行值和可信默认值推导区分来源；默认值必须有设备版本、配置模式与模型前提，不得根据缺行直接编造默认状态。
4. **Contextual Anchoring**：将每条可复用的 Evidence 绑定到明确来源、资源范围、时间和版本条件；无锚定的文本不能作为通用事实传播。

**重要边界**：上述条件并非要求 Observation 必须“对所有 Claim 都完整”才能产生 Evidence。L2 判断 Evidence 是否可用，L3 才判断它是否足以裁决**具体** Claim。

## 3.3 四维 Observation Context \(\kappa\)

定义：

\[
\boxed{\kappa_j=(\mathrm{Provenance}_j,\mathrm{VersionAnchor}_j,
\mathrm{Coverage}_j,\mathrm{Validity}_j)}
\]

| 维度 | 至少应表达的内容 | 防止什么问题 |
|---|---|---|
| `Provenance` | 设备、工具操作、查询参数、发起者、源 Observation ID、解析器版本和 Lineage | 来源不明或重复计权 |
| `VersionAnchor` | 查询起止时间、相关配置版本、相关运行状态版本、资源范围 | 修复前后、状态变化前后混用 |
| `Coverage` | 精确作用域、观测语义、完整性、缺失/截断信息、负向判断条件 | 把“没查到”当作“不存在” |
| `Validity` | 当前 Evidence 对目标上下文是否仍适用，历史失效原因 | 使用过期事实推进当前诊断 |

### 版本不是全网同步 Snapshot

建议：

\[
\mathrm{VersionAnchor}_j=(\tau_j^{start},\tau_j^{end},
\nu_j^{cfg},\nu_j^{state},\sigma_j^{version})
\]

其中 \(\nu_j^{cfg}\) 和 \(\nu_j^{state}\) 是**在相应资源作用域内能够确认的版本**，可以为 `UNKNOWN`；\(\sigma_j^{version}\) 表示版本所指向的设备、协议对象或资源范围。

**同一 Epoch 标识不自动证明不同命令在完全相同的瞬间读到了相同状态；不同设备的 Epoch 也不一定能直接比较大小。** 对联合验证的多份 Evidence，需要独立检查时空兼容性。

### Coverage = Scope + Completeness + Semantics

一份查询可以覆盖 `CE / default VRF / IPv4 BGP Loc-RIB`，但因分页仅获得其中一部分。它仍然能为明确观察到的匹配路由提供正向依据，不能为未出现的其他前缀无条件提供否定依据。

因此：

\[
\operatorname{Valid}(e,\chi)\not\Rightarrow
\operatorname{Sufficient}(e,p,\chi)
\]

Evidence 有效，不等于对任意命题都充分；充分性取决于谓词、断言方向、Coverage 和目标上下文 \(\chi\)。

## 3.4 不完整观测如何支持局部事实？

| Evidence 情况 | 所问 Claim | 可得结论 |
|---|---|---|
| 路由表被截断，但明确发现目标前缀 | “在指定表中存在目标路由” | 具备正向见证，可得到 TRUE（若语义及版本有效） |
| 路由表被截断且未看到目标前缀 | “在指定表中存在目标路由” | UNKNOWN，不能据此得到 FALSE |
| 完整、语义可靠的精确前缀查询为空 | “在指定表中存在目标路由” | 可得到 FALSE，前提是负向覆盖契约满足 |
| 配置未显示某默认项 | “有效运行值为某默认值” | 必须有可信默认行为推导或有效状态观测，否则 UNKNOWN |

这条原则直接回应我们此前受控场景中的问题：**空 `{}` 或未匹配结果不能在缺少完整性保证时，被自动当成可信的路由缺失证据。**

## 3.5 一次原始回显，多个按需 EvidenceSpan

不应为了让每个 Claim 具有自己的 Evidence，而把一份 `show running-config` 复制成大量原始文本。建议物理存储与逻辑引用分离：

```mermaid
flowchart TB
    O["ObservationRecord O1\n完整原始回显：只持久化一份"]
    E1["EvidenceSpan E1\nVRRP 实例配置部分"]
    E2["EvidenceSpan E2\nVLAN/Trunk 配置部分"]
    F1["Finding F1\n验证 VRRP 属性"]
    F2["Finding F2\n验证 VLAN 属性"]
    O -->|"source / lineage"| E1
    O -->|"source / lineage"| E2
    E1 --> F1
    E2 --> F2
```

这里的 EvidenceSpan 是稳定的引用（例如配置 AST 节点、结构化字段选择器、可信文本范围及来源版本），不是另一份完整回显。

同一个 EvidenceSpan 可以服务多个 Finding；不同 EvidenceSpan 也可能源自同一个 Observation。E–C–H 必须保留 `Lineage`，否则只能识别同一 Evidence ID，无法识别来自同一原始配置或共享底层状态的重复信息。

**共享来源不等于两个 Claim 等价**，但它提示 General Diagnosis 不要把多个同源 Finding 当成独立交叉验证。

## 3.6 Evidence 的失效与复用

`EvidenceStatus` 可以继续采用 `VALID / INVALID`，不需要为了每种过期原因无限扩展枚举。但必须保留 `invalid_reason`、相关 Epoch 与适用上下文：

- 配置更新后，依赖旧配置版本的 Finding 可能不再支持**当前状态**；
- 运行状态变化时，不应粗暴使同一设备所有静态配置 Evidence 失效；
- 历史 Observation 和历史 Finding 不删除，它们仍可能用于解释故障发生时的状态；
- Evidence 不再适用 ≠ 相应 Hypothesis 已被反驳。

对于两份 Evidence 是否能够一起使用，定义：

\[
\operatorname{Compatible}(e_i,e_j,p,\chi)
\in\{\mathrm{YES},\mathrm{NO},\mathrm{UNKNOWN}\}
\]

`UNKNOWN` 是重要的合法结果：不知道两份观测是否同步，不意味着它们发生了逻辑冲突。

## 3.7 L2 输入、输出与边界

| 项目 | 内容 |
|---|---|
| **输入** | \(q_i\)、目标网络、Gateway 能力契约、解析/规范化模型、既有 Ledger |
| **输出** | \(o_i\)、\(\mathcal E_i\)、\(\kappa_i\)、查询/解析状态、Coverage 与 Lineage |
| **不负责** | 将某个 Atomic Claim 判 TRUE/FALSE；解释为什么该配置造成症状 |
| **异常反馈** | `ERROR / BLOCKED / UNSUPPORTED / INCOMPLETE / UNKNOWN` 等读取状态与具体原因；这些不是 Claim Truth |

**L2 的完成标准**是：相关网络观测有明确的可信使用边界，能被后续检查器正确复用，且不足、冲突和失效可被发现，而不是把所有数据都标为“已验证”。

---
# L3 · Atomic Claim & Verification Model

## 4. L3 总述：首先解决什么问题？

**问题**：General Diagnosis 能够提出很多合理的网络解释，但这些解释中的具体事实如何可靠地判定？面对不同时间、不同范围、甚至互相冲突的 Evidence，系统如何避免“看起来合理”被升级成 TRUE？

**一句话方案**：**将需要核实的具体事实表示为类型化 Atomic Claim，再通过契约驱动的 Predicate Registry 与确定性 Checker 对适用 Evidence 进行局部裁决，形成有来源、有版本、有边界的 Finding。**

L3 的作用是**局部事实确证**，不是完整的根因证明。它并不负责选择要诊断什么故障；这个目标由 L4 提出，Hypothesis Verification Subagent 将目标转成具体的验证工作。

## 4.1 为什么需要 Atomic Claim？

考虑一个候选解释：

> `CE` 的入方向 BGP 策略过滤了目标前缀，因此目的路由缺失。

如果直接让 LLM 判断这句话为 TRUE，就会把数种性质不同的问题混在一起：

- 该策略是否存在？
- 该策略是否绑定在正确 Peer 的入方向？
- 输入路由是否满足某条规则的匹配条件？
- 策略实际会执行 Permit 还是 Deny？
- 目标前缀是否出现在 CE 的指定 RIB？
- 这一策略行为能否解释用户报告的异常？

其中前几项可以在支持的模型下形成可检查命题，最后一项则是 General Diagnosis 的因果解释责任。

因此需要把“**可局部裁决的命题**”与“**高层根因解释**”分开。Atomic 并不意味着只需一份 Evidence 或一次简单比较；一个精确的 `POLICY_DENIES` 命题也可能依赖多条配置和复杂语义后端。

## 4.2 Atomic Claim 的规范化表达式

建议定义：

\[
\boxed{p=(\psi,x,a,\sigma,\epsilon)}
\]

| 符号 | 名称 | 含义 |
|---|---|---|
| \(p\) | Atomic Claim | Case 内具有稳定身份的具体断言 |
| \(\psi\) | Predicate | 通用逻辑操作或领域语义谓词 |
| \(x\) | Subject / ObjectRef | 被检查的网络对象及其必要身份字段 |
| \(a\) | Arguments | 属性、目标值、前缀、报文或路由输入等类型化参数 |
| \(\sigma\) | Scope | 设备、接口、VRF、地址族、表种类、方向等限定 |
| \(\epsilon\) | Assertion Polarity | 正向或否定断言，例如“路由存在”或“路由不存在” |

例如：

```yaml
claim_id: P1
predicate: EXISTS
subject:
  type: BGP_ROUTE
  device: CE
  vrf: default
  address_family: ipv4_unicast
  table: loc_rib
  prefix: 10.10.10.0/24
args: {}
scope:
  device: CE
  protocol: BGP
  vrf: default
polarity: NEGATIVE
```

这个命题表示：**CE 的指定 IPv4 BGP Loc-RIB 中不存在目标前缀。** 它与“CE FIB 不存在该前缀”“ISP 未向 CE 通告该前缀”是不同命题，不能只靠自然语言相似度去重。

### 命题身份与单次检查上下文分开

同一 Claim 可能在故障前、故障中、故障后反复检查，所以单次验证的时间/模型信息不应随意写进 Claim 的稳定身份。定义：

\[
\boxed{\chi=(\tau^{target},\nu^{target},\mu)}
\]

其中：

- \(\tau^{target}\)：目标时间点或时间窗口，例如“当前”或“故障发生时”；
- \(\nu^{target}\)：目标配置及状态版本约束；
- \(\mu\)：所使用的 Checker、模型和语义版本要求。

若命题本身明确包含“故障发生前”这一历史限定，该时间范围就是命题的实质语义，应参与规范化身份。对于一般当前状态命题，`claim_id` 稳定，而不同检查产生不同 `finding_id`。

其他标识严格分离：`predicate_id` 为计划内别名，`obligation_id` 是执行节点，`finding_id` 是一次结果，均不能冒充稳定 `claim_id`。特别需要注意：**现有部分旧版 Obligation 模型中的 `claim_id` 实际引用父 Hypothesis ID；目标设计应逐步澄清为 `hypothesis_id` 与 `target_claim_id`，而不能直接改变旧字段含义。**

## 4.3 Predicate Registry：不让 Runtime 硬编码协议逻辑

定义插件化注册体系：

\[
\boxed{\mathcal R_P=(\mathcal S_O,\mathcal S_P,\Gamma,\mathcal K_{chk})}
\]

| 组成 | 解决的问题 | 关键声明 |
|---|---|---|
| \(\mathcal S_O\)：Object Schema Catalog | “被检查的网络对象是什么？” | Identity Keys、属性、类型、值域、来源语义 |
| \(\mathcal S_P\)：Predicate Catalog | “这类命题是否合法？” | 支持的算子、参数类型、适用对象与断言语义 |
| \(\Gamma\)：Evidence Requirement Resolver | “要可靠判真/判假，需要哪些证据条件？” | 证据需求、替代来源、条件性和阶段性前提 |
| \(\mathcal K_{chk}\)：Checker Catalog | “由谁执行这个检查？” | Checker 身份、能力、支持范围、语义版本与 Backend |

### Object Schema：类型安全，但不只是数据字段字典

例如 `VRRP_INSTANCE` 可声明 `device / interface / vrid` 为身份字段，以及 `operational_state` 为枚举属性；`OSPF_NEIGHBOR` 和 `ISIS_NEIGHBOR` 自行声明它们的身份和状态值域。身份字段**不能统一强加**，因为一个邻居 IP 不一定足以在所有进程/VRF/接口中唯一标识对象。

如果 Agent 尚不知 VRID，它应使用 `ObjectSelector` 先发现实例，不能随意猜一个主键补齐 Schema。

### Core Operators 与 Domain Semantic Checkers

通用算子可先围绕 `EXISTS`、`EQUALS`、`IN_SET`、`RELATION_EXISTS`、`COMPARE` 等建立，而复杂语义通过 `NEXTHOP_RESOLVED`、`POLICY_DENIES`、`L2_REACHABLE`、`L3_REACHABLE` 等专用 Checker 扩展。

**新增协议尽量不修改 Runtime，不等于新增协议只需增加 Parser**。例如 IS-IS 邻居状态可以复用 `EQUALS`，但 IS-IS 路由传播或邻接机制需要额外对象语义及相应 Checker；复杂 EVPN RT 行为也一样。

**Gateway Capability Registry** 负责回答“有哪些读操作可用”，**Predicate Registry** 负责回答“哪些命题如何被检查”。两者通过证据需求契约连接，不能合成一个概念。

### 4.3.1 当前确定性谓词范围

| Predicate / ObjectType | 已接入的证据与支持范围 |
|---|---|
| `EXISTS / BGP_ROUTE` | Loc-RIB 已选路由。正向为精确见证，负向要求闭域覆盖 |
| `EQUALS / BGP_PEER`、`IN_SET / BGP_PEER` | 单 Peer 的运行态 `session_state`。共享取证和正反证明归并，集合参数按 FSM 值域去重排序 |
| `RELATION_EXISTS / BGP_PEER` | FRR bgpd IPv4 unicast 显式 route-map import/export 绑定。主对象是 peer，参数中是完整类型化 policy 端点，关系方向为 policy → peer |
| `POLICY_EVALUATES_TO / ROUTING_POLICY` | 已 Pin 的受支持模型中求值，依赖同源配置局部闭包 |
| `COMPARE / VRRP_INSTANCE` | 单实例运行态 `effective_priority` 与 0–255 整数常量比较。供给条件为可用的 FRR vrrpd 观测 |
| `SET_CONTAINS` | 当前缺少可用于 Trunk Allowed VLAN 裁决的正式集合生产与覆盖契约 |

`RELATION_EXISTS` 的精确授权目标同时包含两端共享的设备、VRF、AFI/SAFI 和
peer、stage、policy_name。Checker 从证据记录重建同一条配置关系，Finding 引用原始
`EXPLICIT_CONFIG` 证据。缺少绑定见证时保留 UNKNOWN。绑定与策略动作可以作为独立
Claim 求值。实际目标依赖绑定确认时，后继责任可用 `requires_true`，并复用同一次配置读取。

每个注册组合声明所需证据模型、Checker 模型和读取操作。Planner 通过实际注册、安装
及授权投影所支持范围。各单记录证明共享 Applicability、联合兼容性、Grounding 和极性
处理。配置语义档仍由策略 Checker 的独立证明契约核验。跨对象优先级比较和集合缺失证明
依赖后续的联合适用性及覆盖数据。

## 4.4 Evidence Requirement Contract：检查条件，不是全量验证清单

定义：

\[
\boxed{\Gamma(p,\chi,\mathcal E)
\rightarrow\operatorname{EvidenceRequirementPlan}}
\]

它声明**如果决定验证 \(p\)，什么条件能够支持 TRUE，什么条件能够支持 FALSE，以及当前还缺什么**。它绝不负责决定该 Claim 是否值得验证，也不强迫 Agent 把所有列出的 Need 都补齐。

建议将需求区分为：

- `MANDATORY`：特定检查不可缺少的身份、模型或语义前提；
- `ALTERNATIVE`：不同查询方案可以满足同一种验证需要；
- `CONDITIONAL`：特定证明方向或进一步分析才需要的资料；
- `UNRESOLVED_BINDING`：必须先读取某些前置上下文，才知道后续应该查询哪个对象。

例如 `EXISTS(BGP_ROUTE)` 的证明方式并不对称：

| 需要得到的判断 | 足以形成依据的条件示例 |
|---|---|
| TRUE | 在适用范围内发现一条明确匹配的有效路由记录 |
| FALSE | 对指定目标集合具有可信负向覆盖、查询语义可靠且确认不存在 |
| UNKNOWN | 未发现匹配对象但查询不完整，或者必要版本/对象语义无法确定 |

策略检查的需求还可能是**分阶段的**：先发现 Peer 与 Policy Binding，再解析实际绑定的 Route-map 及引用对象，最后获得输入路由属性。第一次调用不能要求预先知道所有对象。

如果已有证据足以支持某个证明方向，应该及时出 Finding；不能因为另一种方向的所有材料还没齐，就阻止检查。这是防止 Over-Verification 的核心设计之一。

## 4.5 Verifier 如何处理多 Evidence：选择、检查与四值聚合

### 第一步：选择适用 Evidence

\[
\mathcal E^*=\operatorname{SelectApplicable}(p,\chi,\mathcal E_t)
\]

选择必须考虑：

1. 目标对象与参数身份是否匹配；
2. Evidence 的观测语义与 Claim 的谓词是否一致；
3. Coverage 是否足以支持**所需判断方向**；
4. 目标时间、配置和运行状态版本是否适用；
5. 多份 Evidence 是否能够被联合解释。

候选集合先按对象与必要依赖限定。相关性回答是否值得考虑，适用性回答能否在
当前上下文使用，支持描述所提供的依据，充分性由具体 Checker 对所选集合判定。
候选记录可能因条件不符被排除，也可能参与证明或成为合法但未选的替代依据。
逐证据原因由执行相应检查的可信组件记录，供 Finding 和下游反馈使用。

**不能一律要求 Evidence 覆盖整个 Claim 作用域**：存在性命题有单个见证即可为 TRUE；全称命题若只观察一部分，通常不能据此证明全体成立；但观察到一个有效反例可以证明它不成立。

**不能简单采取“最新 Epoch 优先”**：故障发生时的历史状态可能正是 RCA 所需；不同 Epoch 不能无条件合并；同名 Epoch 也不自动保证跨查询同步。

### 第二步：由 Checker 产生可信正反依据

定义：

\[
\operatorname{Pos}(p,\mathcal E^*,\chi)\in\{0,1\},\qquad
\operatorname{Neg}(p,\mathcal E^*,\chi)\in\{0,1\}
\]

令 $\operatorname{Proves}^{\pm}_{\mu}(S,p,\chi)$ 表示集合 $S$ 满足 Checker 的
对应方向充分条件。$\operatorname{Pos}$ 与 $\operatorname{Neg}$ 分别表示存在
这样的适用子集。单条见证可构成某些证明，策略求值则要求同一配置观测中的完整
序列和引用闭包。证明方向属于所选集合，每条依赖可以只支撑一个前提。

这里 1 表示存在满足对应证明契约的**可信依据**，不是 LLM 给出的概率分数。先在兼容的目标上下文中计算依据，再进行四值聚合：

| Pos | Neg | `Truth` | 含义 |
|---|---|---|---|
| 1 | 0 | `TRUE` | 基础谓词得到可信正向支持 |
| 0 | 1 | `FALSE` | 基础谓词得到可信反向支持 |
| 0 | 0 | `UNKNOWN` | 证据、覆盖、模型或版本不足 |
| 1 | 1 | `INCONSISTENT` | **同一适用上下文**存在不可消解的正反依据 |

这里 `INCONSISTENT` **不是**“只要两个回显文字相反就代表震荡”。先排除不同时间、不同属性（例如 admin-state 与 oper-state）、不同对象、缓存失效或模型语义不兼容。若版本兼容性本身未知，可以返回 UNKNOWN，并提出复查需求。

等值谓词按取值是否等于期望值划分证明方向。两个不同取值若都不等于期望值，
只提供反向证明。相反方向的充分证明若无法建立共同上下文，保持未决。网络
约束由对应命题单独表述，因此两台设备各自的状态事实可以都得到 TRUE。

### 第三步：区别基础谓词与完整断言真值

如果 \(p\) 断言“目标路由**不存在**”，则 \(\epsilon=\mathrm{NEGATIVE}\)。若基础 `EXISTS` 得到 FALSE，则完整 Atomic Claim 得到 TRUE：

\[
\operatorname{Truth}_{assertion}(p)=
\begin{cases}
\operatorname{Truth}_{predicate}(p),&\epsilon=\mathrm{POSITIVE},\\
\operatorname{Negate}(\operatorname{Truth}_{predicate}(p)),&\epsilon=\mathrm{NEGATIVE}.
\end{cases}
\]

其中 `Negate(TRUE)=FALSE`、`Negate(FALSE)=TRUE`、`Negate(UNKNOWN)=UNKNOWN`、`Negate(INCONSISTENT)=INCONSISTENT`。**把“基础谓词为 FALSE”误读成“否定式 Claim 被反驳”是严重错误。**

### 第四步：生成 Finding

\[
\boxed{f=\operatorname{Verify}(p,\mathcal E_t,\chi,M_t)}
\]

每份 Finding 应能够追踪：`claim_id`、`predicate_truth`、`assertion_truth`、检查器/模型版本、目标时间与版本、正反依据引用、使用的 Evidence、排除的关键 Evidence、缺失事实与 UNKNOWN 原因。

证据原因、方向证明引用和可追溯的策略动作属于内容寻址的裁决内容。取证失败
可追加诊断注解。当前视图和 Goal 复用使用已提交 Finding，并复核 Claim、执行
版本、评估上下文、语义档及相关候选证据。历史记录继续保留原始裁决。

**Finding 只承诺在其适用模型、Scope、时间和证据条件下的局部判定**，不是对整个真实网络的无条件 soundness 保证，更不是对根因因果关系的形式化证明。

## 4.6 Runtime Pipeline：协议无关的固定控制流程

```mermaid
flowchart TD
    P["Atomic Claim p + EvaluationContext chi"] --> V["1. Validate\n类型、身份、Scope、极性"]
    V --> R["2. Resolve\nRegistry 中的 Checker 与能力"]
    R --> G["3. Requirements\n正反证明条件、阶段依赖"]
    G --> E["4. Evidence Preparation\n相关性、Coverage、Epoch、Lineage"]
    E --> C["5. Checker Evaluation\n返回正反依据、缺口与边界"]
    C --> F["6. Finding Finalization\nTruth、依据、版本、审计"]
    C -. "发现新的 EvidenceNeed" .-> N["Verifier Subagent\n评估是否继续取证"]
    N -. "获得新观测" .-> E
```

需要区分：

- **无效 Schema**（例如 `BGP_ROUTE.vlan_id` 不存在）首先是 `ValidationError`，应该反馈修订命题；
- **合法 Claim 但证据不足** 是带 `reason` 的 `UNKNOWN`；
- **工具不可用或 Checker 后端报错** 应保留执行错误，不得冒充网络命题为 FALSE；
- **Obligation 已 DISCHARGED** 仅表示检查工作完成，不能推出对应 Claim 为 TRUE；
- **Subagent 可以因足够、阻塞、预算或决定性反证而提前结束当前 Verification Task**，无需清空整个 Obligation Graph。

Registry 插件需要声明所支持的语义范围和版本；Checker 不自行通过设备网关获取新的实况数据。它可以使用受控的模型分析 Backend，但新的网络观测应通过 Subagent 与 Gateway 取得。

### 4.6.1 验证责任与重规划

Host 为每条已准入 Claim 建立按 Case、Goal、委派和规范 Claim 标识的
`VerificationObligation`。同一委派中的 Readmission、语义档 Pinning 和证据变更
沿用原义务身份。计划可以追加责任，已准入的 DECISIVE 角色及执行依赖受 Host
保护。计划重复提案按规范 Claim 合并。报告中的状态转换记录执行依据，FindingStore
仍保存真值与证明。

正常完成要求当前适用且已提交的 TRUE 或 FALSE Finding。可推进的未决责任保持
OPEN，开始检查或授权读取时进入 RUNNING，当前无可行路径时以结构化原因进入
BLOCKED。当前依据失效后记录 INVALIDATED，合法重新准入沿用原责任。前置责任获得
当前 TRUE 时可以激活显式后继，FALSE 仍可完成前置责任本身。后继只能引用同一委派
内此前 Host 已签发的责任。依赖证据、E-C-H 支持关系和跨责任执行条件各自沿用其契约。

Requirement Resolver 根据可信材料计算 CONDITIONAL 的 TRUE、FALSE 或 UNKNOWN。
策略需求在完整同源序列清单中发现 prefix-list 引用后激活相应闭包义务。一次获准
配置读取可以供应全部相关材料。证明替代组表达同一方向内的 OR，取证候选表达执行
替代，OPTIONAL 缺口保留诊断用途。最终证明充分性由 Checker 和 Runtime 核验。

Planner 使用实际注册的对象、谓词、Checker、读取能力、授权范围及 Profile 范围形成
提案，并消费 Host 的未决原因、预算及义务状态。只有 Host 可以授权执行和确认完成。
报告和 SQLite Trace 保存义务投影及审计依据。可信范围修订撤销旧委派，后续在新范围
重新签发责任。WAIVED 保留给具有明确批准依据的策略。进程级继续执行仍依赖后续的
恢复协议，当前可以恢复已提交的审计记录。

## 4.7 L3 输入、输出与成功边界

| 项目 | 内容 |
|---|---|
| **输入** | Verification Goal 派生的 Atomic Claim \(p\)、Evaluation Context \(\chi\)、现有 Evidence、Registry 与语义模型 |
| **输出** | 可信 `VerificationFinding`、未满足的 `EvidenceNeed`、覆盖/模型缺口、结构化执行状态 |
| **不负责** | 选择整体根因、解释症状因果、决定整个 Case 是否结案 |
| **核心成功标准** | 不越过支持范围就不输出确定性 TRUE/FALSE；能够精确解释 UNKNOWN/INCONSISTENT 的依据与边界 |

---

# L4 · Causal Explanation & Hypothesis Assessment Model

## 5. L4 总述：首先解决什么问题？

**问题**：已验证事实并不会自动告诉系统“为什么发生故障”。当多个假设都与症状相容时，如何比较因果解释、识别最重要的缺口、决定下一次验证什么，并避免过度验证？

**一句话方案**：**由 General Diagnosis 在 E–C–H 图上构建具有证据来源和因果前提的解释子图，比较候选机制的解释力，选择真正可能改变 RCA 决策的 Verification Goal，得到新事实后动态修订。**

L4 是整个 RCA 的主要智能推理层。它不只是给假设贴 `SUPPORTED` 标签，更要解释**配置/状态/路径如何作用于协议行为，并最终产生症状**。

## 5.1 从症状到候选根因：Hypothesis 是什么？

一个 Hypothesis \(h\) 是对本次症状的一种候选根因解释。例如：

- H1：VLAN 120 在某条必要二层路径上没有被正确承载，因此相关 VRRP 通告不能正常传递；
- H2：VRRP 实例的某些关键参数不符合预期，导致双方无法按同一虚拟路由器协调；
- H3：其他控制报文通信条件导致双方持续未能感知对端。

**这些都是可推敲的假设，不是用户 Question 自带的事实。** 不同假设可以同时部分成立；对于复杂网络故障，也可能需要不止一个根因解释全部症状。

Hypothesis 应至少说明：它解释哪些症状、主张什么因果机制、依赖哪些可检查前提、有哪些支持与反证、目前最重要的未知是什么。

## 5.2 Causal Explanation 是 E–C–H 上的结构化子图

定义：

\[
\boxed{\xi_t(h,g)=\operatorname{ExplanationView}(G_t^D,h,g)=(V_\xi,R_\xi,A_\xi)}
\]

其中 \(V_\xi\subseteq V_t^D\)、\(R_\xi\subseteq R_t^D\)，\(A_\xi\) 是相关解释前提与上下文注释：

- \(V_\xi\)：被引用的 Symptom、Mechanism、Configuration 等 Claim，以及必要的 Finding/Evidence；
- \(R_\xi\)：这些节点之间的推理、支持与因果关系记录；
- \(A_\xi\)：解释成立所依赖的模型、网络意图、版本和其他前提。

**它是一张带注释的逻辑子图视图，不是新建第四张独立的因果图，也不一定是一条线性路径。**

### 为什么单条“配置 → 协议 → 症状”链还不够？

一条机制可能需要多个前提共同成立，例如：

- P1：某 Trunk 未允许 VLAN 120；
- P2：该 Trunk 是目标 VRRP 实例之间的必要通信路径；
- P3：在相关条件下，VRRP 通告因此无法正常传递；
- S1：双方被观测到持续 Dual-Master。

在这组假想命题中，P1 不能单独证明 P3；还需要 P2 以及相关协议条件。

```mermaid
flowchart TD
    P1["P1 · Trunk 缺少 VLAN 120"] --> J["机制前提：P1 AND P2\n均需要有依据"]
    P2["P2 · 该路径对 VRRP 通信是必要的"] --> J
    J --> P3["P3 · 控制报文传递可能受阻"]
    P3 --> P4["P4 · 角色协调失败"]
    P4 --> S["S · Dual-Master 症状"]
    H["H · VLAN 承载异常导致双主"] -. "General Diagnosis 的解释" .-> J
```

图中的 AND 表示**当前候选机制要求共同满足的前提集合**，不是已被系统证实的形式化蕴含。实际存储可在 E–C–H 关系记录中附带共同前提引用及关系语义；无需额外维护独立因果数据库。

## 5.3 事实、Finding、因果边：谁有权声明什么？

```mermaid
flowchart LR
    H["Hypothesis H1"] -->|"REQUIRES / AGENT_ASSERTED"| P["Atomic Claim P1"]
    P -->|"EVALUATED_BY / RUNTIME"| F["Finding F1"]
    F -->|"GROUNDED_IN / RUNTIME"| E["Evidence E1"]
    P -. "SUPPORTS / AGENT_INFERRED" .-> H
```

- `EVALUATED_BY`：Atomic Claim 由哪次 Finding 裁决，权威来源为 Runtime；
- `GROUNDED_IN`：Finding 依据哪些 Evidence，权威来源为 Runtime；
- `REQUIRES`：解释依赖哪个前提，须区分 `AGENT_ASSERTED`、`SCHEMA_DEFINED`、`CHECKER_VALIDATED` 等来源；
- `SUPPORTS / WEAKENS`：某个 Claim 如何影响根因判断，由 General Diagnosis 解释；
- `ALTERNATIVE_TO`：两个候选需要比较，**不自动意味着逻辑互斥**；
- `REVISED_FROM / SUPERSEDES`：新解释如何修订旧解释，历史不能被覆盖。

**即使两个端点 Claim 都已由 Checker 判 TRUE，也不能自动认为它们之间的 `CAUSES` 关系已被证明。** 因果边需要记录 `authority`、`basis_refs`、`assumptions`、`unresolved_conditions`、`counterevidence_refs`，以便 Agent 明确知道自己的解释在哪些地方仍是条件性推理。

### 多故障与因果关系组合

需要区分：

1. **竞争原因**：H1 或 H2 都可能单独解释症状；
2. **联合原因**：H1 与 H2 是同一机制的共同必要条件；
3. **多独立故障**：H1 解释症状 g1，H2 解释症状 g2。

不能因为两个 Hypothesis 都连接同一个 Symptom，就推断它们必须同时为真。E–C–H 关系应显式标注 `ALTERNATIVE / JOINT / INDEPENDENT` 等组合语义或相应关系前提。

## 5.4 八个解释力维度：不依赖机械加权评分

定义：

\[
\boxed{A_t(h,g)=(C_g,M_c,E_g,X,D,U,A,L)}
\]

| 维度 | 名称 | General Diagnosis 要回答什么 |
|---|---|---|
| \(C_g\) | Symptom Coverage | 能解释哪些经报告或验证的症状？重要症状是否遗漏？ |
| \(M_c\) | Mechanism Coherence | 配置/路径/协议到症状的因果机制是否连贯？ |
| \(E_g\) | Evidence Grounding | 关键节点与因果前提有多少适用 Finding？是否只是同源重复？ |
| \(X\) | Contradiction | 是否存在足以推翻核心必要前提或机制的可信反证？ |
| \(D\) | Discriminative Power | 相比其他候选，是否能解释它们无法解释的关键观测？ |
| \(U\) | Critical Uncertainty | 哪些未知条件会改变根因选择或结案？ |
| \(A\) | Assumption Burden | 依赖哪些重要且未经验证的前提？ |
| \(L\) | Localization Specificity | 当前可信定位达到故障域、设备、配置对象还是配置条目？ |

这些是**相互关联但不可简单相加的判断维度**。特别是：不能让 10 条一般性支持证据抵消一条已可靠否定必要前提的反证；也不能仅因为解释定位更具体就偏好它。

建议分四步比较：

1. **Validity & Contradiction**：先处理适用性及决定性反证；
2. **Explanatory Adequacy**：检查能否覆盖症状、是否存在合理机制及关键依据；
3. **Comparative Preference**：比较重要候选的证据、前提和定位粒度；
4. **Decision-Critical Uncertainty**：判断是否还需要验证、验证什么。

可以将解释评估视图归纳为：

| `explanation_status` | 含义 | 常见行动 |
|---|---|---|
| `ADEQUATE` | 当前解释已达到相应任务目标的因果与证据要求 | 进入 L5 检查结案 |
| `INCOMPLETE` | 解释可能合理，但关键环节尚缺证据 | 选择有价值的验证或保留不确定性 |
| `INSUFFICIENT` | 即使已有前提成立，当前机制仍不足以解释目标症状 | 修订假设或调整故障域 |
| `CONTRADICTED` | 具体机制存在决定性反证 | 撤回/修订受影响的解释 |

这是**L4 解释能力维度**，不是 L3 的 `Truth`，也不是现有 `VerificationReport.overall_status`。`INCOMPLETE` 不等于 FALSE，`INSUFFICIENT` 不必然等于已被确定性反驳。

## 5.5 Verification Goal：由 General Diagnosis 指定“为什么查”

General Diagnosis 不应该事无巨细地生成底层 `PROPERTY_EQUALS`。它应指定本次最关键的诊断问题：

\[
\boxed{v_t=(z_t,\mathcal H_v,\mathcal U_v,\rho_v,\Delta_v)}
\]

| 符号 | 含义 |
|---|---|
| \(v_t\) | 当前 Verification Goal |
| \(z_t\) | 希望回答的诊断问题，不是底层命令 |
| \(\mathcal H_v\) | 这个问题涉及哪些竞争解释 |
| \(\mathcal U_v\) | 要减少的关键未知条件 |
| \(\rho_v\) | 授权内允许调查的目标范围 |
| \(\Delta_v\) | 不同可能结果将如何影响 RCA 判断 |

例如 VRRP 双主时的 Goal：

> “判断两个目标实例能否通过预期的二层路径正常交换 VRRP 控制报文，以区分 VLAN 承载异常与实例参数不匹配这两种解释。”

随后 Hypothesis Verification Subagent 才决定需要哪些 Atomic Claims、有哪些已有 Evidence 可以复用、必须调用什么只读工具，以及什么时候结束当前验证任务。

好的 Goal 主要来自：

- 不同 Hypothesis 对同一网络行为的相反预测；
- 已建立的因果解释中**最影响当前根因选择**的未验证环节；
- 新观察揭示的、尚未纳入 Scope 的实际依赖；
- 重要反证、证据冲突或关键缺失状态。

“寻找第一个未受支持的环节”是很有用的启发式，但**不是固定的检查顺序**。如果后一个环节易于验证且足以直接排除某个机制，可以优先检查它。

## 5.6 Hypothesis Verification Subagent 如何组织验证？

分工保持清晰：

```mermaid
sequenceDiagram
    participant GD as General Diagnosis
    participant VS as Hypothesis Verification Subagent
    participant PR as Predicate Registry / Runtime
    participant EG as L2 Gateway & Evidence
    GD->>VS: Verification Goal（关键诊断问题）
    VS->>PR: 候选 Atomic Claims + Evaluation Context
    PR-->>VS: Schema / EvidenceNeed / 可用 Checker
    VS->>EG: 按价值与预算选择授权只读查询
    EG-->>VS: Observation + EvidenceRefs + Coverage
    VS->>PR: 重新提交 Claim + 适用 Evidence
    PR-->>VS: Finding（T/F/U/I）与剩余缺口
    VS-->>GD: Verification Report：Finding、反证、阻塞、未知
    GD->>GD: 更新解释子图与根因比较
```

注：如果已有 Evidence 足以验证 Claim，可以**跳过新的网络查询**；如果发生 UNKNOWN，Subagent 不必机械补齐所有 Need，而应评估继续的收益、权限与预算。

## 5.7 何时调整假设、调查范围或验证方法？

这里至少要分三类 Pivot：

| Pivot | 触发 | 结果 |
|---|---|---|
| **Hypothesis Pivot** | 核心前提被反驳；机制解释力不足；新解释更合理 | 修订、降级、撤回或新增 Hypothesis |
| **Scope Pivot** | 新证据揭示上/下游依赖；当前范围不足以解释症状；可以缩小到具体配置 | 在授权内扩大或缩小 \(\rho_t\) |
| **Verification Pivot** | 工具不可用、证据覆盖不足、Semantic Checker 不支持 | 更换观测路径、请求其他资料或反馈 UNKNOWN |

两条规则应当成为不变量：

\[
\text{Verification Blocked}\not\Rightarrow\text{Hypothesis Refuted}
\]

\[
\text{Evidence for Configuration Anomaly}\not\Rightarrow
\text{Proof of Root Cause}
\]

范围调整的目的是消除关键诊断不确定性，不是为了替现有假设无限搜集支持材料。

## 5.8 E–C–H 与现有另外两张 Graph：职责并不冲突

| 图 | 逻辑节点 | 管什么 | 不管什么 |
|---|---|---|---|
| \(G_t^O\)：**Obligation Graph** | 验证义务及依赖 | 一次 Verification Task 的工作顺序、阻塞、完成状态 | 根因可信程度 |
| \(G_t^R\)：**Reasoning Trace Graph** | 推理事件和执行轨迹关联 | Agent 什么时候做了什么、如何修订、调用了什么 | 不能仅凭事件连接证明事实或因果 |
| \(G_t^D\)：**E–C–H Graph** | Evidence、Finding、Claim（Hypothesis 是特殊 Claim） | Case 级事实依据、解释关系、竞争假设与未决条件 | 不替代前两个图的执行 DAG 或事件日志 |

\[
\boxed{G_t^D=(V_t^E\cup V_t^F\cup V_t^P,R_t^D),\quad
\mathcal H_t\subseteq V_t^P}
\]

**E–C–H 是从权威 Evidence、Finding 和 Claim 状态形成的逻辑投影，不是第三套独立维护的真值数据库**。Causal Explanation 是该图的任务相关子图，二者都应保留权威来源与版本引用。

## 5.9 L4 输入、输出与成功边界

| 项目 | 内容 |
|---|---|
| **输入** | \(g\)、\(K_t\)、\(M_t\)、\(\mathcal E_t\)、\(\mathcal F_t\)、\(G_t^D\)、当前 Hypothesis 和预算 |
| **输出** | \(\xi_t(h,g)\)、\(A_t(h,g)\)、候选偏好、\(\mathcal U_t^{critical}\)、Verification Goal 或 Scope Pivot 建议 |
| **主要执行者** | General Diagnosis Agent；Hypothesis Verification Subagent 负责 Goal 的可执行化与验证反馈 |
| **不负责** | 为每个候选评分后自动宣称因果关系被证明；亲自创造可信 Finding |

**L4 的完成标准**不是“所有候选都查完”，而是**解释竞争已清楚到足以提议结案，或已经识别出下一项有决策价值的调查**。

---

# L5 · Diagnosis Decision Model

## 6. L5 总述：首先解决什么问题？

**问题**：新一轮推理与验证后，何时应当继续探索、何时可以有依据地完成配置级 RCA、何时应当停止并明确承认无法定位？

**一句话方案**：**基于 L4 的因果解释充分性、有效证据、反证处理、竞争解释及配置级定位目标形成结构化决策提议；若仍有有意义的调查就继续，已充分则结案，无法继续且不充分则弃权。**

L5 是**行动收口与状态提交边界**，不是新增一个替代 General Diagnosis 的独立根因证明器。

## 6.1 先明确：默认要求配置级，不由用户决定

L5 不再使用“用户没有明确要求配置级，所以达到设备级就可以结案”的规则。系统内置：

\[
\boxed{G_{\mathrm{RCA}}=\text{Configuration-Level Causal Localization}}
\]

对于配置类故障，尽可能形成：

\[
\boxed{\text{Specific Fault Anchor} +
\text{Evidence-Grounded Causal Mechanism}}
\]

**Fault Anchor** 可以包括设备、协议/功能、配置对象、具体条目或错误值、缺失配置及版本。若某项配置确实存在但尚不能证明它解释症状，它仍是**候选配置锚点**，而不是已确定根因。

本目标在授权、预算与观测能力范围内追求；对明确的非配置故障，报告对应类型下最具体的可信根因，不以“找不到错误配置”否定真实网络事实。

## 6.2 DecisionReady：不是追求完美证明

允许一个解释集合满足复杂事故的多个症状：

\[
\mathcal H^*\subseteq\mathcal H_t
\]

定义：

\[
\boxed{\operatorname{DecisionReady}(\mathcal H^*,D_t,K_t;G_{\mathrm{RCA}})}
\]

它表示：**在当前适用证据及系统任务目标下，General Diagnosis 是否具有足够依据提议接受这组根因解释。**

建议用以下五项概念条件进行结构化评估：

| 条件 | 含义 | 主要责任 |
|---|---|---|
| **C1 · Causal Adequacy** | 机制能合理解释目标症状，关键因果关系无致命断层 | General Diagnosis |
| **C2 · Evidence Grounding** | 关键事实有当前适用的可信 Finding；模型前提与 Evidence 范围明确 | Runtime 检查引用和有效性；Agent 判断诊断意义 |
| **C3 · Root-Cause Localization** | 对配置故障达到有依据的具体配置锚点及作用机制；非配置故障达到相应具体根因 | General Diagnosis + 可检查的锚点引用 |
| **C4 · Contradiction Handling** | 不存在尚未处理、足以推翻所选机制的决定性反证 | General Diagnosis 评估；Runtime 核查所引事实 |
| **C5 · Decision-Relevant Alternatives** | 重要竞争解释已被反驳、纳入多故障结果，或虽未区分但不影响可信的目标级结论 | General Diagnosis |

概念上：

\[
\operatorname{DecisionReady}=C_1\land C_2\land C_3\land C_4\land C_5
\]

但**这不是声称五个条件都能由确定性 Checker 求值的布尔公式**。特别是因果充分性、反证的根因意义和竞争解释比较属于 L4/L5 的结构化 Agent 判断；Host 负责执行权限、Evidence 引用、版本、配置锚点与输出契约等硬性约束检查。

### 为什么不要求唯一最优根因？

网络可能存在共同故障，也可能有多个解释在任务决策上等价。不能为了达到唯一性要求而无限验证。

可引入任务级投影 \(\pi_K(h)\)；当两个候选的差异**不会改变已获充分依据的最终配置级结论**时，不必只为区分内部叙述继续调查。反过来，如果差异对应两条不同的待修复配置或不同的风险范围，就仍属于**决策相关竞争解释**，不能因粗粒度输出标签相同而忽略。

**在 anthill 中，用户输出格式不能降低内部配置级定位目标**，因此这里的“等价”需要在系统内部配置级因果定位尺度上判断，而不是只比较用户要求的字符串。

## 6.3 `CONTINUE / CONCLUDE / ABSTAIN` 的决策逻辑

定义可执行且有意义的后续调查目标集合：

\[
\mathcal V_t^{useful}=
\{v\mid v\text{ 合法、可行，且可能实质改善 RCA 决策或具体定位}\}
\]

“可能改善”不需要精确概率信息增益算法，但要能说明不同观察结果会如何影响现有解释或定位。仅仅“还有命令可以运行”不足以使目标进入 \(\mathcal V_t^{useful}\)。

令：

\[
\boxed{
 d_t=\begin{cases}
 \mathrm{CONCLUDE},&\operatorname{DecisionReady}(\mathcal H^*,D_t,K_t;G_{\mathrm{RCA}})\\
 \mathrm{CONTINUE},&\neg\operatorname{DecisionReady}\land
 \mathcal V_t^{useful}\neq\varnothing\\
 \mathrm{ABSTAIN},&\text{otherwise}
 \end{cases}
}
\]

| 决策 | 含义 | 典型结果 |
|---|---|---|
| **CONTINUE** | 仍有受授权、受预算约束、具有实质诊断收益的行动 | 再次 Scoping、提出新的 Verification Goal、修改假设或复查证据 |
| **CONCLUDE** | 已达到配置级因果定位充分性，或已确认并充分定位具体非配置故障 | 提出可审计的 RCA 结案结果 |
| **ABSTAIN** | 尚不足以可靠结案，且继续调查不可行或没有有意义的行动 | 保留最具体可信部分定位、竞争解释、关键未知与停止原因 |

```mermaid
flowchart TD
    A["L4 输出：解释评估 / 关键未知 / 候选集合"] --> B{"DecisionReady ?"}
    B -->|"YES"| C["CONCLUDE\n附结案依据与配置锚点"]
    B -->|"NO"| D{"存在合法且有意义的\n下一步调查？"}
    D -->|"YES"| E["CONTINUE\n选择验证 / 探索 / 范围调整"]
    D -->|"NO"| F["ABSTAIN\n保留可信部分定位与阻塞原因"]
    C --> H["Host 校验和提交"]
    F --> H
    E --> I["返回 L1 / L2 / L3 / L4"]
    H --> J["诊断结果与后续修复接口"]
```

**重要区别**：

- **Verification Task 停止** ≠ **Case 诊断完成**；一个 Subagent 预算耗尽，可以反馈 Report 供 General Diagnosis 转向其他假设。
- **预算耗尽** ≠ **得到根因**；未达到充分性时应 ABSTAIN，不能把最高排名的未完成假设升级为根因。
- **没有更多查询价值** ≠ **已有结论一定正确**；仍要检查 DecisionReady；不足则 ABSTAIN。
- **达到配置级定位** ≠ **Repair Ready**；修复需另外评估意图、风险、影响面、What-if、审批及执行前新鲜度。

## 6.4 ABSTAIN 是有信息量的防守性定位

ABSTAIN 不应变成“什么也没查出来”。它需要说明：

1. **Defensible Localization**：目前证据真正支持的最具体范围，例如协议阶段、某配置对象，或仅能确认的症状；
2. **Supported Findings**：支撑该部分定位的有效 Finding；
3. **Remaining Alternatives**：仍然合理的候选根因，不能假装已排除；
4. **Critical Unknowns**：当前阻碍配置级因果定位的关键条件；
5. **Stop Reason**：预算耗尽、无权限、工具不支持、语义检查缺失或重复无进展等；
6. **Repair Implication**：哪些前提尚不足以进入修复分析，由后续 G1 独立评估。

例如，仅观察到两个 VRRP 实例持续双主，并不能自动报告“已确认两台核心交换机之间通信异常”；没有验证路径通信异常，就必须保持这一机制为候选解释。

## 6.5 结构化的 Diagnosis Decision Proposal

其中 \(\mathcal A_t=\{A_t(h,g)\mid h\in\mathcal H_t\}\) 表示 L4 对当前候选解释产生的评估集合。定义：

\[
\boxed{\operatorname{Decide}(\mathcal A_t,\mathcal U_t^{critical},K_t,B_t)
\rightarrow\delta_t}
\]

建议：

\[
\delta_t=(d_t,\mathcal H_t^*,J_t,Z_t)
\]

其中：

| 符号 | 含义 |
|---|---|
| \(d_t\) | 决策类别：CONTINUE / CONCLUDE / ABSTAIN |
| \(\mathcal H_t^*\) | 当前优先或拟接受的 Hypothesis 集合 |
| \(J_t\) | 结构化决策依据：Explanation、Finding、Config Anchor、反证处理、未决条件 |
| \(Z_t\) | 若继续，则为下一项 Goal；若终止，则为停止原因与输出摘要 |

示意：

```yaml
decision: CONTINUE
selected_hypotheses: [H1]
explanation_refs: [EX1]
valid_finding_refs: [F1, F2]
localization:
  fault_domain: VLAN_120_TRANSPORT
  configuration_anchor: null
  causal_anchor_verified: false
critical_unknowns:
  - "疑似 Trunk 是否为目标 VRRP 通告的必要路径"
alternatives: [H2]
next_goal:
  question: "该链路是否承载目标 VRRP 实例的预期通信路径？"
stop_reason: null
```

这些 ID 和字段属于设计示意，不表示 Demo 已被真实验证。

General Diagnosis 拥有**诊断结案提议权**，Host/Case Runtime 负责检查合法性、Evidence 与版本约束并提交最终状态。用户要求的最终答案格式由 Host 的输出投影负责；内部结案、弃权和未决条件不得因为外部格式不支持就被伪造成某条确定故障原因。

## 6.6 L5 输入、输出与成功边界

| 项目 | 内容 |
|---|---|
| **输入** | L4 的解释评估 \(\mathcal A_t\)、关键未知 \(\mathcal U_t^{critical}\)、任务约束 \(K_t\)、预算 \(B_t\)、当前有效 Evidence/Finding 版本 |
| **输出** | \(\delta_t\)：下一步目标或根因结论/防守性定位、原因及引用；经 Host 处理的 Case 状态 |
| **不负责** | 直接制定修复补丁、审批修改或执行设备配置变更 |
| **核心成功标准** | 已充分则及时结案，仍有价值则继续，无法充分且无有效路径时明确弃权；三者均具有可追溯依据 |

---
# 7. 端到端演练：VRRP Dual-Master 如何贯穿 L1–L5？

> **说明**：下例以用户提供的 VRRP Dual-Master 症状为起点，后续观测均为**为了展示设计逻辑而假设的结果**，不是当前设备实际运行的证据。它用于解释系统应该如何处理不同结果，而不是宣称已经诊断出真实根因。

## 7.1 用户输入与 L1 初始化

用户报告：

> `Core_SW_01` 与 `Core_SW_02` 的 `Vlanif120` 出现 VRRP Dual-Master。

L1 把它拆为：

- **Reported Symptom**：两台设备的某个 VRRP 实例疑似同时处于 Master；状态需观测确认；
- **Diagnosis Goal \(g\)**：解释为何出现这个症状；
- **Default Objective \(G_{\mathrm{RCA}}\)**：尽可能定位到具体配置项及其故障机制；
- **Initial Scope \(\rho_0\)**：两台核心设备、Vlanif120、相关 VRRP/VLAN 依赖；
- **Tool Policy \(\pi\)**：使用 Host 允许的只读操作，遵守任务中任何额外设备限制；
- **Network Context**：目前尚不完整，待主动探索。

此时，即使用户文字明确写了 Dual-Master，也不能直接形成“两个指定实例已由设备验证同时处于 Master”的 Finding。它首先是一个报告的症状线索。

## 7.2 L4 提出候选解释，而不是直接确定原因

General Diagnosis 根据协议知识和初始上下文提出：

- **H1**：VLAN 承载或二层路径问题影响对应 VRRP 通告；
- **H2**：VRRP 实例的关键配置不匹配，造成预期的协同失效；
- **H3**：其他控制报文通信或设备状态异常影响角色协调。

此时 L4 可以形成初步的条件性解释子图，但不能把其中未观察到的配置、端口或通信故障标为已验证事实。

**首个 Verification Goal** 可以是：

> “确认目标 VRRP 实例及其真实运行状态，并识别它们实际依赖的二层承载关系，以判断当前应该重点比较路径问题还是实例配置问题。”

这一 Goal 可以同时包含探索性对象发现与定向验证，不要求 General Diagnosis 一开始就知道 VRID 或具体 Trunk 名称。

## 7.3 Hypothesis Verification Subagent 与 L2 获取观测

Subagent 对 Goal 进行结构化分解，例如：

- 发现 `Vlanif120` 下的 VRRP 实例及身份；
- 获取相关实例的状态和有效配置；
- 查询对应 VLAN 的承载路径及重要端口；
- 根据发现的对象更新 Atomic Claim 的完整参数。

L2 记录每次观测的原始结果、执行状态、查询起止时间、设备来源、Coverage 和版本条件。若某个设备命令不可用，则记录 `BLOCKED / UNSUPPORTED` 与原因，**不得把工具失败解释成 VRRP 状态异常**。

例如，假设成功得到：

- E1：设备 A 的目标 VRRP 实例状态为 Master；
- E2：设备 B 的目标 VRRP 实例状态为 Master；
- E3：相关 Trunk 的配置片段，显示未承载 VLAN 120。

此时仍需确认 E1/E2 的目标时间是否可以支持“同时双主”，以及 E3 所在的 Trunk 是否真正属于该机制的必要路径。

## 7.4 L3 得到局部 Finding，保留缺口

在适用版本、Scope 和语义条件满足的前提下，Checker 可能产生：

| Claim | 目标检查 | 假想结果 | 判断限制 |
|---|---|---|---|
| P1 | 设备 A 指定 VRRP 实例处于 MASTER | TRUE | 仅针对实际采集时间和该实例 |
| P2 | 设备 B 指定 VRRP 实例处于 MASTER | TRUE | 同样受观测时间约束；不能仅据两条异步结果证明严格同时 |
| P3 | 某 Trunk 未允许 VLAN 120 | TRUE | 能证明相关配置事实，尚不等于它造成双主 |
| P4 | 该 Trunk 是目标实例通信所必需的路径 | UNKNOWN | 需要更明确的拓扑、逻辑转发或模型依据 |

这些 Finding 的可信地位不同于 H1/H2/H3 的因果推断。尤其是 **P3 为 TRUE，仍不足以把 H1 判为 VERIFIED**。

## 7.5 L4 比较解释并选择下一步

General Diagnosis 检查 H1 的因果链：

```mermaid
flowchart LR
    C["P3 · Trunk 配置异常\nFinding TRUE"] --> L["P4 · 是否属于必要路径？\nUNKNOWN"]
    L --> M["控制报文是否因此受阻？\n仍为条件性机制"]
    M --> S["报告的 Dual-Master"]
    H["H1 · VLAN 承载问题"] -. "候选解释" .-> L
```

它可以得出：

- H1 具有合理的**条件性**机制，但仍缺少决定 RCA 的路径依赖依据；
- H2 在实例配置未被充分调查前仍然可能成立；
- 下一步最有价值的 Goal 可能是确认目标 Trunk 是否在预期的 VRRP 通告路径上。

如果新的可信 Finding 显示**该 Trunk 与目标 VRRP 通信路径无关**，General Diagnosis 应撤回或修订这条具体 H1，而不是继续寻找更多能证明“Trunk 配置异常”的事实。如果发现明确的必要路径关联和报文传递异常，则 H1 解释力增强，并继续向具体端口/配置条目收敛。

## 7.6 L5 的三种可能结果

**分支 A：CONTINUE。** 路径依赖仍为关键 UNKNOWN，且仍有授权、预算和有效查询途径。L5 返回继续调查，并指定下一项 Verification Goal。

**分支 B：CONCLUDE。** 后续观测与适用语义检查已足以支持某个具体配置条目及其作用机制，竞争解释中足以改变配置级结论的关键未知已妥善处理。General Diagnosis 提交配置级因果定位，Host 检查引用、版本与权限后记录正式结论。

**分支 C：ABSTAIN。** 核心路径或配置信息因权限/工具限制无法获得，且已无其他有意义的观测。系统停止，并输出已可信确认的部分定位、仍可能的原因、关键未知和阻塞理由。**不能将猜测的 Trunk 配置错误强行包装为最终根因。**

这个案例展示了 anthill 的核心价值：**从用户症状开始，通过关键事实验证与因果解释修订逐渐缩小根因范围，既不因某一配置异常就仓促结案，也不为追求所有事实的完美证明而无穷调查。**

---

# 8. 跨层契约：每一轮到底交付什么？

## 8.1 从输入到决策的统一接口链

```mermaid
flowchart TD
    U["Incident Report / Question u"] --> K["TaskContract K_t\nL1"]
    K --> X["Task Context\nScope / Topology / Model / Intent"]
    X --> H["Hypothesis + ExplanationDraft\nL4"]
    H --> V["VerificationGoal / ExploreGoal\nL4"]
    V --> P["AtomicClaim + ObligationPlan\nVerification Subagent"]
    P --> Q["Read Query q\nGateway"]
    Q --> O["ObservationRecord o\nL2"]
    O --> E["EvidenceRef + Context kappa\nL2"]
    E --> F["VerificationFinding f\nL3"]
    F --> A["Explanation Assessment\nL4"]
    A --> D["DiagnosisDecisionProposal\nL5"]
    D -->|"CONTINUE"| V
    D -->|"Scope Pivot"| X
    D -->|"CONCLUDE / ABSTAIN"| R["Host：结果提交与对外交付"]
```

这个流程体现两个关键回路：

- **Evidence Feedback Loop**：新的 Finding 返回 General Diagnosis；每次取证可能改变候选假设、解释图和关键未知。
- **Scope Adaptation Loop**：只有当网络依赖或证据缺口要求时，才从 L4/L5 返回 L1 调整范围；不能为给某个假设“找证据”任意扩展全网调查。

## 8.2 各层最小逻辑工件

| 层次 | 最小工件 | 必须保留的信息 | 主要写入来源 |
|---|---|---|---|
| L1 | `TaskContract`、`ScopeView`、`NetworkContext` | 症状/来源、授权、调查域、拓扑关系和未知边界 | Host + 授权 Scoping |
| L2 | `ObservationRecord`、`EvidenceRef/Span`、`ObservationContext` | 源回显、设备、查询、时间、版本、Coverage、Lineage、有效性 | Gateway / Evidence Runtime |
| L3 | `AtomicClaim`、`EvidenceRequirement`、`VerificationFinding` | 稳定身份、结构化谓词、真值、模型、证据引用、缺口与执行结果 | Registry + Verification Runtime |
| L4 | `Hypothesis`、`ExplanationSubgraph`、`ExplanationAssessment`、`VerificationGoal` | 因果机制、反证、前提、竞争解释、关键未知、下一步调查的决策意义 | General Diagnosis |
| L5 | `DiagnosisDecisionProposal`、`DiagnosisResult` | 决策类别、理由、配置锚点、Explanation/Finding 引用、状态及停止原因 | General Diagnosis 提议，Host 审核提交 |

## 8.3 三种不同的“可靠性/充分性”，不能合并

| 概念 | 归属 | 回答的问题 |
|---|---|---|
| **Evidence Applicability** | L2 | 这份观测在相应来源、时间、范围内可用吗？ |
| **Claim Verification Sufficiency** | L3 | 当前适用 Evidence 足以可靠判断这个 Atomic Claim 吗？ |
| **Diagnosis Decision Sufficiency** | L4/L5 | 当前有依据的因果解释是否足以接受配置级根因？ |

这解释了为什么 `Finding.TRUE` 不自动推出 `Hypothesis.CONCLUDED`，也解释了为什么 `UNKNOWN + MISSING_FACTS` 不意味着 Subagent 必须继续收集全部缺失项。

## 8.4 状态体系不要混用

| 状态/枚举 | 归属 | 典型值 | 特别注意 |
|---|---|---|---|
| `EvidenceReadStatus` | 工具/观测读取 | `ACQUIRED / UNSUPPORTED / BLOCKED / INCOMPLETE / UNKNOWN / ERROR` | 工具执行情况，不是命题真假 |
| `EvidenceStatus` | Evidence 有效性 | `VALID / INVALID` | 当前适用性；历史记录仍保留 |
| `Truth` | Atomic Claim 的检查结果 | `TRUE / FALSE / UNKNOWN / INCONSISTENT` | 与断言极性一起解释 |
| `ObligationStatus` | 验证任务执行 | `OPEN / RUNNING / DISCHARGED / BLOCKED / INVALIDATED / WAIVED` | `DISCHARGED` 不表示 Claim TRUE |
| `HypothesisStatus` | 某次验证报告的局部摘要 | `SUPPORTED / REFUTED / UNRESOLVED` | 不能替代全局根因结案 |
| `Epistemic` | Reasoning/Claim 认知标签 | `PROPOSED / SUPPORTED / VERIFIED / REFUTED / CONDITIONAL / UNKNOWN / STALE` | Agent 声明不是可信 Finding；不同 Claim 类型需解释其含义 |
| `ExplanationStatus` | L4 解释评估（建议） | `ADEQUATE / INCOMPLETE / INSUFFICIENT / CONTRADICTED` | 不是 Checker 四值 Truth |
| `DiagnosisDecision` | L5 | `CONTINUE / CONCLUDE / ABSTAIN` | 由 General Diagnosis 提议，Host 管正式状态 |

以上部分值空间参照已讨论的现有对象，`ExplanationStatus`、`DiagnosisDecisionProposal` 等属于目标设计语义；不能假设全部已经落地成现有代码枚举。

---

# 9. 不变量、设计边界与研究定位

## 9.1 贯穿五层的关键不变量

| ID | 不变量 | 涉及层次 |
|---|---|---|
| **INV-01** | 用户症状是报告线索，不自动是经过设备查询确认的事实 | L1/L2 |
| **INV-02** | 系统默认追求配置级因果定位，不由用户的输出格式降低内部 RCA 目标 | L1/L5 |
| **INV-03** | 所有调查必须满足 Host 的授权、设备排除及资源约束 | L1/L2/L5 |
| **INV-04** | 工具执行成功、Evidence 有效、Claim 得到验证是三种不同的状态 | L2/L3 |
| **INV-05** | 未观察到对象不代表对象不存在，除非满足负向覆盖与查询语义契约 | L2/L3 |
| **INV-06** | 不同时间 Evidence 不自动构成同步快照；同 Epoch 名称也不自动保证可组合 | L2/L3 |
| **INV-07** | 同一规范化 Atomic Claim 复用稳定身份，多次检查形成不同 Finding | L3 |
| **INV-08** | 只有可信 Runtime/Checker 能创建确定性 Finding；Agent 不直接改写事实真值 | L3/L4 |
| **INV-09** | Atomic Claim 为 TRUE，不自动证明 Claim 之间的因果边，更不自动证明 Hypothesis | L3/L4 |
| **INV-10** | E–C–H 是 Case 级逻辑投影，不取代 Obligation Graph 和 Reasoning Trace Graph | L3/L4 |
| **INV-11** | Evidence Requirement 描述验证条件，不构成必须完成的全量检查清单 | L3/L4 |
| **INV-12** | 验证失败/阻塞不等于假设被反驳；解释不充分也不等于确定性反证 | L3/L4 |
| **INV-13** | 不按 Verified Claim 数量机械排序；以因果机制、决定性反证和关键未知评估解释力 | L4 |
| **INV-14** | 继续调查必须能解释其潜在决策价值，不因仍有工具/预算而无限取证 | L4/L5 |
| **INV-15** | `CONCLUDE` 追求具体配置锚点和可信机制；`ABSTAIN` 不得伪造完整配置级结论 | L5 |
| **INV-16** | L5 的结论版本受 Evidence/Finding 有效性约束；诊断结案不是修复准入 | L2–L5 |

## 9.2 正确认识“形式化”和“可靠性”边界

anthill 并非要把所有网络协议、所有因果关系乃至整个 RCA 过程都转换为可完全证明的公式。我们的目标是：

1. **把可明确检查的事实结构化为 Atomic Claim**；
2. **用受支持、可追溯的确定性 Checker 对局部 Claim 给出可信判断**；
3. **让 General Diagnosis 使用这些事实进行开放式但受证据约束的因果推理**；
4. **让 L5 显式检查为什么应该继续、结案或弃权**。

这里的确定性只针对**被支持的局部模型及契约条件**。Parser、设备版本、覆盖范围、观察新鲜度或模型前提一旦不满足，就必须输出相应的 UNKNOWN、缺口或失败状态。不能把局部检查器的正确性宣传成系统已经形式化证明“全网唯一根因”。

## 9.3 目标能力与现有代码的衔接提醒

本文是目标架构说明，而不是代码整改报告。依据已讨论的现有目录与 `diagnosis.md`：

- `reasoning/graph.py` 现有内容主要是推理事件/轨迹图，**不应直接当作 E–C–H 的可信逻辑图**；
- `verification/graph.py` 管验证 Obligation DAG，**不应与 E–C–H 混为一张图**；
- Atomic Predicate、Obligation 与 Case Claim 的身份映射，以及 Finding 的稳定投影，仍需按照上述契约逐步梳理；
- `diagnosis.md` 已要求 progressive localization、区分事实与推断、保留反证、遵守 Host 输出和权限边界，后续可在不改变这些原则的基础上补齐 `VerificationGoal`、`ExplanationAssessment`、`DiagnosisDecisionProposal` 的结构化输出；
- **不应先大幅修改 Prompt，再倒逼 Runtime 迁就新字段**；应先确定 Host/Agent 接口和权威来源，再同步调整 Prompt 与代码。

---

# 10. 结语：完整闭环最终交付什么？

回到最初的问题：用户只报告网络故障症状，anthill 应当做什么？

**L1** 负责把症状变成可调查、可约束、可动态更新的任务；**L2** 负责把网络观测变成范围与版本明确的可信材料；**L3** 负责把这些材料转化为可复核的局部命题判断；**L4** 负责从多种候选机制中不断构建、比较和修订有证据支撑的因果解释；**L5** 则负责判断是否已经达到默认配置级 RCA 目标，或者是否应继续和弃权。

最终希望交付的**不是一个孤立的故障标签**，而是：

\[
\boxed{
\text{Reported Symptom}
\longrightarrow
\text{Specific Fault Anchor}
\longrightarrow
\text{Evidence-Grounded Causal Explanation}
\longrightarrow
\text{Auditable Diagnosis Decision}
}
\]

一份成功的诊断工件应当能够回答：**异常是什么、故障锚点在哪里、它通过什么机制导致症状、哪些局部事实已可信验证、哪些因果连接仍是模型/Agent 推断、为什么选择这个解释而不是竞争解释，以及当前结论适用于什么时间和网络版本。**

当这些条件已经足够支撑配置级因果定位，General Diagnosis 提议 `CONCLUDE`，由 Host 校验和提交；当仍有重要且可执行的调查，选择 `CONTINUE`；当无法再推进且结论不足，选择 `ABSTAIN`，并保留最具体可信的部分成果。

**这就是 anthill 的 L1–L5 理论闭环：以症状驱动探索，以证据约束事实，以结构化解释组织推理，以面向修复的配置级因果定位作为诊断终点。**
