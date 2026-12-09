# Anthill GDA–HVA Cognitive Collaboration Specification

> 编号：04 · 版本：v1.0 · 状态：目标规格，待用户审阅确认
> 日期：2026-12-07
> 上位规范：`Anthill_Agent_Harness_Architecture_Specification.md`（00）
> 前置规范：01 Workbench and Context Lifecycle、02 Knowledge Access and Reference Semantics、03 Cognitive Primitives and Function Calling
> 后续规范：05 Diagnostic Response and Termination
> **本文定义目标协作契约，不是源码整改计划，不授权修改生产代码、Prompt、AGENTS.md、预算或运行付费实验。**

---

## 0. 摘要与规范边界

Anthill 的研究核心并非让多个 LLM 相互发送消息，而是将故障解释的生成、独立调查与全局认识修订分离，并利用共享 E–C–H Graph 保留能够服务后续诊断的认识。GDA 负责提出可能解释症状的机制、选择有价值的验证问题、消费反馈并进行全局综合；HVA 负责受委派命题的自主调查与独立评价；Host 负责身份、授权、执行、资源、真实交付与准入，不裁决开放式因果判断。

C6-A 的三次真实运行已经显示：合法假设的创建并不意味着验证可以启动，验证启动也不意味着能够形成独立报告，报告形成更不意味着 GDA 能够正确消费它。目标是打通完整认知闭环，而不是单独提高 `verify` 调用成功率或 REPORT 数量。

本文确定 Goal、Assignment、Investigation、REPORT、反馈及复用的正式逻辑语义。Workbench 物理消息组织由 01 定义；身份解析、实际交付及 Receipt 由 02 定义；工具参数、批次、统一执行反馈由 03 定义；最终诊断产物与 Case 停止由 05 定义。本文给出的 YAML 是规范性逻辑字段或明确标注的示例，不要求直接成为 SQLite 表、Pydantic 类型或一组新增模块。

### 0.1 核心决策索引

| 编号 | 决策 |
|---|---|
| V01 | Goal 是 GDA 的认知委派；调查策略属于 HVA；Assignment 是 Host 执行授权记录，不是调查剧本。 |
| V02 | 采用 H 驱动的命题入口；局部问题可以关联多个已提交 H；验证对象/覆盖与认知目的分离，不强制竞争假设数量。 |
| V03 | 每个被接受的 Goal 必须实际派发 HVA 或留下明确 BLOCKED；接受、签发、启动、报告保存、交付分别审计。 |
| V04 | 保留 REQUEST / REPORT / HANDOFF 逻辑原语；目标默认沿用现有同步等待式委派与原生 asyncio，不引入新编排框架。 |
| V05 | 分离归因范围、候选故障对象、调查起点、HVA 实际调查范围和 Case 可读范围；正常授权内直接只读执行。 |
| V06 | HVA 开场获命题、获准目录、相关结构和少量预览；自行决定材料与命令，不继承 GDA Receipt、不默认复制全部原文。 |
| V07 | 每个 Assignment 最多一份正式 REPORT，内含按目标、实际覆盖、版本绑定的评价条目；不新增 Assessment 对象或独立生命周期。 |
| V08 | 执行结果与四值认识评价正交；只有真实 HVA 提交并合法保存的 REPORT 才是独立评价，Host 状态不得伪造报告。 |
| V09 | 全机制独立评价不能由局部评价、普通支持边或 GDA 自身判断代替；保留现有完整 RCA 对 COMPLETED、SUPPORTED、适用性及反证处理的保护。 |
| V10 | GDA 明确消费适用报告；HVA 不覆盖 H 全局综合状态；Host 只显示评价差异与机械准入状态。 |
| V11 | 报告可按实际版本、范围、材料闭包和用途复用；不强制重复物理读取；重大变化不得静默重绑。 |
| V12 | 后来有效完整 REFUTED 不得被旧 SUPPORTED 绕过；重新支持必须明确处理适用反证并留下真实复核依据。 |
| V13 | 首交接 Read Gate 退出目标默认；从 Case 启动保障 HVA 与最终收尾资源；不改变全案总预算，不以首次 H 为触发条件。 |
| V14 | 失败、中断与重派发必须保留真实已完成材料和认识；不重复执行不明操作、不冒充独立评价、不新增 Manager/认知状态机。 |

### 0.2 规范用语与决策权限

MUST 表示目标实现必须满足，MUST NOT 表示禁止，SHOULD 表示默认设计、如有必要偏离须明确说明。本文内的具体选择（如单报告多条目、初始授权核定、租约释放策略）是本次在此前冻结原则下作出的目标契约选择，需审阅；不得当成当前实现事实。

本规格不改变 00 §9.2 的完整 RCA 门槛，不修改 02 的直接引用与间接闭包语义，不将 03 的参数减负变成 Host 代做认知。不恢复已经退出的 Assessment、Question、Finding、内部 Formal Checker 或探索性 Repair。定向 Scoping 的既有消费闭包不在本文顺手删除。

---

## 1. Design Motivation：为什么需要重新定义协作接口

### 1.1 真实实验基线

依据 C6-A 报告 §4.3–4.5、§5，三次均为默认全流程真实运行，不是同一固定输入的模型随机性实验。

| 事件 | Run 01 | Run 02 | Run 03 |
|---|---|---|---|
| 合法 H | 1 | 1 | 1 |
| Goal 接受 / Assignment / HVA 启动 | 1/1/1 | 1/1/1 | 0/0/0 |
| 正式独立 REPORT | 1：PROVISIONAL / COMPLETED | 0：Host FAILED | 0 |
| GDA 消费反馈 | 实际交付报告后将 H 修订为 SUPPORTED | 实际交付失败状态 | 无 HVA 反馈 |
| 完整 RCA | 否 | 否 | 否 |
| 停止 | DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED | NO_PROGRESS | NO_PROGRESS |

Run 01：SQLite 361 接受 Goal、363–365 REQUEST/签发/启动，457 独立 REPORT，464 GDA 收到报告，467 GDA 修改 H 综合评价。报告确认重复实地址前提，但未解决广告处理机制、对侧状态及二层分割的区别。GDA 随后尝试完整结案，实际先在结案字段被拒绝；不能称此次运行已经充分测试了最终报告 gate。

Run 02：283 接受、285–287 启动，319–320 和 328–329 两次双授权申请组合被拒；336 REPORT 直接依据含未交付归一化事实，337 Host 保存 FAILED / INVALID_VERIFICATION_BATCH，另有 interaction_error=EVIDENCE_NOT_DELIVERED，无报告 ID；345 失败反馈交付 GDA。两个错误需分别可见。

Run 03：G2 事件 221 已确认完整 217 字节配置，399/447 对应 raw-cli 定位选择器仍被拒；不存在已接受 Goal，因此不是已派发任务丢失。正确修复是用途分离及一致 Locate 判定（02/03），不是删除所有引用保护。三次各自运行 Scoping，固定输入投影在预检中未稳定；不能把认知差异完全归咎于 Prompt 或模型。

### 1.2 当前实现与目标差异

以下是本次局部读到的历史源码，作为迁移依据而非全仓删除清单。

| 当前位置 | 实际职责 / 约束 | 目标 |
|---|---|---|
| `contracts/goals.py` 的 VerificationGoalProposal/Goal | 含精确 targets、cli_reads、evidence_refs、span_refs、单一 mechanism_subject/version 等 | 薄 Goal + 多目标 Host 内部绑定；命令不属于 Goal 必填 |
| `verification_runner.py:223–429` | authorize 绑定完整机制单 H、选择器、精确命令授权；execute_verification 持久化 REQUEST 并 `await work.run()` | 保留同步委派与真实签发；替换窄调查合同、恢复路径 |
| `verification_host.py` 的 permits_acquisition、grant_cli | 命令级签发/补充许可与实际执行核定 | 授权范围内直接核定只读动作；保留 Gateway 安全 |
| `verification_runner.py:794–895` prepare_report | 单 status、从 Goal 取 coverage/subject、逐项材料闭包、reviewed_report_refs | 报告按实际覆盖分项，保留真实依据、复核与执行身份 |
| `report_admission.py:119–218` | 当前性、COMPLETED、完整机制、非纯拓扑依据、交付、复核反证 | 保留保护；按报告内目标项核定而非顶层 verdict |
| `verification_runner.py:1685–1746` commit | checkpoint、报告/中断、completed_reports 与手递原文窗口 | 保留有效持久化，交付须遵守 02；不默认全量转发 |
| `case/budget.py` BudgetLedger | 分资源 reserve/commit/release，内存账本本身无并发/持久化能力 | 复用算术、Host 保障资源、明确事务与恢复 |

主要工程风险不是 GDA/HVA 没有更多角色，而是 Agent 合法认知意图被 Host 内部选择器、精确命令 grant、交付错位和批次代数阻塞。

### 1.3 成功的定义

- Execution Correctness：合法 Goal 可执行，HVA 自主只读与材料消费正确，报告持久化和交付无伪造，失败可恢复。
- Cognitive Effectiveness：GDA 选择有判别价值的问题，HVA 主动检查关键条件及反证，GDA 根据不同反馈进行合理认识修订。
- Diagnostic Quality：完整或部分诊断的正确性、粒度、依据及认识边界。

前一项可用免费集成测试；后两项需要有 ground truth 或经过验证的离线评价，不能仅凭 REPORT 数量、状态或测试通过断定。不把完成 RCA 作为所有阶段的唯一门槛，也不把形式合格的 partial 当作认知已经达标。

---

## 2. Responsibility Boundary：两个认知角色、三个协作概念

### 2.1 角色边界

| 行为 | GDA | HVA | Host |
|---|---|---|---|
| 形成全局 H、竞争机制 | 决定并提交 | 可指出潜在解释/缺口，不写全局 H | 绑定身份/版本 |
| 选择验证对象与问题 | 决定 | 可指出命题不清/不足 | 核定实际目标和授权，不选择最优命题 |
| 调查方法及先后顺序 | 可给非强制线索，可补充自身调查 | 自主决定自身调查 | 核定操作、执行、归档 |
| 增量 Claim / Relation | 有权提交 | 在 assignment 内有权提交 | 资格、真实来源、事务 |
| 全局 H 综合评价 | 独占 | 不得写入 | 不自动推断 |
| 独立 REPORT | 消费、明确采用或质疑 | 真实生产者 | 核定、保存、交付 |
| 最终诊断 | 唯一认知决定者 | 不决定 RCA | 机械准入、持久化 |
| 资源与权限 | 表达需求 | 表达需求 | 唯一执行权威 |

Scoping 保留环境发现职责，不主动写 E–C–H、不评价完整机制。HVA/GDA 可以通过真实定向发现通路补足环境知识，不把 Scoping 变成第二个 HVA。

### 2.2 Goal / Investigation / Assignment

```mermaid
flowchart TD
    G[GDA: choose question and target] --> Q[VerificationGoal]
    Q --> H[Host: bind scope and reserve resources]
    H --> A[Assignment]
    A --> V[HVA: independent investigation]
    V --> P[Shared Evidence / Topology / E-C-H]
    V --> R[REPORT: actual evaluation]
    R --> D[Host: persist and deliver]
    D --> G
    P --> G
    H --> B[Explicit BLOCKED if not executable]
    B --> G
```

| 概念 | 权威生产者 | 包含 | 不包含 |
|---|---|---|---|
| VerificationGoal | GDA 提意图，Host 绑定 | 目标、覆盖、问题、目的、理由、可选起点/提示 | 许可凭证、完整调查计划、已验证结论 |
| Investigation | HVA | 自主选择材料、命令、分析与认识提交 | GDA 必填步骤、固定协议工作流、独立任务管理系统 |
| Assignment | Host | 绑定 Goal、真实主体、实际许可范围、租约、时限、审计 | 机制真值、GDA 预写的命令剧本 |
| REPORT | HVA 提认识，Host 绑定 | 实际评价、证据作用、理由、未解与局限 | 全局 H 写入、第二套 Assessment、自动 RCA |

Investigation 是活动语义，不需要新增持久化 InvestigationPlan 对象。HVA 可以有临时推理、明确的关注点和最近活动，由 01 提供 Continuity。Host 只记录真实行动和结果。

### 2.3 保留的协作记录与唯一权威

Goal、Assignment、REPORT、已有 checkpoint 和交付记录属于协作/执行事实，不是第四知识池。E–C–H 的 E/C/H/R 仍为唯一认识图；HVA 不为每个 assignment 建一套永久 ECH，也不复制 Evidence Pool 或 Topology Pool。Assignment 的生命周期与 HVA 的认知评价不同；Host 不根据运行状态自动更新 H。

---

## 3. VerificationGoal：认知意图的正式绑定

### 3.1 对外合同（沿用 03 §7.1）

```yaml
verify:
  target_hypotheses: [H1, H2]
  coverage: premise
  purpose: distinguish
  question: "Do relevant VRRP advertisements reach the peer interface?"
  rationale: "Arrival information may distinguish address-processing failure from L2 isolation."
  focus_devices: [CORE_SW_01, CORE_SW_02]
  reference_cues: [cap_03, cap_04]
```

| 字段 | 语义 |
|---|---|
| target_hypotheses | 非空、去重、正式已提交且可合法消费的 H 列表；Host 按模型实际获得的版本绑定 |
| coverage | `premise` 或 `full_mechanism`，请求的验证覆盖，不是实际报告覆盖 |
| purpose | `confirm` / `challenge` / `distinguish`；distinguish 至少两个真实候选；其他目的无需强制两个 |
| question | 具体可调查的命题/问题；局部条件可用自然语言明确表达 |
| rationale | 该调查对当前解释的认知价值；不能替代证据 |
| focus_devices | 可选相关设备/对象提示，不构成访问许可或最终闭包 |
| reference_cues | 可选可定位材料线索；不用 Cite；不得成为封闭白名单 |

