# anthill：面向角色的 L1–L5 RCA 职责、推理任务与协作契约

> **版本**：v1.0 · 角色统一视角 / 目标设计稿  
> **主题**：Symptom-Driven, Evidence-Grounded, Repair-Oriented Configuration-Level RCA  
> **范围**：用户故障症状进入系统之后，直至 `CONTINUE / CONCLUDE / ABSTAIN` 决策完成。**不包括**修复方案生成、风险准入和配置执行。  
> **定位**：本文件按“谁负责思考、求解和交付什么”组织，不再按 L1–L5 分别叙述。它与《anthill：L1–L5 诊断模型与端到端流程设计》互为视角：前者定义**职责层**，本文定义**角色及协作边界**。  
> **实现状态说明**：下文“应当”“目标接口”“建议工件”表示目标设计，并不声称当前代码已经实现。尤其 `VerificationGoal`、`ExplanationAssessment`、`DiagnosisDecisionProposal`、Case 级 E–C–H 投影等应与现有 Runtime 接口逐步对齐，不能直接把新结构当作已存在的数据类型。

---

## 0. 总览：什么任务，谁完成，为什么要分角色？

### 0.1 我们究竟要解决什么问题？

**问题**：用户只报告网络故障症状，既不指出根因位置，也不要求指定的诊断粒度。网络状态部分可观测，设备、拓扑、协议与配置相互依赖；不同配置问题可能产生相似症状。系统必须自主探索、比较解释、验证关键事实，**默认定位到具体配置对象或条目及其故障机制**，以便后续开展修复分析。

**一句话方案**：**General Diagnosis 负责“为什么可能故障、下一步值得查什么、是否足以结案”；Scoping 负责“当前应调查哪里”；Hypothesis Verification Subagent 负责“如何把关键诊断问题转成可执行验证”；确定性 Gateway/Runtime/Checker 负责“究竟观察到了什么、哪些局部命题能被可信裁决”；Host/Case Runtime 负责授权、调度、一致性和正式状态提交。**

这里特别区分：**主导 RCA 的 Agent 不等于自动化验证执行器；可信局部 Finding 也不等于已证明整个因果解释。**

### 0.2 系统内部的默认目标

用户的 Question `u` 表述症状，实例相关目标 `g` 是需要解释的异常；系统内置目标为：

\[
\boxed{G_{\mathrm{RCA}}=\text{Evidence-Grounded Configuration-Level Causal Localization}}
\]

即：对于配置类故障，力求具体设备、配置对象、错误条目/值或缺失配置，并能说明它为何引起 `g`；对于真实的非配置故障，则定位到对应类型下最具体、有证据支持的根因，**不为了配置级目标编造错误配置**。

`CONCLUDE` 表示达成有依据的 RCA；不表示修改配置已被批准。诊断完成后是否能进入修复分析由下游准入机制另行判断。

### 0.3 角色地图：不要把五层误认为五个 Agent

| 参与者 / 逻辑角色 | 形态 | 跨越层级 | 需要完成的“求解目标” | 权威边界 |
|---|---|---|---|---|
| **General Diagnosis Agent** | 主推理 Agent | L1、L4、L5；消费 L2/L3 | 找到最有依据的故障机制、识别关键未知、决定继续/结案/弃权的**提议** | 可评估因果解释，**不可签发可信 Finding**，不可提交最终权威状态 |
| **Scoping Agent / Scoping 能力** | 可被委派的 Agent 或可组合能力 | L1；反复由 L4/L5 触发 | 发现并维护最小有用的网络调查范围和依赖关系 | 不作最终根因判断，不放宽授权；**不要求一定是独立 Agent** |
| **Hypothesis Verification Subagent** | 有界任务型 Agent | L3–L4，组织 L2 | 将 Verification Goal 转为可检验问题、按需主动取证、报告可靠结果与未决条件 | 可选择查询和验证计划，**不可伪造真值或结案** |
| **Host / Case Runtime** | 确定性协调与权威控制组件 | L1–L5 | 将角色输出联成一致的 Case 状态机，执行授权、预算和状态提交 | 不替代 General Diagnosis 进行开放式因果判断 |
| **Network Tool Gateway** | 确定性工具服务 | L1/L2/L3 | 安全执行授权只读查询，形成可审计的观测 | 不作根因推理；不能把工具失败认定成网络状态 |
| **Observation Interpreter / Evidence Ledger** | 确定性数据与语义服务 | L2；支撑 L3–L5 | 将回显规范化为可溯源、可限定作用域的 Evidence，并管理版本与失效 | Evidence 有效不意味着任意 Claim 成立 |
| **Predicate Registry / Verification Runtime / Checkers** | 确定性验证组件群 | L3；支撑 L4–L5 | 对受支持 Atomic Claim 产生带边界的可信 Finding | 不选择整体根因，不依据“合理”猜测 TRUE/FALSE |
| **Reasoning State / E–C–H / Context Manager** | 跨层共享状态及只读视图 | L1–L5 | 保持 Case 范围的事实、解释和轨迹可追溯，并提供有界上下文 | 不成为第二个决策 Agent，也不新建独立真值库 |

**本设计没有增设独立的 RCA Judge、Causal Reasoner、Evidence Planner 等新 Agent。** 判断是否值得验证、如何解释事实主要由现有 General Diagnosis 与 Verification Subagent 完成；最终授权和状态提交仍由 Host 负责。

### 0.4 全局协作图

```mermaid
flowchart TB
    USER["用户报告故障症状 u"] --> HOST["Host / Case Runtime\n任务约束、权限、预算、调度"]
    HOST --> SCOPE["Scoping 能力\n局部拓扑、协议与依赖范围"]
    SCOPE --> GD["General Diagnosis Agent\n假设、因果解释、关键未知"]
    GD --> VG["Verification Goal\n为什么要验证、不同结果改变什么"]
    VG --> HOST
    HOST --> VS["Hypothesis Verification Subagent\n命题分解、检查计划、主动取证"]
    VS --> REG["Registry / Verification Runtime\nSchema、需求、确定性裁决"]
    VS --> GATE["Network Gateway / L2\n授权读取与证据生成"]
    GATE --> LEDGER["Evidence Ledger\nObservation / Evidence / Context"]
    LEDGER --> REG
    REG --> REPORT["Finding + Verification Report\n真值、依据、缺口、阻塞"]
    REPORT --> HOST
    HOST --> GD
    GD --> DEC["L5 Decision Proposal\nCONTINUE / CONCLUDE / ABSTAIN"]
    DEC --> HOST
    HOST -->|"CONTINUE: Scope Pivot"| SCOPE
    HOST -->|"CONTINUE: 新验证"| VS
    HOST -->|"CONCLUDE / ABSTAIN"| END["正式诊断结果\n可信定位、解释、版本、未决条件"]
    LEDGER -. "只读/按需投影" .-> CONTEXT["E–C–H + Context Manager\n跨角色一致视图"]
    REG -. "Finding 投影" .-> CONTEXT
    CONTEXT -. "有界上下文" .-> GD
    CONTEXT -. "有界上下文" .-> VS
```

**读图注意**：Host 的调度并不是“每得到一个 Finding 都自动再派发 Verifier”。应先把反馈交给 General Diagnosis 重新评估 RCA 价值。Scoping 也不是只能在开头运行一次。

---

## 1. 全局对象、角色权限与求解分层

### 1.1 每个角色共同操作的逻辑诊断状态

\[
\boxed{D_t=(\mathcal H_t,\mathcal P_t,\mathcal E_t,\mathcal F_t,
\mathcal U_t,G_t^D,\rho_t,B_t)}
\]

- `t`：诊断逻辑轮次，不等于设备物理时间。
- `\mathcal H_t`：候选根因假设；`\mathcal P_t`：Claim，包括可检查的 Atomic Claim 与高层解释命题；`\mathcal H_t\subseteq\mathcal P_t`。
- `\mathcal E_t`：在当前目标上下文可用的可信 Evidence；`\mathcal F_t`：带适用范围、模型和版本的验证 Findings。
- `\mathcal U_t`：未解决的事实与因果前提，其中 `\mathcal U_t^{critical}` 是可能改变最终 RCA 判断的关键未知。
- `G_t^D`：Evidence–Finding–Claim–Hypothesis 的 Case 级 E–C–H 逻辑图。
- `\rho_t`：可动态扩缩的调查范围；`B_t`：剩余工具、时间和计算预算。

角色对同一状态有**不同的写入权限**。D_t 是逻辑视图，实际可由 Case Runtime、Evidence Ledger、Reasoning State 和只读投影分别管理，不要求一个巨型共享可变对象。

\[
\boxed{D_{t+1}=\operatorname{Update}(D_t,\Delta\mathcal E,\Delta\mathcal F,
\Delta\mathcal H,\Delta\rho,\Delta B)}
\]

新增或失效的 Evidence、Finding，候选假设的修订、调查范围变化与预算消耗都会触发状态更新。**更新不是累积“支持票数”**：新的反证、版本变化和因果前提缺失可能降低甚至撤回旧解释。

### 1.2 职责按“谁能决定什么”划分