本次选择：**默认只支持关联至少一个正式 H 的 Goal。** 现有局部 Claim 或因果链条件可以在 question 中指明，并以相关 H 作为绑定；若需使用 Claim 的具体认识内容，遵守 02。暂不添加完全无 H 的 Goal 或通用 Agent 任务派发入口。已有历史非 H 目标消费者待源码差距审查，不能据此直接删除。此选择明确收敛 03 留出的局部目标开放项。

### 3.2 Coverage 与 Purpose 的正交性

| 请求覆盖 | 认知目的 | 例子 |
|---|---|---|
| premise | confirm | 两侧接口真实地址是否相同？ |
| premise | challenge | 当前配置是否实际上不允许目标 VLAN？ |
| premise | distinguish | 通告能否到达对侧，还是在处理之前丢失？ |
| full_mechanism | confirm / challenge | H1 是否足以解释任务症状？ |
| full_mechanism | distinguish | 明确要求对 H1/H2 的完整机制分别调查，而非仅获得一个区分性观测 |

目标设计允许多 H 的 Goal。`full_mechanism` 多 H 仅表示对指定候选各自请求完整覆盖，不表示一个共享结论同时证明所有 H；它可比局部判别更贵，GDA 应按问题价值决定。保留一个 H 的常规全机制路径。现有代码只接受一个 H 的 FULL_MECHANISM（见 §1.2），支持多目标须通过授权迁移，不可假装已经具备。若实际合法资源不足可明确 BLOCKED，不能静默将多目标变为只调查第一个。局部判别未覆盖完整机制时不得升级评价。

Confirm 不表示只寻找支持，challenge 不表示必须反驳，distinguish 不要求候选互斥。多个机制可能共同作用；Host 不执行自然语言等价、互斥性或最优信息增益推导。

### 3.3 Host-owned Goal 绑定

以下为逻辑记录示例（内部字段不进 Agent 工具参数）：

```yaml
goal: G1
case: case-q1-demo
producer: diagnosis.general
accepted_action: <trusted native invocation and call identity>
requested_coverage: premise
purpose: distinguish
question: <original question>
rationale: <original rationale>
targets:
  - {hypothesis: H1, mechanism_version: 1, mechanism: <bound H1>, fault_targets: [CORE_SW_01]}
  - {hypothesis: H2, mechanism_version: 1, mechanism: <bound H2>, fault_targets: [CORE_SW_01]}
parent_scope: <trusted current scope binding>
task_revision: <trusted binding>
accepted_cues: [cap_03, cap_04]
focus_devices: [CORE_SW_01, CORE_SW_02]
```

MUST 绑定每个真实目标的机制版本、实际机制与 fault_targets；保存原始 question，不以 H 文本静默覆盖用户/GDA 的具体问题。机制普通评价更新与机制版本分开（00/02）。不能把 GDA 见到的旧 H 短 ID 静默绑定到并发发生的新机制。对可合法消费、已经折叠的 H 引用不要求当前切片可见。用于认知依据的显式引用按 Cite，材料线索按 Locate。

P0-C 在接受的 Goal 中追加当前认识快照的 `hypothesis_bindings`，授权派发时再核对该绑定。完整 REPORT 仍绑定实际机制版本与覆盖范围。合法的可选 `reference_cues` 用于归档选材，HVA 的内容交付由该 Assignment 单独确认。

### 3.4 必要字段与可选提示

必要目标、覆盖、目的、问题和理由校验失败：明确 RECOVERABLE_ERROR，尚未接受 Goal。必要权限无法核定且意图已被接受：明确 BLOCKED，不能偷换问题。

可选 cue 按 03 §7.2 单项安全 warning；不要求 GDA 已读，未在当前摘要不是拒绝理由。未授权 cue 不得透露是否真实存在；对 HVA 还需独立核定披露及定位资格。若 GDA 声明某对象是实质调查必要条件，不能将它按可选提示静默删除。Host 只检查明确可机器识别的条件，对无法核定的必要限制返回具体澄清/阻塞，不自动解析自然语言产生扩权。

### 3.5 接受与重复意图

- 新建 H 与委派依赖新 H 分轮；Host 不猜测临时别名（03）。
- 一个被合法接受的 Goal 应持久化其 native 调用绑定，且能被可靠地派发或明确 BLOCKED。
- 同一次调用重放返回已有接受/执行结果，不再创建一个 G；一个语义近似但真实的新 `verify` 是新的意图，按实际资源核定，不用自然语言相似度去重。
- 不要求历史 Goal 全部完成；Goal 不是 Question 工单。不因当前候选数或历史未解项建立全局待办锁。

---

## 4. Collaboration Execution：REQUEST、签发、启动、REPORT、HANDOFF

### 4.1 默认执行方式

目标默认保留现有 Python asyncio 的同步等待式 GDA→HVA 委派：GDA 发出 `verify` 后 Host 完成必要核定，实际运行 HVA（可内部异步 I/O），待收到正式报告或明确执行状态后再唤醒 GDA。不是固定认知 Workflow；GDA 可以自主选择是否继续 `verify`、观察、修订或结案。

03 的 SUCCESS 回执表示 Goal 接受，而不是报告已经完成。同步等待时可以由一个工具反馈承载完整的实际结果，但所有阶段必须可区分。首版目标不需要并行多个 HVA，不需要队列、事件总线、新 Scheduler；若底层已有并发能力，仍须保证同一 Case 权威提交和资源账本安全，不能因本文示意而新增并行默认。

### 4.2 事件语义（不强制新的事件名称）

| 事实 | 何时成立 | 不代表什么 |
|---|---|---|
| Goal accepted | 合法意图与绑定已持久化 | 已签发、已验证 |
| REQUEST | Host 记录实际派发请求 | 已开始模型调查 |
| Assignment issued | 授权与租约核定并可靠保存 | 模型已启动或已读材料 |
| HVA started | 真实 assignment 运行开始记录 | 已完成任何模型调用 |
| HVA model interaction | 真实 SDK 尝试/可信响应、按 02 登记实际交付 | 合法 report 已提交 |
| REPORT committed | 真正的 HVA report 动作通过准入并持久化 | GDA 已得到它 |
| Execution status available | Host 对无合法报告的真实停止/阻塞记录 | 独立评价 |
| HANDOFF available | 可向 GDA 交付报告/状态及相关材料 | GDA 已实际获得正文 |
| HANDOFF delivered | 02 的可信关联模型请求确认相应实际内容交付 | GDA 已认同评价 |
| GDA adoption/revision | GDA 自己提交合法采用或认识修订 | 自动完整 RCA |

保留 REQUEST/REPORT/HANDOFF 的现有逻辑语义。Host 状态可沿现有协作结果链回传，不冒充 REPORT 原语的独立认识。日志/数据库命名允许复用现有事件；不建立一套平行消息协议。

### 4.3 事务及中断

接受持久化与派发之间必须有恢复边界。若进程在 accepted 后、REQUEST 前崩溃，应从已提交事实恢复同一 Goal 的待派发工作，或明确记录 BLOCKED（含无法恢复原因）。不能静默消失。

Assignment 与租约绑定必须协调持久化。仅生成 assignment 对象或授权 DTO 不证明真实权限；开始前核对权威记录。启动、SDK 调用、读取、报告持久化均遵守 02/03 的幂等性及不确定副作用政策；不可把未知是否已执行的网络/模型请求重新执行并记为原请求。

若 REPORT 持久化成功但尚未 HANDOFF，恢复同一报告并交付，禁止重新运行 HVA 仅为了补齐消息。若保存失败，不生成报告 ID 的成功反馈，不新增独立评价资格；合法中间 C/R 与观测保留。若 HVA 中断且没有成功提交报告，写真实 FAILED/BLOCKED/PARTIAL 执行状态，按实际事实恢复或结束。恢复同一 assignment 必须能够证明相同主体连续性、未撤销授权、有效租约及动作去重；否则关闭旧执行并明确失败，再由 GDA 重新委派。

不引入重型状态机。上述是可观察执行事实和事务约束，认知步骤不被状态锁定。

---

## 5. Authorization：有界自主调查，不再逐命令双重申请

### 5.1 五类范围

| 范围 | 权威来源 | 例子（Q1 推演） |
|---|---|---|
| Case attribution scope | 用户/任务契约 | CORE_SW_01 |
| Hypothesis fault_targets | GDA 提交并通过归因核定 | CORE_SW_01 或其合法归因配置对象 |
| focus_devices | GDA 可选提示 | CORE_SW_01、CORE_SW_02 |
| Assignment investigation scope | Host 实际授权 | 已核定两台核心设备的相关可读范围 |
| Case readable scope / capabilities | 用户及真实环境/父范围政策 | 可用设备、只读能力与限制 |

观察权限不等于归因权限。CORE_SW_02 即使获准读取，也不因此可被 GDA 作为最终归因设备。拓扑发现了更多邻居，不能自动授权全部邻居或全网。

### 5.2 初始授权的目标政策

R1 的根级父权限按当前 Task、可信清单与适用精确选择器核定。GDA 的初始调查设备只描述焦点。合法的中间设备可作为 Goal 起点并进入经 Host 收窄的 Assignment，HVA 的常规读取继续逐项检查 Assignment。

本次选择一种明确、保守且无需 LLM 安全审批的默认初始核定方式：以当前 Goal 绑定的候选归因设备和 GDA 明确的有效调查起点为候选种子。对种子逐项核定当前 Case readable、父级调查范围、设备/对象/能力及任务限制；实际授权取核定后的范围。只允许当前父级政策批准的目标，不因某设备是 fault_target 就自动赋予其可读权限。focus_devices 为空时仍可从已绑定的合法目标种子启动，无需强迫 GDA 再填写同一设备。合法归档可用且不具备新读取能力时，仍可建立只读归档调查路径（按相应访问权限）。

```text
seed = normalized explicit focus + devices already bound to H fault_targets
initial_scope = individually authorized subset of seed under parent Case policy
capabilities = actually registered read/retrieve/explore/learn capabilities
assignment = goal + initial_scope + capabilities + lease + expiry
```

上述表达是确定性的范围核定，不意味着任何 seed 都有读取权限，也不将所有邻居自动加入。是否允许更细粒度对象、协议实例或命令类型，依现有父级权限和真实注册能力而定。Goal 的自然语言不是授权来源。

若可选起点被拒，反馈未采用且不泄露未授权对象信息。若明确必需范围不能满足，或者完全没有合法调查路径（既无适用可查材料又无可用读取/发现能力），则 BLOCKED，提供可安全披露的具体原因。不以空 assignment 启动模型消耗资源。Host 不保证一个已签发范围一定足以完成命题，HVA 调查中可以发现需要扩大范围。

### 5.3 Assignment 逻辑合同

```yaml
assignment: A1
case: case-q1-demo
goal: G1
subject: <trusted HVA execution identity bound to A1>
target_bindings: <immutable goal target snapshot>
allowed_investigation_scope: <actual host-approved scope>
allowed_capabilities: <registered read-only / retrieval capabilities>
lease: <actual local budget reservation>
issued_at: <host time>
expires_at: <host deadline>
authorization_ref: <trusted binding>
```

Agent 侧只需看到本任务、合法读取范围、可用工具和剩余资源。内部 revision、lease ID、authorization_ref 等不得要求 Agent 手工填。Assignment 的 serialized 内容不是 bearer token；每次执行根据实际可信主体、当前 Case/assignment 权威授权核定。HVA 不因收到 GDA 提供的设备名或材料 ref 直接获得权限。

### 5.4 正常读取

```yaml
observe:
  device: CORE_SW_01
  command: display vrrp verbose
  freshness: fresh
```

Host MUST 执行真实设备身份、assignment、父范围、只读能力、命令适用性、预算、时限、Gateway 安全校验；允许则直接执行。`fresh` 默认获取新观测；`allow_reuse` 明确允许适用归档复用，见 03。不能将旧材料偷偷包装成新读。实际采集结果归档到共享 Evidence Pool；内容交付与 Receipt 按 02。

正常范围内不暴露 `request_verification_read` 作为每条 CLI 的前置动作。删除的是 Agent 参与的两段式授权合同，不是命令安全校验。不能因为 HVA 自主就允许任意 CLI 或配置修改。

### 5.5 扩大调查范围

```yaml
request_scope:
  devices: [ACCESS_SW_03]
  rationale: "The observed partial path suggests this device may carry the relevant VLAN."
```

设备名为假设性例子，不是已证实 Q1 拓扑。仅在现有任务范围不足时使用。Host 对当前 assignment、父 Case 授权、允许的扩域政策、实际可读性、SCOPE_PIVOT 等资源及时间核定；不得直接修改用户归因约束。若允许，保存权威 scope revision/授权变更并返回实际新增范围；随后 HVA 可以直接 observe。拒绝则明确 BLOCKED 或按可修复问题返回 RECOVERABLE_ERROR；保持先前合法范围，不能偷偷扩权或请 GDA 重新做一次命令审批。

如果现有父级 InvestigationScope 还限制该设备，必须按其真实可授权扩展规则核定，不得简单以 task.can_read(device) 代替所有范围判断。跨出父 Case 用户授权的请求始终拒绝。Host 不用 LLM 做安全审批，也不声称能够理解并证明所有自然语言相关性；rationale 是 Agent 的调查理由，授权依据仍为明确政策。若无合法扩展能力，反馈实际限制，不提供虚假成功。