| 事项 | 提议或计划 | 可信裁决 / 授权提交 |
|---|---|---|
| 当前故障的候选解释是什么 | General Diagnosis | 由 General Diagnosis 持续修订解释；不产生确定性真值 |
| 当前调查域是否该扩大/缩小 | General Diagnosis + Scoping | Host 检查授权并提交 Scope |
| 当前哪项未知最值得验证 | General Diagnosis | Host 按权限/预算准许派发 |
| 需要哪些 Atomic Claims、工具和证据 | Verification Subagent | Registry 提供契约，Host/Gateway 检查授权 |
| 一份原始回显是否可解释为 Evidence | L2 处理组件 | Evidence Runtime 按来源、覆盖、版本契约判断 |
| Atomic Claim 的 TRUE/FALSE/UNKNOWN/INCONSISTENT | Verifier 发起检查 | **可信 Verification Runtime / Checker** |
| 一个 Finding 对根因解释意味着什么 | **General Diagnosis** | Runtime 记录推理来源但不升格为形式化证明 |
| 停止当前 Verification Task | Verification Subagent 建议 | Host 执行有界任务停止、保留 Report |
| 整体诊断是否结案或弃权 | **General Diagnosis 提议** | **Host 校验硬性约束并正式提交** |
| 是否准入修复、执行改动 | 非当前诊断角色 | 后续 G1 / VeriGate / RepairExecutor 等修复链路 |

### 1.3 三种充分性不要混用

1. **L2 Evidence Applicability**：这份网络观测在哪些来源、时间和范围内可以被使用？
2. **L3 Claim Verification Sufficiency**：这些 Evidence 是否足以确认某个 Atomic Claim 的真值？
3. **L4/L5 Diagnosis Decision Sufficiency**：当前受证据约束的故障机制是否已经足以接受为配置级根因？

一个 TRUE Finding 不能自动把整个 Hypothesis 标为已证明；一个 UNKNOWN Finding 也不意味着必须补齐所有 Missing Facts。

---

## 2. 角色 A：General Diagnosis Agent——RCA 的主推理者与诊断决策提议者

### 2.1 总述

**在解决什么问题？** 用户只报告症状，但网络上可能存在多个配置和协议机制都与症状相符；谁最能解释故障，哪些证据是关键，什么时候该继续、修订或结案？

**一句话解决方法**：**在 E–C–H 图上构建并比较候选故障的因果解释，选择对根因决策影响最大的 Verification Goal，根据可信反馈修订假设和调查范围，最终提出 `CONTINUE / CONCLUDE / ABSTAIN`。**

**角色性质**：整个 RCA 的主 Agent。L4 是其主要推理场所，但它同时理解 L1 任务与 Scope、消费 L2/L3 的结果、负责 L5 的决策提议；不能把它简单理解成“L4 的一个组件”。

### 2.2 求解目标：不是寻找最多的支持证据，而是找到可接受的机制解释

\[
\operatorname{Explain}\bigl(g\mid D_t,M_t\bigr)
\longrightarrow
\bigl(\mathcal H_t^{preferred},\{\xi_t(h,g)\},\mathcal U_t^{critical}\bigr)
\]

其中 `g` 是用户报告的异常；`M_t` 是当前可用的网络结构与语义知识；`\mathcal H_t^{preferred}` 是当前优先考虑的候选解释集合；`\xi_t(h,g)` 是假设 `h` 在 E–C–H 上的**结构化因果解释子图**，不要求它是一条简单路径。

最终不是要把所有 Hypothesis 都验证完，而是要获得**具体故障锚点（Fault Anchor）+ 有依据的因果机制**；若无法得到，则保留不确定性。

### 2.3 必须完善的七项推理能力

**能力 A1：症状语义理解与可解释目标分解（L1→L4）**

- 将 Question 中的“用户报告”“输出格式”“设计前提”“设备限制”分离，不能直接把用户叙述升格为设备已验证事实。
- 把症状拆成可被解释的目标；多症状允许多故障机制覆盖。
- 利用 Scoping 的局部拓扑/协议依赖形成初始机制线索，保持“已观察”和“推断”来源分离。

**能力 A2：候选假设与反事实预测（L4）**

- 提出多个结构化候选根因：涉及什么设备、协议阶段、配置锚点，怎样影响症状。
- 每个假设都要回答：“如果该机制真实成立，网络上可能出现什么可检验行为？什么结果会削弱或反驳它？”
- 假设可被提出而未验证；不能因为相似网络故障经验就自动认定配置错误。

**能力 A3：构造有证据锚点的因果解释子图（L4）**

\[
\xi_t(h,g)=\operatorname{ExplanationView}(G_t^D,h,g)
\]

- 从 `Fault Anchor → Protocol/Forwarding Effect → Observed Symptom` 建立有方向的机制解释；支持多前提 `AND`、竞争原因 `OR`、独立多故障的语义区分。
- 对节点标注 Verification Finding 对其真值的裁决；对因果边单独标注 `AGENT_INFERRED / MODEL_SUPPORTED / CHECKER_VALIDATED` 等来源与前提。
- 两个节点均为 TRUE **不代表它们之间的 CAUSES 关系已被证明**。

**能力 A4：解释力评估与竞争假设比较（L4）**

\[
A_t(h,g)=(C_g,M_c,E_g,X,D,U,A,L)
\]

八个维度分别是：**症状覆盖、机制连贯性、证据基础、反证、相对鉴别力、关键未知、额外假设负担、可信定位粒度**。按“处理决定性反证 → 检查解释充分性 → 比较仍合理的候选 → 找决策关键未知”进行，而不是给 TRUE Claim 数量加分。

解释状态建议区别 `ADEQUATE / INCOMPLETE / INSUFFICIENT / CONTRADICTED`：解释不完整不等于解释被证伪，某个配置异常真实也不等于它是根因。

**能力 A5：提出具有决策价值的 Verification Goal（L4→L3）**

\[
v_t=(z_t,\mathcal H_v,\mathcal U_v,\rho_v,\Delta_v)
\]

其中 `z_t` 是希望回答的关键诊断问题；`\mathcal H_v` 是需要区分的候选；`\mathcal U_v` 是目标未知；`\rho_v` 是调查范围；`\Delta_v` 说明**不同答案会怎样改变假设、Scope 或结案判断**。

例如不是简单命令：“查询 Core_SW_01 的 VRRP 状态”；而是：“确认两个实例是否在预期二层路径上交换控制报文，以区分 VLAN 承载机制与 VRRP 实例错配”。

“第一个未验证的因果环节”是优先线索，而不是机械的固定检查顺序；更便宜且具有决定性反证作用的后续环节，可以先查。

**能力 A6：根据反馈执行三种 Pivot（L1/L4）**

| Pivot | 触发问题 | 应做什么 |
|---|---|---|
| Hypothesis Pivot | 必要前提被有效反驳；解释不足；新机制更符合事实 | 修改、降级、撤回或增加候选；保留修订关系 |
| Scope Pivot | 当前已知拓扑/依赖不足以解释症状，或可以进一步缩小到具体对象 | 请求 Scoping 扩大/收缩调查域；不得越权 |
| Verification Pivot | 特定查询阻塞、Coverage 不足、Checker 不支持 | 交回 Verification Subagent 尝试非等价但有价值的替代路径；不要认定假设为假 |

**能力 A7：诊断充分性与停止判断（L5）**

- `CONCLUDE`：达到默认配置级因果定位（或已确认具体非配置根因）；关键事实适用、机制解释成立、决定性反证得到处理，重要竞争解释不再改变配置级结论。
- `CONTINUE`：仍有授权、可行且可能实质提高 RCA 定位的调查目标。
- `ABSTAIN`：仍不足以结案，且有效调查路径已耗尽或均被阻塞；保留最具体可信定位和关键未知。
- **不能因为用户只要故障类别就停在设备级；也不能因为预算耗尽就把当前最高排序假设升级成根因。**

### 2.4 输入、输出和不可越权的操作

| 类型 | 内容 |
|---|---|
| **输入** | `TaskContract K_t`、症状 `g`、局部拓扑 `\widehat T_t`、`Scope \rho_t`、网络模型 `M_t`、有效 Finding `\mathcal F_t`、Evidence 摘要、E–C–H 解释视图、预算 `B_t` |
| **内部更新** | Hypothesis 集合、解释子图、解释评估、候选偏好、关键未知、对哪些验证结果有价值的预期 |
| **对外输出** | `HypothesisRevision`、`ExplanationAssessment`、`VerificationGoal` / `ExploreGoal` / `ScopePivotRequest`、`DiagnosisDecisionProposal` |
| **不得执行** | 把原始日志直接宣称为可信 Evidence；将 Agent 评估写成 `Finding.TRUE`；主动修改网络；越权调度 Subagent；绕过 Host 提交权威结案 |

**当前 Prompt 对齐说明**：已有 `diagnosis.md` 明确了渐进定位、保留反证、区分配置存在/绑定/语义效果/运行因果，以及 `assessments: []` 的运行时约束。**目标设计应增加结构化解释和目标输出的渠道，但不能直接把 `assessments: []` 改成由 Agent 签发权威验证结果。** `ExplanationAssessment` 是非权威推理评估，与 Runtime 的 Claim 裁决是不同概念。现有 Prompt 还限制自行 handoff，应通过 Host 的结构化调度实现 Subagent 协作。

### 2.5 如何判断这个角色是否真正发挥作用？

1. 面对相同症状，能提出具备可证伪预测的不同机制，而不是重复类似说法。
2. 每轮能指出**最影响根因选择**的未知及取证结果的决策意义。
3. 当必要机制被反驳，会转向或修订，而不是继续收集支持同一假设的无关事实。
4. 获得 Finding 后必须重新解释其因果意义，不是只在结尾堆积事实清单。
5. 能在设备/协议阶段继续向配置对象、条目和因果机制定位；不能支持时敢于 ABSTAIN。

---
## 3. 角色 B：Scoping Agent / Scoping 能力——构建与调整调查边界

### 3.1 总述

**在解决什么问题？** 用户仅报告某个症状，实际故障可能位于上游、下游、跨设备二层路径、协议邻接或配置依赖中；不可能一开始知道完整的故障域。

**一句话解决方法**：**以症状对象为种子，按需发现物理、逻辑和配置依赖，产生有来源、有未知边界的局部网络视图，并根据诊断反馈动态扩大或缩小 Scope。**

**组织定位**：这是一个完整的逻辑角色，但**不必固定实现为独立 Agent**；可以是现有 Scoping 阶段的一组能力，由 Host 在 Case 初始化或 General Diagnosis 申请 `ScopePivot` 时调度。

### 3.2 求解目标

\[
\operatorname{Scope}(K_t,\widehat T_t,\mathcal E_t,\mathcal Q_t)
\to(\rho_{t+1},\widehat T_{t+1},\Phi_{t+1},N_{t+1})
\]

- `K_t`：当前任务和授权限制；`\widehat T_t`：已知部分拓扑；`\mathcal E_t`：当前可用证据；`\mathcal Q_t`：可执行只读查询。
- `\rho_{t+1}`：更新后的调查范围；`\Phi_{t+1}`：相关协议/故障域；`N_{t+1}`：仍未解决的上下文需求。

目标不是找到“离症状设备最近的几个邻居”，也不是做固定 `k-hop` 拓扑爬取，而是找到**能解释症状和支持后续根因判断的最小有用依赖子图**。

### 3.3 需要完善的推理与探索逻辑

**B1：从症状提取种子和潜在功能依赖**。VRRP 双主应优先考虑 VRRP 实例身份、对应 VLAN、二层通信条件；BGP 路由缺失应考虑邻居、收发策略、RIB 阶段、下一跳依赖。此处仅是探索方向，不能先验宣布原因。

**B2：按关系类型构建多层拓扑**。至少区分：

- **物理关系**：设备、端口、链路及接口状态；
- **逻辑/协议关系**：VLAN、VRF、VRRP 实例、BGP/OSPF 邻接等；
- **配置引用/行为依赖**：接口绑定、路由策略挂载、Prefix-list/Route-map 引用、协议阶段间的条件关联。

物理连接不等于 VLAN 连通；有 Route-map 不等于策略被应用。

**B3：发现对象而不猜对象身份**。如果只知道 `Vlanif120`，可以先发现其中实际存在的 VRRP 实例/VRID。如果已知设备但未知 BGP Peer，先通过明确支持发现的工具读取邻居列表，不能把“要求 peer 参数的状态检查”冒充邻居发现接口，更不能猜地址。

**B4：按证据驱动而非按既有假设偏见扩缩范围**。已证实故障域与一个上游依赖有关时可以扩大；已发现具体受影响的 Trunk/策略时应缩小；没有依赖理由时不能扩大到全网。

**B5：严格区分调查边界与授权边界**。`ExcludedFaultTarget`、`DeniedReadTarget`、`DeniedOperation` 不同；Scoping 不能自行解释为可越权。发现范围超出权限时报告边界，不生成虚假拓扑。

**B6：把未发现写成 Unknown**。没有观察到邻居/链路不自动证明不存在；不完整发现应保留 Coverage、执行状态及进一步探测需求。

### 3.4 输入、输出、回调

| 项目 | 内容 |
|---|---|
| **输入** | 用户症状/种子对象、`TaskContract`、授权工具目录、已有拓扑与 Evidence、来自 General Diagnosis 的 Scope Pivot 理由 |
| **输出** | `ScopeView`、`PartialTopology`、`RelevantFaultDomains`、`ContextNeeds`、已知边/未知边/来源区分 |
| **何时触发** | Case 初始化；发现新邻居/拓扑依赖；当前解释无法覆盖症状；需要定位更细的配置锚点 |
| **回馈对象** | General Diagnosis（调查上下文）；Host（授权确认、范围提交）；Context Manager（按需上下文） |
| **不负责** | 把发现的异常直接认定为配置级根因；执行修复；生成可信 Atomic Finding |

**验收要点**：从不同 VLAN 的相似双主症状建立**各自独立**的部分拓扑；有范围扩大依据；阻塞时能说明缺什么；不会把 Scope 限制自动改写为网络事实。

---

## 4. 角色 C：Hypothesis Verification Subagent——把关键问题转为有界、可执行的验证

### 4.1 总述

**在解决什么问题？** General Diagnosis 提出的是“要查明什么才能选择根因”，但设备工具和 Checker 需要具体对象、参数和证据。如何把高层目标可靠拆解、按需取证、避免过度验证？

**一句话解决方法**：**接收 Verification Goal，构造类型化 Atomic Claim 和有依赖的检查计划，利用 Registry 契约选择低成本且有鉴别力的授权观测，获得可信 Finding 后尽早向 General Diagnosis 反馈。**

**组织定位**：这是任务型 Subagent，其生命周期和预算由 Host 控制；它不是第二个全局 RCA 决策者。

### 4.2 求解目标：让验证目标得到充分反馈，而不是完成所有检查项

\[
\operatorname{VerifyGoal}(v_t,\mathcal E_t,K_t,B_t)
\to R_t^{verify}
\]

- `v_t`：General Diagnosis 的验证目标，包含关键问题、候选解释、未知和不同结果的诊断意义。
- `R_t^{verify}`：Verification Report；包括已验证/反驳的 Claim、未决条件、EvidenceNeed、阻塞原因、覆盖与版本约束。

该目标不等于必须使所有 Atomic Claim 均为 `TRUE` 或将所有 Obligation 均完成。**一条决定性反证、一次可信否定结果或一个不可突破的硬性阻塞，都可能足以结束当前验证任务。**

### 4.3 必须完善的八项推理与求解能力

**C1：把 Verification Goal 分解为语义正确、可检验的 Atomic Claims**。

例如“Import Policy 过滤了目标路由”不能只化成“route-map 存在”；可能需要分别检查绑定方向、被引用对象、输入路由属性、策略匹配结果、Loc-RIB 状态。每项 Claim 必须有正确的设备、VRF、地址族、表、方向及目标时间含义。

**C2：对象身份发现与绑定变量求解**。

已知 CE 但未知邻居 IP，应先完成对象发现；已知策略名但未知引用的 Prefix-list，应先读取配置依赖；存在多个 VRRP 实例时不能误绑定错误 VRID。允许通过 `ObjectSelector` 表达未解析身份，不能让 LLM 猜一个参数凑齐 Schema。

**C3：构建最小有用的 Verification Obligation DAG**。

\[
G_t^O=(V_t^{obligation},R_t^{depends})
\]

- `V` 为任务内验证义务，`R` 为执行上的前置依赖；它**不是** E–C–H 因果解释图。
- 只添加当前 Goal 相关的义务；尽量减少不必要的 `depends_on`，防止首个探索失败后所有分支被级联阻塞。
- 不把 `obligation_id`、`predicate_id`、`claim_id` 与父 `hypothesis_id` 混用。

**C4：使用 Evidence Requirement Contract，但不执行全量清单**。

\[
\Gamma(p,\chi,\mathcal E)\to\text{EvidenceRequirementPlan}
\]

- 契约描述什么证据可建立 TRUE/FALSE、有哪些替代方案及条件性需求；
- Subagent 根据当前已持有 Evidence、期望区分的候选、工具权限及预算选择需要满足的部分；
- `UNKNOWN + MISSING_FACTS` 是反馈，不是强制自动补齐所有 Need。

**C5：主动取证与证据复用**。

- 先通过 Ledger/Context 查找已适用的 Evidence，避免重复请求；
- 当新观测确实必要时，依据 Gateway 能力和参数契约调用只读工具；
- 用同一份观测支持多个不同 Claim，但必须保持共源关系，不把它们误作独立验证次数；
- 处理 `BLOCKED / UNSUPPORTED / INCOMPLETE / ERROR`，并适当考虑不同但不等价的替代证据路径。

**C6：接收确定性 Truth，不自行改写可信结果**。

Checker 可能输出 `TRUE / FALSE / UNKNOWN / INCONSISTENT`，Subagent 不得将一个部分 Coverage 的空结果解释为“对象不存在”，也不得因为假设看起来合理而把 UNKNOWN 改成 TRUE。对否定 Claim 必须区分基础谓词真值和完整断言真值。

**C7：多轮反馈与控制验证工作量**。

当 Finder 给出新的证据缺口时，必须判断它是否与当前 Goal 的关键判断有关：

- 可以改变根因选择且授权、成本可控 → 继续；
- 已有结果能解答 Goal / 获得决定性反证 → 提前返回；
- 缺少的材料仅用于完善不重要的分支 → 放弃该分支；
- 预算耗尽、能力不足或无新信息 → 返回受阻/未决，**不是对假设作假判断**。

**C8：形成可直接供 General Diagnosis 更新解释的 Report**。

不只返回 `SUPPORTED / REFUTED / UNRESOLVED` 一词；应明确哪个 Atomic Claim 被裁决、用了哪些 Evidence、关键缺口是什么、是否存在反证、哪些目标未完成及原因、是否出现新的发现需要修订 Hypothesis 或 Scope。

### 4.4 Subagent 的内部决策循环

```mermaid
flowchart TD
    G["接收 Verification Goal"] --> D["分解 Atomic Claims\n检查对象身份和 Scope"]
    D --> P["建立有界 Obligation Plan\n区分必要 / 可选 / 条件性需求"]
    P --> L["查找已有适用 Evidence"]
    L --> C["调用 Runtime + Checker"]
    C --> R{"是否足以回答当前 Goal？"}
    R -->|"是 / 得到决定性反证"| OUT["提前生成 Verification Report"]
    R -->|"否"| N["识别 Missing Facts / 冲突 / 未支持语义"]
    N --> V{"有价值、授权、预算可行？"}
    V -->|"是"| Q["选择 Gateway Query\n先发现对象，再执行定向读取"]
    Q --> E["L2 形成 Evidence + Context"]
    E --> L
    V -->|"否"| OUT
    OUT --> H["Host 回传 General Diagnosis"]
```