范围扩大不自动扩大已有 Receipt，不自动变更目标机制，不自动使全部历史报告失效或重新适用。报告当前性按实际权威 scope/task binding 和材料判断（§9）；现有 scope/task revision 严格匹配保护默认保留，若将来细化兼容性必须另有明确确定性契约，不能仅因增加一台设备就忽略旧保护。

### 5.6 定向发现

`request_discovery` 仅在已有真实且授权的定向 Scoping 通路时开放（03 §7.4）。HVA 给环境问题及起点，Host 为子任务核定不超过父级允许的范围与资源。Scoping 返回环境认识、结构及目录，不写全局 H、不独立 REPORT；HVA 自行调查和评价。子任务结果对接收者独立交付，不能借子任务绕过 assignment 权限、归因边界或租约。初始 Scoping 正常仅一次；不默认重复完整环境还原。

---

## 6. HVA Investigation：共享知识与独立性

### 6.1 开场 Workbench

```yaml
role: hva
task:
  assignment: A1
  target_hypotheses: [H1, H2]
  question: "Do VRRP advertisements reach the peer?"
  purpose: distinguish
  coverage: premise
  attribution_scope: [CORE_SW_01]
  investigation_scope: [CORE_SW_01, CORE_SW_02] # 例：已实际授权
  reference_cues: [cap_03, cap_04]
structure: <authorized typed relations with provenance and uncertainty>
captures:
  - {ref: cap_03, seen: UNSEEN, visibility: FOLDED}
  - {ref: cap_04, seen: UNSEEN, visibility: FOLDED}
cognition:
  hypotheses: <bound mechanisms as questions, not established truth>
  related_claims: <source-marked relevant claims>
  prior_reports: <authorized relevant reports including applicable counterevidence>
affordance: <available operations and actual remaining lease>
```

不默认复制 GDA 所读全部原文，不让 HVA 从零做 Scoping；GDA 的可选提示不是白名单。初始预览实际展示哪些范围，就在确认后登记 HVA 自己的 Receipt。只出现目录/ID 不是材料内容交付。工具 look 可恢复其他获准材料；observe 可自主采集。原文在 HVA 自己会话折叠后保持合法引用；另一 assignment 不因同名 HVA 自动继承 Receipt（02 主体语义）。

### 6.2 三种独立性及可测试边界

| 独立性 | 设计保证 | 不保证 |
|---|---|---|
| 调查独立性 | 无强制命令清单，在有界范围内自选方法 | HVA 总能选择最优调查 |
| 材料消费独立性 | 自己实际收到所直接引用内容；独立交付及来源校验 | 模型一定理解所有原文细节 |
| 认识评价独立性 | HVA 自行提交评价，GDA 综合状态不会被自动复制或覆盖 | 两者统计独立、无认知偏差、一定正确 |

同一真实捕获可以被两个角色分别合法物化，不要求二次物理读取或使用不同 LLM。共享 Claim 可作为带来源的认识线索/依据；不能冒充 HVA 自己直接阅读其底层原文。完整机制方向性独立评价需要真实的 HVA 自身材料基础，不允许仅复述 GDA 状态或依赖只有中性拓扑的引用。02 允许历史证据闭包复用，Host 需校验原生产者的合法依据；不一律要求每位消费者重复交付全部闭包。独立评价的充分性仍是 Agent 语义职责，结构准入不能保证没有确认偏误。

### 6.3 自主调查而非固定流程

HVA 可根据命题选择 `look`、`observe`、`explore`、`learn`、必要的 `claim`/`relate`，在授权不足时 `request_scope` 或真实 `request_discovery`。不规定必须先加载 Skill，必须先查两份配置或必须提交 N 个 Claim。没有实际执行能力时不提供假工具。复用适用归档不会消耗 NETWORK_READ，但归档访问、扫描、原文交付、真实模型调用等仍按实际消耗记账（01–03）。

HVA 应注意命题的必要条件、可观测预测、反证、竞争解释和局限；可以结论为 SUPPORTED、REFUTED、PROVISIONAL、UNDETERMINED，而不是为了交付必须确定。确认某个前提不等于证明整条机制。域知识来自真实 Skills/工具，不硬编码 Q1 答案，也不恢复强制 Formal Checker 证明计划。

### 6.4 认识写入

HVA 可按 03 提交有共享价值的 C/R，绑定真实生产者、版本、直接依据和历史闭包。HVA 不创建/修订全局 H；可在 REPORT 中提出反证、其他解释或后续建议，由 GDA 自主形成或修订 H。`relate` 的方向性边由 Agent 明确表达实际证据作用，Topology 外部依据只作 GROUNDS。REPORT 是独立评价的权威记录，不是图节点、不是新边类型。

一次报告失败不撤销之前合法提交的 C/R，不要求 HVA 重新提交全部图。中间 Claim 可被 GDA 获取，但不能用它们替代独立完整机制 REPORT。

---

## 7. REPORT：独立评价的正式结构与执行语义

### 7.1 选择：一个 Assignment 对应一份 REPORT

03 §7.5 已规定 `report(evaluations, summary, unresolved, limitations, ...)` 的认知接口。00 §15.1 将多目标报告的持久化方式交由本文确定。现有源码中 `VerificationReport` 只有 `target_ref / target_version / coverage / conclusion`，`report_ref(assignment_ref)` 由 Assignment 确定，`completed_reports` 按 Goal 索引，报告生命周期及终止均围绕一次真实 HVA 运行。基于此，选择：

**一次 Assignment 最多产生一份正式的独立 REPORT；报告可以有多条评价，每条评价分别绑定实际目标、范围及版本。**

| 方案 | 优点 | 风险与取舍 |
|---|---|---|
| 一个 Assignment 一报告、单一 verdict | 贴近现行结构 | 多目标时作用对象歧义；易错误扩张结论 |
| 同一 Goal/Assignment 每个 H 一个 REPORT | 可复用部分单目标字段 | 多个终止提交、重复报告身份和执行记录、跨报告原子性复杂 |
| 一个 Assignment 一报告、多评价条目（选择） | 保留独立 REPORT 的统一执行边界；可精确表达局部/全机制及多目标差异 | 需改造单目标字段消费者、投影与准入；不能只加数组而继续按顶层 status 结案 |

评价条目是 REPORT 内容的一部分，不是独立 Assessment 实体。不需要额外的发布、提交、版本管理、权限或第二套生命周期。不创建 `AssessmentRecord`、`EvaluationPool`，不将条目复制到一张独立认识表。内部索引可从 REPORT 派生，不能成为另一权威源。

每条评价由报告身份加其确定性条目定位构成可审计绑定（例如 R1 内的 target/coverage/ordinal，内部实际表示待源码映射）。Agent 仍通过稳定 REPORT 引用与自己明确采用的 H 来选择相关评价，不要求填写下标、哈希、版本或新增 `assessment:` ID。若同一目标存在多个可选的同范围评价，必须消除歧义或拒绝，不由 Host 任选其一。

### 7.2 Agent-facing `report`

```yaml
report:
  evaluations:
    - target: H1
      coverage: premise
      proposition: "Both Vlanif120 interfaces use the same configured real IP."
      status: SUPPORTED
      rationale: "The two independently delivered configurations show the same address."
      basis: [E11, E12]
    - target: G1
      coverage: premise
      proposition: "Whether the peer advertisements reach the receiving interface before VRRP processing."
      status: UNDETERMINED
      rationale: "The available counter does not distinguish path loss from protocol processing."
      basis: [E15]
  summary: "The address premise is supported, but the requested discriminator remains unresolved."
  unresolved:
    - "Operational advertisement arrival versus processing."
  limitations:
    - "Packet-level information has not been established as available."
```

以上是 Q1 假设性判别分支，不是实际已有 REPORT。`target: G1` 表示当前 Goal 的问题本身，可使用当前 assignment 中唯一可确定的 Goal 引用（03 允许 Host 绑定）；不是创建 Question 对象或全局 H。`E11/E12/E15` 仅示意 HVA 自身已合法取得的证据。实际 stats 命令、计数器含义与可用性需要真实环境确认。

| 字段 | 必要性与含义 |
|---|---|
| `evaluations` | 真实作出的评价列表。可为空：确实未能形成认识时，不造一条虚假的 UNDETERMINED；见 §7.6 |
| 每项 `target` | 受委派的正式 H，或当前 Goal 本身的具体问题；单目标可确定时由 Host 绑定。多目标不可省略以避免混淆 |
| `coverage` | `premise` 或 `full_mechanism`，实际评价范围。Goal 本身的问题评价仅作局部/问题层，不提供完整 H 的独立支持 |
| `proposition` | 实际评价的命题。局部评价必须清楚说明具体条件；完整机制评价以 assignment 已绑定的实际 H 为准，补充说明不得替换目标 |
| `status` | `SUPPORTED / REFUTED / PROVISIONAL / UNDETERMINED`，必要时 null 表示未评价，不是第五种状态 |
| `rationale` | Agent 对该评价的实际解释，说明依据如何作用于目标；有缺口时不假称全部已解决 |
| `basis` | 该评价实际采用的合法 E/C 等依据，按 02 核定；不是报告级所有材料自动适用 |
| `reviewed_reports` | 该评价实际复核的已交付、适用的独立报告引用；若要恢复完整机制的结案支持，须明确处理同目标有效完整反证（§10） |
| `summary` | 本次任务的认知结果，允许说明未决、部分完成、无足够依据 |
| `unresolved` / `limitations` | 仍影响任务或完整机制的实质未决条件及限制。应能对应相关目标（可在每项 rationale 明确），不强制拆成 Question 待办 |
| `suggestions` / `claims` | 可选，前者是 HVA 自己的后续调查建议，后者是确实消费的已提交共享认识引用；不得用其扩大评价的 basis |

`reviewed_reports` 延续现行 `reviewed_report_refs` 的反证复核职责，在多评价结构中绑定到具体条目；这是对 03 §7.5 留给 04 的细化，不是新业务对象。可选报告级 `claims` 不是把其闭包自动分配给所有条目的依据。若一个 C 用于方向性评价，必须明确放进该条目的实际 basis。模型无需填写 `execution_outcome`、Case、assignment ID、生产者、rounds、lease、机制版本等 Host-owned 字段。

### 7.3 目标、覆盖与证据作用的核定

| Goal 请求 | REPORT 可合法表达 | 不得自动得出 |
|---|---|---|
| 局部 H1 前提 | H1 的实际前提评价、Goal 问题结果 | H1 完整 SUPPORTED/REFUTED |
| H1/H2 局部判别 | 各自相关前提、问题层 UNDETERMINED 或方向性评价 | 两个完整机制的统一 verdict |
| 完整 H1 | H1 完整机制评价，或降为局部/未评价并说明局限 | 因 Goal 要求完整就必然得到完整评价 |
| 完整 H1/H2 | 分别实际完整或局部的评价，明确缺失/未评价 | H1 获支持即 H2 获支持或被反驳 |

报告可以比请求覆盖更窄，不能自动升级超出请求覆盖的 H 结论。超出 assignment 目标的潜在其他机制，可在 summary、suggestions 或合法局部 C/R 中指出，由 GDA 决定是否建立 H；不能在同一个 REPORT 写入未授权的目标并获得该目标完整机制资格。

对于 `coverage=full_mechanism`，评价目标必须是实际请求完整验证的 H，绑定完整机制及归因；不能用 Goal 层条目、局部 Claim 或 `proposition` 的自然语言替换目标机制。对于同一 H、同一报告、同一机制版本，至多一个完整机制评价；多个局部命题允许存在，需表达清楚、可追溯。若完整条目与局部条目表面不同，保留各自语义，不由 Host 推导矛盾或自动覆盖。

请求完整但实际只有局部评价不构成机械错误：应接受合法局部报告并明确没有覆盖完整机制。若实际 `report` 声明完整覆盖，Host 能机械核定的是目标、范围、版本、主体、来源、交付等，不自动裁决自然语言是否真正解释了症状。Agent 必须如实表达实际覆盖；后续语义评价考查这一点。不能将通过 schema 误当成充分性证明。

### 7.4 REPORT 内部逻辑记录

```yaml
report_ref: R1
case_id: <host-owned>
goal_id: G1
assignment_ref: A1
producer: <trusted HVA identity>
agent_reported: true
native_invocation: <actual SDK invocation>
native_call_id: <actual report tool call>
execution_outcome: COMPLETED
stop_reason: <actual execution stop>
rounds: <actual model rounds>
evaluations:
  - target: H1
    target_binding: <mechanism version / attribution / task context>
    coverage: premise
    proposition: <actual evaluated condition>
    status: SUPPORTED
    rationale: <actual explanation>
    direct_basis: <qualified delivered references>
    provenance_closure: <pinned original sources and legal producers>
    reviewed_report_bindings: <actual applicable reviewed evaluations>
  - target: G1
    coverage: premise
    status: UNDETERMINED
    proposition: <actual question>
    rationale: <actual explanation>
    direct_basis: <qualified references>
summary: <Agent text>
unresolved: <Agent text>
limitations: <Agent text>
execution_details: <actual reasons, checkpoint, usage and relevant errors>
```

此记录仅为逻辑结构；可复用现有 VerificationReport 与 assignment-based `report_ref` 生成机制。不再以顶层 `conclusion`、`coverage` 或 `target_ref` 代表多目标报告的所有评价。报告完整性 fingerprint 必须覆盖真实评价条目、来源及版本绑定；不能将同一 report_ref 静默改成另一份报告内容。原报告保存为不可变事实；新的独立调查使用新的实际 assignment 和 REPORT。撤回/失效沿用可信历史记录，不删除曾发生的报告。