**这个循环不应无限重试**：重复的 Need、已知不可用工具、相同覆盖下的无变化结果应有停止/去重控制。

### 4.5 输入输出契约

| 项目 | 内容 |
|---|---|
| **输入** | `VerificationGoal`、`HypothesisRef`、允许范围/能力/预算、相关 E–C–H 子图、现有 Evidence、目标 Evaluation Context |
| **输出** | `VerificationPlan`、必要 `AtomicClaimRefs`、`VerificationReport`（FindingRefs、Contradictions、MissingFacts、BlockedReasons、UnresolvedObligations、Coverage/Version） |
| **可自主决定** | 验证顺序、证据需求替代方案、是否执行新的授权查询、何时结束自身的验证任务 |
| **必须委托** | Atomic Claim 真值 → Verification Runtime；网络读取 → Gateway；RCA 根因选择与结案 → General Diagnosis + Host |

### 4.6 和 General Diagnosis 的最重要接口差异

| 问题 | General Diagnosis | Verification Subagent |
|---|---|---|
| 为什么要查？ | 负责提出决策相关不确定性 | 负责理解并保持目标不漂移 |
| 查什么？ | 提出高层 Verification Goal | 分解 Atomic Claims 和 EvidenceNeed |
| 怎么查？ | 不应该定义全部底层细节 | 规划依赖、工具、执行顺序及成本 |
| 查到 TRUE/FALSE 后意味着什么？ | 判断它如何改变根因解释 | 如实报告 Claim 的裁决，不给整体因果关系盖章 |
| 何时停止？ | 决定是否结束整个 Case 的提议 | 决定当前验证任务已足够或无法推进 |

**验收要点**：在 BGP 路由缺失实验中不会猜 Peer，不会让一个失败的发现步骤阻塞全部可并行检查，不会将 `{}` 错误升格成“路由不存在”；完成验证后必须明确反馈给 General Diagnosis 而不是只写入数据库。

---
## 5. 角色 D：Host / Case Runtime——授权、调度与权威状态边界

### 5.1 总述

**在解决什么问题？** 多个 Agent、工具和确定性组件交替工作，谁负责保证权限、预算、身份、状态和决策提交的一致性？

**一句话解决方法**：**以 Case 为边界持有不可越过的任务契约，负责初始化、调度、状态合并、有效性检查与正式决策提交；把开放式根因推理留给 General Diagnosis。**

这里的 Host 是**系统层的控制职责**，不是要求新增一个会独立思考根因的“Host Agent”。CaseProxy / Case Runtime 可以承载这一职责，避免再创造一级模块。

### 5.2 求解目标

\[
\operatorname{AdvanceCase}(D_t,\operatorname{Proposal},K_t)
\to (D_{t+1},\operatorname{AcceptedActionOrRejection})
\]

`Proposal` 可以来自 General Diagnosis 的 Verification Goal / Scope Pivot / Diagnosis Decision，也可以来自 Subagent 的结构化 Report。Host 要保证动作合法、来源可信、状态一致，**不负责基于这些材料推理哪个根因最有解释力**。

### 5.3 必须完善的运行逻辑

**D1：初始化与 Task Contract 冻结**。将 `scenario_id`、用户症状、限制、工具能力与资源预算转换为 Case；把用户原始描述作为 reported context，不假装是 Verification Finding。明确系统默认配置级 RCA 目标。

**D2：角色路由与委派**。决定何时运行初始 Scoping、何时调用 General Diagnosis、何时把 Verification Goal 委派给 Subagent。General Diagnosis 可以提出请求，但当前 Prompt 禁止它直接 handoff；Host 统一调度即可。

**D3：稳定身份与引用一致性**。跨 Agent、Trace、Verification Task 对同一 Atomic Claim 保持统一 `claim_id`；`hypothesis_id`、`predicate_id`、`obligation_id`、`finding_id`、`evidence_id` 不得混用。不同任务共享只读 Evidence 时仍保留 provenance。

**D4：事件驱动的 Evidence Feedback**。一旦收到可信 Finding、阻塞或 Evidence 失效，应让相关的 General Diagnosis 判断得到更新；不能让 Subagent 查询到关键事实之后，主 Agent 仍只看到旧 Hypothesis 状态。

**D5：预算与策略门控**。执行设备/命令级授权，限制总调用、时间、反复无进展查询和未经批准的写操作；委派任务的预算不能悄悄扩大整个 Case 的预算。

**D6：L5 提议检查**。接受 `CONCLUDE` 时检查 Claim/Finding/Evidence 引用确实存在、版本适用、输出对象符合 Scope 和任务约束、候选配置锚点不是凭空生成；但不能假装这些引用本身证明了因果边。若拒绝，须给出确定性拒绝原因，并把原因反馈给 Agent。

**D7：结果投影与后续交接**。正式 `CONCLUDE/ABSTAIN` 保留结构化诊断、配置锚点、机制解释、关键事实和剩余未知；对外答案格式另行投影。诊断结果可交给后续 G1 评估，**不直接触发配置执行**。

### 5.4 输入输出、必须保留的反馈

| 项目 | 内容 |
|---|---|
| **输入** | Question、环境/授权、角色提议、Gateway Observation、Verification Report、Evidence 版本更新 |
| **输出** | `Case`、`TaskContract`、委派任务、接受/拒绝的状态事件、`DiagnosisResult` 或诊断继续动作 |
| **必须反馈** | 委派失败、预算不足、无效引用、过期 Finding、Scope 越界、Schema 不满足、结果未被接受 |
| **不能做** | 把自己的硬性约束检查包装成根因已被形式化证明；为了顺利结案自动补写 Agent 的因果说明 |

**验收要点**：在多轮真实网络查询后，General Diagnosis 可以立即看到新 Finding；无效/过期引用不能被用于当前结案；一次 Verification Task 失败不会直接使整个 Case 失败；Host 能区分 Agent 的提议和正式提交结果。

---

## 6. 角色 E：Network Tool Gateway 与 Observation Interpreter——把“设备回显”变成“可用的网络观测”

### 6.1 总述

**在解决什么问题？** 不同网络设备提供 CLI、API、结构化状态和错误回显；怎样让 Agent 安全读取、准确理解执行状态，而不是把返回字符串当网络事实？

**一句话解决方法**：**Gateway 根据注册能力执行授权只读操作；Observation Interpreter 把返回信息规范化为 Observation 与受版本、覆盖范围约束的 Evidence 引用，并显式记录失败和不完整性。**

**形态**：L2 的确定性服务，不是一个额外的 LLM Agent。

### 6.2 两个紧邻但不同的求解目标

\[
\operatorname{Acquire}(q_i)\to o_i
\]

\[
\operatorname{Interpret}(o_i,M_t)\to(\mathcal E_i,\mathcal K_i,r_i)
\]

其中 `q_i` 为具体只读 Query；`o_i` 为原始 ObservationRecord；`\mathcal E_i` 为受限证据引用；`\mathcal K_i` 为其 Observation Context；`r_i` 为读取/解析/覆盖状态。**执行失败也要留下记录，但不能形成证明网络协议状态的 Evidence。**

### 6.3 Gateway 需要完善什么？

- **Capability Registry**：声明操作目标、必要参数、适用平台、输出语义和只读权限。`READ_BGP_PEER_STATUS(peer=...)` 不等于发现邻居列表。
- **授权与参数约束**：按 Case/设备/操作检查权限；禁止猜测 Target、Peer、接口等参数。
- **执行结果分类**：区分成功、超时、权限不足、命令不支持、参数错误、输出截断；这些是 Tool/Read 的状态，不是 Claim Truth。
- **平台无关接口**：Containerlab/FRR、厂商 CLI、API 等可由不同 Adapter 实现，不让 General Diagnosis 感知大量环境细节。
- **受控重试与缓存**：同参数、同网络版本可重用结果；缓存键需要纳入 Case、Operation、Args、配置与状态版本及观测时点，不能让旧缓存冒充新状态。

### 6.4 Observation Interpreter 需要完善什么？

四个约束：

1. **Execution & Parsing**：原始结果真实、解析语义受支持；失败记录归档，但不能给网络事实签发证据。
2. **Coverage & Completeness**：声明实际覆盖的设备、表/VRF/地址族、对象，以及是否具有可信负向完整性。
3. **Effective State Normalization**：显式配置、直接观测运行值、可信模型推导默认值必须区别来源；不能见不到一行配置就假设默认值。
4. **Version & Provenance**：设备、Query、发起者、时间区间、相关 Config/State 版本、Parser/模型版本和失效条件。

对于部分路由表，如果真实出现某目标前缀，可以形成局部正向 Evidence；如果没有出现且查询被截断，不能作为目标不存在的负证据。

### 6.5 输入输出与交接

| 项目 | 内容 |
|---|---|
| **输入** | Subagent 或 Scoping 发出的授权 Query、工具能力、目标设备环境 |
| **输出** | `ObservationRecord`、执行状态、`EvidenceRef/Span`、`ObservationContext`、Coverage/Completeness |
| **交给谁** | Ledger 保存；Runtime 按需取证；Subagent 查看缺口与可用性；Scoping 更新上下文 |
| **不负责** | 验证任意高层 Hypothesis，解释全网因果关系，决定 Root Cause |

---

## 7. 角色 F：Evidence Ledger / Network Memory Fabric / Context Manager——保持跨轮次和跨角色的一致认知

### 7.1 总述

**在解决什么问题？** Agent 分多轮工作，旧配置/状态可能失效，同一回显服务多个 Claim；如何保证大家讨论的是同一份事实，而不是各自保存互相矛盾的日志片段？

**一句话解决方法**：**将原始记录、证据引用、验证 Finding 与 Agent 推理关系保持身份和版本可追溯，并根据当前问题按需提供有界上下文。**

这一组是**横向状态和上下文服务**，不是一位会判断根因的 Agent；不应该因为它们跨越 L1–L5 就为每一层各建一套存储。

### 7.2 共享状态的三类信息不要合并

| 信息类型 | 例子 | 主要权威来源 | 不能被替代为 |
|---|---|---|---|
| **Observation / Evidence** | CE 查询得到的特定路由条目、绑定配置及 Coverage | Gateway / Evidence Ledger | Agent 对路由状态的猜测 |
| **Finding** | 在明确 Scope 和模型下 `EXISTS(BGP_ROUTE)=FALSE` | Verification Runtime / Checker | “我觉得应该不存在” |
| **Reasoning / Explanation** | Import Policy 拒绝目标路由解释某种缺路由症状 | General Diagnosis，标注来源 | 形式化证明所有实际运行因果关系 |

同一原始 Observation 存一次，按需要创建多个轻量 EvidenceSpan/Ref，不预生成每一行配置的独立 Evidence 对象。通过 `Lineage` 识别同源或共享派生依据，避免多个 Finding 被当成互相独立的“票数”。

### 7.3 Context Manager 要做什么？

- 给 General Diagnosis 提供当前候选、关键 Finding、竞争解释、关键未知、相关局部拓扑和重要历史反证；**不把全量日志重新塞进上下文**。
- 给 Verification Subagent 提供当前 Goal 及其必要的 EvidenceRefs、Checker 能力和依赖缺口；不要把整个 Case 的所有 Hypothesis 都交给它。
- 保留重要的决策更新与结构化 Checkpoint，使上下文压缩之后仍能重建当前的诊断进度。
- Evidence 过期或配置变更时，触发相关 Finding 适用性的再评估，进一步标记依赖的推理关系可能需要复审；历史结果不删除。

### 7.4 E–C–H 图：谁写事实，谁写解释？

\[
G_t^D=(V_t^E\cup V_t^F\cup V_t^P,R_t^D),\qquad
\mathcal H_t\subseteq V_t^P
\]

- `EVALUATED_BY`：Claim → Finding，由可信 Runtime 关联；
- `GROUNDED_IN`：Finding → Evidence，由可信 Runtime 关联；
- `REQUIRES / SUPPORTS / WEAKENS / ALTERNATIVE_TO`：主要由 General Diagnosis 声明、Host/Reasoning State 记录，并明确是否属于 Agent 推断、Schema 前提或可信模型支持；
- `SUPERSEDES / REVISED_FROM`：保留修订关系，不覆盖历史。

**E–C–H 是 Case 级逻辑投影，不是额外的真值数据库。** 同时保留：

| 图 | 核心责任 | 主要消费方 |
|---|---|---|
| **Obligation Graph** `G_t^O` | 某次 Verification Task 的义务依赖、执行与阻塞 | Verification Subagent / Runtime |
| **Reasoning Trace Graph** `G_t^R` | Agent 思考活动、工具调用、反馈和修订的事件轨迹 | 开发调试、审计、复盘 |
| **E–C–H Graph** `G_t^D` | Case 级 Evidence、Finding、Claim、Hypothesis 解释关系 | General Diagnosis / Verification Subagent / L5 |

**不能把三张图物理合并为同一套实体及状态机**。它们可以相互引用，共享 Case/Claim/Evidence 标识，但分别服务执行调度、过程追踪和诊断解释。

### 7.5 输入、输出与失败处理

| 项目 | 内容 |
|---|---|
| **输入** | L2 原始记录与 Evidence、L3 Finding、L4 Claim/推理边、L5 Decision、Config/State 变化事件 |
| **输出** | 可查询的可信引用、按角色组装的 Context Pack、当前 E–C–H 视图、失效通知、Checkpoint |
| **不能做** | 因多个 Agent 重复引用 Evidence 就增加“真实性权重”；自动推断因果边一定为 TRUE；用新状态覆盖历史证据 |

---

## 8. 角色 G：Predicate Registry、Verification Runtime 与 Checker——局部确定性事实判断的可信边界

### 8.1 总述

**在解决什么问题？** Agent 能提出任意网络命题，但并非所有命题在现有模型和 Evidence 下都能被可靠判断；如何让 BGP、VRRP、OSPF、EVPN 等协议扩展不破坏统一验证流程？

**一句话解决方法**：**用类型化对象 Schema、Predicate 和 Evidence Requirement Contract 声明可验证能力；由协议无关 Runtime 调度受支持 Checker，在适用证据上输出 TRUE/FALSE/UNKNOWN/INCONSISTENT 及其依据。**

这组是三个相互协作的**确定性组件**，不是三位新 Agent。

### 8.2 Registry：声明“能够检查什么”，不选择“值不值得查”

\[
\mathcal R_P=(\mathcal S_O,\mathcal S_P,\Gamma,\mathcal K_{chk})
\]

| 注册部分 | 求解对象 | 新协议扩展点 |
|---|---|---|
| `Object Schema` `\mathcal S_O` | 对象身份、属性类型、值域、语义来源 | IS-IS/EVPN 对象及其身份定义 |
| `Predicate Catalog` `\mathcal S_P` | 哪些算子和参数组合是合法的 | Core Operator 与领域语义谓词 |
| `Evidence Requirement` `\Gamma` | 何种证据足以支持正向/反向判断 | 需求的条件性、替代来源、分阶段发现 |
| `Checker Catalog` `\mathcal K_{chk}` | 具体由哪个 Checker/Backend 验证、版本覆盖多少 | 新插件、支持矩阵及版本测试 |

`Gateway Capability Registry` 回答“设备能读什么”，`Predicate Registry` 回答“可以可靠检验什么”，不要合并。

### 8.3 Verification Runtime：只调度和约束，不硬编码协议逻辑

对于 Atomic Claim：

\[
p=(\psi,x,a,\sigma,\epsilon)
\]

其中 `\psi` 为谓词，`x` 为对象，`a` 为参数，`\sigma` 为作用域，`\epsilon` 为肯定/否定方向。具体检查上下文：

\[
\chi=(\tau^{target},\nu^{target},\mu)
\]

包含目标时间/版本和 Checker/模型条件。Runtime 需要固定以下步骤：

1. **Schema & Type Validation**：无效字段、对象身份或参数类型要反馈结构化错误，不能虚构命题真值。
2. **Checker Capability Resolution**：检查插件是否支持当前对象、厂商/版本、数据模型。
3. **Evidence Requirement Planning**：得到正向/反向的充分证据条件、替代路径、当前缺口。
4. **Evidence Preparation**：筛选 Scope、Coverage、Provenance、时间/版本兼容的材料。
5. **Checker Evaluation**：执行受支持的确定性比较/策略语义/模型查询。
6. **Finding Finalization**：持久化 Truth、检查器版本、证据正反依据、未知原因和适用条件。

### 8.4 Checker：验证一个命题，不验证整体根因

建议使用通用算子 `EXISTS / EQUALS / IN_SET / RELATION_EXISTS / COMPARE` 来处理已规范化、受支持的属性/集合；策略行为、下一跳递归、二层/三层可达性等使用领域语义后端。

对于正向和反向证明条件，不能一概要求完整全量数据。例如：

- 部分路由表出现目标前缀 → 可以成为存在性的正向见证；
- 部分路由表未出现目标前缀 → 不能据此得到不存在；
- 完整且语义适用的精确范围查询未发现对象 → 可以在其封闭世界契约内提供否定依据。

多 Evidence 结合前必须检查语义、对象和时间兼容性；**不同 Epoch 不简单最新优先；同 Epoch 的相反字符串不直接等于 INCONSISTENT**。

当正反证明条件分别满足时，可采用局部四值聚合：

| 可接受正向依据 | 可接受反向依据 | Truth |
|---|---|---|
| 1 | 0 | `TRUE` |
| 0 | 1 | `FALSE` |
| 0 | 0 | `UNKNOWN` |
| 1 | 1 | `INCONSISTENT` |

结果要区分 `predicate_truth` 与 `assertion_truth`：例如断言“目标路由不存在”，基础 `EXISTS` 为 FALSE 时，否定式 Claim 的断言真值是 TRUE。

### 8.5 反馈边界：UNKNOWN 不是失败，而是受限知识声明

- `MISSING_FACTS`：缺少满足证明条件的事实；
- `PARTIAL_COVERAGE`：当前未覆盖否定判断需要的范围；
- `EPOCH_COMPATIBILITY_UNKNOWN`：无法确认多次观测可联合；
- `UNSUPPORTED_SEMANTICS`：当前网络模型/Checker 不支持；
- `SCHEMA_VALIDATION_ERROR`：命题本身不合法，需 Agent 修订；
- `EXECUTION_ERROR`：执行/后端失败，不是网络命题 FALSE。

以上是建议的原因类别，不需全部加入 `Truth` 枚举；有些属于验证调用失败，应与 Finding 语义区分。

### 8.6 对上游的交付与限制