Host 负责从真实 native invocation、call ID、assignment、合法启动及实际材料获得身份与闭包。模型提交伪造的 `agent_reported=true`、`execution_outcome=COMPLETED`、任意 Report ID 均不能产生独立权威。报告动作默认单独提交（03）；所有条目应在同一正式报告事务中完成校验、持久化。任一条必要内容非法时返回一次性可核定错误；不得静默丢弃有意义的评价后声称整个报告成功。HVA 可纠正或明确缩小实际评价；先前已合法提交的 C/R 不受失败报告事务影响。

### 7.5 独立评价的实际依据

HVA 可以综合直接观测、间接证据、适用协议语义和有判别价值的比较来评价指定命题。观测无法获得本身没有证据方向。把可能改变因果结论或归因的条件写进 REPORT 的 `unresolved`，把只降低精度的限制写进理由。局部前提支持只覆盖局部命题。完整机制仍须独立评价，Host 核定执行、覆盖、交付和来源约束。

对 SUPPORTED、REFUTED、PROVISIONAL 等方向性评价，必须有真实且适用的材料依据，不能只用中性 Topology GROUNDS、Capture 目录、Hypothesis 文本、其他 Agent 的状态或无证据循环作为依据。现行 `prepare_report` 已要求方向性结论具有非 topology 的 material。02 进一步区分直接引用与历史闭包；目标保持该安全边界并明确完整机制独立评价必须有本次 HVA 主体合法取得的真实实质材料。

- 直接 E 引用：HVA 自身实际交付、授权、适用；FOLDED 不影响引用。
- Claim 引用：已交付其内容及适用版本，Host 验证原生产者的合法闭包；HVA 不能把继承原文当作自己看过。
- 若方向性完整评价的材料闭包全部只来自 GDA 认识而没有本 HVA 的实际实质调查依据，不得据此获得完整机制独立支持资格。不能通过多级 C/R 或仅转发 GDA REPORT 冒充独立。
- 有适用的真实 HVA 自身材料，并有合法共享 Claim 作为补充时，不要求 HVA 重读每一个继承闭包来源；但自身材料必须由 HVA 用作该条评价的真实依据，而不能从报告内其他无关条目借用。是否具有语义充分性，仍由 Agent 判断与离线评估验证。
- UNDETERMINED 可因实际尝试后证据不足而给出，无需编造方向性证据；说明尝试、未获得什么以及重要局限。null/空评价不是成功的独立判断，不提供完整支持。

对 REFUTED 也要求真实反向依据。执行错误不构成反证；未观察到某材料不必然是不存在。不得为了完成 Branch B 而在 Mock 中直接注入 REFUTED 而没有相应材料，继而将其当作真实认知效果。

### 7.6 执行结果与认识评价的关系

沿用既有 execution_outcome 枚举，不增加新认识状态。对外工具 `outcome`（03）和本次调查 execution_outcome 不同：例如 report 工具 SUCCESS 只是成功保存报告，报告的调查 execution_outcome 仍可能 PARTIAL。

| execution_outcome | 典型事实 | 认识内容 |
|---|---|---|
| COMPLETED | 真实 HVA 正常提交合法终止报告，所选调查已正常收束 | 可为 SUPPORTED / REFUTED / PROVISIONAL / UNDETERMINED 或未评价；并不意味着请求覆盖一定满足 |
| PARTIAL | 任务存在真实中断/限制，HVA 已合法交付其尚未完成的调查结果，或 Host 仅记录已完成部分执行 | 有真实报告才有其实际评价；没有报告时只保存合法中间认识与状态 |
| BLOCKED | 不能获得必要许可/资源/调查路径，或已签发后受明确限制而无法继续 | 不自动生成 REFUTED；若有真实合规报告可保留已经得到的局部评价，否则无报告 |
| FAILED | 工具、SDK、持久化、不可恢复执行错误等导致执行失败 | Host FAILED 状态不是报告；不得伪造独立结论 |

本次选择：允许已真实启动、有可信 native report 动作且报告合法持久化的 HVA 提交空 evaluations（或显式 null），说明真实限制及尝试；保存为真实报告但无独立评价资格。Host 根据真实结束原因绑定 COMPLETED/PARTIAL/BLOCKED，不接受 HVA 自填执行状态。若 HVA 明确表示仍有调查未完成，应保存其限制并按实际结束条件标记 PARTIAL 等；不能通过 `SUPPORTED` 标签覆盖执行不完整。03 `report` 的 summary/unresolved/limitations 可表达此事实；必要时保留现有 incomplete 的语义作为明确报告内容，而不是让模型填写 Host stop_reason。具体序列化由迁移核查，不在此增加第二套 report 工具。

一次正常调查即使结论 UNDETERMINED 也可以 COMPLETED；一次方向性结论即使语义存在价值，如果执行结果 PARTIAL，仍不能因此取得现行完整 RCA 的 COMPLETED 门槛。不能将全部未决条件直接解释为 PARTIAL 执行：认识未决与执行是否正常完成正交。

### 7.7 Host 状态、checkpoint 与正式报告的分离

- Goal 未签发即 BLOCKED：保存真实 Goal/执行原因，无 assignment 成功事件，无正式 REPORT ID。
- Assignment 已启动，HVA 因错误停止且没有合法 report 动作：保存 FAILED/PARTIAL/BLOCKED 状态、已合法中间 C/R 与观测，无正式 REPORT ID。
- HVA 提交 report 并真实保存：报告身份存在，可向 GDA 交付；之后 GDA 请求失败，不撤销 HVA 报告，亦不假称 GDA 已消费。
- report 持久化失败：不发送成功报告、不开放 gate；按实际事务结果恢复。若已保存与未保存无法确认，应先查权威记录，不重复创建。

现行 `VerificationReport` 类型兼承载 Host BLOCKED/FAILED DTO；可以在内部复用有明确判别的执行包络，不需要因此新增一种知识记录。但外部语义必须严格区分 `report_ref` 存在且真实 `agent_reported` 与仅执行状态。checkpoint 是恢复用事实，不是 HVA 的最终独立判断。

---

## 8. HANDOFF 与认识修订：GDA 如何真正消费 HVA 反馈

### 8.1 回传的最小有意义内容

```yaml
feedback:
  goal: G1
  assignment: A1
  execution_outcome: COMPLETED
  report: R1
cognition:
  reports:
    - ref: R1
      producer: HVA
      goal: G1
      execution_outcome: COMPLETED
      evaluations:
        - {target: H1, coverage: premise, status: SUPPORTED,
           proposition: "Configured real IP duplication", rationale: <actual text>, basis: [E11, E12]}
        - {target: G1, coverage: premise, status: UNDETERMINED,
           proposition: "Advertisement arrival", rationale: <actual text>, basis: [E15]}
      summary: <actual summary>
      unresolved: <actual gaps>
      limitations: <actual limitations>
  divergence: []
affordance:
  complete_rca: {ready: false, reason: INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING}
```

以上是逻辑投影，避免在 feedback 与 cognition 重复全文。反馈保留真实事件与可恢复身份，cognition 呈现权威实际评价。下一次相关 GDA 唤醒优先提供 REPORT 的生产者、目标、版本/适用性、覆盖、执行结果、评价、理由、重大反证、未决条件及可恢复依据；不只发 R1 ID 或状态标签。完整机制支持或反证相关评价的内容不得被无关背景裁剪掉（01 P0/P1/P2）。若无法安全完整交付，保持可定位并明确尚未满足采用资格；不得凭摘要 `SUPPORTED` 字符串准入。模型下一请求确认交付时按 02 登记真实范围；此后折叠不撤销已交付。

GDA 不必重复读取 HVA 的所有底层原文：报告是带来源的独立认识；按 02 检查其原生产者的材料闭包。GDA 若直接引用底层 E11，仍需 GDA 自己的交付。报告 ID 本身不等于 GDA 已采用，完整 RCA 必须有 GDA 明确的选用动作（03/05）。

### 8.2 执行失败的反馈不能被简化成一句 FAILED

```yaml
feedback:
  goal: G1
  assignment: A1
  execution_outcome: FAILED
  report: null
  stop_reason: INVALID_VERIFICATION_BATCH
  interaction_error: EVIDENCE_NOT_DELIVERED
  details: <safe field-specific actual rejection and remaining limits>
  available_partial_knowledge: [C4] # 仅当真实已提交且允许发现
```

Run 02 中 stop_reason 和末次 interaction_error 必须并列保留；两者可能来自不同轮次，不能将某个累计错误当作最后真实拒绝原因。GDA 可以判断是工具/授权摩擦、需要重新获得材料、调查真实不可达，还是必须选择另一命题。不能由 Host 自动创建一个新 Goal 或强制 GDA 重派发。

状态回传不是 REPORT；无 `report` 时不要出现在独立评价列表，不在 H 上生成虚假 PROVISIONAL/REFUTED。已提交的 C4 仍可合法消费，但不能用于伪造完整机制独立报告。

### 8.3 `divergence` 的生成规则

以同一 Case、同一 H 机制版本、可比评价范围、实际可采用的评价为基础，Host 投影已经存在的状态及理由，不做语义判断。

| GDA 综合评价 | HVA 独立评价 | 投影 |
|---|---|---|
| null | 任何合法当前评价 | 新报告，不是分歧 |
| PROVISIONAL | 完整机制 PROVISIONAL | 两份认识并列，无状态差异 |
| SUPPORTED | 同版本完整机制 PROVISIONAL | 显示状态差异、理由、未决和结案准备情况 |
| SUPPORTED | 同版本完整机制 REFUTED | 显示状态差异及真实反证，按 §10/05 阻断不合格结案 |
| SUPPORTED | 局部前提 REFUTED 或 SUPPORTED | 评价范围不同，分别呈现；不制造完整机制状态冲突 |
| 任意 | Goal 层问题 UNDETERMINED | 判别未决，不能自动给所有 H 一个状态 |
| 任意 | 旧机制报告 | 标注历史/不适用，不构造当前可比分歧 |

Host 不从状态不同断言逻辑矛盾；同状态也可能具有不同理由。若报告包含多个目标，逐条匹配；不得用一个 report-level `status` 对全部 H 展示。分歧投影不新增 Conflict Manager、持久化 Conflict、分歧评分或 Judge Agent。

### 8.4 GDA 的认识修订

GDA 消费 HVA 报告后，可以保持、降低、加强、撤回或修改自己的候选；可以补充调查、再次委派、输出部分诊断或弃权。工具 `revise` 的认识内容由 GDA 提交（03 §6.2）；Host 绑定目标、版本、引用及事务。不要硬编码 HVA=REFUTED → GDA=REFUTED 或 HVA=SUPPORTED → GDA=SUPPORTED。HVA 不具有写入全局 H 的权力。

若 GDA 不接受 HVA 的评价，应该以已合法消费的报告和实际依据解释为何不同（例如另有适用材料或机制覆盖不同）；但 Host 不强制每次收到报告后必须调用 revise，也不替 Agent 生成理由。在完整 RCA 中，独立报告要求仍必须满足；GDA 自己更乐观不能代替独立支持。GDA 可直接采用自己新增的合法证据或已交付的 Claim，也可根据报告修订 H 的综合状态而不改变机制版本。若改变机制、归因对象或撤回 H，依 §9 使旧完整评价不自动适用。

### 8.5 E–C–H 的共享认识演化

```text
E03/E04 ──GROUNDS/SUPPORTS（Agent 明示）──> C1: 两侧配置地址相同
E01/E02 ──GROUNDS/SUPPORTS（Agent 明示）──> C2: 双主状态已观察
C1/C2   ──GROUNDS──> H1: 重复地址影响通告处理的候选
C2      ──GROUNDS──> H2: 二层隔离的候选
HVA 新增真实 E16 ──GROUNDS/SUPPORTS──> C4: 某相关链路运行状态
C4      ──由 Agent 判断的证据作用──> H1/H2 的具体条件
REPORT R1：按实际目标及范围记录独立评价、理由和未决
GDA 消费 R1 / C4，主动修订 H 或补充调查
```

此图为概念示例，E/C/R 的边类型与端点严格沿用 00/02/03。REPORT 不作为 E–C–H 图端点，Assignment 也不是图节点。关系方向不自动产生目标状态。反证可能只针对一个必要条件；是否足以反驳完整机制由 Agent 判断，而非图边传播。

HVA 可直接用证据报告原子命题。复杂命题调查中优先复用适用且等价的已交付 Claim 版本，每次评价都基于自身取得的合法依据。共享命题保留生产者、版本和各主体的独立评价。

---

## 9. Applicability and Reuse：报告的当前性与重复委派

### 9.1 报告不是永久真值

一份 REPORT 可以是合法真实历史记录，却不再适用于当前机制、任务、网络状态或认识用途。02 定义的 D/A/L/V 继续有效；本节细化报告的目标绑定及实际用途。

| 核定项 | 必要检查 |
|---|---|
| 身份 | 同 Case、真实已启动合法 assignment、可信 HVA native report action、真实持久化、未被撤回或破坏完整性 |
| 评价定位 | 具体报告中的目标项、实际 coverage、评价及必要理由，不使用其他 H 的项 |
| 目标版本 | 当前 H 机制版本、机制实际内容和合法 fault_targets 与绑定相符 |
| 任务/范围 | 当前 task revision、相关父 scope revision 及用途授权；沿用已有保守匹配保护，不能因为短 ID 相同忽略 |
| 证据闭包 | 来源/内容范围/原生产者实际交付合法，材料 pin、Claim 版本、Epoch 和已知失效符合当前用途 |
| 当前消费 | GDA 已实际获得相关报告内容，当前仍有采用资格；只是已存档/收到 ID 不够 |
| 反证 | 对完整机制正式结案，适用完整反证已正确纳入（§10） |