| 项目 | 内容 |
|---|---|
| **输入** | 合法 Atomic Claim、目标 Evaluation Context、受限 EvidencePool、已注册 Checker 与网络模型 |
| **输出** | `VerificationFinding` 或结构化验证错误；包含可追溯 Evidence/Checker/模型版本、MissingFacts/UnresolvedReason |
| **交给谁** | Verification Subagent 汇总报告；E–C–H 投影可信 `EVALUATED_BY / GROUNDED_IN`；General Diagnosis 消费报告 |
| **不可执行** | 自主选择根因、将 Hypothesis 判为全局 VERIFIED、未经委派读取新设备数据、修改网络配置 |

---
## 9. 把所有角色串成一个 RCA：跨角色工作协议

### 9.1 一轮 RCA 不等于一次工具调用，而是一次“诊断问题的更新”

```mermaid
sequenceDiagram
    autonumber
    actor U as 用户
    participant H as Host/Case Runtime
    participant S as Scoping
    participant G as General Diagnosis
    participant V as Verification Subagent
    participant R as Registry/Runtime/Checker
    participant L as Gateway + Evidence Ledger
    participant X as E–C–H / Context
    U->>H: 报告症状 u
    H->>S: 初始化 K 与允许的 Scope
    S->>L: 按需探索相关设备与依赖
    L-->>S: Observation/Evidence + Coverage
    S-->>H: ScopeView / PartialTopology / Unknowns
    H->>X: 更新网络上下文视图
    H->>G: 本轮 Context Pack
    G->>G: 生成/修订 H，建立解释子图并比较
    G-->>H: Verification Goal + 决策价值
    H->>V: 派发有界验证任务
    V->>R: Atomic Claims + Schema/Requirement
    R-->>V: 可用 Checker、证据条件与缺口
    opt 现有 Evidence 不足且取证有价值
        V->>L: 选择合法只读 Query
        L-->>V: Observation + EvidenceRefs
    end
    V->>R: 在适用证据上执行检查
    R-->>V: Finding + Truth + MissingFacts
    V-->>H: Verification Report
    H->>X: 持久化 Finding 与依据投影
    H->>G: 反馈当前 Finding / Contradictions / Unknowns
    G->>G: 修订因果解释与关键未知
    G-->>H: CONTINUE / CONCLUDE / ABSTAIN 提议
    alt CONTINUE：Scope Pivot
        H->>S: 有证据依赖的扩缩范围请求
    else CONTINUE：Targeted Verification
        H->>V: 新 Verification Goal
    else CONCLUDE 或 ABSTAIN
        H->>H: 检查证据版本、权限和决策契约
        H-->>U: 对外诊断结果 / 状态与说明
    end
```

**核心协议**：

1. **General Diagnosis 为验证提出原因和目的**：不直接下发一组必须全部完成的 Atomic Claims。
2. **Verification Subagent 为可执行验证负责**：不负责最终根因解释。
3. **Runtime/Checker 为局部真值负责**：仅在支持范围内签发可信 Finding。
4. **Host 为状态一致性负责**：每次新 Finding、反证或失效必须可追溯并反馈给 General Diagnosis。
5. **L5 决策由 General Diagnosis 提议、Host 正式提交**：`CONCLUDE` 不能跳过检查；`ABSTAIN` 不是“选一个看起来最合理的猜测”。

### 9.2 每种状态变化由谁触发谁？

| 触发事件 | 受影响的状态 | 首先通知/处理 | 可能的下一步 |
|---|---|---|---|
| 用户新症状或追加约束 | `K_t`、`\rho_t` | Host + Scoping | General Diagnosis 重新解释诊断目标 |
| 发现新的拓扑依赖 | `\widehat T_t`、`\rho_t` | Scoping / Host | General Diagnosis 修订候选与验证目标 |
| 收到新 Evidence | `\mathcal E_t` | Evidence Ledger | 若被用于当前 Claim，则 Runtime 重评或继续验证 |
| 收到可靠 Finding | `\mathcal F_t`、`G_t^D` | Runtime → Host | **必须触发 General Diagnosis 解释更新** |
| Finding 受版本变化影响 | 有效 Findings 集、依赖解释边 | Ledger / Host | 提示 General Diagnosis 重新审视当前结论 |
| 验证目标被硬性阻塞 | 当前 Obligation / Unknown | Verification Subagent | 向 General Diagnosis 报告，考虑转向 |
| 竞争解释出现决定性反证 | Hypothesis Assessment | General Diagnosis | 修订假设、Scope 或下一项 Verification Goal |
| 配置级根因解释达到充分性 | `DecisionReady` | General Diagnosis | Host 审核 CONCLUDE |
| 无合理行动且仍不充分 | `DecisionReady=false` | General Diagnosis | Host 提交 ABSTAIN |

**“必须反馈”不等于“每份 Finding 都单独唤醒一次大模型”**：Host 可以在同一个有界 Verification Task 完成后批量反馈；关键是避免主 Agent 因缺少新结果而在旧事实基础上重复推理。

### 9.3 角色交接的最小结构化工件

| 交接方向 | 最小工件 | 必须表达的语义 |
|---|---|---|
| Host → Scoping | `ScopingTask` | 症状种子、允许/禁止范围、预算、发现目标 |
| Scoping → Host/General | `ScopeView` | 已知对象/依赖、来源、未知边界、扩缩理由 |
| Host → General | `DiagnosisContextPack` | 任务、候选、最新适用 Finding、关键反证、相关拓扑、剩余预算 |
| General → Host/Verifier | `VerificationGoal` | 问题、竞争解释、关键未知、允许 Scope、各结果的诊断意义 |
| Verifier → Runtime | `AtomicClaim + EvaluationContext` | 规范化谓词、对象与参数、目标时间/版本、断言方向 |
| Registry → Verifier | `EvidenceRequirementPlan` | TRUE/FALSE 的充分条件、替代与条件性材料、未知绑定 |
| Gateway → Ledger | `ObservationRecord` | 原始返回、目标、执行状态、采集时间、来源 |
| Ledger → Runtime | `EvidenceRef/Span + Context` | 内容选择器、来源、Coverage、版本与有效性 |
| Runtime → Verifier | `VerificationFinding` | 可信真值、正反依据、模型版本、缺口/原因 |
| Verifier → General | `VerificationReport` | 关键 Finding、阻塞、未知、有效性边界、是否回答 Goal |
| General → Host | `DiagnosisDecisionProposal` | CONTINUE/CONCLUDE/ABSTAIN、解释引用、锚点、反证与停止/继续理由 |
| Host → 修复接口（后续） | `DiagnosisResult` | 配置级故障锚点及机制、证据与版本、残余未知、非配置故障说明 |

以上均为**逻辑契约名**，并非要求新增同名 Python 文件或类。接口正式落地之前应先与已有 `Case`、`TaskContract`、`Claim`、`VerificationReport`、`ReasoningState`、`EvidenceRef` 类型核对。

---

## 10. 端到端案例一：VRRP Dual-Master 的每个角色如何思考？

> **案例性质**：以下除用户症状之外的查询结果均为**假设性的流程示范**，用来解释角色职责，而不是当前设备的实际故障结论。

### 10.1 用户仅给出症状

用户报告：`Core_SW_01` 与 `Core_SW_02` 的 `Vlanif120` 出现 VRRP Dual-Master。

**Host**：建立 Case，解析设备、接口、症状和任何外部限制。配置级 RCA 为内部默认目标；当前问句**不是已经验证的双主事实**。

**Scoping**：识别两个核心设备、Vlanif120、VRRP 相关实例和可能的 VLAN 120 逻辑/物理承载；发现相关 VRID、Trunk、邻居和配置引用；不得超出设备排除限制。

**General Diagnosis**：形成几个不同的解释方向，例如 VLAN 承载异常、VRRP 实例关键参数错配或其他影响控制报文的条件。其目标不是从关键词直接猜端口，而是提出各方向的可观察预测。

### 10.2 先获得第一批验证事实

**General Diagnosis 提出 Goal**：

> 确认两个相关 VRRP 实例的实际身份、状态及其通信依赖，并寻找可以区分 VLAN 承载问题与实例参数错配的关键事实。

**Hypothesis Verification Subagent**：将 Goal 拆解成对象发现、当前状态、实例配置、相邻 VLAN/Trunk 相关 Claims；根据必要先后确定工具顺序。未知 VRID 时先发现实例，不应猜测主键。

**Gateway/L2**：读取状态和相关配置，记录观察时刻、数据是否完整、设备版本和各自 Scope。对于两台设备异步得到的 Master 状态，不能没有同步依据就宣称“同一瞬间双主已严格证明”。

**Checker/L3**：在支持的条件下判断“指定 VRRP 实例是否 MASTER”“相关端口是否允许 VLAN 120”等具体 Claim；不检查“为什么出现双主”这一整体根因。

### 10.3 假设出现一个配置异常

假设取得两项 Finding：

- `P1 = TRUE`：某个 Trunk 没有允许 VLAN 120；
- `P2 = UNKNOWN`：该 Trunk 是否是两个 VRRP 实例通告所依赖的必要路径。

此时：

- **Runtime** 只证明 P1，并清楚说明 P2 的未知原因；
- **Verification Subagent** 判断能否合法查询 P2 所需拓扑/转发信息，返回结果和阻塞；
- **General Diagnosis** 认为“VLAN 配置问题导致双主”的机制仍是 `INCOMPLETE`，不会因为 P1 为 TRUE 就直接定根因；
- **Scoping** 若发现新的路径依赖，扩展至相关链路；如果 P2 被可靠反驳，则回到 General Diagnosis 修订具体 H1。