报告的来源 assignment 正常结束或租约到期不自动撤销其已合法生产的历史认识；审计检查生产时真实授权与交付，当前消费者按其自身授权及材料适用性决定能否采用。不能把已经正常释放的预算当成报告失效理由。

### 9.2 机制版本与普通认识更新

| 事件 | 旧 REPORT 是否仍可用于当前 H |
|---|---|
| GDA 仅调整综合状态或理由 | 若其他条件仍满足，可以 |
| 补充新依据，原机制和归因范围不变 | 若仍适用，可保留；新反证需要处理 |
| mechanism 实质变化 | 不能自动复用完整机制评价 |
| fault_targets 变化 | 不能自动复用完整机制评价 |
| 相关 Claim/材料 pin 失效或被撤回 | 重新按 02 核定；不能默认继续使用 |
| 网络 Epoch 或任务条件变化 | 按实际用途保守失效；可作为历史分析材料 |
| H 被撤回后恢复成相同文本 | 不因文字相等自动恢复旧报告资格 |
| 工作台折叠报告正文 | 不抹除已合法确认的实际交付 |

目标变化发生在 GDA 模型请求、Goal 接受、assignment 签发、HVA 请求、REPORT 提交任一边界时，必须防止旧目标意图静默重绑。若运行中目标已实质变化，允许保留此前合法观测/Claim 和可核验历史报告，但不能作为新机制的当前完整评价；实际报告是否可合法提交仍取决于真实授权与任务绑定。不以简单 case revision 变化替代机制/知识用途判断，也不削弱现有 task/scope revision 的确定性保护。

### 9.3 Reuse 的两种用途

- **认识消费**：已交付且适用的独立报告可被 GDA 用于修订、讨论未决及部分诊断。局部、PROVISIONAL、UNDETERMINED、合法 PARTIAL 的认识均可具有价值。
- **完整 RCA 资格**：必须满足 §10 与 05 的更严格条件，包括真实 COMPLETED 完整机制 SUPPORTED、当前适用、GDA 实际交付并明确采用、处理有效反证。一个报告中 H1 的完整支持不自动为 H2 提供资格。

若已有报告真正适用且足够完成目标，GDA 可以直接消费，无需为了让 HVA 出现而再次派发。Host 可确定性显示符合目标和范围的已有报告索引及其资格，但不能自动宣布一项新 Goal 在自然语言上等价于旧报告、默默用缓存结论代替新委派。若 GDA 确实要求新的独立调查，合法接受后必须派发或明确 BLOCKED。

### 9.4 重新委派

新的 `verify` 应基于实际未决、反证、版本变化、可用新材料或真实失败原因，产生新的 Goal/Assignment（或按 §4 恢复同一未完成执行；不得混同）。不需要 `parent_goal_ref` 由模型维护，也不要求创建一棵 Question/Goal 依赖树。若现有审计需要关联前次实际委派，Host 可从明确动作/执行因果关系绑定，不能猜测语义父子关系。历史报告保持可追溯。

新 HVA assignment 不能继承上一 assignment 的直接证据交付资格，仅因角色名一样不成立；若是同一真实连续主体的可验证恢复，依 02 按历史 Receipt 与权威状态核定。共享已归档观测仍可复用，无须重新物理读取；已获准交付的报告/Claim 可作为带来源认识进入新工作台。对先前反证的复核必须实际交付相关报告内容，不得只通过 `reviewed_report_refs` 自报已经读过。

---

## 10. Independent Full-mechanism Gate and Counterevidence

### 10.1 目标级报告准入，不依赖顶层状态

**P3 生产补记。** `respond(complete)` 按 `selected[].reports` 核定显式采用的当前完整机制支持。现有 `proven_support()` 检查全部当前适用反证，包括尚未交付 GDA 的反证。正式 SQLite 事务对照前置准入所用的认识提交、正式 REPORT 和 REPORT 交付事件。任何权威集合变化会阻止旧响应写入。T-X10 和 T-X11 通过真实 Assignment、SDK MockTransport 及现有 REPORT 提交路径验收。报告层 readiness 仍只表达该层资格。局部或未完成报告的用途服从其实际评价覆盖。

00 §9.2、AGENTS.md §5.4 与 03 §8.2 的独立报告要求必须保留。本节仅定义 04 提供的报告资格和反证处理；05 负责完整诊断的其余字段、症状覆盖、锚点、停止及正式输出准入。

现有 `applicable_reports` 明确要求 `execution_outcome == COMPLETED`、`agent_reported`、实际 rounds、无 interaction_error、完整机制、非纯拓扑 material、当前性和实际交付；本次不因引入多条目而放宽。对于每个被 GDA 选入 RCA 的当前 H，必须有至少一条来自真实报告的合格完整机制独立支持。

令 `h` 为选中的 H 当前机制快照，`e` 为报告 `r` 中一条具体评价。以下是逻辑谓词，不要求新增 Qualification Manager 或万能函数：

```text
IndependentFull(r, e, h, now) =
    real_started_assignment(r)
    AND real_native_report_committed(r)
    AND actual_hva_producer(r)
    AND r.execution_outcome == COMPLETED
    AND valid_completed_execution(r)       # 保留实际 rounds、完整性及无未解决执行错误保护
    AND e.target == h.ref
    AND e.coverage == full_mechanism
    AND exact_current_mechanism_binding(e, h)
    AND current_authorized_applicable_basis(e, now)
    AND own_substantive_hva_basis(e)        # 不是仅 GDA 判断、空目录或中性拓扑
```

```text
EligibleSupport(r, e, h, GDA, now) =
    IndependentFull(r, e, h, now)
    AND e.status == SUPPORTED
    AND confirmed_delivery_and_current_use(GDA, r, e, now)
    AND applicable_counterevidence_addressed(r, e, h, now)
```

最终 GDA 必须在 `respond(complete)` 的 selected 中明确将相关报告用于该 H。Host 可以确定性定位其唯一适用项及版本，不替 GDA 选择报告、不替它声称已解释症状或排除竞争解释。如果一个多目标报告只有 H1 的支持项，GDA 同时选 H1/H2 时 H2 仍不满足门槛；如果一个报告中分别有 H1/H2 的完整合格支持项，可为二者分别明确采用，不强制多开报告。

`ready` 表示报告层具备某个 H 的必要条件，不表示完整 RCA 全部业务条件通过，更不证明开放因果的 soundness。所有选中机制仍需要 05 的诊断准入。GDA/HVA 局部评价的数量、方向性边数、HVA 运行次数、报告是否 COMPLETE 调查、是否全部历史目标结束，都不是替代条件。

### 10.2 后来有效完整反证

若同一当前 H 已有完整 SUPPORTED R1，之后出现有效完整 REFUTED R2，旧 R1 不能被静默选取结案。现有 `proven_support` 会要求可采用支持报告的 `reviewed_report_refs` 覆盖全部当前适用完整反证；本文保持这一保守保护（不只处理时间上晚于支持的反证）。计算反证集合时，不能仅检查已交付 GDA 的报告：已真实保存的当前有效完整反证即使还未确认 GDA 交付，也必须阻止绕过并优先交付。当前局部反证、旧版本反证或 Host FAILED 不自动进入完整机制 REFUTED 集合，但实质影响解释的局部缺口必须向 GDA 可见并由 Agent 处理。

令 `F(h)` 为当前真实、适用、满足完整机制独立报告结构保护且状态 REFUTED 的具体评价集合（保留现行 COMPLETED 约束）。一次重新支持若要成为 eligible，必须有当前 HVA 对每个 `F(h)` 成员的实际复核：

```text
for f in F(h):
    require f was actually delivered to the supporting HVA subject
    require f matches this H and mechanism version and coverage
    require supporting entry explicitly identifies f's parent report
    require actual rationale addressing the material counterevidence
    require valid pinned review provenance (report entry and actual basis)
```

`reviewed_reports` 是 HVA 明确表达已处理相关反证的引用，不是 Host 自动填充所有 ID。Host 可以核定实际交付、目标、版本、引用集合及解释存在；不能机械证明其理由充分。对于同一 report_ref 中其他 H 的反证，不能将其误计为当前 H 的已复核项；内部按条目身份绑定。若对应报告没有当前 H 的完整 REFUTED 条目，就不是 `F(h)` 中该 H 的有效反证。不得通过评价项共用报告身份造成误复核。

### 10.3 正反例

| 已知情况 | 完整报告资格判断 |
|---|---|
| R1 完整 H1 SUPPORTED、实际交付且所有保护满足，无有效反证 | H1 报告层可用 |
| R1 只有 H1 局部 SUPPORTED，HVA 正常结束 | 不可用于 H1 完整支持 |
| R1 完整 H2 SUPPORTED，GDA 选 H1 | 不可用于 H1 |
| R1 完整 H1 PROVISIONAL，GDA 综合 SUPPORTED | 不可用于 H1 完整支持 |
| R1 PARTIAL / SUPPORTED | 有认识价值；保留现行 COMPLETED 门槛，不取得完整 RCA 资格 |
| R1 真实支持，R2 后来当前完整 REFUTED 未交付 GDA | 阻止旧支持绕过；优先实际交付 R2 |
| R3 当前完整 SUPPORTED，但未实际获得/复核 R2 | 不可恢复结案资格 |
| R3 当前完整 SUPPORTED，实际取得并明确处理所有相关反证，其他条件满足 | 可以重新成为报告层候选；不代表 Host 证明因果真值 |
| H1 机制版本变更，R1/R2/R3 绑定旧机制 | 历史评价；不能自动用于新机制 |

不要求所有候选都被反驳；竞争 H 的存在不自动锁死结案。也不根据 REPORT 状态强制 GDA 修改 H。完整 RCA Gate 是结论条件，不是读网、查归档或继续推理的限制。

---

## 11. Resource Policy：取消 Read Gate 后的独立验证资源保障

### 11.1 为什么不保留默认首交接读门

当前 `gate_gda_reads_until_first_handoff` 在存在活跃 H 且尚无合法 HVA 返回时限制 GDA 的物理读取。它试图解决 GDA 独自调查、HVA 不参与的问题，却将协作路径的接口失败放大为调查阻塞。Run 03 即无法派发 HVA，同时 GDA 不能自由补充网络观测；这不是严格的程序死锁，但造成有效调查路径受到约束。

目标架构区分：

| 机制 | 约束对象 | 目标 |
|---|---|---|
| 首交接 Read Gate | GDA 的物理读取动作 | 退出默认目标策略 |
| 完整 RCA Gate | 正式完整诊断的独立依据 | 保留，不放松 |
| 资源保障 | 可用于调查和收尾的实际预算 | 保留 HVA 与最终收尾的最低资源机会 |

GDA 可以在父范围、能力、实际可用资源和正常只读政策内补充材料，即使尚未完成第一次 HVA handoff。合法 accepted Goal 仍须实际派发或明确 BLOCKED。HVA 没有参与时完整 RCA 仍不能越过独立报告要求，但合法部分诊断、弃权和继续调查不会被锁死。不得用新的 `H_CREATED -> VERIFY_ONLY`、先验命令配额或工具相位代替旧读门。GDA 可能仍过多自己调查，这是待认知验收的风险，不以新硬门先验解决。

旧实现是否完全删除或保留明确的实验消融开关，必须在源码差距分析与用户授权时决定；本规格不修改现行生产默认值。

### 11.2 统一账本与资源分类

沿用实际 `BudgetResource` 维度，不建立 HVA 自有的独立总预算。当前枚举包含 `LLM_CALL`、`LLM_TOKEN`、`NETWORK_READ`、`EVIDENCE_ACCESS`、`ARCHIVE_SCAN_BYTES`、`MODEL_RAW_BYTES`、`SCOPE_PIVOT`；时间期限与角色轮数是既有独立约束，不与不同物理资源加总。是否某维度可强制实时计量，取决于真实当前能力和配置；不得将未配置资源默认为无限或把统计用量冒充硬配额。

| 资源 | 验证与收尾为何需要 | 保障原则 |
|---|---|---|
| LLM_CALL | 至少有机会执行 HVA 调查、报告及 GDA 消费/响应 | Case 启动时保护验证与收尾容量，不以首次 H 为触发 |
| LLM_TOKEN（若配置真实上限） | Workbench、工具及推理输出 | 使用实际资源政策与 SDK 计量，不因 cache 命中假称 token 未用 |
| NETWORK_READ | 某些命题需要新鲜运行观测 | 若环境支持且预算允许，为必要 HVA 调查预留；纯归档场景不强制新读 |
| EVIDENCE_ACCESS / ARCHIVE_SCAN_BYTES | 定位、查找、恢复合法归档材料 | 保留实际可用访问机会，不以“原文已采集”认为无开销 |
| MODEL_RAW_BYTES | 向 HVA 交付其自己的真实依据 | 不让 Scoping/GDA 默认耗尽原文首次交付额度；按主体已确认精确范围计费，重复呈现不重复扣减；租约不足时 BLOCKED |
| SCOPE_PIVOT | 必要且获授权的调查扩展 | 仅在该能力可用且实际配置允许时保障；不自动扩权 |
| deadline / role rounds | 调查、报告及收尾均需要时间与运行机会 | 局部租约/角色上限服从全案时间及角色剩余；不擅自延长 |

不要求每项都预留固定正数。例如当前网络快照没有新读能力，就不能为不存在的能力制造额度与 affordance。预留量由经授权的 Case 资源政策提供，具体数值、计量实现及工作负载合理性待 05、源码核查和实验确定；不是本次更改生产默认预算。

### 11.3 Case 启动时保护两类资源机会

选择在 Case 启动时根据现有资源账本配置建立两个逻辑保障额度，而不是在第一次 H 提交时临时争抢剩余量：

- `verification reserve`：未来真实 HVA assignment 所需的最低调查与报告机会（按实际资源维度）。
- `settlement reserve`：GDA 消费必要反馈、完成正式诊断响应及必要有界收尾的最低机会。

Scoping/GDA 的普通调查只能使用扣除这两类保障及其他在途操作后的可用资源。GDA 提交 `verify` 时由 Host 将真实 HVA 租约从可用验证保障和普通剩余额度中核定；不由 GDA 手工填写 lease quotas，也不需要首次 H 事件来启动保障。保护的是资源而非认知阶段。HVA 每次获得的局部租约需给合法 report 动作保留必要的结束机会，避免全部花在前置调查；不能承诺资源不足时一定正常报告。

下面是每一资源维度 `r` 的逻辑账本，使用非负整数（时间采用单独期限约束），不是新增持久化账本：

```text
L[r] = 已授权 Case 总上限
U[r] = 已确认实际消耗（按现有可靠计量及保守不确定性策略）
P[r] = 已签发或在途的真实预留（含活跃 assignment lease）
V[r] = 尚未分配给 HVA 的验证保护额度
S[r] = 尚未用于收尾的保护额度
F[r] = L[r] - U[r] - P[r] - V[r] - S[r]

invariant: U[r] + P[r] + V[r] + S[r] <= L[r]
invariant: all quantities >= 0
ordinary investigation: admit only within F and local bounds
```

`V/S` 可以映射为现有 BudgetLedger 中的 reservation 或由同一 Host 权威政策维护的保护份额；不能既将它们计入 `P` 又另行扣一次。若使用既有 reserve/commit/release，没有直接 transfer API，须在同一可恢复 Host 事务/串行临界区内实现等价转移，保证释放后重新预留之间不出现可被其他角色抢占的空档。不强制新增 Resource Manager 或第二本账。

若初始资源配置无法同时满足已配置的最低保障，应在 Case 启动预检明确配置不足；不偷偷增加 L、不默默将保护降为零并声称已有保证。可以由已有业务入口拒绝不满足政策的运行或经明确授权接受受限诊断模式，实际限制须可见；不将资源不足伪造成任务完成。

### 11.4 租约核定、消费与释放

一个 Assignment 的实际租约由 Host 在签发时核定：合法目标、真实能力、资源向量、现有 HVA 角色上限及 Case deadline 共同约束。若需求不能满足合法最低执行条件，Goal 明确 BLOCKED。不得给每个 Goal 自动创建额外预算。

```text
issue A1:
  validate current case/goal/scope/capabilities/deadline
  choose bounded local lease from protected verification + unprotected capacity
  atomically reserve/transfer and persist assignment
  keep final GDA settlement reserve protected

run A1:
  before each real call/read/access -> check local lease and Case authority
  account actual usage, including failed attempts and real repeated delivery per 02/03
  protect feasible HVA report-return opportunity within local lease

close A1:
  reconcile actual usage (no fake zero for uncertain side effect)
  persist report or status + checkpoint + budget outcome
  commit consumed resource; return unused reservation exactly once
  preserve unused original verification protection for future legitimate HVA
```

租约归还的政策：未用的原保护份额返回验证保护；从普通剩余额度借用的未用部分返回普通可用额度；已消耗不可退回。具体分配记账方式可复用现有实际记录；若无精确计量或副作用确认，先按 02/03 的可信边界处理，不释放无法确认是否已使用的资源。保护容量并非可无限循环使用，HVA 消费了验证资源就消耗了相应 Case 上限；没有自动充值或重新扩大 L。

一次 assignment 完成、获得一次 PROVISIONAL 或已有一个适用 REPORT，不意味着整个 Case 不再需要其他独立验证。默认保留未用验证保护直至 Case 正式结束（或明确、不可误解的受权终止/释放策略，不能在普通调查中自动取消）。最终收尾保护只能用于真实结束阶段的有界消费/响应与必要纠偏，不给普通调查自由透支；05 细化停止与资源释放时机。此约束不规定第几轮必须收口，不能借资源保护新增先 HVA 再读取的相位门。

### 11.5 数值演算（仅测试 fixture，不是生产默认）

假设某一资源维度 `LLM_CALL` 总额为 36，初始保护 V=8、S=3；示例不代表真实 HVA 最低次数、当前实验额度或建议实际配额。

| 时点 | 已消费 U | 在途租约 P | 未分配 V | 收尾 S | 普通 F |
|---|---:|---:|---:|---:|---:|
| Case 启动 | 0 | 0 | 8 | 3 | 25 |
| Scoping/GDA 已使用 18 | 18 | 0 | 8 | 3 | 7 |
| 签发 HVA 租约 8（来自 V） | 18 | 8 | 0 | 3 | 7 |
| HVA 实际消费 5，正常返还余 3 | 23 | 0 | 3 | 3 | 7 |
| GDA 正常读取/推理再消费 7 | 30 | 0 | 3 | 3 | 0 |
| 下一次 HVA 如合法最低条件可满足，分配 3 | 30 | 3 | 0 | 3 | 0 |
| HVA 用完 3 | 33 | 0 | 0 | 3 | 0 |
| 最终收尾实际消费 2、终态释放余 1 | 35 | 0 | 0 | 0 | 1 |

各行都满足总额约束；GDA 普通 F 为 0 并非首交接读门，而是实际普通资源已用尽。若第二次验证需要超过剩余，则明确 BLOCKED；并不保证任意多个验证任务都有足够容量。最终剩余不应继续启动已终止 Case 的调查。其他资源维度各自核算，不能用剩余 LLM_CALL 抵扣原文或物理读不足。保护目标是最低运行机会，不保证诊断成功。

### 11.6 可观察进展与失败计量

取消 Read Gate 后，GDA 的合法 observe 不被 HVA 未交接阻止，但仍受进展/实际预算约束。HVA 同样允许自由调查；错误反馈遵守 03：可恢复机械失败冻结（不清零）调查停滞计数，消耗真实调用预算且有界纠偏。真实合法执行但没有新可观察进展与机械错误区分。重复同一错误不能无限重试、也不能刷新停滞计数。停止原因和执行结果不等于认识评价。05 负责统一计数及终态政策，不建设语义进展评分器。

---

## 12. End-to-End Trace：CTBench Q1 的认知闭环与三个反馈分支

### 12.1 真实材料与推演边界

真实 C6-A 记录支持：任务为 `CORE_SW_01` 与 `CORE_SW_02` 的 `Vlanif120 / VRID 6` 双主症状，归因范围为 `CORE_SW_01`；两侧相关材料显示相同配置实地址 `10.1.120.253/24` 及双主，Run 01 HVA 的独立报告仍 PROVISIONAL。Run 03 的 `CORE_SW_01` 配置归档完整 217 字节已交付。实际 REPORT 尚未建立同源丢弃因果机制，三次均无完整 RCA。不得将示例中的 Eth-Trunk1 物理连接、STP 状态、报文计数器或假想 SUPPORTED/REFUTED 当成实测或 ground truth。

以下 `H1/H2/G1/A1/R1/E*` 为目标规格示意短引用。模拟每轮意图、Host 反馈及评价范围，用于验证逻辑契约，不要求实际 Agent 按同一顺序工作，不运行新的模型。

### 12.2 GDA 建立认识并委派

| 轮次 | 实际可见内容（假设性的目标视图） | Agent 自主意图 | Host 必须完成 |
|---|---|---|---|
| S | 任务症状与初始范围 | 发现环境、归档观测、环境 handoff | 保存 ScopingResult；不写 C/H |
| G1 | Scoping PARTIAL 摘要、两侧相关 Capture 目录 | `look([cap_01, cap_02, cap_03, cap_04])` | 逐项物化；SDK 确认后登记 GDA 自己的 E 交付 |
| G2 | 两侧配置与运行状态 | `hypothesize` 建立 H1（重复地址影响通告处理）和 H2（L2 通路隔离），均为未评价 | 原子保存候选，返回正式 H1/H2 |
| G3 | 已提交 H、已有材料和未决问题 | `verify` 提出局部判别问题 | 校验目标绑定、Locate 提示、授权及资源，持久化 REQUEST/Assignment，实际启动 HVA 或明确 BLOCKED |

```yaml
verify:
  target_hypotheses: [H1, H2]
  coverage: premise
  purpose: distinguish
  question: "Do the relevant advertisements reach the peer before protocol processing?"
  rationale: "Identify whether available observations distinguish path loss from processing failure."
  focus_devices: [CORE_SW_01, CORE_SW_02]
  reference_cues: [cap_03, cap_04]
```

两种机制可能共存，不要求 Host 以 H2 支持作为 H1 反证。H1/H2 不是 Q1 实验的实际两条提交结果，而是本次目标推演。

### 12.3 HVA 自主调查

| 轮次 | HVA 自主意图 | Host 必须完成 |
|---|---|---|
| V1 | 查看自己未消费的配置/VRRP 状态、相关结构或领域知识 | 在同一 assignment 合法范围内查阅；只读独立批次按 03 执行；实际 SDK 交付登记 HVA 自己的范围 |
| V2 | 根据命题决定补充运行状态或路径相关新观测（若实际能力支持） | 直接核定 observe，不需逐命令 grant；必要时 request_scope/真实定向发现 |
| V3 | 可选提交具有共享价值的 C/R，并形成独立评价 | 依据、来源、版本与权限校验；返回正式身份；不要求为了报告补齐整图 |
| Vn | 提交实际 report，明确覆盖/认识/局限 | 真实执行身份、依据闭包、报告原子持久化、租约结算，生成可交付 handoff |
| G4 | 报告内容、重要缺口、共享认识、实际剩余资源 | GDA 消费报告并自行选择继续、修订或响应 | 02 真实交付确认；01 相关工作台；不替 GDA 自动推进状态 |

调查方式不是固定剧本。HVA 可以仅复用合法归档，也可需要新的观测。如果缺少能力，必须诚实表达限制，不能凭空制造 stats 命令回显或物理读权限。

### 12.4 Branch C：判别未决（与当前实验认识边界相近的假设性推演）

假定 HVA 重新取得两侧配置/运行状态，发现某个已合法采集的计数不能区分通告未到达还是到达后拒绝（计数器实际语义需要确认）：

```yaml
report:
  evaluations:
    - target: H1
      coverage: premise
      proposition: "Both peer interfaces have duplicate configured real IP."
      status: SUPPORTED
      rationale: "Both independently delivered interface configurations show the same address."
      basis: [E11, E12]
    - target: G1
      coverage: premise
      proposition: "Advertisement arrival before processing"
      status: UNDETERMINED
      rationale: "Available observations cannot distinguish loss locations."
      basis: [E15]
  summary: "The configuration premise is supported; the discriminator is unresolved."
  unresolved: ["Actual peer advertisement arrival and processing", "Operational L2 path"]
  limitations: ["No established packet-level discriminator in the available observations."]
```

Host 记录真实正常结束时为 COMPLETED，报告仍不具备 H1/H2 完整机制支持资格。GDA H 若均未评价，divergence 为空；局部前提得到支持不意味着整个 H 为 SUPPORTED。GDA 可选择更多有价值的调查或给出有依据的 partial。不能断言环境一定无法再提供证据，只有在实际调查和权限限制支持时才声称不可观测。

### 12.5 Branch B：真实反证与认识修订

反事实 fixture 需要真正对应 H1 的必要条件，而不是单独伪造一个 REFUTED 字符串。

例如把 H1 明确限定为“在该症状期间相关 peer 通告已经到达指定接收处理边界，随后因为地址冲突而被丢弃，导致双主”。如果获准取得的真实/受控 fixture 证据能够证明：在与症状相符的时段，相关通告未到达该边界；已覆盖与命题相关的全部可用路径，并能排除记录缺失、计数语义误解等足以破坏该判断的条件，那么这会反驳 H1 所限定的必要前提。该证据示例不是对 Q1 已完成的调查。

若实际只发现一个 Eth-Trunk1 DOWN、某成员口 DOWN 或一个 VLAN 配置不一致，仍可能存在其他路径；最多表明有价值的局部线索，不能自动判为 H1 REFUTED 或 H2 完整 SUPPORTED。重复 IP 本身仍可能存在，其他机制也可能共存。完整评价需由 HVA 对真实因果命题独立调查。

为得到完整 H1 REFUTED，可由 GDA 在局部判别后明确发起针对 H1 的全机制 Goal（或者初次 Goal 本就明确请求该完整覆盖）。示意：

```yaml
report:
  evaluations:
    - target: H1
      coverage: full_mechanism
      proposition: "The bound H1 mechanism explains the dual-master in the observed incident."
      status: REFUTED
      rationale: "<Explain actual evidence contradicting H1's required arrival premise; match incident time and path coverage.>"
      basis: [E16, E17]
  summary: "<Actual independent refutation and its scope.>"
  unresolved: ["Whether the competing mechanism fully explains the incident and its configuration-level cause."]
  limitations: ["<Actual observation limits.>"]
```