```mermaid
flowchart LR
    P1["配置 Claim P1\nTrunk 未允许 VLAN120\nTRUE"] --> R["因果缺口 P2\n是否必要通信路径？\nUNKNOWN"]
    R --> B["报文传递受阻\n条件性推断"]
    B --> S["用户报告的 Dual-Master"]
    H["H1: VLAN 承载导致双主"] -. "General Diagnosis 声明" .-> R
    V["Verification Goal"] -. "针对关键缺口" .-> R
```

只有当具体故障锚点、该配置的实际效应及其与症状的关键机制都获得足够依据，并处理可能改变配置级结论的竞争解释时，General Diagnosis 才提议 `CONCLUDE`；若依赖链仍可调查则 `CONTINUE`；若已无可行路径但证据不足则 `ABSTAIN`。

---

## 11. 端到端案例二：BGP Import Policy 路由缺失——跨角色边界为何重要？

> **场景依据**：此处围绕已讨论的受控 F1 场景展开：CE 存在入方向 `FROM-ISP deny 5` 过滤目标 `10.10.10.0/24` 的配置，ISP Loc-RIB 存在该路由。具体 RCA 是否已充分结案，仍需按各证据条件判断；此处不把 ISP Loc-RIB 存在等价成 ISP 已向 CE 通告。

### 11.1 谁提出问题，谁检验事实？

**General Diagnosis**：面对“CE 缺失目标路由”的症状，可提出：

- H1：上游没有通告目标前缀；
- H2：CE 入方向策略拒绝目标前缀；
- H3：CE 收到但后续路由安装/下一跳处理出现问题。

这三种解释在初始阶段都可能合理，不能只凭 CE 没有路由就确定 H2。

**Verification Goal**：

> 判断目标路由在“上游存在 → 实际通告 → CE 接收/入方向策略 → CE Loc-RIB”各阶段中，哪一关键转换与已观察症状不一致，并区分输入缺失、策略拒绝和后续处理问题。

**Verification Subagent**：先检查已有的 ISP 与 CE 证据，明确各表与方向语义；发现 CE 邻居身份和实际绑定策略；不把邻居状态查询误用成发现工具。围绕绑定与策略匹配生成 Atomic Claims；必要时由 Checker 对策略行为做条件性模型分析。

**Runtime/Checker**：分别验证“目标前缀存在于 ISP Loc-RIB”“相关入方向 Policy 被绑定”“给定输入路由匹配规则并被拒绝”“CE 指定表内是否存在目标前缀”。若精确路由查询返回空对象但工具/Parser 不能证明负向覆盖，必须保留 `UNKNOWN`。

### 11.2 为什么“找到 deny 5”还不能自动结案？

- 找到 `route-map FROM-ISP deny 5` 是一条配置事实；
- 它是否绑定到相关 Peer 的入方向是另一条事实；
- 目标路由在实际输入属性条件下是否命中 `deny 5` 是策略语义判断；
- 在当前运行状态下该策略行为能否解释症状，还涉及相关路由实际通告/接收等前提与观察时间；
- 该过滤是否属于**错误配置**，还需要任务意图或可靠的预期行为依据。

**General Diagnosis** 应将这些差别写成机制解释中的已验证节点与未知因果连接，选择关键缺口继续验证，而不是将“配置存在”直接转为“根因已证实”。

### 11.3 关键反馈与失败隔离

假设 Subagent 发现：

- ISP Loc-RIB 包含目标前缀：`TRUE`；
- “ISP 已向 CE 通告前缀”：由于查询能力限制 `UNKNOWN`；
- CE Import Policy 具体匹配：部分条件可以由语义 Checker 计算，其他条件仍缺失。

**Verifier** 返回各自的 Finding、Scope 和 MissingFacts；**Host** 把反馈提交进 Case 状态并再次唤醒 General Diagnosis；**General Diagnosis** 决定优先补全哪个转换条件，是否调整 H1/H2/H3 的优先级，以及是否已有证据足以配置级定位。

这是我们要避免的失败模式：**Verifier 已经发现新事实，General Diagnosis 却未得到反馈，下一轮重复从旧的候选假设出发，直到工具预算耗尽。**

---

## 12. 角色视角下的三种终止：验证任务停止、诊断结案、诊断弃权

### 12.1 验证任务局部停止（Verification Subagent）

可能因为：Goal 已解答、决定性反证出现、没有新的可行证据路径、预算或权限阻塞。返回完整 Report，即使某些 Obligation 未被清空也允许停止。**不自动终止 Case。**

### 12.2 诊断结案（General Diagnosis → Host）

\[
\operatorname{DecisionReady}(\mathcal H^*,D_t,K_t;G_{\mathrm{RCA}})
\]

- `\mathcal H^*`：拟接受的根因集合，支持独立多故障或联合机制；
- `D_t`：当前诊断逻辑状态；`K_t`：任务、授权、输出等约束；`G_RCA`：默认配置级因果定位目标。

概念上应满足：

1. **Causal Adequacy**：能够合理解释目标症状，且关键机制关系没有致命缺口；
2. **Evidence Grounding**：必要事实有当前有效、适用的可信 Finding；
3. **Root-Cause Localization**：对配置故障定位到具体故障配置锚点与作用机制；对于已确认的非配置故障，则是对应的具体根因；
4. **Contradiction Handling**：没有尚未处理的决定性反证；
5. **Decision-Relevant Alternatives**：重要替代解释已经处理到不改变当前配置级根因接受决策，**不要求形式化证明唯一解**。

因果充分性和竞争解释处理由 General Diagnosis 给出结构化评估；Host 负责证据引用有效性、权限、版本和状态提交等硬约束，不能用数据字段检查替代因果推理。

### 12.3 三态决策

\[
\boxed{
 d_t=\begin{cases}
 \mathrm{CONCLUDE},&\operatorname{DecisionReady}(\mathcal H^*,D_t,K_t;G_{\mathrm{RCA}}),\\
 \mathrm{CONTINUE},&\neg\operatorname{DecisionReady}\land
 \mathcal V_t^{useful}\neq\varnothing,\\
 \mathrm{ABSTAIN},&\text{otherwise.}
 \end{cases}}
\]

这里 `\mathcal V_t^{useful}` 是**授权、预算可行且能实质改变 RCA 判断或缩小具体定位**的下一步调查目标集合，不是“还有命令可以执行”的工具目录。

| 结果 | 谁决定 | 必须提供什么 |
|---|---|---|
| `CONTINUE` | General Diagnosis 提议，Host 调度 | 下一目标、期望消除的未知、Scope/预算约束、不同结果的决策意义 |
| `CONCLUDE` | General Diagnosis 提议，Host 校验并提交 | 具体 Fault Anchor、解释子图、适用 Finding、相关模型/版本、竞争解释处理 |
| `ABSTAIN` | General Diagnosis 提议，Host 提交 | 最具体可信的部分定位、剩余候选、关键未知、阻塞或无进展原因 |

`ABSTAIN` 不等于完全没有诊断成果，也不允许在输出格式不支持弃权时随意编造一个确定故障标签；对外格式由 Host 另行投影，内部决策状态必须真实保留。

---
## 13. 以角色为单位安排后续完善工作：先闭环，再增强智能

这一部分回答“各角色究竟还需要补齐什么能力”，是**目标工程路线**，不是对当前仓库全部功能状态的验证性审计。原则是：优先让一条真实 Case 在新 Evidence 到来后能够正确改变 RCA 判断；其次提高定向验证质量；最后丰富不同协议与跨设备语义能力。

### 13.1 P0：打通最小可信闭环（最高优先级）

| 角色 | 必须先完成的能力 | 验收重点 |
|---|---|---|
| **Host / Case Runtime** | `VerificationGoal` 委派与 `VerificationReport` 回流；稳定 Case/Claim/Obligation/Finding 身份；Agent 决策与权威提交分离 | 得到新 Finding 后主 Agent 重新评估，而非继续使用旧 Hypothesis |
| **General Diagnosis** | 可结构化表达候选机制、重要反证、下一项 Goal、不同结果的诊断影响；明确 CONCLUDE/ABSTAIN 提议 | 说明“为什么查这一项”和“结果会怎样改变根因判断” |
| **Verification Subagent** | 规范化 Atomic Claim、必要参数发现、合理的任务依赖、UNKNOWN/MissingFacts 反馈 | 不猜 peer，不把 `{}` 当可靠路由缺失，不强制清空 DAG |
| **Gateway + L2** | 读操作能力与参数契约一致；错误状态、Coverage/Completeness、时间/版本及 Evidence ID 正确记录 | 工具失败不产生网络事实；负证据必须满足覆盖契约 |
| **Runtime / Checker** | 断言正负极性、当前适用版本、条件性正反证明、可信 Finding 统一输出 | `EXISTS` 为 FALSE 时，`NOT EXISTS` Claim 可为 TRUE；UNKNOWN 不被升级 |
| **Shared State** | Evidence/Finding 到 Case Claim 的正确映射；E–C–H 基础引用及可信来源 | 相同 Claim 跨验证任务身份不变；Agent 无权伪造 VERIFIED |

**P0 的验收不是“完成所有模块的豪华设计”，而是确认一个具体故障可以从症状、候选假设、关键验证、可信反馈走到新的根因解释，并作出有依据的继续/结案/弃权决策。**

### 13.2 P1：让角色真正具备自适应 RCA 能力