E16/E17 必须来自合法受控材料或真实观测并被 HVA 实际获取；此处只是结构占位。若原 Goal 是 premise，则应报告局部 REFUTED，不越权升级全机制覆盖。HVA 可提交其有意义的局部 C4/R；GDA 实际获得 R 后决定 revise，可能降低 H1、修订机制、撤回或转向其他解释。H2 仍需自己的完整支持与配置锚点，且归因必须在 CORE_SW_01 允许范围内。Host 不自动修改 H1/H2，不将 CORE_SW_02 的状态直接当归因。

### 12.6 Branch A：完整机制获得独立支持

反事实 fixture 必须具备足以支撑实际目标机制的材料，而不仅确认 IP 重复。局部判别 Goal 即使得到到达证据，也不自动获得完整支持。GDA 可进一步提出完整 H1 的 Goal，HVA 独立处理必要前提、机制、真实症状连接及实质反证后，若其评价确实支持完整机制：

```yaml
report:
  evaluations:
    - target: H1
      coverage: full_mechanism
      proposition: "The bound H1 mechanism explains the task symptom."
      status: SUPPORTED
      rationale: "<Actual causal explanation, supported conditions, treatment of material counterevidence.>"
      basis: [E11, E12, E18, E19]
      reviewed_reports: [] # 仅当没有须处理的既有有效完整反证；否则明确采用真实已复核报告
  summary: "<Actual independent evaluation and remaining scope limits.>"
```

该模板不是实测 SUPPORTED；E18/E19 必须由受控真实依据支撑。正常结束、合法持久化并实际交付 GDA 后，GDA 可以明确采用报告，修订综合认识，检查最终配置锚点及症状解释；完整 RCA 是否准入仍由 05 核定。若后来反证已存在或新增，按 §10 禁止旧报告绕过。

### 12.7 认知对照的完成定义

固定相同已提交 GDA H、初始合法材料、资源与角色上下文，分别提供具有真实受控材料依据的支持、反证、未决反馈，观察 GDA 的实际动作与认识更新是否合理分化。

- 支持分支：可能增强或细化解释，并根据正式门槛考虑结案。
- 反证分支：应处理具体反证，合理弱化、修订或放弃相关机制；不要求任何特定 status 字符串作为唯一合格行为。
- 未决分支：应保留不确定性，调查有价值的判别条件，或给出边界清楚的部分诊断。

免费 Mock 可验证同一 pre-feedback 状态下不同有效报告是否真实到达工作台、动作准入及 ECH 提交是否正确；脚本规定的下一步不能作为模型自主认知证据。真实模型对照另行授权，不能将人工编写的反事实 JSON 当成真实 HVA 推理结果。

---

## 13. Design Invariants and Counterexamples

### 13.1 不变量

| 编号 | MUST / MUST NOT |
|---|---|
| I-V01 | GDA 持有全局 H 写权限；HVA 不创建或覆盖 H 综合状态；Scoping 不主动写 E–C–H。 |
| I-V02 | Goal 是意图、Assignment 是授权、Investigation 是 HVA 自主活动，互不替代。 |
| I-V03 | 每个 accepted Goal 实际派发或明确 BLOCKED，崩溃恢复不得静默遗失或重复派发。 |
| I-V04 | 目标、版本、Case 与归因范围明确绑定；旧意图不得静默重绑。 |
| I-V05 | 可选 cue 只作 Locate；不要求 GDA 先读，不赋予 HVA Cite，不因非必要提示错误阻塞合法 Goal。 |
| I-V06 | 初始调查范围逐项核定，不自动授权全部对端；正常已授权只读直接执行；用户归因边界保持。 |
| I-V07 | HVA 自主选择真实工具与材料，跨主体直接引用资格隔离；无强制重复物理读取。 |
| I-V08 | 一个 Assignment 最多一份正式 REPORT；多目标评价按实际条目绑定，不引入 Assessment。 |
| I-V09 | 报告实际覆盖不因 Goal 名称、执行完成或其他条目自动升级。 |
| I-V10 | 方向性独立评价有真实合法依据；完整机制必须有 HVA 自身实质材料，不仅复述 GDA。 |
| I-V11 | 报告保存、真实交付、Agent 采用为不同事件；仅 ID、失败状态、checkpoint 不得冒充独立评价。 |
| I-V12 | 执行结果与认识状态正交；机械失败、预算停止均不自动 REFUTED。 |
| I-V13 | 完整 RCA 的每个 H 都须明确采用适用且已交付的真实 COMPLETED / FULL_MECHANISM / SUPPORTED 独立报告项。 |
| I-V14 | 已保存的适用完整反证即使未交付 GDA 也不得被旧支持绕过；复核必须真实、按目标绑定。 |
| I-V15 | 普通认识修订不无故撤销报告；机制/归因/适用性实质变化不能复用旧完整报告。 |
| I-V16 | 认识差异仅投影可比评价；Host 不裁决因果、不自动推荐命令、不自动覆盖状态。 |
| I-V17 | Read Gate 退出目标默认；资源保障自 Case 启动，实际总预算、角色/时间上限不扩大。 |
| I-V18 | 租约、实际消耗与未使用释放真实核算、幂等、可恢复；不新增第二总预算、不因重复恢复扣费或漏计。 |
| I-V19 | 中间合法认识与原文在失败后保持可恢复；不伪造 REPORT、不将停止改写为诊断。 |
| I-V20 | 不要求固定 H 数量、固定排障步骤、所有未知关闭或未选候选全部证伪；不新增重型认知状态机。 |

### 13.2 禁止行为速查

| 错误实现 | 为什么禁止 | 正确行为 |
|---|---|---|
| `verify` 必须列出所有 CLI，否则不派发 | 调查规划泄漏回 GDA | Host 核定任务范围，HVA 自选命令 |
| cap 已折叠或未读，Goal 选择器拒绝 | 混淆 Locate/Cite | 按用途核定，真正依据仍要交付 |
| 一个错 cue 使合法 Goal 丢失 | 非必要提示变准入门 | warning 并继续合法部分 |
| 把 focus_devices 当权限凭证 | GDA 越过 Host | 逐项核定，必要范围不足明确 BLOCKED |
| 自动给所有邻居读取权 | 扩权超出明确政策 | 必要时 request_scope |
| HVA 读取 CORE_SW_02 后把故障归因到它 | 混淆读与归因 | 保持用户归因限制 |
| GDA 的 Receipt 自动复制给 HVA | 共享材料不等于独立消费 | 实际独立交付 |
| HVA 收到 GDA 的 SUPPORTED，自动提交支持 | 认识独立性丢失 | HVA 自己判断与取证 |
| Goal 为 full，局部事实支持就把 REPORT 标 full | 请求覆盖冒充实际覆盖 | 实际局部评价与局限 |
| `REFUTED_H1_SUPPORTED_H2` 复合枚举 | 混淆目标与状态 | 多条目独立四值评价 |
| R1 的 H1 支持自动使 H2 也支持 | 报告身份不等于所有目标结论 | per-target 准入 |
| Host FAILED 当作 REPORT | 执行状态伪造认识 | 失败原因与已合法部分结果 |
| R1 已写 DB 就声明 GDA 已采用 | 混淆保存/交付/采用 | 真实 SDK 交付及 GDA 明确选择 |
| 将 C/R 或 checkpoint 用于替代完整独立 REPORT | 破坏独立评价权威 | 保留独立 gate |
| 看到新 REFUTED，Host 自动修改 H | 越过 GDA 认知权 | 展示反证，GDA 自主修订 |
| 只查 GDA 已见反证，遗漏已保存未送达反证 | 支持选择绕过 | 检查全部当前适用完整反证 |
| 重复派发仅因 handoff 丢失 | 无谓成本、重复执行 | 恢复已持久化报告并交付 |
| 预算预留在首次 H 才启动 | 可能早已耗尽 | Case 起始保护 |
| HVA 完成一次就解除所有验证保护 | 后续必要验证可能饥饿 | 按真实终止/保护政策释放 |
| 因 HVA 未返回禁用所有 GDA observe | 重新引入 Read Gate | 只做真实权限/资源准入 |
| 强制两个 H 或要求每个 H 都被验证 | 形式主义、非必要调查 | 以实际解释需求驱动 |

### 13.3 Non-goals

不新增 Judge/Critic/Recovery Agent；不新增 Goal Manager、Assignment Manager、Conflict Manager、Assessment 子系统、第二 ECH 或跨 Case 知识池；不引入 LangGraph、队列编排或默认多 HVA 并行；不重接 Repair、Finding 或内部 Checker；不清理未核查的 Lead/Need/定向发现消费者；不以缓存、预算、真实模型实验掩盖执行缺陷；不宣称语义可靠性或因果 soundness 已通过形式证明。

---

## 14. Acceptance Criteria：工程验收与认知验收

### 14.1 方法与前置

本节是待执行的验收契约，不是已执行测试报告。优先使用真实生产 Host、MockTransport/可控网络适配器、真实授权和 SQLite 持久化，不只调用纯 schema validator。观察真实 wire、事件顺序、实际执行次数、目标绑定、真实 Receipt/报告交付与资源账本；正反例须经过同一生产入口。

在新的付费模型对照前，D1 语义稳定投影、D4 选择器与引用分离及固定输入/阶段停止入口必须通过。固定输入使用相同合法归档材料与语义相同拓扑进入新 Case；短 ID/Case ID 允许变化，规范化语义成员须一致。能在已合法接受/签发的指定边界停止且不启动 HVA SDK；阶段性测试不能把默认全流程当固定输入。

### 14.2 免费工程验收矩阵

| 编号 | 场景 / 输入 | 必须观察到的结果 |
|---|---|---|
| T-V01 | 新 H 与依赖其身份的 verify 同批 | 已合法创建可保存；未绑定依赖拒绝；下一轮用正式 H 可派发 |
| T-V02 | 合法单 H 完整 Goal，无命令清单 | 接受、REQUEST、签发、HVA 启动；绑定当前机制及归因 |
| T-V03 | 两个已提交 H 的 premise/distinguish | 一 Goal、一 Assignment；两个目标分别绑定；不因多 H 拒绝 |
| T-V04 | 完整多 H Goal | 对各 H 绑定完整请求；资源不足明确 BLOCKED；不得静默丢目标 |
| T-V05 | distinguish 只含一个 H、未知/重复目标或过期绑定 | 清楚机械拒绝；未接受、不启动 HVA |
| T-V06 | 已完整收到 217 bytes，原文折叠并从默认摘要移出 | 对应 Capture cue 仍合法，Goal 可派发，不需重复 look |
| T-V07 | 可授权定位但 GDA 未读的 cue | 允许指路；GDA/HVA 均不自动获得正文引用资格 |
| T-V08 | 非必要 cue 拼错或不可披露，其他目标有效 | 逐项安全 warning，Goal 继续；不泄露非法对象细节 |
| T-V09 | 明确必需对象无法授权 | 不偷换命题；拒绝接受或已接受后明确 BLOCKED |
| T-V10 | accepted 后、REQUEST 前进程中断 | 恢复同一 Goal 或明确 BLOCKED；无静默遗失 |
| T-V11 | 重放同一已提交 verify action | 不新增第二 Goal/assignment；返回权威已有状态 |
| T-V12 | 签发时租约/授权保存失败 | 不伪造成功 assignment；资源一致；保留实际失败信息 |
| T-V13 | 合法初始 seed 与父级可读范围 | 实际授权逐项核定，focus 非凭证，不自动全邻居 |
| T-V14 | HVA 在既有合法设备上选择未由 GDA 指定的只读命令 | 直接执行核定后的读；无 request_verification_read 前置 |
| T-V15 | HVA 选择未注册能力、写命令或未授权设备 | Gateway/Host 拒绝，无实际非法执行 |
| T-V16 | HVA 请求合法新增相关调查设备 | 父政策、预算及版本核定后成功；实际 scope 更新，归因不变 |
| T-V17 | 请求超出父 Case 范围或自行变更归因 | BLOCKED，不扩权；不需 GDA 认知审批替代安全 |
| T-V18 | 真实定向 Scoping 子任务 | 授权与租约守恒；仅环境 handoff；HVA 自己独立交付/评价 |
| T-V19 | HVA 开场 GDA 已读四份配置 | HVA 目录和预览按实际范围；不默认复制全文或继承 Receipt |
| T-V20 | HVA 读取未在 reference_cues 的合法 Capture | 允许；目录白名单不存在；自身交付正确 |
| T-V21 | HVA 复用 GDA/Scoping 已有适用归档 | 无新 NETWORK_READ；真实访问/扫描/原文/SDK 成本核算 |
| T-V22 | Skill + 多项独立查询或多个已授权 read | 依 03 独立逐项执行，错误项不抹除合法结果 |
| T-V23 | HVA 未交付归一化事实作 report basis | 正确拒绝；不能因 raw 同源或其他角色读过而放行 |
| T-V24 | 共享 Claim 仅间接闭包 vs HVA 自己真实材料 | 允许有来源的认识消费；仅复述 GDA 不得满足完整独立支持；不强制复制全部闭包 |
| T-V25 | 合法已折叠 HVA Evidence 作 REPORT 新依据 | 不因当前窗口缺失拒绝；适用及授权仍检查 |
| T-V26 | 一个 REPORT 含 H1 局部支持、Goal 问题 UNDETERMINED | 原子保存一份报告；实际目标/覆盖不同；无顶层合并 verdict |
| T-V27 | 完整 Goal 实际只支持局部前提 | 允许合法局部报告；不自动升级为完整支持 |
| T-V28 | 未请求完整覆盖或未授权目标声称 full_mechanism | 拒绝非法评价范围；不静默丢条目；可合法缩小重新提交 |
| T-V29 | 多条目报告中某个必要依据非法 | 报告整体原子失败，保留合法中间 C/R；反馈全部可判定错误 |
| T-V30 | HVA 正常 report UNDETERMINED、合法空评价或 PROVISIONAL | 真实保存并回传；执行正常不产生 SUPPORTED gate |
| T-V31 | HVA 机械失败、无报告；Run 02 型 stop_reason + interaction_error | 双原因回传，无正式报告 ID，无独立评价；中间认识可恢复 |
| T-V32 | 合法 PARTIAL / SUPPORTED 报告 | 可保留认识及部分诊断依据；不满足 COMPLETED 完整 gate |
| T-V33 | report 保存失败、恢复或不明提交 | 不假成功；先核对权威记录；不重复创建或丢已保存报告 |
| T-V34 | report 已保存，GDA 下一次 SDK 请求失败 | REPORT 保持可恢复；未确认交付不准采用；恢复同一报告，不重跑 HVA |
| T-V35 | GDA 收到 report ID 或不足内容摘要 | 不生成完整报告采用资格；后续确认充分实际内容后才可采用 |
| T-V36 | GDA 未评价、局部/全机制、同版本不同状态组合 | divergence 只呈现真实可比状态差异，不自动写 H |
| T-V37 | GDA 综合状态更新，机制未变 | 仍适用报告保留；普通认识修订不误失效 |
| T-V38 | 机制/归因/材料/任务适用性变化 | 旧报告不自动用作当前完整机制；保留历史记录及合法已得材料 |
| T-V39 | 跨 assignment 恢复旧 Receipt；同一可信主体恢复 | 新 assignment 不继承；真实连续主体按 02 核定 |
| T-V40 | R1 仅支持 H1，selected 同时包含 H1/H2 | H2 报告条件不满足；不能由同一 report_ref 自动放行 |
| T-V41 | 一个多条目 R 同时实际完整支持两个 H，GDA 分别明确采用 | 逐 H 核定实际条目及依据、交付；报告层可用，仍须 05 其他条件 |
| T-V42 | 当前完整 SUPPORTED，后有当前完整 REFUTED 尚未交付 GDA | 阻止旧支持结案；优先交付反证 |
| T-V43 | 新支持未真实复核反证、复核旧版本/其他 H 条目 | 不恢复报告层资格 |
| T-V44 | 新完整支持真实复核所有当前适用完整反证、其他条件满足 | 报告层候选可恢复；不宣称语义因果已由 Host 证明 |
| T-V45 | Case 初始保护 V/S、Scoping/GDA 尝试耗尽普通 F | 普通资源耗尽时保护仍在；无新增总预算，不依首次 H |
| T-V46 | HVA 签发/消费/返还、重复恢复与中断 | 各维度守恒；未用份额按来源返还；真实使用不退款；不重复 lease |
| T-V47 | 无合法 HVA 最低资源/能力，或 Case 时间到期 | 明确 BLOCKED/真实停止；保留已有合法材料，不伪造报告/扩预算 |
| T-V48 | GDA 已建 H 但未完成首次 handoff，仍有合法读取资源 | observe 可按目标默认执行；没有等价 Read Gate；完整 RCA 条件不被放松 |
| T-V49 | 首次机械失败、重复机械失败、合法无进展 | 冻结不清零、有界纠偏；真实计量；区分 NO_PROGRESS 与执行停止 |
| T-V50 | 固定 pre-feedback GDA 状态，真实受控依据支撑 A/B/C 三分支 | Workbench 分别呈现正确评价/理由/缺口；相关 revise/respond 事务及报告资格正确，不把 Mock 行为称为自主认知 |

### 14.3 必须复现 C6-A 的三个关键执行闭环

1. Run 03：先真实交付原 217 字节材料，随后使正文和默认摘要不包含相应 Capture；以合法定位 cue 委派，应走通 Goal 接受、assignment、真实 HVA 启动或明确受权 BLOCKED。未交付归一化作为直接 basis 仍拒绝。若通过只因为测试绕开 Host 或人为注入 `delivered_material_refs`，不能达标。
2. Run 02：合法 Skill 与查询组合、正常范围内的 HVA 多读取意图，应不再受旧逐命令 grant 批次禁令；错误 basis 仍拒绝。模拟真正失败，GDA 必须看到准确停止原因及末次交互错误，无伪造 report。合法替代依据能生成独立报告并实际回传。
3. Run 01：真实 HVA PROVISIONAL/局部支持回传，GDA 自行上推综合 SUPPORTED 的模拟动作可以保持认知自主但完整报告层不合格；向模型提前呈现差异/缺口。独立验证 gate 必须由专门对抗场景直接到达，不能以更早结案字段拒绝冒充 gate 测试。

### 14.4 真实认知验收（另行授权）

只有固定输入及上述关键执行正确性达标、用户明确实验目标及预算后，才考虑真实模型验收。同一冻结配置独立运行三次，逐次分析工程链路、实际 SDK 请求、认知行为与差异，不自动增加场景/消融/付费次数。优先 CTBench Q1。记录：

| 指标 | 计量边界 |
|---|---|
| 合法 Goal 接受后派发结果 | 分母为实际 accepted Goal，BLOCKED 明确分类；不把预准入失败当静默丢失 |
| HVA 实际启动与有效 REPORT | 分开统计真实启动、合法 report、执行状态与 GDA 实际交付；不能只数 report 类型事件 |
| HVA 调查自主性 | 是否自选受权材料/命令及处理缺口；是否被 GDA 精确命令剧本支配 |
| 验证覆盖 | 前提、判别问题、完整机制分别评价；不能只用报告 SUPPORTED 标签统计 |
| 反馈驱动修订 | 基于同一目标及真实反证观察 GDA 合理修订，不机械要求固定 status 或不同字数 |
| 机械摩擦 | 参数/引用/授权申请/批次重复、实际重读字节及失败原因 |
| 资源公平 | Scoping/GDA 是否耗尽验证/收尾机会，保护是否真实、是否形成不必要阻塞 |
| 诊断质量 | 完整/部分/弃权及真实 stop_reason；根因正确性、粒度、证据充分性、未决实质性 |

前几项执行事实可自动统计；判别价值、认识修订、实际语义独立性和诊断准确性需要有真实材料与 ground truth 或经验证的人工/离线评价。不要引入在线 Judge 来定义这些指标。工程通过不等于真实 Agent 能完成诊断，部分诊断格式正确也不代表认知已经达标。

---

## 15. Migration Boundary：目标处置方向（不是实施授权）

| 对象或机制 | 目标处置 | 说明 |
|---|---|---|
| Scoping/GDA/HVA | RETAIN | 三角色及认识权分离 |
| Python asyncio / 同步等待式 Host 委派 | RETAIN | 不增加调度框架 |
| VerificationGoal / Assignment 持久化 | RETAIN / REFACTOR | 薄意图、明确目标绑定、真实授权及恢复 |
| REQUEST / REPORT / HANDOFF | RETAIN | 保留协作语义、真实交付 |
| `verify_open` 精确 targets/cli_reads/混合 evidence_refs | REPLACE | 以 03 verify 及 02 Locate/Cite 分离替代对外合同 |
| `request_verification_read` 正常范围逐命令双段 | DELETE（对外合同） | 不删除真实 Gateway/Host 安全准入 |
| `verification_host.py` 权限与范围 | REFACTOR | 有界自主读取及真实扩域；不自动授权所有对端 |
| GDA/HVA 交付账本与作用域 | REFACTOR | 复用 02 权威语义，保留真实主体隔离 |
| `VerificationReport` 单 target/status | REPLACE/REFACTOR | 一 assignment 一报告、逐目标评价；审查所有消费者 |
| `report_admission.py` 当前性、COMPLETED、适用反证检查 | RETAIN / REFACTOR | 逐评价绑定；不得放松完整支持门槛 |
| `completed_reports` / checkpoint / handoff | RETAIN / REFACTOR | 报告与执行状态区分；恢复幂等、实际交付 |
| 原文 handoff 默认全文复制 | REPLACE | 目录、少量合法预览、HVA 独立按需取证 |
| `gate_gda_reads_until_first_handoff` | REMOVE FROM DEFAULT | 实现最终是否删除或保留受权消融开关待审 |
| BudgetLedger | RETAIN / REFACTOR | 统一真实资源，保护独立验证与收尾，租约守恒 |
| NO_PROGRESS | REFACTOR（05） | 机械错误与合法无进展分开 |
| 已有 Lead / Need、定向发现的实际消费者 | RETAIN UNTIL AUDITED | 不在本轮擅自扩大删除闭包 |
| Assessment、Question、Finding、内部 Formal Checker | DO NOT REINTRODUCE | 不恢复旧认知对象与证明链 |
| Judge/Critic、Conflict Manager、新状态机框架 | DO NOT INTRODUCE | 不新增额外角色/权威系统 |

源码差距分析必须核对单目标 REPORT 的全部真实消费者（保存与恢复、Workbench 投影、H 认识引用、结案、反证、原文交接、旧 trace 工具等），不允许为了兼容错误历史语义永久保留新旧两条权威链。历史案例恢复需要明确可验证的迁移/只读兼容策略；旧报告缺少新覆盖/交付/主体证据时不能自动补成合格独立报告。本文不指定具体删除文件、代码 diff 或数据库迁移方案。

---

## 16. Specification Handoff：已冻结与尚待确认

### 16.1 本文选择并定义的目标合同

- H 驱动 Goal，覆盖与目的正交；多 H 目标独立绑定，可请求局部判别或分别完整机制；无 H 通用任务不作为默认入口。
- 同步等待式真实协作，接受/签发/启动/报告/交付/采用分开审计；一 accepted Goal 派发或明确 BLOCKED。
- 初始授权按合法目标种子及可选起点逐项核定，正常只读直接执行；扩域由 Host 安全核定，不需 GDA 命令审批。
- 每个 Assignment 最多一份 REPORT，实际目标条目可为 H 或当前 Goal 问题；四值及实际覆盖逐项绑定，不创建 Assessment；完整支持与反证按条目核定。
- 保留现有 `COMPLETED` 完整报告 gate；后续复核真实适用完整反证，未交付的已保存反证也不得被绕过。
- Case 启动保护验证和收尾资源，按实际租约消费/释放，不提高总额；Read Gate 退出目标默认。
- GDA 独占全局认识修订；HVA 自主取证及评价；失败状态不是认识；无新增 Manager/Judge/重型状态机。

### 16.2 由 05 确定的内容

| 事项 | 本文已确定的边界 | 05 的职责 |
|---|---|---|
| 正式完整 RCA | 每个选 H 的适用独立完整支持条目及反证规则 | 选定 H、配置锚点、症状解释、替代解释处理、最终准入及 DTO |
| Partial / Abstention | 独立认识产物；执行结果不等于诊断；可消费合法局部/不确定 REPORT | 最小实质内容、部分诊断与弃权契约、强制停止保存语义 |
| 终止 | HVA execution_outcome 与认识正交；失败不得伪造 REPORT | Case/角色停止原因、纠偏与 NO_PROGRESS、终态优先级 |
| 资源 | 统一预算、起始保护 V/S、有界租约、不扩大总额 | 最终收尾何时使用 S、最后合法响应机会、退出与回收政策；具体数值需实测确认 |
| 反馈 | 真实 REPORT、适用性、失败详情、实际交付 | `respond` 失败/继续/收口反馈，与 03 对外契约一致 |

### 16.3 与现行 AGENTS.md 的关系

当前 `AGENTS.md` §3.2、§3.3、§4、§5.1–5.4 已定义 GDA/HVA 职责、E–C–H、四值、REQUEST/REPORT/HANDOFF、独立报告与合法完整 RCA，本文延续这些权威原则。其 §5.5 首交接 Read Gate 仍是当前生产默认；现行精确命令/选择器、单目标 REPORT、结案和委派入口仍由当前生产规范及源码控制。本文选择的多条目报告、初始范围、资源保护、协作语义均为目标设计。六份规格确认后统一协调 AGENTS.md；再执行只读源码差距分析、计划审阅、获授权实施与免费验收。不能借本文提前修改生产策略。

### 16.4 依据及局限

本次直接阅读 00–03 号实际规格、现行 AGENTS.md、C6-A 报告，并局部核查历史源码包中 `contracts/goals.py`、`contracts/enums.py`、`case/budget.py`、`case/orchestration/verification_runner.py`、`verification_host.py`、`report_admission.py` 的相关实现。真实 SQLite 事件和计量依据为 C6-A 审计报告，未在本次重新全量解包/replay 或重新核验每个 SQLite 事件；未完成所有下游消费者、Provider/跨进程恢复能力和权限注册的源码差距审计。具体阈值、租约数值、物理持久化结构和真实认知收益仍待验收。Q1 的三个分支是明确的目标/受控反事实示意，不是新真实结论。

本次未改生产代码、Prompt、AGENTS.md、预算或停止条件，未执行上述 50 项测试，也未运行付费模型实验。

参考文件（仓库正式文件名以实际归档为准）：

- `AGENTS.md`
- `Anthill_Agent_Harness_Architecture_Specification.md`
- `Anthill_Workbench_and_Context_Lifecycle_Specification.md`
- `Anthill_Knowledge_Access_and_Reference_Semantics_Specification.md`
- `Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md`
- `docs/Anthill_GDA_C6_A_Real_Agent_Stability_and_Engineering_Audit_Report.md`
- `Anthill_Post_C6A_Harness_Cognition_and_Architecture_Discussion.md`
- `Anthill_Post_C6A_Agent_Harness_and_Authority_Discussion.md`
- `Anthill_Post_C6A_Harness_Reform_Opinions.md`