| 角色 | 重点完善的推理/控制能力 | 结果 |
|---|---|---|
| General Diagnosis | 因果解释子图、八维解释力档案、竞争解释比较、决定性反证识别 | 选择有鉴别力的 Goal，而非堆叠检查项 |
| Scoping | 根据新解释缺口动态发现拓扑和配置依赖、缩小/扩大范围 | 从症状设备定位到相关路径及具体配置对象 |
| Verification Subagent | 条件性 Evidence Requirement、多阶段对象发现、替代观测路径、提前终止 | 少调用工具，清楚解释 UNKNOWN |
| Context Manager | 以 Goal 为中心提供有界 Context Pack 和结构化 Checkpoint | 多轮与长上下文下不丢失重要反证与历史 |
| E–C–H 视图 | 共享证据 Lineage、因果边来源、反证和修订关系 | 解释可信且可回溯，不用多张图竞争真值 |
| Host | 事件驱动的失效通知与部分结果回传 | 状态翻转后旧 Finding 不继续支持当前结论 |

### 13.3 P2：协议扩展与可靠性评价

| 方向 | 扩展策略 | 评价重点 |
|---|---|---|
| 协议覆盖 | 新 Object Schema + Adapter/Parser + 受支持 Semantic Checker；Runtime 核心尽量不变 | 新协议可插拔接入，真实值域/身份正确 |
| 正反裁决 | 完整性契约、部分观察、跨 Epoch 兼容与多源冲突处理 | 不因“未查到”推断不存在，不因不同时间状态产生伪冲突 |
| RCA 质量 | 配置级 Fault Anchor 与因果机制分别评估 | 找到异常配置不等于找到根因 |
| 验证效率 | 关注工具数、总时间、无价值重复查询、每次 Goal 的诊断增量 | 在不损失关键正确性的条件下减少 Over-Verification |
| 安全与弃权 | 权限不足、模型缺失、状态变化、含糊意图、非配置故障 | 不能可靠结案时给出有信息量的 ABSTAIN |

### 13.4 不应该被当前设计诱导出来的错误实现方向

- **不新增 RCA Judge Agent**：目前 Explanation Assessment 与 L5 决策提议属于 General Diagnosis；Host 保留可检查的安全与状态门控即可。
- **不让 Verification Subagent 自动闭合所有 Obligation**：验证需求服务于 RCA 决策，不能成为穷举式 SOP。
- **不让 Predicate Registry 决定诊断优先级**：Registry 声明能力和证明条件，不判断哪个根因最值得追查。
- **不把 E–C–H 设计成一套独立真值数据库**：它关联权威 Evidence/Finding 与 Agent 推理图；不取代现有执行 DAG 和 Trace。
- **不靠 Prompt 掩盖程序契约错误**：如果工具要求 `peer`，提示词不能宣称可省略；如果 Runtime 无负证据覆盖，提示词不能强行要求判断缺失路由为 FALSE。
- **不把配置级诊断与修复准备度合并**：RCA 已结案后仍可能因意图、保护业务、影响分析或状态时效不足而暂不能修复。

---

## 14. 角色级验收场景与不变量

| 测试场景 | 应表现出的角色协作行为 | 必须避免的错误 |
|---|---|---|
| 用户只描述双主，没有 VRID | Scoping/Verifier 先发现相关实例；General Diagnosis 保持初始症状为报告线索 | LLM 猜 VRID，把报告当成已验证状态 |
| 用户禁止调查某设备 | Host 限权；Scoping 说明未知依赖，尝试其他授权观测 | 为了获取证据绕过限制 |
| 分页截断的路由表未出现目标前缀 | L2 标记部分 Coverage；Checker 返回 UNKNOWN，Verifier 寻找可行替代 | 返回 FALSE 并声称路由不存在 |
| 部分路由表明确包含目标前缀 | Checker 在正确 Scope 下允许正向见证 | 因整个表不完整而一律跳过所有验证 |
| 找到 Route-map，但绑定方向未知 | General Diagnosis 把策略应用写成关键未知；Verifier 查绑定 | 把配置存在直接等同于策略实际拒绝 |
| ISP Loc-RIB 有目标前缀 | Verifier 报告指定表路由存在；General Diagnosis 判断后续是否检查通告路径 | 自动推出 ISP 已向 CE 通告 |
| 某个必要因果前提被明确反驳 | General Diagnosis 修改/撤回相应具体解释 | 把支持票数叠加到足以抵消反证 |
| 工具持续 UNSUPPORTED | Verifier 停止当前路径并反馈；General Diagnosis 决定替代验证或 Pivot | 无限重试、把阻塞当根因被反驳 |
| 运行状态变更导致 Evidence 失效 | Ledger/Host 将受影响 Finding 从当前适用视图撤出，并促使重评 | 靠历史 TRUE 继续结案当前故障 |
| 仅定位到 BGP 协议阶段、仍可查配置 | General Diagnosis 继续配置级定位 | 因用户没有要求配置级就提前 CONCLUDE |
| 已获得配置项与可信机制，且剩余检查无实质决策价值 | General Diagnosis 提议 CONCLUDE，Host 校验提交 | 为达到“全量验证”继续耗尽预算 |
| 当前仅有部分可信定位、关键设备不可读 | General Diagnosis 提议 ABSTAIN，Host 保留已知事实与未知 | 把最高排序的猜测当最终根因 |
| 多个独立故障共同解释多个症状 | General Diagnosis 使用多个解释的集合，Verifier 分别验证关键事实 | 强迫寻找一个万能单根因 |

### 14.1 建议固定的角色边界不变量

1. **User Reports ≠ Trusted Network Evidence**：用户症状是起点，不是设备实况的自动证明。
2. **Reasoning Authority ≠ Verification Authority**：General Diagnosis 的因果判断与 Runtime 的 Claim 真值分离。
3. **Verification Blocked ≠ Hypothesis Refuted**：工具失败或证据不够不能冒充反证。
4. **Finding.TRUE ≠ Root Cause Proven**：局部命题成立不自动证明完整因果机制。
5. **No Unsupported Negative Evidence**：负向不存在判断必须满足封闭世界/等效覆盖契约。
6. **No Unbounded Search**：拓扑扩展、证据补齐、反复验证都要有明确 RCA 决策价值。
7. **No Direct Agent Handoff or Unauthorized Mutation**：角色请求经 Host 授权调度；诊断只读，不修改网络。
8. **Distinct Identities and Graph Semantics**：Case Claim、计划 Predicate、Obligation、Finding、Evidence 身份分离，三张图职责分离。
9. **Feedback Must Reach RCA Owner**：重要新 Finding、反证、失效、受阻反馈最终必须可被 General Diagnosis 消费。
10. **Default Configuration-Level RCA**：外部输出格式不能降低内部根因定位目标；非配置故障不得强制伪造配置错误。
11. **Decision Proposal ≠ Committed Case Result**：Agent 提议由 Host 进行硬约束与版本检查并提交。
12. **Diagnosis Ready ≠ Repair Ready**：诊断交付的是根因依据，不是立即安全执行补丁的授权。

---

## 15. 从角色视角看，我们真正设计出了一套什么机制？

把所有角色压缩成四句话：

**General Diagnosis 决定为什么查与是否够了。** 它使用协议知识、当前 Evidence 和 E–C–H 因果解释，在多种候选根因中识别最关键的未知，并判断新的事实怎样改变根因解释。

**Scoping 和 Hypothesis Verification Subagent 决定调查哪里、怎样查到。** 前者依据网络依赖扩大或缩小调查域，后者围绕 Verification Goal 组织可检验 Claims、按需取证、处理阻塞和提前停止。

**Gateway、Evidence Ledger、Predicate Registry、Verification Runtime 与 Checker 保障局部事实不被猜测替代。** 它们通过来源、Coverage、Epoch、Schema 和语义契约，明确哪些网络命题可以得到可信 TRUE/FALSE，哪些只能是 UNKNOWN 或存在冲突。

**Host/Case Runtime 保障整个循环可控且不断推进。** 它连接各角色的输入输出，维护身份与状态一致性，把 Verification Report 回传主诊断 Agent，并对最终 CONTINUE/CONCLUDE/ABSTAIN 提议进行授权与提交。

于是全局 RCA 可以抽象为：

\[
\boxed{
\text{Reported Symptom}
\xrightarrow{\text{Scope + Hypothesize}}
\text{Causal Candidates}
\xrightarrow{\text{Targeted Verification}}
\text{Grounded Findings}
\xrightarrow{\text{Explanation Revision}}
\text{Configuration-Level RCA Decision}
}
\]

**这不是“很多 Agent 一起查日志”，而是“一个主推理者在可信局部验证约束下不断修订因果解释，由有界辅助角色按需提供网络上下文与验证信息”的自主 RCA 闭环。**

---

## 附：与当前资料的关系

- **《anthill：L1–L5 诊断模型与端到端流程设计》**：提供公式、对象、图和五层逻辑定义；本文从实际承担这些责任的角色重新组织。
- **当前 `diagnosis.md`**：已包含证据意识、渐进式定位、目的驱动探索、可证伪 Hypothesis、配置语义与因果区别，以及 Host 的权威决策限制；本文件提出的结构化 Goal、Explanation Assessment 和 Decision Proposal 是后续目标接口，需先与 Runtime 对齐再修改 Prompt。
- **《架构定位梳理》**：用于校对 Claim 稳定身份、Finding 与 Agent 认知状态分离、E–C–H 与原有 Obligation/Trace 两张图的边界；本文不主张合并三套不同职责的图，也不修改既有 `ClaimType`/`Truth` 的意义。

> **最终设计原则**：**用户描述症状；General Diagnosis 负责根因解释及决策；Scoping 和 Verification Subagent 负责高价值调查；确定性服务负责局部事实可靠性；Host 负责闭环与权威状态。默认目标是有证据支撑的配置级因果定位。**
