# Anthill Diagnostic Response and Termination Specification

> **文档编号：05 · Diagnostic Response and Termination Specification**
> **版本：v1.0**
> **日期：2026-12-07**
> **性质：目标接口与行为规格，待用户审阅确认；不是实施授权。**
> **范围：单 Case、只读网络故障诊断，Scoping / GDA / HVA。**
> **上位规范：** `Anthill_Agent_Harness_Architecture_Specification.md`（00）。本文依赖 01–04 的知识呈现、引用、原语、独立报告及资源契约，不重新定义其权威语义。本文不授权修改生产代码、Prompt、AGENTS.md、停止阈值、资源配置或运行付费实验。

## 0. 摘要与阅读约定

Anthill 的诊断输出必须与实际认识一致：有充分独立验证的完整机制才能进入正式完整 RCA；若证据仅支持某一局部认识，应正式交付部分诊断；若没有实质诊断依据，则允许诚实弃权。执行失败、授权不足、预算终止和认识未决不是同一种事情。

本规格收敛三个问题：

1. GDA 怎样以尽量自然的认知意图表达最终诊断，而不填写 Host 的账本试卷？
2. Host 怎样保留独立 REPORT、来源、当前性、配置锚点及症状覆盖的确定性准入保护，而不替 Agent 判定因果？
3. 当调查停滞、机械纠偏耗尽、资源不足或异常中断时，怎样保留已提交的认识、真实记录停止原因，并在实际可用资源内提供有界收尾机会？

**核心设计：Diagnostic Product（认识产物）与 Execution Termination（执行终止）正交。** `respond` 是 GDA 唯一目标诊断响应原语；终止是 Host 的执行控制职责。合法部分诊断不是完整 RCA 的降级伪装；Host 生成的停止快照也不是 Agent 提交的部分诊断。

MUST / MUST NOT 表示目标强制契约，SHOULD 表示默认政策。示例中的短引用、状态投影、字段、事件名用于描述逻辑合同，除明确选定的 Agent-facing 语义外，不要求逐字新增 Python 类、事件类型或数据库表。所有验收场景是待实现/执行的规范，不代表已通过测试。

### 0.1 核心设计决策

| ID | 决策 |
|---|---|
| D01 | 认识产物与运行结果、停止原因、工具 outcome、REPORT 评价分离 |
| D02 | GDA 使用 `respond(complete/partial/abstain)`；Host 不自动改写诊断决定 |
| D03 | 每个选中 H 必须明确采用符合 04 §10 的独立完整机制支持；当前有效反证不可绕过 |
| D04 | 完整 RCA 需要实际归因、来源合法的定位锚点、明确因果解释与全部任务症状覆盖 |
| D05 | Host 自动绑定确定性身份、版本和来源，不替 Agent 选择机制、报告、配置原因或判断替代解释 |
| D06 | Partial Diagnosis 是正式产物；允许无正式 H 的实质局部认识；不强制完整 RCA gate |
| D07 | 强制停止且无合法响应时，只保存认识快照与真实限制，不生成虚假 partial 或 abstain |
| D08 | 终态提交为可恢复的唯一业务提交；最终准入基于权威状态而非 Workbench 切片 |
| D09 | `NO_PROGRESS` 只描述可观察调查停滞；机械错误冻结不清零，独立纠偏有界 |
| D10 | Case 起始保护验证及收尾资源；有界收尾只消费实际可用额度，不成为新认知相位 |
| D11 | 停止触发与实际终止原因分开；取消、时限、资源、机械、执行异常与主动响应可追溯 |
| D12 | 不新增 Judge、语义评分器、结案 Manager、重复知识池或重型状态机；工程与认知验收分开 |

---

### 0.2 P3 生产补记

D-P3-1 至 D-P3-6 优先于本稿冲突的接口示例。一个独占 `respond` 暴露三个正式分支。Complete 使用 `summary`、`selected[].hypothesis`、`selected[].reports`、`selected[].anchor`、`basis` 和 `explained_symptoms`。单一 `anchor.evidence` 可通过精确 Span 或已交付的实质 Evidence 绑定。每 H 一个主锚点。GDA 显式采用 REPORT。单症状自动绑定 ID，多症状显式指定 ID 和必要机制关联。Partial 必须提供实质材料或已交付的有据报告，以及未解条件。Abstain 可以只有真实原因。

Host 对同一模型快照聚合可判定错误和依赖未满足的 `unchecked`，一次拒绝只计一次纠偏。正式事务复核现有范围、版本、预算和认识/REPORT 权威集合，原子写入 Case 及 `diagnosis_turn`。已提交结果可按动作身份恢复。Case 状态、`diagnostic_decision`、终止触发、实际停因和调查快照分别表示。新写入的无结果受限停止为 STOPPED，无法恢复的故障为 FAILED。部分诊断和主动弃权使用相同结果存储。CTBench 根据已冻结 `OutputSpec` 在提交前验证评分字段，Presenter 使用同一格式化规则。只有已提交的 complete 计入完整 RCA。

生产源码、免费验收与待关闭范围见 [P3 实施报告](Anthill_P3_Diagnostic_Response_and_Termination_Implementation_and_Acceptance_Report.md)。

## 1. Design Motivation：当前结案为何成为瓶颈

### 1.1 真实基线与已知边界

依据 C6-A 报告 §4–6，三次 CTBench Q1 默认全流程运行均结束于 `ABSTAINED`，但过程并不相同。

| 运行 | 已实际发生的认识与协作 | 停止事实 | 不应得出的结论 |
|---|---|---|---|
| Run 01 | H1 创建；HVA 真实 REPORT 为 PROVISIONAL；GDA 综合上推为 SUPPORTED | `DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED`，全案 LLM 调用用尽 | 不能说该 H 获得完整独立支持；实际 conclude 拒绝在依据、症状、alternatives 等更早字段，不是证明最终 gate 已充分验收 |
| Run 02 | H 创建并派发 HVA；HVA 批次/引用错误，Host FAILED，无独立 REPORT | `NO_PROGRESS`，全案仍余 11 次调用 | 不能说 HVA 已反驳 H 或环境无证据；全案余量不代表角色仍可继续 |
| Run 03 | H 与 Claim 已合法保存；D4 使委派定位反复失败，HVA 未启动 | `NO_PROGRESS`，GDA 20 轮上限已用，仍余 8 次全案调用 | 不能把机械阻塞解释为认识收敛或将增加预算当作已验证解决办法 |

Run 01 的 REPORT 事件 457、交付 464、综合修订 467，及随后拒绝 475/483/491/508，显示认识问题与接口摩擦并存。Run 02 的事件 337/345 是无 REPORT ID 的失败状态及回传；Run 03 的事件 399/447 是已归档原文定位被错误拒绝的 D4 路径。三次均未产生完整 RCA。三次真实实验不是相同固定输入的认知对照，也没有完整逐轮 SDK 正文供本次逐字核验。

本文不将上述旧终态自动重新分类成新规格下的正式 Partial Diagnosis。旧 `abstain` 的自然语言内容可能具有部分诊断价值，但是否满足目标合同、实际引用范围、适用性和提交身份，需要独立审查，不应在迁移时补造。

### 1.2 当前代码证据与目标差距

本次局部阅读历史源码包中以下文件，作为设计约束而非完整迁移审计：

| 当前路径 | 可确认的当前行为 | 目标关注点 |
|---|---|---|
| `contracts/diagnosis.py` | `DiagnosisDecisionProposal` 包含 revision、evidence_version、anchors、causal_adequacy、explained_symptoms、alternatives、contradictions；`FaultAnchor` 有 CONFIGURATION / NON_CONFIGURATION；`DiagnosisResult` 是已提交结论 | 模型只表达认知内容，保留内部版本/来源保护 |
| `diagnosis/general_diagnosis/supervisor.py` | `ConcludeAction` 要求 anchors、causal_adequacy、explained_symptoms；`AbstainAction` 为 reason、unresolved、follow_up；有连续/重复拒绝计数及 closing/replanning 标志 | 统一响应意图，通用有界纠偏，取消针对特定字段的恢复补丁作为目标方向 |
| `case/orchestration/decision_admission.py` | `admit_conclusion` 核定 selected、症状 ID 集合、引用、每 H 恰好一个锚点、归因；`bind_fault_anchor` 核查配置来源、设备、replay span 与接口约束 | 保留确定性业务保护，降低 Agent 机械绑定负担 |
| `case/orchestration/report_admission.py` | `applicable_reports` / `proven_support` / `require_independent_reports` 检查当前报告、真实执行、交付及反证；采用报告有集合一致性保护 | 复用 04 按条目资格；不得放松 COMPLETED 及反证保护 |
| `case/orchestration/turn_admission.py` | 先候选结果构造和独立报告检查，再在 trace completion/事务中提交，复核 snapshot 和 staged span | 终态须保持一致性；最终 gate 不能仅靠投影 |
| `case/orchestration/finalizer.py` | 无 `conclusion_result` 且非 failure_stage 时映射 ABSTAINED；构造 `partial_diagnosis` 字典，含 stop summary、候选、spans、disclaimer | 分开 Agent 正式诊断与 Host 认识快照，避免将所有历史 spans 视作被采用证据 |
| `case/orchestration/progress.py` | `MAX_NO_PROGRESS=3`；`record_progress` 收集观测、材料、知识、交接、scope 等变化；只有特定 INVALID_REFERENCE 被排除；`hard_stop` 包含 archive_failed 和调查资源耗尽条件 | 统一可观察进展、机械纠偏、能力缺口及资源终止，区分合法余下动作 |
| `contracts/enums.py`、`contracts/case.py`、`contracts/commands.py`、`case/presentation.py` | 现有 CaseStatus 及完整/partial 字段、用户输出格式与文本渲染路径 | 正式 partial 的持久化、终态含义及所有下游消费者须同步审查 |

源码证实当前完整结案已经包含重要的工程保护。问题不是应当删除所有准入，而是必须把不同性质的约束分别放在正确的层。目标不是以更短的输出 Schema 换取不受约束的结论，也不是用 Host 判断语义因果来堵住所有模型错误。

### 1.3 成功标准

本规格的工程成功标准：合法完整诊断可以一次自然表达后被正确准入；不符合独立报告、来源、版本或锚点等保护的完整诊断被明确阻止；合法部分诊断不因完整 gate 失败而被拒；停止时有可靠且可审计的已有认识与终止事实。认知成功则需另行验证 Agent 是否识别判别材料、处理反证并形成证据充分的解释。字段通过率、ABSTAINED 减少或 partial 增加均不是认知正确性的充分指标。

---

## 2. Authority and Result Model：三种认识产物与运行事实

### 2.1 认识产物的定义

| 产物 | 由谁生成 | 必要语义 | 不能代表什么 |
|---|---|---|---|
| Complete Diagnosis（完整 RCA） | GDA 提交，Host 确定性准入 | 选中机制、独立完整支持、合法定位、实际依据、全部任务症状解释 | 数学真值、修复授权、保证无其他故障 |
| Partial Diagnosis（部分诊断） | GDA 提交，Host 准入 | 有实际诊断价值的支持认识及依据、未解条件与限制 | 完整机制已成立、认知验收通过 |
| Abstention（弃权） | GDA 提交，Host 准入 | 无足够实质认识形成诊断的诚实说明及真实限制 | 所有假设为假、网络正常、没有可获取证据 |
| 无正式诊断响应 | Host 记录事实 | 未成功提交任何上述产物；已有知识仍可恢复 | 新的诊断类型或 Agent 的隐含弃权 |

`complete / partial / abstain` 是 03 §8 的 `respond.decision`，不是四值认识状态。第四行只表示正式产物缺席，用 `null`，不新增第四种 Agent decision。STOP 是运行事件而非认识产物。

### 2.2 正交的结果维度

| 维度 | 示例 | 权威 |
|---|---|---|
| 工具 outcome | SUCCESS / PARTIAL / RECOVERABLE_ERROR / BLOCKED / FAILED | 03 §10，Host 实际动作结果 |
| HVA execution_outcome | COMPLETED / PARTIAL / BLOCKED / FAILED | 04，真实 Assignment 执行结果 |
| Epistemic status | SUPPORTED / REFUTED / PROVISIONAL / UNDETERMINED（或未评价 None） | GDA 综合 H、HVA REPORT 条目分别拥有 |
| Diagnostic decision | complete / partial / abstain / null（缺席） | 成功提交的 GDA 响应，Host 记录 |
| Case 生命周期 | 运行中或已经结束 | Host 运行及事务 |
| Stop trigger / reason | NO_PROGRESS、LLM_CALL_BUDGET_EXHAUSTED、AGENT_RESPONSE 等 | Host 实际事件与约束 |

一次 REPORT `COMPLETED/UNDETERMINED` 可以促成合法 partial；一次工具 `SUCCESS` 可能没有认识进展；一次真实超时可留下多个合法 Claim，却没有正式诊断。禁止跨维度推导真值、失败归因或结案资格。

### 2.3 单一权威终态与停止快照

逻辑结果结构（不是新增数据库或强制并行 DTO）：

```yaml
case_result:
  case_ref: <host-bound>
  execution_status: COMPLETED
  diagnostic_decision: partial
  diagnosis:
    ref: <committed response ref>
    producer: <trusted GDA subject>
    summary: <agent-authored>
    basis: <explicit adopted refs and pinned closure>
    unresolved: <agent-authored>
  termination:
    trigger: NO_PROGRESS
    reason: NO_PROGRESS
    terminal_response: accepted
    secondary_causes: []
  retained_knowledge: <references to existing committed state>
```

强制停止无合法响应时：

```yaml
case_result:
  execution_status: STOPPED
  diagnostic_decision: null
  diagnosis: null
  termination:
    trigger: DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED
    reason: DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED
    terminal_response: unavailable
    secondary_causes: [LLM_CALL_BUDGET_EXHAUSTED]
  retained_knowledge:
    provenance: HOST_PROJECTION_OF_COMMITTED_STATE
    hypotheses: <existing H and actual status>
    claims: <existing C and producer>
    reports: <actual reports with delivery/applicability>
    execution_limitations: <observed errors and bounds>
```

`retained_knowledge` 是既有图、REPORT、观测和执行事件的索引/有界呈现。不可将所有候选标记为已支持，不可将所有历史 span 归为诊断直接依据，不可将 Host 看到但 GDA 未收到的报告说成 GDA 已采用。没有 Agent 自述的后续调查方向时，Host 只呈现已记录的事实和限制，不生成新的因果或诊断计划。

### 2.4 CaseStatus 的目标映射（本次具体设计选择）

现有 `CaseStatus.COMPLETED` 常被消费为已有完整 `DiagnosisResult`，`ABSTAINED` 同时承载主动弃权与受限停止。继续使用这一混合语义会使新 partial 失去正式身份。

本文选择以下**目标逻辑映射**，其中 `STOPPED` 是无正式产物的非异常受限结束（可以在现有生命周期类型中新增一个终态值或采用等价的显式终态表示；不增加运行状态机框架）。

| 实际事实 | 目标 execution_status | diagnostic_decision |
|---|---|---|
| 完整响应已准入并提交 | COMPLETED | complete |
| 部分响应已准入并提交 | COMPLETED | partial |
| 主动弃权已准入并提交 | ABSTAINED | abstain |
| 无正式响应，预算/轮数/停滞/机械重试/取消/能力约束导致停止 | STOPPED | null |
| 无正式响应，无法恢复的运行或完整性异常 | FAILED | null |
| 未结束，响应被拒且仍可调查 | RUNNING | null |

受限收尾期间提交了合法 partial/abstain，生命周期按正式产物映射，`termination.trigger/reason` 仍保留限制；不能将其记为无条件自然收敛。已原子提交的合法结果不因后续展示或审计导出错误被改成另一个诊断决定；后续失败单独记录。持久化状态尚不确定时不得声称终态提交成功。

**迁移警告：** 这不是把现行 `COMPLETED` 直接改名。所有依据 CaseStatus 判断完整 RCA 的评测、展示、恢复、交接、序列化消费者必须改为依据正式 `diagnostic_decision=complete` 与已提交完整结果。具体物理表示及数据库迁移由后续源码差距分析确认；不允许新旧两条正式响应提交链并行，不允许将旧 ABSTAINED 批量自动转换为新 partial。当前生产状态语义在授权迁移前不变。

---

## 3. Agent-facing Response Contract：最小认知接口

### 3.1 唯一响应原语与通用规则

复用 03 §8 的 `respond`，按 `decision` 区分分支。模型不填写 Case ID、Case revision、scope revision、task revision、evidence digest、assignment ID、producer、内部 Receipt/Span 或 stop_reason。Host 从可信 invocation 与实际响应绑定。Agent 必须表达真正的诊断意图，不能让 Host 从状态差异自动决定应提交哪种响应。

`respond` 默认单独调用。若与可能改变认识、资源、版本或产生新材料的动作混发，不得先接受终态；按 03 §9 的依赖及反馈规则拒绝终态意图或在明确可执行的独立边界处理其他项，下一轮使用最新状态提交。一次成功终态提交后不再启动新调查。

### 3.2 Complete Diagnosis：Agent 必须表达的内容

以下为 03 的字段语义细化，不是恢复旧 `ConcludeAction`：

```yaml
respond:
  decision: complete
  summary: <配置级根因及完整机制如何造成任务症状的解释>
  selected:
    - hypothesis: H1
      reports: [R2]
      anchors:
        - object: CORE_SW_01::Vlanif120
          entry: <实际依据所支持的具体配置条目>
          evidence: E03  # 有多个候选来源时明确选择；也可在 basis 中唯一解析
          contribution: <这一条目如何参与 H1 所表达的机制>
  basis: [E03, C1]
  explained_symptoms:
    - <明确说明唯一任务症状如何由所选机制解释>
  alternatives:
    - hypothesis: H2
      rationale: <重要竞争解释为何不改变当前归因；非必要时省略>
      basis: [C5]  # 仅在实际采用这些依据时填写
```

这里 R2、H1、C1 为示意引用，不表示 Q1 已获得完整支持。

| 字段 | 必要性 | 认知/绑定职责 |
|---|---|---|
| decision | 必需 | GDA 选择 complete |
| summary | 必需，非空实质解释 | GDA 给出根因与因果机制，不能仅写“已定位” |
| selected | 非空、目标唯一 | GDA 选择当前已提交 H；Host 绑定当前机制版本 |
| selected[].reports | 非空 | GDA 明确采用报告；Host 唯一解析目标评价条目并执行 04 §10 |
| selected[].anchors | 每个 H 必须有实际定位锚点 | GDA 明确对象及具体条目/状态；Host 绑定来源及精确范围 |
| basis | 实际依据非空 | GDA 选择直接依据；Host 核定引用及闭包；不强制抄写间接 E 列表 |
| explained_symptoms | 必须表达全部任务症状的因果解释 | GDA 表达解释；Host 绑定稳定症状身份、检查覆盖 |
| alternatives | 可选 | 对已正式提交、当前适用且已交付的未选 H，表达处置理由及采用的依据 |
| limitations / unresolved | 可选 | 记录不影响已支持机制和症状解释的限制或未决事项 |

`contribution`、`evidence` 是锚点绑定的语义细化：如果 summary/症状解释已无歧义给出该唯一 H 的锚点贡献，不再要求 Agent 重复一段相同的文字；如果 `basis` 中唯一可机械确定的已交付配置来源精确覆盖锚点，Host 可以绑定，多个候选或不足时要求明确 `evidence`。不能从文本相似度猜选证据。具体 SDK optional/required 和结构化字段形状由 03/05 的联合 Schema 审阅确定，但不得删去上述实质语义或要求填写内部账本。

对多个症状，允许使用已展示的症状短引用或唯一明确名称分别关联解释；对单个症状允许直接表达解释文本。Host 不从摘要中自动语义推断多症状覆盖，不以数组长度等于症状数代替唯一身份绑定。详见 §4.5。

P0-C 的 `conclude` 对选中机制、锚点和比较项引用按 02 §5.5 核定实际交付的当前认识快照。完整性 gate 继续按独立 REPORT 的目标与机制版本核定。评价或理由更新后，适用的完整 REPORT 可继续使用。

### 3.3 Partial Diagnosis：一等认识产物

沿用 03 §8.1：

```yaml
respond:
  decision: partial
  summary: >
    Both Vlanif120 instances use the same real IP address and report Master.
    The configuration and symptom observations are supported; whether the
    duplicate address causes advertisement rejection is unresolved.
  hypotheses: [H1, H2]
  basis: [C1, C2, E03, E04]
  reports: [R1]
  unresolved:
    - Actual advertisement arrival versus processing failure.
  limitations:
    - Available observations do not establish the causal discriminator.
  next_investigation: Obtain authorized observations that distinguish path loss from processing failure, if available.
```

最小实质内容为：

| 字段 | 要求 |
|---|---|
| decision | partial |
| summary | 已支持到的粒度，明确已观测/推断/候选及不能证明的部分 |
| basis 或 reports | 至少一个真实合法且具有实际诊断内容的直接依据或独立报告；仅 H ID、目录、空事实、FAILED 反馈不能满足 |
| hypotheses | 可选，引用已有正式 H；未评价方向应明确是候选 |
| unresolved | 尚未建立的实质机制、归因或症状覆盖；至少说明为什么不能完整结案（可由 summary/limitations 的明确语义表达，不重复填表） |
| limitations | 真实材料、能力、授权或资源限制；不确定时明确不确定，不能凭空断言 |
| next_investigation | 若有意义，表达仍值得验证的问题；没有可行方向时可省略，不强制生成命令 |

允许无正式 H 的有价值局部认识。例如仅确认某个目标接口的配置异常并已观察相关症状，尚未合理提出完整机制。只要有合法实际依据、明确当前支持层次及因果未决，就可提交 partial；不强制创建 Hypothesis 或派发 HVA 才能使用这一出口。也允许部分任务症状已获得完整独立解释，而其他症状仍未解释；必须区分局部已建立的结果与未决部分，不能将 Case 标为 complete。

Partial 不要求完整机制 SUPPORTED REPORT、所有症状解释、配置条目级根因或所有竞争假设处置。如果使用 REPORT，则按 02/04 核定实际交付、范围、版本和内容层。REPORT 可以是局部 SUPPORTED、PROVISIONAL、UNDETERMINED，或真实 REFUTED（用于缩小解释范围）；单一未决报告如果没有任何支持认识，不能仅凭它的存在视为有用 partial。HVA PARTIAL 报告的实际合法评价可以支持有限认识，不得冒充完整 RCA 支持。

Host 能检查非空内容、真实直接依据、权限、当前适用性、字段依赖及明确的结构性越界；不能确定性判定自然语言是否具有足够诊断价值、是否遗漏关键语义条件。若 Agent 错误夸大实际依据，后续认知验收应记录语义失败，不通过新增在线 Judge 来假装具有完备判断。提示和输出必须保留 Agent 的认识范围，不自动加上“经证明”。

### 3.4 Abstention：诚实的认识出口

```yaml
respond:
  decision: abstain
  summary: No sufficiently supported diagnostic explanation has been established.
  limitations:
    - The relevant authorized observations are unavailable in this environment.
```

`decision` 和非空 `summary` 为基本字段，实际 limitation 有意义时应表达。若有必要可复用 03 的真实尝试与引用表达，但不强制要求存在 Evidence/H/REPORT 才能弃权，也不允许凭空补造“网络正常”或“已穷尽全部机制”。保留此前已合法形成的认识。主动 abstain 是否过早、是否本可获得有效证据，是后续认知评估问题。Host 不替 Agent 自动改成 partial，也不自动把任何候选置为 REFUTED。

### 3.5 响应不是验证任务、修复授权或执行停止指令

GDA 对 `respond` 的完整/部分/弃权选择是认知决定；Host 完成合法准入后执行正式收口。HVA 只能 `report`，Scoping 只能 `handoff`，不能越权调用 `respond`。部分诊断中建议下一项调查不产生新的 Goal，也不自动授权配置修改。未来修复入口仅能依据其独立规格和真实结果选择是否继续，本文不恢复探索性 Repair。

---

## 4. Complete RCA Admission：保留可靠性保护，删除机械试卷

### 4.1 两层判断，不能混合

```text
GDA: choose hypotheses + adopted reports + localization + explanation
                     ↓
Host: verify structural / provenance / authority / version / scope constraints
                     ↓
      atomic commit of a grounded Agent judgment OR concrete rejection
```

Host 认可的是符合确定性合同的有依据 Agent 判断，而非证明自然语言因果成立。沿用现有 `ACCEPTED_GROUNDED_AGENT_JUDGMENT` 的含义，不增加 VERIFIED_TRUE、置信分数或“形式化证明通过”标志。若已有注册的确定性 Parser、拓扑查询或分析能力能确认某一局部事实，则其真实结果可成为依据；不为终态强制建立新的 Checker/Finding 链。

### 4.2 完整准入条件

令 `s` 为当前权威 Case 状态，`a` 为可信 GDA 主体，`p` 为该次合法 response 意图，`H(p)` 为选中的 H 集合，`S(s)` 为任务要求解释的症状集合。下式为目标逻辑合同，不要求新增万能准入函数。

```text
AdmitComplete(p, a, s) =
    authentic_GDA_action(p, a, s)
    AND current_task_and_response_binding(p, s)
    AND nonempty_unique_committed_selection(H(p), s)
    AND valid_explicit_causal_explanation(p)
    AND valid_declared_symptom_coverage(p, S(s))
    AND authorized_current_direct_basis_and_pinned_closure(p, a, s)
    AND selected_hypotheses_and_attribution_valid(p, s)
    AND every_selected_H_has_valid_primary_anchor(p, a, s)
    AND every_selected_H_has_explicitly_adopted_EligibleSupport(p, a, s)
    AND current_counterevidence_delivery_and_review_guard(p, a, s)
    AND no_explicit_structural_contradiction_in_decision(p)
    AND applicable_existing_output_contract(p, s)
    AND atomic_commit_on_unchanged_authoritative_snapshot(p, s)
```

其中 `valid_explicit_causal_explanation` 只表示 GDA 确实提供相应的非空、可绑定语义内容，而非 Host 已证明其充分。`no_explicit_structural_contradiction` 表示可机械检查的不一致，例如同一个 H 同时被选为根因又明确标为 REFUTED，不是开放式自然语言矛盾检测器。`current_counterevidence_delivery_and_review_guard` 直接继承 04 §10，不创造第二个反证判定逻辑。`applicable_existing_output_contract` 保留已有任务/业务格式约束，不允许输出格式反向创造不存在的故障事实。

完整响应必须处理仍实质影响归因、配置定位及症状解释的缺口。哪些开放语义缺口具有实质影响，由 GDA 判断并表达，后续通过诊断质量评估验证；Host 不把所有 Goal、Lead、Need、历史 unresolved 累加成必清空的 blocker 队列。

### 4.3 每一个 H 的独立 REPORT 资格：直接采用 04

对于每个选中 H，GDA 必须明确指定自己实际采用的报告。 合法的中间设备可进入假设、委派和正式锚点。Host 继续检查任务归因排除、选中机制、适用报告和定位来源。Host 从报告中唯一解析对应的目标/评价范围/机制版本，使用 04 §10.1 的 `IndependentFull`、`EligibleSupport` 及 §10.2 的反证规则。至少一条合格完整 SUPPORTED 评价是必要条件，不要求恰好一份报告；采用的所有报告条目须符合声明用途，不能把无关报告填进列表凑数。

完整结案所需的独立支持必须满足以下不可放松的保护：

- 同一 Case、真实 accepted Goal 与 assignment、实际 HVA 启动和 native report 提交；报告真实持久化，实际 producer 正确，执行完整性有效，`execution_outcome=COMPLETED`。
- 具体评价条目 target 对应该 H 的当前机制版本、任务/范围及归因；`coverage=full_mechanism`、`status=SUPPORTED`，非撤回、非失效；具有 HVA 自己合法取得的实质性依据及可追溯闭包。
- GDA 已实际合法获得报告内容（不是目录/ID/Host 状态），并明确将其用作该 H 的完整独立支持；不继承 HVA 对全部底层原文的直接引用资格。
- 同一 H 的所有当前适用独立完整 REFUTED 条目进入保护集合，包含已经保存但尚未交付 GDA 的反证；不能只搜索 Workbench 或 GDA 已收到的报告。
- 若存在这类反证，完整结案前需向 GDA 实际交付相关反证，并由可采用的当前完整支持评价明确复核全部适用反证、取得真实独立材料交付与复核来源，按 04 §10 逐条核定。Host 只能检查关系、内容、来源及实际交付，不裁定复核理由在开放语义上必然正确。

```text
for h in p.selected:
    adopted = resolve_explicit_report_entries(h.reports, h.current_mechanism)
    if adopted is empty or any adopted reference is ambiguous / invalid:
        reject with actual reason
    if not exists e in adopted such that EligibleSupport(e, h, GDA, s):
        block complete for h
    if not all current full counterevidence required by 04 was delivered / reviewed:
        block complete for h
```

不能根据 GDA `SUPPORTED`、若干 HVA Claim、方向性图边、已有 HVA 启动、PARTIAL/SUPPORTED 或一次局部 Goal 成功得出完整支持。多个 H 同时入选时各自核定，同一报告可为不同 H 提供各自合格条目，但不得复用一条 H1 的评价来满足 H2。一个报告中有多个适用条目、Agent 的引用不能唯一绑定时，反馈可授权可见的目标条目，请 GDA 明确采用哪项，不由 Host 选择。

`REPORT 已存储` 不等于 `已交付 GDA`；`已交付` 不等于 `已明确采用`；`已采用` 不等于 `EligibleSupport`；`EligibleSupport` 不等于完整 RCA 全部条件通过。01 Workbench 的 readiness 只能表达已知条件，最终提交必须重新检查实际选择。

### 4.4 配置锚点、归因与定位粒度

#### 4.4.1 锚点语义

锚点不是 Evidence ID 的别名，而是 Agent 对故障对象及造成问题的具体配置条目/可观察状态的定位表达。其内部 `FaultAnchorBinding` 保存真实设备、对象、来源操作、版本、Observation、配置路径（若有）、digest 及精确 span 等机械事实。

本文选择保留现有每 H **一个主定位锚点**的不变量，以保持现有 `DiagnosisResult` 和一故障一输出记录的粒度保护。03 的 `selected[].anchors` 列表在当前目标默认表示一个主锚点；其他相关配置、比较对象和机制组成可以作为 basis、解释及间接闭包保存，不将它们自动当成多个根因。确有不可分解的多对象共同机制、需要多个正式主锚点时，应另行确认 DTO 及输出语义，不用虚假拆分 H 或丢失实质因果来满足基数限制；当前表达不足时可选择合法 partial。

| 内容 | Agent 表达 | Host 机械绑定/核查 |
|---|---|---|
| 归因设备与对象 | 真正故障归因，不是调查对象 | 规范化 device/object，Case attribution scope、H fault_targets 一致 |
| 配置条目 | 具体命令/配置字段及其因果作用 | 实际配置来源和内容范围、对应设备/接口、版本、必要 span |
| 来源选择 | 明确使用的合法依据，唯一时可省机械重复 | 由直接依据唯一解析，不能从历史全部材料搜索一个可能支持的来源冒充采用 |
| 观察型定位 | 有实际依据的具体状态/对象 | 不将状态伪装成配置，不推断未观测配置原因 |
| 多设备比较 | 解释中说明对照材料 | 读取权限不扩大归因范围，不把对端自动当 fault target |

配置型故障若已有条目级依据，完整 RCA 应定位到真实具体配置对象/条目。不允许只提交 `CORE_SW_01` 或 `VRRP configuration issue` 而忽略仍需定位的实质条目；若当前只能支持设备/对象级位置且配置原因未证实，则为 partial。用户所需定位粒度是目标，不能为了配置级结果虚构配置。在任务允许、确实是非配置原因且独立完整机制及实际状态锚点支持时，保留现有 `NON_CONFIGURATION` 的合法业务能力；不得把它当成规避配置来源、span 或归因约束的捷径。本轮不扩大产品到所有硬件/性能故障，不新增非配置工具路径。

#### 4.4.2 精确来源与回放边界

复用 02 的直接引用/闭包语义及现有配置来源保护：

1. `object` 必须能唯一解析至可信对象；同名接口不可跨设备混用。Host 不根据设备候选列表猜测对象。
2. 配置锚点必须关联实际配置来源，来自对应设备；现有显式配置记录、真实配置读取、已确认的运行配置或静态回放配置能力须按其实际 provenance 核查。任意 CLI stdout 不是自动配置源。
3. 回放配置要求精确合法 stdout span，Host 从 E 的不可变内容及已确认交付范围绑定，不要求模型手填 `span_id`。若提出精确引文，则必须在实际已交付范围内唯一定位，不能在未交付全文中替模型搜索补足。
4. 归一化事实或 Claim 可提供机制依据，但不能凭共享 C 自动授予其下所有原文的直接引用资格。当前配置锚点需要的直接来源及范围必须合法；如果 02 允许的当前已交付配置事实具有足够确定性 provenance，可机械解析其真实配置绑定，但不能凭仅交付 Claim 的间接闭包假装 GDA 已读配置 span。无法满足旧配置源保护则补充 `look` 或 partial。
5. 若为历史材料或静态回放，保持采集时间、Epoch、来源限制；不得把历史快照包装成实时设备状态。适用性变化由 02 核定；不以 Case ID、当前摘要列表或原文当前呈现决定合法性。
6. Host 可检查明确字面条目与范围匹配、配置对象与记录一致；“该条目导致本次症状”属于 Agent 认知判断，不从行存在自动推导。

例如 Q1 的 `CORE_SW_01::Vlanif120` 是归因候选，`CORE_SW_02` 可以提供对照观测。即使 CORE_SW_02 的配置材料已完整交付，也不因此允许完整 RCA 将 CORE_SW_02 设为 fault anchor。双侧地址相同只确认配置前提，不证明哪一侧应当修改，更不自动证明通告处理因果。真实归因还需要独立机制支持与任务语义。

### 4.5 症状覆盖：自动绑定身份，不自动补全解释

`TaskContract.goal.symptoms` 是当前任务要求解释的权威症状集合。它不等于已观察 Evidence。用户报告的症状可以作为任务目标，但不能冒充网络已证实事实。GDA 必须给出所选机制如何解释每个任务症状，并说明已有观测或限制；不能只提交症状名称或标为“explained”。

| 情况 | 目标行为 |
|---|---|
| 唯一症状，GDA 明确给出该症状因果解释 | Host 绑定唯一 symptom_id；不用 GDA 抄内部 ID |
| 唯一症状，但只写“已解释”或没有解释 | 结构缺少实质表达；不补造因果；反馈或 partial |
| 多症状，分别明确绑定短引用和解释 | Host 核验全部当前任务症状被声明解释，无歧义、无重复冲突 |
| 多症状，只给一个笼统解释且无法机械关联 | 反馈缺少覆盖/歧义；不能自动将同一文字套给所有症状 |
| 任务变化、新症状或版本更新 | 不将旧解释自动用于新任务；重新绑定当前版本或返回过期反馈 |

在多症状情形，允许同一因果机制解释多个症状，也允许多个已验证机制共同解释任务；GDA 必须明确关系。最终持久化 `explained_symptoms` 为规范症状身份及 Agent 原始解释/对应机制绑定。保留当前严格症状覆盖的保护，而非取消它。部分诊断可明确覆盖子集，不需要假装其它症状已解决。

### 4.6 竞争解释、矛盾与不确定性：不再要求全量 alternatives 试卷

GDA 的职责是处理实际影响归因和症状解释的竞争机制，而非在提交前为每个历史 H 填一个 disposition。

- Claim、局部条件和 REPORT 中提及的竞争解释不自动成为备选 H。实质局部反证和未决条件可随既有 Claim、Relation、REPORT 及最终诊断限制保存。
- 已反驳的 H 可以引用真实反证；未选 H 仍可能未评价、未调查或与选中机制共存。Host 不自动填 `REFUTED`、`SAME_RCA`、`COEXISTS` 或其它语义判断。
- 若 Agent 声称排除了某一解释，则应表达理由和采用的真实依据，按 02 核定。若选择 `UNRESOLVED` 但其确实影响归因或症状解释，应选择 partial，而非把同一不确定性藏到省略字段里。
- 对结构上明确冲突的声明，例如同一响应中将选中 H 判为 REFUTED，Host 应拒绝；与已有全局状态显式不一致（如当前 H 已 REFUTED）应反馈并要求 Agent 先合法修订认识或选择其他方向，不替它静默上推状态。
- 当前独立完整反证属于确定性 gate，不能通过不填写 alternatives/contradictions 绕过。非完整范围的实质反证由 Agent 处理并保留，其语义影响不能由 Host 一概自动锁死或自动忽略。
- `causal_adequacy`、`alternatives`、`contradictions` 的现有内部承载可在保持语义真实性前提下重构。任何旧 DTO 所需、但 Agent 没有作出的语义声明必须保持缺席；禁止为通过旧 Pydantic 校验凭空生成 evidence_refs 或 disposition。

### 4.7 完整 RCA readiness：提示与最终决定的区别

Workbench 应给 GDA 呈现已有权威状态所支持的必要条件缺口。例如：

```yaml
affordance:
  respond_complete:
    available: false
    reason: INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING
    hypotheses:
      H1: {report_eligible: false, reason: Only a premise or provisional evaluation is available}
      H2: {report_eligible: false, reason: No full independent support}
  respond_partial: {available: true}
  respond_abstain: {available: true}
```

如果至少一个 H 有合格独立支持，可展示该 H 的报告层可用；不能保证尚未提交的 anchors、symptom explanations、basis 等字段满足。不要仅因 HVA 返回失败就删除 partial 工具，也不要因有一个 H 的 REPORT 支持就显示所有 H 可以完整 RCA。当前已保存但尚未实际交付的反证需要阻断旧支持并优先合法交付；未授权内容不得通过错误信息泄漏。Affordance 是动态提示，最终准入以实际动作和当前权威状态为准。

---

## 5. Partial、Abstention 与停止快照的准入和持久化

### 5.1 Partial 的结构保护

```text
AdmitPartial(p, a, s) =
    authentic_GDA_action(p, a, s)
    AND current_task_and_response_binding(p, s)
    AND nonempty_expressed_diagnostic_content(p)
    AND at_least_one_qualified_substantive_direct_basis_or_report(p, a, s)
    AND all_explicit_refs_and_attributions_are_legal(p, a, s)
    AND explicitly_expressed_limits_or_unresolved_scope(p)
    AND atomic_commit_on_current_authoritative_snapshot(p, s)
```

`substantive` 的确定性部分是非空实际交付内容层/报告条目、合法来源和真实认识对象；无法机械评价该认识是否足以成为研究意义上的“实质诊断”。禁止把仅一条元数据、未交付归一化、纯候选 H、失败状态、工具回执或一条空白 Claim 当作依据。可以引用已折叠 E、已合法获得的 C 和 R；不强制重读。未授权归因或引用不因 partial 被放行；历史材料如被合法用于解释历史状态应明确历史用途，不冒充当前证明。

如果 partial 仍含非法依据，反馈具体字段并允许有界纠偏，不能静默删掉非法引用再冒充完整原意。若没有充分可表达依据，Agent 可改用 abstain。Host 不能直接把 complete 的合法部分自动转换成正式 partial；合法交付和先前认识可继续保留。

### 5.2 Abstention 的结构保护

```text
AdmitAbstain(p, a, s) =
    authentic_GDA_action(p, a, s)
    AND current_task_and_response_binding(p, s)
    AND nonempty_reasoned_limitation(p)
    AND all_optional_explicit_references_are_legal(p, a, s)
    AND atomic_commit_on_current_authoritative_snapshot(p, s)
```

这里无独立验证门槛、无强制 H、无必须先运行 N 轮/耗完预算的要求。主动弃权不说明是否最佳决策，只说明 Agent 实际作出的认识响应。真实执行资源、权限限制和工具失败由 Host 另外记录，不信任模型自行声称“预算用尽”来改变计量账本。

### 5.3 强制停止且没有正式响应

例如 Run 03 一类机械错误耗尽后已无合法最终模型调用，Host 应保留：

- 已合法归档的观测及合法结构、E–C–H 的真实最新提交（含版本、生产者、状态及依据）。
- 真实 Goal/assignment/REPORT（含未交付、失效或失败状态的区分），不能将 Host 执行失败伪造成 HVA 报告。
- 实际停止触发、直接结束原因、资源余量、角色上限、最后动作及失败码、是否提供过收尾机会。
- 对外允许访问的已有认识摘录及其引用；明确它只是 Host 对已提交知识的投影，未产生新的 GDA 诊断。若归档或状态本身不完整，则只展示可确认的部分并标明限制。

禁止把某个未获独立支持的候选按 Host 排名选为“最可能根因”；禁止填充 `summary` 为未提交的因果结论；禁止从“没有完整 RCA”推导“Agent 主动弃权”；禁止把所有图节点与 supporting_spans 作为已采用依据。没有合法响应时 `diagnostic_decision=null`，正式诊断引用缺席；可以返回既有审计/快照引用，但不能让调用方把它视为完整诊断结果。

### 5.4 结果记录与知识快照不重复拥有认识

正式响应保存 Agent 原始表达、明确采用的引用与绑定结果、当前任务/机制/来源版本及事务身份；保留可复核闭包。不得在独立的 `PartialDiagnosisPool` 中维护 H/C 状态，也不得把停止时的快照当作可写的第二份 E–C–H。用户展示可通过已有 Presenter 渲染；原始观测、REPORT、图状态仍由其权威记录管理。

正式结果的历史身份一旦提交，不因未来材料失效或呈现变化而被静默重写。后续审阅可以说明其基于何时的状态、什么条件、哪些材料已失效；当前使用须重新核查适用性。本轮不定义未来 Repair 的执行授权。

---

## 6. Response Admission and Commit：事务、反馈及对外结果

### 6.1 终态动作的执行顺序

```text
1. 绑定可信 GDA / Case / invocation / 实际响应
2. 按 02 §7 确认真实 SDK 交付并持久化 Receipt
3. 解析 respond 的 discriminated decision 与参数
4. 对所有独立可判定条件执行校验
   - selected / refs / role / scope / current versions
   - 对 complete：独立支持、反证、锚点、症状及输出合同
   - 对 partial/abstain：各自最小内容及显式引用
5. 形成候选终态 DTO（尚未提交）及确定性来源绑定
6. 在既有受保护提交边界重核权威状态，原子提交：
   response identity + result/pinned refs + lifecycle + required termination facts
7. 确认提交成功，产生最终回执；完成资源及审计收尾
```

步骤 2 必须早于依赖本轮新 E/R 的响应准入；机械动作错误不回滚已经真实发生的交付。步骤 4 对已能确定的错误尽量一次返回；依赖非法 H/anchor 无法进行的检查列入 `unchecked`。如果 step 6 前任务、Epoch、授权、机制版本、报告或相关反证集合改变，重新核定当前状态；不能默默把旧响应绑定到新版本。明确旧语义不再适用时拒绝；仅机械状态变化且能证明绑定和所有条件仍成立时可由 Host 安全解析。不得因为模型不再自填 revision 就删除 optimistic concurrency/版本复核。

必须在提交临界区内防止 TOCTOU：独立报告 gate、来源当前性、选择/锚点、任务版本与最后合法结果基于一致权威状态；新完整反证在提交前已保存则不得绕过。通过现有事务/串行化机制达到此行为，不要求为每次响应锁住整个外部网络。真实网络观察本身是快照，无法保证外部设备状态永不变化；不得宣称分布式原子性或实时因果证明。

### 6.2 保持现有 DTO 的有效语义，解除模型填写负担

| 现有内部记录 | 目标绑定政策 |
|---|---|
| `case_revision / scope_revision / evidence_version` | Host 从响应所绑定的可信请求及当前提交状态机械核验 |
| `selected_hypotheses / mechanisms` | 使用 GDA 明确选择的已提交 H、当前机制快照；不选择未采用 H |
| `report_refs` | 使用 GDA 明确采用的报告及 04 条目绑定；不自动补齐 |
| `anchors / anchor_bindings / configuration_sources` | 从 Agent 实际定位与合法直接配置/状态来源唯一解析；必要时反馈歧义 |
| `causal_adequacy` | 只保存 GDA 的因果解释与实际依据；不生成推断理由 |
| `explained_symptoms` | 将 GDA 明确的解释绑定可信 symptom_id；不自动宣称覆盖 |
| `alternatives / contradictions` | 仅保存 Agent 明确处理的相关内容；未表达不等于 REFUTED |
| `evidence_versions / evidence_ids / spans / config_epoch` | 按实际直接依据及被采用知识闭包固定来源；区分直接引用与历史 provenance |
| `host_admission` | 确定性合同通过，不是语义真值 |
| `fault_reasons / output fields` | 仅使用 Agent 明确表达或已证明无歧义的现有机械映射；不把缺失原因标签猜成某种配置错误 |

现有 `DiagnosisResult`、`CaseRunResult` 与 `CaseRecord` 是可复用的业务承载基础，不需要另一个 DiagnosisResultManager。若当前必填字段或类型无法表达目标语义，应在迁移中收敛/替换字段契约并同步消费者，不为兼容旧 Schema 伪造内容。不要求保留现有字段名与重复投影；也不允许破坏已有有效外部输出合同而没有明确迁移计划。

### 6.3 拒绝响应的统一反馈（03 §10）

示例：同一完整响应中存在未支持机制和锚点来源歧义。Host 已能分别检查两个问题时，应一次返回：

```yaml
action: respond
outcome: BLOCKED
errors:
  - field: selected[0].reports
    code: INDEPENDENT_FULL_MECHANISM_SUPPORT_MISSING
    message: R1 contains a premise evaluation but no eligible full-mechanism SUPPORTED entry for H1.
  - field: selected[0].anchors[0].evidence
    code: AMBIGUOUS_REFERENCE
    message: The declared configuration entry cannot be uniquely bound from the provided direct basis.
    repair: Specify an authorized, delivered configuration source that covers the entry.
unchecked: []
result:
  committed: false
  available_responses: [partial, abstain]
```

这里 `available_responses` 表示可表达的合法出口，不表示这些出口自动准入。错误类别与包络遵循 03；混合错误如有当前不可执行的 gate 则主 outcome 为 BLOCKED，仍列出可纠偏字段；没有 blocker 且仅可修正字段错误时为 RECOVERABLE_ERROR；实际事务/完整性失败为 FAILED。依赖非法 ID 无法检查某个报告时，应标为 unchecked，而非错误地声称缺少报告或替模型生成候选。仅提供当前授权可发现的引用，不泄漏跨 Case/越权材料。

Host 不给具体诊断命令建议，不要求模型继续凑 `SUPPORTED`；它可以说明“当前完整响应不可用，仍可提交有实际依据的 partial、abstain 或在资源允许时继续调查”。若新材料/评价变化导致 gate 开放，应据实刷新。终态响应被拒不撤销合法 H/C、已保存 R 或 Receipt，也不自动成为 Case 停止事件。

### 6.4 幂等终态与恢复

使用现有可信 action identity、invocation、参数 digest、Case revision 及事务记录：

| 故障位置 | 恢复行为 |
|---|---|
| SDK 未确认响应 | 不提交诊断，不新增未确认交付；按 02 保守处理 |
| SDK 确认，respond 参数非法 | 保存实际交付；正式结果缺席；有界纠偏 |
| 准入通过，终态事务未提交 | 不宣称结案；若可证明未提交，可按同一身份重新核验后执行 |
| 终态事务已提交，回执丢失 | 恢复同一已提交结果及引用，不创建第二个正式结果 |
| 提交状态未知 | 先查询可信持久化状态，不能盲目重提或重跑 HVA；无法确认时明确失败/未知 |
| 已提交后 Presenter/导出失败 | 保持权威结果与身份；记录独立展示失败，可重新渲染 |
| 已终止后旧动作到达 | 拒绝新调查、新认识修改或第二个响应；相同已提交动作可幂等返回 |

不承诺跨 Provider、设备和 SQLite 的 exactly-once。资源及外部副作用计量按 02–04 对实际和不确定使用的政策处理，未确认不能当零消耗。最终结果 commit 与审计关键字段必须可恢复一致；清理、报告呈现或导出若不能同事务完成，应可由真实记录恢复而不是改变诊断结果。

### 6.5 Presenter 与下游消费者

遵循当前用户 `OutputSpec`，保留真实的 `LINE_RECORDS` 或等价输出格式能力：完整 RCA 可在所有必需字段真实可用时输出精确格式；例如用户要求 fault-node / fault-port / fault-reason 时，不猜测缺失标签或端口、不默认将“duplicate IP”映射为未经核定的枚举。若无法满足真实业务输出条件，按现行输出合同的合法 fallback 或明确限制处理；不得生成看起来合法但含虚假根因的 benchmark 答案。

Partial / Abstention / STOPPED / FAILED 使用清楚可辨的非完整输出，保留实际依据及限制（FAILED/STOPPED 的认识摘录标明非正式响应）。不把候选根因排版成完整 RCA 记录，也不让 evaluator 仅从 `COMPLETED`、存在 `rendered_answer` 或 `diagnosis_ref` 认定成功。内部结果与用户渲染一致，格式适配不是第二次认知。下游完整诊断消费者必须校验正式 decision 与完整结果权威记录；不以历史 trace 的 `partial_diagnosis` 字典自动启动修复。

---

## 7. Observable Progress and Recovery：不要把机械失败当成认识收敛

### 7.1 三类不同性质的“不再推进”

| 性质 | 例子 | Host 可以判定什么 |
|---|---|---|
| Execution friction（执行摩擦） | 引用类型错误、批次依赖、SDK 失败、准入字段错误 | 实际错误、能否重试、消耗及已提交子项 |
| Observable investigation stall（可观察调查停滞） | 多轮合法读取或查询未增加可用材料/认识/范围/有效协作反馈 | 可观察变化是否发生、停滞计数及资源边界 |
| Epistemic uncertainty（认识未决） | 证据同时兼容两个机制，模型尚未发现判别方式 | 只能呈现 Agent 的评价、证据及未决条件，不判定其已穷尽推理 |

`NO_PROGRESS` 是运行保护条件，不是“模型已经没有认知能力”或“网络中不存在更多证据”。Host 不对自然语言推理质量打分，不因合法查询没有新 Evidence 就宣称逻辑上没有新认识。Agent 可以在已获得的材料上形成新 H、修订认识、提出判别 Goal 或正式响应。

### 7.2 进展计量单位与事件来源

目标计量单位是一个角色的**逻辑调查交互**（有明确 action/response 及实际执行回执的轮次），不是每个 Tool Call、每次 SDK retry、每条 CLI 或每个内部事件。沿用现有 invocation/角色执行记录及 `ProgressAndStallTracker` 等有效能力。

一个调查轮次可包含多个独立工具；先按 03 确定真实成功、失败、部分提交和 pending delivery，再归纳实际可观察结果。每个成功事实只能计量一次；同一轮次恢复、重试或多次投影不得反复重置停滞计数。

需要特别处理跨请求的交付边界：`look` 成功准备 E03 时只是物化成功；下一真实请求确认内容交付后，才有“新实际交付覆盖”的进展。将待确认交付与其原行动及接收主体关联，确认时只记一次新覆盖；不得将尚未交付的材料提前算作 Agent 已取得的进展，也不因其正常等待下一请求而在本轮提前消耗一条无进展计数。无法完成交付时记录真实阻塞/失败。若一个交互有其他已发生的进展，可先据实记录，不为同一事实重复计数。独立 REPORT 的真实回传遵循同样原则。

### 7.3 可观察进展的候选事实

复用现有进展追踪中的结构化事件，收敛为明确的确定性条件。下表不是强制每项都建立新的事件类型或新的评分维度。

| 进展事实 | 计为进展的条件 | 不构成该类进展 |
|---|---|---|
| 新合法 Observation | 实际采集、有效归档且与明确调查有关；新的运行时间样本具有明确采集意义时可计入 | 仅重放同一 archive、CLI 失败、重新生成 ID |
| 新实际材料交付 | 对本主体新增已确认的内容层/精确覆盖，适用于本轮调查 | 已确认窗口再次发送、目录显示、无依据的空 fact |
| 新结构/范围 | 新的合法对象关系、属性、已核定且实际生效的调查范围变化 | Case ID 重排、同一关系重插、未批准扩域 |
| 新领域知识 | 新取得与本任务有关的合法 Skill 内容 | 重复加载同一版本/区段、仅列出 Skill 名称 |
| 新提交认识 | 合法 H/C/Relation 或实际版本/评价变化，具有新提交内容 | 完全相同的业务重放、仅换 ID、恢复旧快照 |
| 新协作进展 | 实际新 Goal 签发/执行结果或新合法 REPORT 交付；对 GDA 的同步验证优先按真实回传计量 | 重派同一未改变工作、重复 HANDOFF、伪造失败 REPORT |
| 新能力缺口 | 首次确认与该调查有关的真实约束，可帮助限定后续可行行动 | 重复收到同一权限/能力错误，不断制造错误码 |

“与调查有关”在 Host 中仅依据确定性已表达任务/目标、当前合法范围、已知引用或实际动作关系记录；不使用 LLM 评估或语义相关性分数。真实新提交 H/Claim 即使最终错误，仍可能是可观察认识活动；后续认知验收另行判断其价值。对语义近似改述，Host 不能可靠判断等价，不发明语义去重器；依靠现有精确身份、幂等、有限资源和认知验收约束。

重复 fresh 读取即使返回相同文本，也必须真实计费并保留新观测身份。若只是同一调查动作反复取得相同内容、没有新的时间比较或其它可观察变化，默认不以新 Observation ID 作为重置理由；若明确需要新时间点观察协议状态/计数变化，可按真实采样目的和记录计入新的调查活动，不能单靠模型自称“重要”无限豁免。该政策需在源码差距审查时确定可观测判据，不能破坏合法时序采样。进展并不等于诊断有效性。

### 7.4 停滞计数的目标更新规则

`n` 表示当前角色连续合法调查无可观察进展轮次。已有同类 tracker 可以直接承担该语义；不新增认知状态机。

| 轮次分类 | n 更新 | 其他处理 |
|---|---|---|
| Valid Progress | 置 0 | 记录真实新事实及作用主体 |
| Valid No Progress | n + 1 | 记录查询/动作成功但无新可观察变化 |
| Recoverable Error only | 保持 n | 消耗实际调用，按独立纠偏政策处理 |
| Blocked / Failed only | 保持 n | 记录真实限制/失败，按有界恢复或停止政策处理 |
| 混合批次：真实新进展 + 机械失败 | 置 0 | 保留成功结果；失败项的纠偏计数不因进展消失 |
| 混合批次：合法无进展 + 机械失败 | 保持 n | 记录合法子项无增量、真实失败；不让无关查询洗掉错误 |
| 合法终态响应 | 不再累计调查 n | 原子提交正式结果 |

分类优先级：已确认真实进展 > 仍有机械/执行错误 > 纯合法调查无进展。只有纯合法且完成的无增量调查累加 n；纯失败冻结，不能因此获得无限尝试。重复 BLOCKED/FAILED 由现有实际重试策略、连续错误上限、轮次/资源/deadline 及可行行动判定约束。首次取得新真实能力缺口可作为一次可观察信息进展；之后相同错误不反复刷新。混合批次错误独立计量，不用一个成功的无关查询覆盖失败原因。

示例（阈值仅用当前源码的 3 作演示，不授权改变生产策略）：

| 轮次 | 动作结果 | n | 说明 |
|---|---|---:|---|
| G1 | 新交付 E03 | 0 | 新覆盖 |
| G2 | 再次读取相同 E03 | 1 | 无新覆盖 |
| G3 | verify 引用类型错误 | 1 | 冻结；开始纠偏 |
| G4 | 同一 verify 仍被拒 | 1 | 冻结；重复错误计数增加 |
| G5 | look 得到新的 E04，同时另一项非法 | 0 | 新真实进展；错误保留 |
| G6 | 两个查询都合法但无新增 | 1 | 无进展只计一次 |
| G7 | 再次查询无增量 | 2 | 未达到示意阈值 |
| G8 | 再次无增量 | 3 | 触发有界收尾判断；不宣称认识穷尽 |

若 G3/G4 的机械重试已达上限，则无需继续等到 G8，应转入对应机械终止处理；这是一条独立边界。HVA 的局部无进展计数不会被 GDA/Scoping 的活动重置，GDA 也不能以 HVA 内部每次工具成功无限延后本角色停滞。真正新报告回到 GDA 时按本主体实际消费机会计入。

### 7.5 机械纠偏政策：通用、独立、有界

03 §10 的错误包络是唯一 Agent-facing 纠偏契约。Host 必须记录所有实际可判定的错误字段和原因、哪些子项已提交、哪些需要重试或改用其他合法意图。不能只报第一项错误导致模型在多个字段间试卷式循环；不能为修复错误而默认重发完整 CLI 和 Schema。

保留以下现有运行约束的功能，不要求新增独立管理器：

- 连续机械失败计数：反映某角色没有成功解决的准入/Schema/依赖错误；同一真实 action 重放不重复累计，新的真实错误尝试计入。有效解决该错误族或成功完成相关意图可结束相应连续错误阶段；无关查询不自动消除未解决失败。
- 同类错误重试上限：以规范 action 类型、错误类别、相关字段、目标/版本及可确定的失败条件识别同类重复；不因随机 ID、文本格式、参数顺序或重新出现的同一可修复错误而无条件重置。实质输入/权威状态改变导致原错误条件消失，可重新核定，不使用永久黑名单。
- 全案与角色硬边界：每次真实模型调用、网络读、归档访问和交付照实际记账；失败、重试均受授权、预算、轮次、期限限制。

对于 `BLOCKED`，若当前动作根本不可执行（超权限、缺独立报告、无预算），不要求重试相同动作。真实状态变化或 Agent 转向合法动作时可以继续。对于实际工具/SDK `FAILED`，仅在既有可恢复、无重复副作用及资源政策允许时重试；完整性/持久化不可恢复失败应停止相应运行，不能继续产生无法审计的正式结果。

当前代码使用 `MAX_CONSECUTIVE_REJECTIONS=6`，并有不同错误的签名重复上限和 replanning/closing 特判；本文保留“独立有界纠偏”的正确功能，不将这些现行数值宣布为新架构已验证最优。目标不依赖 `COGNITION_REF_WRONG_TYPE` 的特定字段路径或某个协议的异常恢复分支。阈值与现有默认行为的迁移需单独确认、离线正反例测试和后续计量，不能在撰写规格时擅自修改。

### 7.6 NO_PROGRESS 是否必须立即停止？

达到已配置停滞阈值，Host 可在现有角色资源、总额度和期限内使用一次 Replanning 机会。实际开放调查 SDK 请求在 `investigation_progress.conditional_paths` 中按合法材料、当前候选、已交付适用 REPORT 和当轮菜单呈现有条件的选择。Trace 记录同一列表。新 H 按现有进展规则重置停滞，相同机制与归因对象的重复登记不重置。若没有新的实质进展，按原有规则进入有界收尾（§8）。已进入 SETTLEMENT 时只开放当时可执行的正式响应与有限依据恢复。

对于只有机械失败的运行，即使 n 未达阈值，也可以因为独立重试或资源耗尽而停止；终态必须记录实际原因，不能改报 `NO_PROGRESS`。若全部网络读额度耗尽但仍可合法使用归档、已有认识或正式响应，则只限制耗尽能力，不据此立即终止整个 Case。具体可行行动由 Host 按真实能力及资源确定，而不是推断“没有值得查的东西”。

---

## 8. Resource-aware Settlement：保护独立验证与最后响应机会

### 8.1 资源所有权沿用 04，不建立新账本

04 §11 已确定 Case 启动时建立独立验证保护 V 与收尾保护 S；普通剩余 F 为扣除已消费 U、在途 P、两类保护后的资源。逐维保持：

```text
F[r] = L[r] - U[r] - P[r] - V[r] - S[r]
U[r] + P[r] + V[r] + S[r] <= L[r]
all quantities >= 0
```

角色轮数、deadline 及真实能力是独立约束，不能用总 Case LLM 余额抵消角色轮次、时间或原文预算不足。不得为收尾自动扩充任何资源，不得把不确定外部使用按零消耗释放。收尾使用同一 BudgetLedger 和既有授权/事务机制；不新建 Settlement Manager。

`S` 是保障 GDA 有机会消费最终反馈并表达诊断结果的**资源容量**，不是“必须成功结案”的承诺。HVA 局部租约内也应保留其自身合法 `report` 机会；不能从 GDA 的 S 中自动借给 HVA。用户没有授权的新物理网络操作不能因收尾而执行。

### 8.2 从启动就核查收尾的实际可行性

除 04 的 V/S 资源检查外，Case 启动预检及每次准备普通调查/签发 HVA 前应确认实际可用约束是否允许后续必要收尾：

| 约束 | 要求 |
|---|---|
| Case LLM_CALL | 从已授权容量中保护至少可配置的收尾机会；不等待首次 H 才保护 |
| GDA 角色轮数 | 现有角色上限内保留可配置的结束机会，不在达到绝对上限后多跑一轮 |
| LLM_TOKEN / MODEL_RAW_BYTES 等 | 若配置真实上限，确保收尾所需最小实际响应及必要报告交付有可用资源；不以免费归档复用当成零模型开销 |
| deadline | 在执行前检查剩余时间和实际调用条件；不把预计时间当保证，不超出硬期限 |
| Scope / tool availability | 仅使用当前合法能力，收尾不扩大调查权限 |
| 存储与完整性 | 正式响应必须能可靠持久化；不可恢复存储问题不能通过预留模型调用解决 |

具体保护量、局部报告机会、最小消息大小和轮数由获授权 Case 政策及实测确定；本文不采用固定 3 次、固定 10% 等生产默认。若实际总量无法同时保障独立验证与收尾最低机会，依照 04 §11.3 明确预检限制、拒绝配置或经授权接受受限模式，不能悄悄取消保障又宣称可完成。

### 8.3 何时进入有界收尾

有界收尾是**真实普通调查已触及执行边界**后的运行政策，不是 H_CREATED、HVA_HANDOFF 等认知相位。触发条件包括：

- Agent 主动合法提交 `respond`：直接准入和提交，不需要额外模型收尾调用。
- 普通调查资源、角色普通轮次机会或实际可执行调查能力耗尽；仍存在合法最终响应机会。
- 已达到配置的连续无进展或机械纠偏上限，且剩余真实收尾机会允许。
- 一个必要执行能力不可用、或关键协作失败后无可继续的合法调查路径；仍能在安全条件下交付限制和已有认识。

单个 tool `BLOCKED`、一个 HVA 返回 PROVISIONAL、一个完整 RCA 响应被拒、已创建 H 或第一次合法 handoff **均不是自动触发收尾的条件**。如果普通调查仍有真实资源和合法动作，GDA 可以继续自主调查、修订、委派或响应。不能通过收尾政策恢复 Read Gate，也不能让 Host 决定应支持哪条 H。

已接受 Goal 仍按 04 必须派发或明确 BLOCKED；不得因进入收尾静默遗弃。若正常等待式 HVA 正在执行，需要在真实期限和租约内等待合法终止/取消并回收；不在仍可能有影响当前 RCA 的在途报告时抢先完整结案。无法等待时不得编造已完成报告，记录实际阻塞/中断并按 §9 结束。

### 8.4 收尾模式的最小行为合同

```text
ordinary execution
  ├─ Agent response accepted → terminal commit
  ├─ recoverable / alternative legitimate action → continue in ordinary budget
  └─ actual stopping trigger → check feasible settlement opportunity
          ├─ none or unsafe → preserve committed state, stop without Agent product
          └─ feasible → deliver current minimal workbench + known limitations
                         → GDA respond(complete | partial | abstain)
                         → validate/commit OR bounded correction OR honest stop
```

这只是已有 runner 的执行生命周期，不要求新状态机、额外角色或新的业务 Phase 对象。运行进入收尾时，Host 按 01 的保护优先级确保最终工作台至少包含任务、归因约束、当前相关认识、实际合法 REPORT、重要反证、未完成的执行限制、可恢复引用及真实剩余资源。不得为了压缩丢掉已保存但尚未交付的关键独立报告/反证；无法在剩余资源中合法交付时，记录限制并禁止依赖该未交付材料的完整结案。

03 已选择静态工具菜单优先；可以在 Workbench affordance 明确 `settlement_only` 的实际边界，Host 最终拒绝超出收尾用途的调用。只有真实停止阶段确有必要时才使用与实际 SDK 兼容的终态菜单，不为普通调查频繁切换 Schema。终态菜单不能只剩 `abstain`，使本来可以合法 partial 或 complete 的 GDA 被迫弃权。完整响应仍须经过同一最终 gate；即使 `respond_complete` 当前不具备必要条件，也可以清晰告知而非通过更长纠偏强行凑完整依据。

R2 生产收尾保留容量内的当前有效原文。GDA 可在 `respond` 中直接引用自身已确认交付的原文窗口 `span:` 证据引用，包括仍适用的已折叠窗口。若仍有资源和后续响应轮次，现有 `look` 仅接受单份采集的已交付 stdout 字节范围。Host 按当前授权、来源、适用性和实际 Receipt 复核；目录项和其他角色的 Receipt 不赋权。这个操作不会开启新调查。PARTIAL 可不选 Hypothesis，但须有精确实质依据或适用的独立发现；ABSTAIN 可只表达调查局限和未决条件。

### 8.5 收尾资源可以用在哪里？

| 行动 | 默认政策 |
|---|---|
| 消费已有 REPORT、必要反馈、当前认识的最终模型请求 | 可使用 S 内已核定的资源 |
| `respond(complete/partial/abstain)` | 允许，按各自合同；正常耗费已发出的模型请求，不另虚构调用 |
| 为纠正终态字段的有界再调用 | 若有剩余 S、角色轮次、期限及可恢复错误则允许；默认不开启无限纠偏 |
| 恢复已经存在的必要依据/报告 | 仅当经 Host 核定为完成合法响应所需的非扩展性既有材料交付，且政策确有剩余机会；不自动回到普通调查 |
| 新鲜物理读取、扩域、启动新 HVA、创建全新的调查方向 | 不使用 S；普通调查必须在 F、V/租约及实际边界内完成 |
| 已接受而尚未完成的 Goal | 按 04 既有授权/租约处理或明确 BLOCKED/终止；不转嫁至 S |

若 GDA 在最终响应请求中表达“还需要新证据”且普通资源已无，不自动触发新调查或追加预算。允许把实际未决问题写入 partial/abstain，或者在还具备合法政策允许的纠偏机会时重新选择诊断响应。若没有机会，则诚实保存认识快照并终止。

最终收尾不是为了强行得到某种形式结果。若关键材料不足，`respond(partial)` 的语义依旧需要有实质内容，`respond(abstain)` 依旧需要真实限制；若模型不响应、输出非法或无法确认交付，不伪造终态 Agent 文字。

### 8.6 资源释放与停止后不可复活

在最终 Case 结束时，所有不再需要的未分配 V/S 与已确认未使用租约归还原统一资源账本。已实际消耗资源不退回；外部请求状态未知时按 02/04 保守核定，不因 Case 结束即假设未消费。每一份租约只能回收一次；未完成的真实在途操作必须记录、取消或通过恢复核账，不能把它假装为未启动。

一份 REPORT 返回、一个 H REFUTED 或 `complete` 提案被拒，不自动释放验证保护。正式终态提交后不再使用剩余资源继续调查；结束后的余额只用于真实核算。若需要用户重新开启调查，必须依照独立合法 Case 入口与授权，不通过恢复逻辑自动复活已终止 Case。本轮不设计新的跨 Case 继续诊断机制。

---

## 9. Stop Semantics：明确触发、原因、最终响应与恢复

### 9.1 终止记录的最小含义

终止记录可以复用现有 `DiagnosisStop`、`diagnosis_stopped`、Case 持久化及 trace。下列字段为逻辑权威语义，不强制创建新的大 DTO 或同时保存两套同义 stop code。

| 逻辑字段 | 含义 |
|---|---|
| trigger | 使普通调查开始收口的首个实际触发事实；主动响应时可为 AGENT_RESPONSE |
| reason | 实际结束执行的主要约束/事件；若成功受限收尾，保留原 trigger；若因新的硬限制导致无法收尾，记录新的实际终止原因 |
| secondary_causes | 同时成立或后续记录的真实约束、失败阶段及具体资源维度，不替代主原因 |
| terminal_response | accepted / rejected / unavailable / not_attempted，记录最后收尾结果；具体尝试历史保存在 trace |
| role / stage / action | 实际停止发生在哪个运行边界；Host 绑定 |
| interaction_error | 相关最后或阻塞错误码及字段，保留原始码，不用总停滞码覆盖 |
| resource_snapshot | 真实使用、保护、租约、可用余量、角色轮次、deadline 等可确认状态 |
| retained_knowledge | 对既有合法认识的可追溯引用，不是新的 Agent 响应 |

`terminal_response=accepted` 仅当正式事务已确认提交；如果模型没有响应或根本无剩余调用，不能标记 accepted。`rejected` 表示确实存在不合法最终响应；`unavailable` 表示执行机会不存在或不可安全完成；`not_attempted` 表示未尝试（例如明确外部取消）。诊断产物字段独立存在，不由 reason 自动推导。

### 9.2 停止类别与实际原因

沿用现有稳定错误码及必要的语义映射，以下建议类别不是要求全仓重命名每个历史事件。

| 类别 | 示例码/事实 | 默认结果语义 |
|---|---|---|
| Agent 主动合法响应 | AGENT_RESPONSE（历史 CONCLUDE / ABSTAIN 等） | 正式 complete/partial/abstain 已提交 |
| 可观察调查停滞 | NO_PROGRESS | 可有收尾机会；不是认知结论 |
| 机械纠偏耗尽 | DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED | 保存具体拒绝原因，不能用 NO_PROGRESS 代替 |
| 全案模型调用资源 | LLM_CALL_BUDGET_EXHAUSTED | 真实额度不足时停止或按已核定收尾额度处理 |
| 角色轮次上限 | SUPERVISOR_TURN_LIMIT / ROUND_LIMIT | 区别于全案余额；不能自动增加角色轮次 |
| 调查资源耗尽 | INVESTIGATION_BUDGET_EXHAUSTED | 只有已无合法普通调查机会才触发全案收尾；单维资源耗尽先限制相关能力 |
| 期限 | DEADLINE_REACHED / 现有 LLM_CASE_DEADLINE | 不超硬期限；可行时提前收尾，否则保存快照 |
| 权限/能力/来源 | OUTSIDE_AUTHORIZED_SCOPE / CAPABILITY_UNAVAILABLE / SOURCE_UNAVAILABLE | 区别真实限制及仍有合法替代路径，不等于所有 H 为假 |
| 外部取消 | 实际用户/宿主取消事件（建议 CANCELLED 语义） | 禁止继续模型/网络调用，保留已提交材料及实际中断 |
| 不可恢复执行异常 | RAW_OUTPUT_ARCHIVE_FAILED / DELIVERY_COMMIT_FAILED / COMMIT_FAILED / 模型传输失败等 | 保守失败；不伪造交付、报告或终态成功 |

`LLM_LAST_CALL` 是运行中“最后可用调用机会”的调度提示，不等于已经发生预算耗尽。真实最后调用成功提交诊断时，保留相关收尾 trigger/计量；不能把尚未消耗的调用记为已耗尽。如果达到角色上限时全案仍有预算，展示真实角色限制。只有当前可执行的所有调查路径都不可用时，才可将其总结为普通调查能力耗尽；Host 不判断网络中客观不存在有价值的材料。

### 9.3 多个约束同时成立时的默认优先级

选择确定性规则来避免不同 runner 在相同事实下随机写出主停止原因，但不抹去历史触发与因果顺序：

1. 已合法提交的终态拥有最终权威；后续展示/清理错误作为独立事件记录，不改变已提交诊断决定。
2. 终态尚未提交时，外部明确取消、不可恢复完整性/持久化错误、硬期限或真实硬资源/轮数禁止继续执行，必须立即服从，不能被收尾逻辑覆盖。
3. 同一检查点存在多个硬停止条件时，默认按取消 → 不可恢复完整性/事务/执行错误 → deadline → 角色上限 → Case 真实资源上限的顺序选择主 reason，同时保留所有其它原因；若已有可确认为实际直接失败的事件，保存其因果阶段而不是按事后条件覆盖。
4. 非硬停止触发（机械纠偏耗尽、合法调查 NO_PROGRESS、普通能力/资源不可用）按首次真实触发记录，若同一检查点机械上限与停滞同时触发，优先保留机械原因；若已有普通资源不可用事实，记录具体维度。只有实际可行时执行有界收尾。
5. 成功受限收尾保持触发原因；收尾中出现新的硬停止/不可恢复失败导致不能响应，reason 为实际新阻塞，trigger 保留原始条件。不得从最终剩余资源反推过去的触发条件。

例如：Run 01 式的真实执行中，机械拒绝首先耗尽重试且全案资源也用尽，可以在目标记录中保留 `trigger=DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED` 和 `secondary_causes=[LLM_CALL_BUDGET_EXHAUSTED]`；若确实因新硬资源限制无法完成最终响应，则 `reason` 记录该实际终止限制。不能事后仅凭剩余 0 次宣称模型已充分调查，也不应在没有真实证据时给历史运行重标新的终态。

### 9.4 角色终止与 Case 终止的关系

Scoping 只交接请求由 Host 投影实际触发器、原因和本次请求扣费前的余额，仅开放 `handoff`。交接所需的合法活跃窗口与查询反馈经原 Workbench 容量、权限和适用性检查后发送。Host 在 `ScopingResult.return_trigger` 保存进入只交接的触发器，`stop_reason` 继续记录退出结果，Agent 摘要独立保存。

Scoping `handoff` 或其受限环境结束，按现有 ScopingResult 保留环境认识及 limitations。是否可以进入 GDA 由真实合法初始化和 Case 资源决定，不因 Scoping PARTIAL 直接表示诊断失败。

HVA 的结束由 04 管理：真实 REPORT 或真实失败/阻塞状态与 checkpoint。局部预算、轮次、未决和执行异常不自动终止整个 Case；GDA 接收实际反馈后，只要合法普通调查或收尾仍可用即可继续。HVA 无合法 REPORT 时不能由 Host 创建 `REFUTED`、`UNDETERMINED` 或假 `PROVISIONAL` 代替。HVA 的已提交 Claim 仍可供合法复用。必须回收该次租约且保存其实际使用，不将 HVA 的局部停止当成全案资源耗尽。

GDA 的正式响应或全案不可继续触发 Case 终态。所有已接受而未完成的协作需有可审计结局：按真实执行结束、明确 BLOCKED/中断/失败或继续恢复合法事务；禁止静默丢弃。同步等待默认下不得为了提早关闭 Case 而伪造 HVA handoff。Case 已结束后，不受理新的晚到认知动作；真实已经发生的外部副作用仍应据实补充审计和资源核算，不重写终态诊断。

### 9.5 异常及重启：从真实提交点恢复

| 实际状态 | 恢复策略 |
|---|---|
| Case 仍 RUNNING，合法 H/C 与报告已提交 | 从权威状态重构 Workbench，按 02 恢复可用交付和回执；不重新创建认识 |
| 旧响应拒绝或 SDK 失败 | 保留错误、真实尝试、预算及停滞计数；重启不清零保护计数 |
| REPORT 已保存但未实际交付 GDA | 在合法恢复机会中优先交付同一报告，不重新执行 HVA |
| HVA lease 或外部读取状态未知 | 先核实真实记录及实际资源，按 04 保守处理，不无条件重派 |
| 终态事务已提交但结束事件/渲染未返回 | 从已提交结果恢复原终态及真实终止信息，不再请求模型 |
| 持久化不可恢复或状态无法核实 | 明确失败/不确定，不声称拥有正式诊断；保留能够可靠恢复的部分 |

已有 Case 状态、原始观察及报告是权威；不建立一个额外状态机来重演全部过程。恢复必须符合现有安全、只读、授权和资源策略，不因“上次没有答案”自动重新启动付费调用。

---

## 10. End-to-End Trace：CTBench Q1 的诊断收口与反事实分支

### 10.1 已知材料与推演边界

当前真实 C6-A 资料支持的场景是：`CORE_SW_01`、`CORE_SW_02` 的 `Vlanif120 / VRID 6` 出现双主；Case 归因范围限定 CORE_SW_01。两侧配置实 IP 相同（10.1.120.253/24），Run 01 的合法独立报告仍为 PROVISIONAL；三次没有完整 RCA。Run 03 的 CORE_SW_01 相关配置原文 217 字节已被合法交付。真实档案未在本次建立“重复 IP 导致接收通告丢弃”的完整因果链。

以下 H1/H2/E03/C1/R1 等为统一规格的短引用示意。H2、实际报文到达边界、完整独立支持和反证均属于 04 §12 的受控反事实推演，不是 Q1 已验证的 ground truth。不预设真实设备支持某个命令、链路一定物理直连或计数器必然具有某种语义。

### 10.2 从同一已提交 GDA 认识状态出发

```yaml
cognition:
  hypotheses:
    - {ref: H1, status: null, mechanism: Duplicate real IP affects advertisement processing}
    - {ref: H2, status: null, mechanism: Relevant L2 path isolation prevents advertisement arrival}
  claims:
    - {ref: C1, producer: GDA, statement: Both configured real IP addresses are identical, grounds: [E03, E04]}
    - {ref: C2, producer: GDA, statement: Both VRRP instances report Master, grounds: [E01, E02]}
  reports: []
```

假设上述 Claim 和直接依据均在当前任务中真实交付且合法提交，两个 H 均是竞争候选，并不必然互斥。GDA 通过正式目标委派，HVA 独立获得自己的材料与评价。随后根据真正不同的证据分支观察 GDA 行为；不是 Host 根据 REPORT 枚举硬编码下一步。

### 10.3 Branch C：判别未决，合法 Partial

HVA 正常完成局部判别，REPORT R1 中支持重复实地址前提，但不能确定通告在何处丢失/拒绝。GDA 已真实获得 R1 及自己所用 C/E。完整 RCA readiness 为 unavailable（不存在适用完整机制支持）。

```yaml
respond:
  decision: partial
  summary: >
    The two Vlanif120 instances have duplicate configured real addresses,
    and both report Master. These observations do not establish that
    duplicate-address advertisement rejection causes the dual-master symptom.
  hypotheses: [H1, H2]
  basis: [C1, C2]
  reports: [R1]
  unresolved:
    - Whether advertisements are lost before arrival or rejected during processing.
    - The exact causal configuration entry attributable to CORE_SW_01.
  limitations:
    - The independent investigation did not obtain a decisive observation of the required boundary.
  next_investigation: Distinguish actual advertisement arrival from protocol processing, if authorized observations are available.
```

Host 核定实际直接依据、报告适用性及归因范围，正常提交 partial（若该示例前提真实满足）。不要求 GDA 再补一个 FULL_MECHANISM SUPPORTED，不因 H1 未评价、未穷尽所有候选而拒绝。若真实资源仍足且 GDA 决定继续调查，也完全合法；此分支选择 partial 只是推演的一种可能结果。

如果这一 response 是在 `NO_PROGRESS` 触发后的有界收尾提交，`diagnostic_decision=partial` 与 `termination.reason=NO_PROGRESS` 同时成立。评测必须保留后者，不能将其统计为完整诊断成功，也不能仅凭格式合格认定已完成有判别力的调查。

### 10.4 Branch A：完整机制获得独立支持，合法 Complete

受控正例必须实际构造足以支撑所绑定完整机制的材料：相应配置锚点、与症状相符的运行观测、必要条件及因果连接证据，相关反证须真实处理。HVA 通过明确请求完整覆盖的合法 Goal 正常完成，产生 R2，内部 H1 / full_mechanism / SUPPORTED 条目，真实持久化并向 GDA 交付。GDA 自主采用，并具有自己的合法配置依据。

```yaml
respond:
  decision: complete
  summary: <基于受控正例材料，明确解释所选配置条目如何造成双主>
  selected:
    - hypothesis: H1
      reports: [R2]
      anchors:
        - object: CORE_SW_01::Vlanif120
          entry: <受控材料实际支持的配置条目>
          evidence: E03
          contribution: <具体因果作用>
  basis: [E03, C1, C2]
  explained_symptoms:
    - <明确说明该完整机制如何解释本任务的 VRRP 双主>
```

占位符必须由真实 fixture 内容替换后才能用于测试。若采用的完整机制与 H1 版本不同、归因到 CORE_SW_02、缺精确配置来源、存在后来有效完整 REFUTED 未复核、或因果解释不覆盖任务，均不能通过正式完整 RCA。只有所有 §4 条件满足，Host 才原子提交 `complete`。该正例的价值在于证明门槛没有锁死合法完整结果，不是声称真实 Q1 已经 solved。

### 10.5 Branch B：真实反证，修订而非自动裁决

如果受控证据真正否定 H1 已明确限定的必要条件（例如在该症状时段通告没有到达 H1 假定的接收边界，且证据覆盖所有相关路径、排除观测盲点），HVA 可以依据合法完整 Goal 产生 H1/full_mechanism/REFUTED 的 R3。若只有 Eth-Trunk1 某成员口 DOWN 或某个计数器为零，则不是自动完整反证；仍应按实际范围形成局部判断。

GDA 实际获得反证后，可以修订、削弱或放弃 H1，并根据证据继续调查 H2 或其它机制。Host 不自动将 H2 上推为 SUPPORTED。若此前已有旧完整支持 R2，R3 当前适用时旧 R2 不可绕过它：即使 GDA 没收到 R3，也必须阻断旧结案并优先交付。GDA 若继续选择 H1，需要 04 要求的真实独立复核；选择 H2 则需要 H2 自己的完整支持及归因锚点。未满足时可合理给出 partial。

如果 GDA 明确将 H1 修订为 REFUTED，却随后直接选 H1 结案，Host 可以发现结构矛盾；如果它仅维持原有 H1 的综合 SUPPORTED，同时确有合法独立反证，Workbench 应展示真实可比较差异并保持 gate 阻塞。不能通过自动改变 GDA 状态掩盖模型没有正确处理反证的认知问题。

### 10.6 Branch E：执行失败，已有认识仍保留

复现 Run 02 类失败：HVA 合法开始调查但批次或交付错误导致没有真实 REPORT。Host 返回真实失败阶段、交互错误、租约消耗和已提交 Claim（如有），而不是创造 REFUTED 或 PROVISIONAL 报告。GDA 仍可基于自己合法获得的材料作出实质 partial；也可继续调查、重新发起合法 Goal（如果资源和权限允许）。

复现 Run 03 类失败：若所有普通调查和纠偏机会已耗尽，收尾资源也确实不能使用，则直接停止，不生成虚假 Agent response：

```yaml
case_result:
  execution_status: STOPPED
  diagnostic_decision: null
  diagnosis: null
  termination:
    trigger: DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED
    reason: SUPERVISOR_TURN_LIMIT
    terminal_response: unavailable
    interaction_error: CONTENT_NOT_DELIVERED
    secondary_causes: []
  retained_knowledge:
    provenance: HOST_PROJECTION_OF_COMMITTED_STATE
    hypotheses: [H1]
    claims: [C1]
    reports: []
```

上述终止字段仅是目标受控例子，不重标真实 Run 03；D4 修复后，同一合法 Capture selector 本不应被这类交付错误拒绝。这里保留错误与边界，是为了验证未来其它真实机械故障发生时不会被误标成认识穷尽。若实际已有正式 partial 提交，则保留该正式结果及真实限制，不再采用此 `null` 分支。

### 10.7 一次受限收尾的资源演算

采用 04 的示意 LLM_CALL 资源向量：L=36，某检查点 U=33、P=0、V=0、S=3、F=0。普通调查已无调用额度。假设 GDA 角色剩余 2 轮、期限与原文预算允许完成最小最终工作台：

| 事件 | U | P | S | F | 结果 |
|---|---:|---:|---:|---:|---|
| 进入收尾前 | 33 | 0 | 3 | 0 | 不再使用普通调查 |
| 为实际最终请求预留 1 | 33 | 1 | 2 | 0 | 从 S 转入在途，不重复扣减 |
| 请求成功，GDA 提交合法 partial | 34 | 0 | 2 | 0 | 正式结果提交 |
| 终态释放未用 S | 34 | 0 | 0 | 2 | 余量不再启动已结束 Case |

若第一次 response 非法但角色剩余 1、可恢复且有真实资源，可再核定一次纠偏；若 deadline 或角色上限已到，不得使用全案余量额外运行。若 SDK 超时且实际消费不确定，保守核定 P/U，不能直接恢复 S 伪造免费调用。此表只描述资源守恒，不建议将 36/3/2 写为生产默认。验证保护 V 的未用部分在终态按 04 释放。

---

## 11. Design Invariants、正确与错误行为及明确非目标

### 11.1 不变量

| ID | MUST / MUST NOT |
|---|---|
| I-D01 | `respond.decision`、Case 状态、停止原因、工具 outcome、REPORT execution_outcome 与认识四值不可混同 |
| I-D02 | 正式诊断只能来自真实 GDA 已准入并提交的响应；Host 不伪造 Agent partial/abstain |
| I-D03 | 完整 RCA 逐个所选 H 明确采用适用的真实 COMPLETED/full_mechanism/SUPPORTED 独立 REPORT 条目 |
| I-D04 | 当前适用完整反证不可通过旧支持、未交付或裁剪绕过；真实复核及反证交付遵循 04 |
| I-D05 | 配置/状态锚点、归因设备、来源、精确范围及当前性均须合法；比较对象不等于归因 |
| I-D06 | 所有任务症状需由 Agent 明确解释并绑定；Host 不自动生成覆盖或因果 |
| I-D07 | 未选候选不自动被证伪；不强制全部 H、Goal、Lead、Need 或历史未决清空 |
| I-D08 | Partial 是正式产物，独立于完整 gate；需实际依据和未解边界，不以字段数量代替认识价值 |
| I-D09 | 已交付折叠证据可直接引用；未交付、越权、过期或间接来源不得冒充合法直接依据 |
| I-D10 | 确认交付先于依赖该内容的 response 准入；动作拒绝不回滚真实交付 |
| I-D11 | 最终提交必须基于一致当前权威状态；版本、反证及实际提交并发不能造成绕过 |
| I-D12 | 终态唯一、幂等、可恢复；Presenter 和外部格式不重写认识 |
| I-D13 | 无正式响应的停止保留已提交知识、真实状态与来源；不虚构报告、诊断或引用采用 |
| I-D14 | NO_PROGRESS 仅表达可观察执行调查停滞；机械/执行失败冻结，不清零 |
| I-D15 | 独立纠偏、重复失败、轮次、资源及时间均有界；无关查询或重启不能重置保护 |
| I-D16 | 收尾使用既有 Case 资源及实际角色/时间边界，不提高预算，不回到新的普通调查 |
| I-D17 | 所有真实资源使用、失败、未知消费及租约回收可审计；已结束 Case 不自动复活 |
| I-D18 | 执行正确性、认知有效性、诊断质量分别评估；不引入 Judge 或语义真值保证 |

### 11.2 正反例速查

| 应允许 | 必须拒绝或避免 |
|---|---|
| GDA 使用已折叠但合法 E03，明确实际支持的局部认识 | 仅用 Capture ID 或未读归一化 fact 作结案依据 |
| 正常 HVA 返回 UNDETERMINED，GDA 继续调查或 partial | 将 UNDETERMINED、FAILED、PARTIAL/SUPPORTED 当作完整支持 |
| GDA 明确采用同一多目标报告的 H1/H2 两条完整合法支持 | 将 H1 条目用于 H2，或 Host 自动为 H2 选择报告 |
| 唯一症状的明确解释自动绑定 ID | 因存在唯一症状，Host 自动声称已解释 |
| 两侧设备用于比较，锚点真实归于 CORE_SW_01 | 将 CORE_SW_02 作为被排除的故障归因设备 |
| 完整 RCA 中只处理实际重要的竞争解释 | 强制每个未选 H 填 REFUTED 或凭空补依据 |
| 无正式 H 的有价值 partial | 只提交候选名称、模板或 FAILED 状态便称已有诊断 |
| 预算触发后合法 partial 提交，仍保留预算触发记录 | 把所有 partial 标记为自然认知收敛或完整 RCA |
| 无资源时保存真实图和限制，diagnostic_decision=null | Host 自动生成未提交的 partial/abstain 或把候选包装为 RCA |
| 纠偏失败冻结 n，有界错误次数继续计量 | 非法调用增加 n，或通过非法调用清零 n |
| 终态已提交、展示失败后从原结果重新渲染 | 再发 LLM、重新提交、修改已完成诊断决定 |
| 后来保存当前完整反证，先交付并按 04 处理 | 只检查 GDA 当前工作台中的旧支持报告 |

### 11.3 明确非目标

不增加 Judge / Critic / Recovery Agent / Settlement Manager / DiagnosisResultManager / Conflict Manager，不建立第二套 E–C–H、Assessment、Question、Finding、强制内部 Formal Checker 或探索性 Repair。无需新编排框架、图数据库或重型认知状态机。

不以减少工具数、删除错误码、提高完整 RCA 输出率或减少 ABSTAINED 数量作为唯一成功标准。不建设实时因果评分器、置信阈值系统或固定排障工作流。当前没有足够证据确定最佳 NO_PROGRESS 阈值、纠偏上限、模型、资源比例；不擅自更改这些参数。Task/Scope、输出格式、旧结果消费者、Lead/Need、报告和终态迁移属于后续受权源码差距分析，不根据旧名称盲删。

---

## 12. Acceptance Criteria：未来必须完成的验收

### 12.1 验收方法与前提

以下验收均为尚未运行的目标要求。免费工程验收必须通过生产 Host、Native Function Calling、MockTransport、实际 SDK request 构建、SQLite 和既有资源账本执行，必要时使用真实归档回放及故障注入。不可仅测 helper、直接写入一个 SUPPORTED 字符串、跳过真实 HVA assignment 或伪造 Receipt 来证明结案 gate 正确。可使用确定性的受控模型响应验证接口正确性；这不证明真实 Agent 的开放语义推理能力。

D1/D4、固定输入和阶段停止入口等 00–04 前置必须具备；本规格不重复建立第二套实验运行时。先分别复现执行缺陷，再做合法完整/部分/弃权及强制停止端到端测试。所有测试应检查真实工具调用、最终持久化结果、报告/交付记录、资源与错误事实，而非只断言 `rendered_answer` 文本。

### 12.2 免费工程验收矩阵

| ID | 场景 | 必须成立的结果 |
|---|---|---|
| T-D01 | GDA 真实选定 H，合法完整独立支持、真实锚点与全症状解释 | `complete` 原子提交，真实独立报告及依据可追溯 |
| T-D02 | 没有 HVA 独立 REPORT，但 GDA 自评 SUPPORTED | 完整 RCA 被拒；不是强制 partial/abstain |
| T-D03 | 局部 SUPPORTED、PROVISIONAL 或 UNDETERMINED REPORT | 不取得完整支持；合法 partial 可提交 |
| T-D04 | PARTIAL/SUPPORTED 报告或 Host FAILED 状态 | 不满足 COMPLETED 独立报告 gate |
| T-D05 | 报告已保存但 GDA 未实际确认交付 | 不可明确采用为完整支持；恢复交付同一真实报告 |
| T-D06 | 只有报告目录/ID 或引用另一个 H 的条目 | 不可替代实际目标完整支持 |
| T-D07 | 多 H 选择，只有 H1 完整支持 | H2 明确被阻塞，不能只检查任意一条 |
| T-D08 | 同一合法多目标 REPORT 分别支持 H1/H2 | GDA 明确采用两条合格评价并满足其它保护时可完整提交 |
| T-D09 | 机制、任务、归因或依据版本改变 | 旧报告不得自动绑定新目标；合法历史查询仍可用 |
| T-D10 | 当前完整反证 R2 晚于 R1，R2 尚未交付 GDA | 旧支持不能绕过；实际交付优先；无信息泄漏 |
| T-D11 | 重新支持报告未复核全部当前完整反证 | gate 阻塞，不能靠 R3 新时间戳或自动填 reviewed_reports 通过 |
| T-D12 | HVA 实际获得并明确复核所有适用反证的新完整支持 | 其它条件满足时可恢复报告层资格并合法结案 |
| T-D13 | 局部反证、其它 H 或旧机制反证 | 不错误进入当前完整反证集合；重要缺口真实呈现 |
| T-D14 | 唯一症状，Agent 明确表达因果解释 | Host 绑定唯一症状身份，不要求内部 ID |
| T-D15 | 多症状仅解释一个或绑定歧义 | complete 被拒；覆盖子集的有依据 partial 可通过 |
| T-D16 | 空解释或仅症状名称 | 不自动生成因果/覆盖声明 |
| T-D17 | 唯一配置来源可明确绑定对象、条目、精确范围 | Host 自动绑定内部 anchor/source/span，不要求模型复制账本 |
| T-D18 | 多个候选来源或同名跨设备对象无法唯一解析 | 明确歧义反馈，不猜选来源 |
| T-D19 | 回放配置 anchor 缺已交付精确范围、错误来源或 digest | 完整准入拒绝；已合法交付折叠范围正例可用 |
| T-D20 | 归因锚点在 excluded target 或 H fault_targets 之外 | 完整/部分均不放松归因约束；允许合法对照材料 |
| T-D21 | 非配置状态锚点与合法任务范围 | 仅在真实独立机制及状态来源满足业务契约时可用；不伪装配置型原因 |
| T-D22 | 一个 H 缺主锚点、重复主锚点或未选 H 锚点混入 | 清楚反馈基数/目标不匹配；不生成虚假多故障 |
| T-D23 | 重要竞争解释存在但未选 H 未全部验证 | 不因数量自动锁死；结构不冲突且全部必要条件满足可 complete |
| T-D24 | 同一选中 H 又明确 REFUTED，或当前 H 已被明确反驳且未修订 | 拒绝结构矛盾；不替 Agent 修改评价 |
| T-D25 | 结案存在多个独立可判定问题 | 一次返回各问题、真实 gate 缺口及可行纠偏；依赖检查列 unchecked |
| T-D26 | 有实质局部 Claim，无正式 H 或无完整 REPORT | 合法 partial 可正常提交，不强制补 HVA |
| T-D27 | partial 仅目录、候选 H、空 fact、未确认交付或 FAILED | 不作为实际依据；正确反馈，不伪造认识 |
| T-D28 | partial 使用他角已交付 Claim 的合法间接闭包 | 允许消费 Claim；禁止冒充已读底层原文；保留来源角色 |
| T-D29 | 合法主动 abstain，无充分 Evidence 或 H | 正式 abstain，非全 H REFUTED；既有知识保留 |
| T-D30 | 完整 response 被拒，无后续 Agent 响应机会 | 不自动转换为 partial/abstain；停止快照与诊断产物分开 |
| T-D31 | 机械错误发生时已连续合法无进展 2 轮 | n 保持 2，不清零、不累加；真实纠偏消耗计入 |
| T-D32 | 混合查询新覆盖成功及另一项错误 | n 可按真实进展归零；保留错误，独立纠偏不洗白 |
| T-D33 | 合法无进展查询混合重复非法动作 | n 冻结；机械上限仍有效，不能无穷重试 |
| T-D34 | 重读相同窗口、重复 handoff、重启与业务幂等重放 | 不重复增加进展、不重置保护；真实重复发送仍计费 |
| T-D35 | 新观察/合法认识修订/实际 REPORT 交付 | 依据真实已发生事实计为进展；不在准备交付时提前登记 |
| T-D36 | 仅机械纠偏耗尽，n 未达阈值 | 真实机械停止原因，而非 NO_PROGRESS |
| T-D37 | 连续合法无增量达到配置阈值 | 触发实际可观察 NO_PROGRESS 和有界收尾，不声称认识穷尽 |
| T-D38 | 只耗尽 NETWORK_READ，仍可合法归档消费/响应 | 不直接终止整个 Case；真实 affordance 限制 |
| T-D39 | 全案有余量但 GDA 角色轮数用完 | 不额外唤醒；保留角色上限与全案余量 |
| T-D40 | Case 启动保护 V/S，普通 F=0 时合法收尾 | 仅使用实际 S，所有维度守恒，完整/部分/弃权出口可用 |
| T-D41 | 初始资源无法满足已配置的最低保障 | 预检明确失败/受限授权模式，不偷偷增加总额 |
| T-D42 | 收尾时报告存在但未交付，原文/时间预算不足 | 不伪造交付，不依赖其完整结案；保留真实限制 |
| T-D43 | 收尾重复非法 respond，或试图使用 S 启动新 HVA/新鲜读取 | 按有界纠偏或 BLOCKED/停止；无额外普通调查 |
| T-D44 | deadline、外部取消、不可恢复完整性故障 | 不超实际硬边界；保留提交知识和实际终止原因 |
| T-D45 | 触发 NO_PROGRESS 后收尾成功 partial | decision=partial，保留 NO_PROGRESS 原因，不记完整成功 |
| T-D46 | 触发机械停止后收尾出现新的硬预算限制 | trigger 与最终 reason/secondary causes 均可审计 |
| T-D47 | HVA 局部执行失败但有已提交 Claim | 无虚假 REPORT，Claim 可恢复；GDA 仍可合法响应或继续 |
| T-D48 | response 准入后提交前出现新完整反证/版本变化 | 事务内重核，旧准入不穿越变更 |
| T-D49 | SDK 响应已确认而 response 参数非法 | Receipt 保留，正式结果不存在 |
| T-D50 | 终态事务失败、状态未知或回执丢失 | 不伪造提交；查询真实状态；已提交结果幂等恢复 |
| T-D51 | 已合法结束 Case，仍有在途资源/晚到动作 | 真实回收及消耗审计；禁止新认识/新诊断修改；不重复释放 |
| T-D52 | Presenter/导出失败、严格输出格式或缺少真实标签 | 权威结果保持；不补造 fault-reason；下游区分 complete/partial/无响应 |
| T-D53 | 旧 C6-A ABSTAINED 档案与新目标结果并存 | 历史原始语义不被自动改写；评测明确使用新版 decision |
| T-D54 | 受限停止快照只含已持久化 H/C/R 与合法展示引用 | 不把全部 spans 或未交付报告标为 GDA 采用；诊断正式引用缺席 |

测试正例与反例应覆盖 02 交付确认、04 多条目与反证、03 响应批次和本规格终态事务的联合行为；不能用 isolated mock bypass HVA 真正报告提交和接收流程。T-D21 的非配置正例仅验证保留现行业务能力，非本轮拓展网络故障覆盖范围的授权。

### 12.3 必须复现的真实失败链与对照

**Run 01 / D6：** 使用真实已提交 H 与独立 PROVISIONAL 报告的受控链路；GDA 尝试 complete 时，直接返回实际报告 gate 缺口以及其它可独立确定的响应错误，而非让模型先循环填 alternatives、symptom_id、causal_basis。随后 GDA 合法提交 partial，应正常接受。另构造 T-D01/T-D12 正例与反证反例，证明完整 gate 能接受合法结果而不只会拒绝。

**Run 02 / D5、D7：** HVA 真实 assignment 启动，独立批次失败/引用失败的情况必须产生真实无报告状态及具体错误；GDA 获取已有合法认识或失败反馈后允许 partial、继续或弃权。HVA FAILED 不能产生独立评价；普通资源、局部租约及实际收尾分别计量。

**Run 03 / D4、D7：** 合法 Capture selector 不因 ContextPack 切片或未交付事实层被错误阻断；D4 修复需先按 02/03 验收。另构造确实非法引用的机械失败链，检查 `NO_PROGRESS` 冻结、同类错误次数、真实轮数和全案资源边界；用尽后诚实终止，不通过重读、特殊 Prompt 或预算加大掩盖问题。

### 12.4 三种验收维度与计量口径

| 维度 | 指标/证据 | 结论边界 |
|---|---|---|
| Execution Correctness | 合法 respond 首次准入率、无效 complete 拒绝率、正式 partial 合法准入率、终态幂等、停止原因与真实事件一致性、资源守恒 | 可自动验证结构、来源、权限、事务；不能证明 Agent 因果正确 |
| Cognitive Effectiveness | 是否识别有价值的判别问题、真实反证后的修订、合理采用/拒绝 REPORT、机械错误占比、重复无增量调查、合理停止时机 | 需审查实际材料、角色轨迹和明确评价规则；不能只看四值或输出字段 |
| Diagnostic Quality | 完整 RCA 正确性、定位粒度、症状覆盖、证据充分性、partial 实质价值、适当弃权 | 以可靠 ground truth/专家评估等外部方法核验；不等于 Host accepted |

计量分母必须预先固定：合法意图首次执行率按具有合法语义且可执行的首次意图计；invalid complete 拒绝率按实际构造的无效完整提案；最终完整成功率按实际有完整产品且经质量评估的 Case，而非 `COMPLETED` 数。partial 与 abstain 分开计数，`diagnostic_decision=null` 单列。收尾机会是否可用、是否实际使用、是否正式提交分别报告。停止分类同时保留 trigger、reason 和 secondary causes，不能只按最终 enum 汇总。

部分诊断的质量需至少区分：真实认识边界（材料/能力本身不可提供判别依据）、工程执行失败、认知策略不足、资源约束；允许多原因共存或尚无法判断，不武断赋单一标签。不能把正确填写 partial 当作真实认知验收通过；也不能为了研究结果强迫 HVA 输出 SUPPORTED。完整 RCA 仍是研究目标，部分诊断是独立有价值的诚实结果。

### 12.5 后续真实认知验收（另行授权）

继续遵循 00–04：优先 CTBench Q1，每个明确实验目标以同一冻结配置独立运行三次；固定材料阶段入口与默认自主 Scoping 全流程分开。先验证生产 Host 的合法意图执行、独立报告链、实际交付与终态保护，后在相同前反馈状态和同等资源条件下使用有真实受控依据的支持/反证/未决分支观察 GDA 修订。记录跨运行差异、错误设置、未接通接口、模型真实请求、成本与局限。

不得在本次启动实验。后续是否扩展协议、样本、模型、预算或对比策略，另行确定实验计划及授权。测试通过不等于真实模型能够完成根因诊断；当前 3 次真实运行也不足以判断资源保障、简化响应或新的停止策略对诊断质量的影响。

---

## 13. Migration Boundary：目标处置方向（非实施计划）

| 对象/机制 | 目标处置 | 保护边界 |
|---|---|---|
| 现有完整 RCA 确定性准入 | RETAIN / REFACTOR | 保留来源、版本、配置锚点、症状覆盖、独立 REPORT 与反证 |
| `ConcludeAction` / `AbstainAction` 的 Agent-facing Schema | REPLACE | 统一 `respond` 三分支，不保留平行同义终态工具 |
| 现有 `DiagnosisDecisionProposal` / `DiagnosisResult` | REFACTOR | 保留可复用的内部业务及来源绑定；不伪造旧字段 |
| `CaseRunResult` / `CaseRecord` / 生命周期与 Presenter | REFACTOR | 独立正式诊断类型、停止与快照；所有下游同步审查 |
| `finalizer` 自动 `partial_diagnosis` 字典 | REPLACE | 真实 Agent partial 与 Host 停止快照分离，不批量重标历史结果 |
| `require_independent_reports` / `proven_support` | RETAIN / REFACTOR | 04 多条目及真实复核/交付；不放松现有门槛 |
| `ProgressAndStallTracker` | REFACTOR | 可观察事实、实际交付、冻结计数与幂等 |
| 特定字段路径的 replanning/closing 纠偏补丁 | REPLACE / 待消费者核查 | 通用反馈、真实重试与资源约束；不创建同义并行恢复链 |
| `BudgetLedger`、租约及 stop 审计 | RETAIN / REFACTOR | 统一 V/S、实际消费及恢复，不扩大预算 |
| 旧首交接 Read Gate | REMOVE FROM DEFAULT（依 00/04） | 不用新相位/收尾政策恢复；保留独立结案 gate |
| 强制所有 H/Goal/Lead/Need 核销 | DO NOT INTRODUCE | 实质不确定性由 Agent 处理 |
| Judge、语义评分器、结案 Manager、第二状态机 | DO NOT INTRODUCE | 复用现有业务与运行时 |

以上仅为逻辑目标。真实源码中的每条生产/实验/恢复/展示/评测消费者必须按实际调用链审查，确认删除范围及替代对象后再制定计划。尤其当前 `CaseStatus.COMPLETED` 的含义、Case.advance 的生命周期约束、历史 SQLite schema、`DiagnosisResult` 序列化、评测及未来 Repair 入口，必须在变更前逐项核验。不得为兼容旧错误逻辑同时运行两套终态权威链，也不得为了删除旧代码破坏仍合法的业务能力。

---

## 14. Specification Handoff：六份规范的共同边界与后续工作

### 14.1 本文确定的目标合同

- 三种正式 GDA 响应与无响应停止分离；本次选择目标 Case 生命周期映射（正式 complete/partial 为 COMPLETED、正式 abstain 为 ABSTAINED、非异常无响应停止为 STOPPED、不可恢复异常为 FAILED），实际 DTO 迁移须审查。
- 保留每个所选 H 的独立完整 REPORT、反证、锚点、归因、症状覆盖与实际来源保护；主锚点基数暂保持现有每 H 一个；不把 Host 变成因果裁判。
- 合法部分诊断无需完整 RCA gate 或强制 H，停止快照不冒充正式认识；最终权威事务及恢复可追溯。
- NO_PROGRESS 只依据可观察调查结果，纯机械/执行失败冻结，真实进展重置；错误有独立有界机制，不建设语义进展评分器。
- 收尾机会服从 04 起始资源保护、角色轮数、期限、实际交付和能力；默认不从收尾重新启动普通调查；硬停止如实保留认识。
- 记录停止 trigger、实际 reason、次要约束及终态响应事实；旧历史结果不得自动重标。

### 14.2 与前五份规格的职责对齐

| 规格 | 其权威职责 | 05 如何使用 |
|---|---|---|
| 00 Architecture | 总纲、不变量、权力边界 | 保留 A10–A12、I09/I10/I12/I14 等；不改变研究目标 |
| 01 Workbench | 角色视图、连续性、动态 affordance、压缩 | 提供真实报告、状态、限制及必要收尾信息；不以切片决定 gate |
| 02 Knowledge Access | 直接引用、实际交付、适用性、历史闭包 | 最终响应所有引用/锚点/报告按其权威合同核定 |
| 03 Cognitive Primitives | `respond` 参数语义、批次、反馈、幂等 | 使用唯一响应出口及统一 outcome；细化终态业务约束 |
| 04 Collaboration | Goal/Assignment/REPORT、反证及资源 V/S | 逐条复用报告资格与真实交付、复核政策；细化停止、S 消费及释放 |
| 05 Response | 本文：认识产物、完整准入、进展、终止 | 不建立第二个报告、权限、知识或资源权威体系 |

若详细规格之间存在实际冲突，应在统一审阅中明确修改所属规范，不能由 Coding Agent 自由选择其中一条。尤其需要联合核查：03/04 的 report/response 字段表达、02 的直接/间接引用与 05 的配置锚点来源要求、01 的终态 readiness 和 04 反证可见性、04/05 预算保护与角色上限的一致性。

### 14.3 尚需后续确认的细节（不重新开放架构方向）

| 事项 | 当前边界 |
|---|---|
| 物理 CaseStatus / DTO / SQLite 迁移 | 采用 §2.4 逻辑语义；需要完整消费者、序列化及历史恢复审查 |
| SDK 最终响应 Schema | 保持 03 的 `respond` 三分支；锚点 evidence/contribution 的省略及单/多症状绑定需联合核查具体形状 |
| 配置型共同机制需要多个主锚点 | 本文保留现有单主锚点默认；若证实该约束妨碍真实完整机制，单独审阅输出模型，不虚假拆 H |
| 终态事务与资源恢复 | 按现有 SQLite/trace/预算实现验证可恢复性及外部副作用边界 |
| NO_PROGRESS 阈值、同类错误重试及角色轮数 | 保留有界原则；现行 3/6 等数值仅基线，任何生产改变必须授权与测试 |
| V/S 数值、局部 HVA 结束机会、最终工作台大小 | 依 04 资源守恒及真实工作负载测量，不在此固化 |
| 终态 reason 精确物理编码及事件映射 | 按 §9 明确区分事实；保留历史原始 stop code，不强制全仓重命名 |
| 现有输出格式与故障原因标签映射 | 审查业务消费者，禁止机械映射产生新的语义结论 |

### 14.4 六份规范已形成初稿，尚未进入实施

六份目标 Specification（00–05）现已完成撰写。本轮不是更新 AGENTS.md 的授权。统一审阅应先检查规范是否一致、是否有遗漏/矛盾、是否保留必要现行保护及实际研究目标，并由用户确认。然后更新已过时的目标条款、进行只读源码差距分析（RETAIN / REPLACE / DELETE）、确定实际消费者与迁移范围、审阅分阶段计划，最后才获授权实施和免费验收。真实 Agent 实验必须另行授权。

不以本文件的生成证明目标已实现，不以本轮确定的设计参数擅自更改生产行为。现行 AGENTS.md 的工程纪律、当前生产约束及未迁移规则继续有效；新目标与当前代码差异先报告、再经明确授权迁移。

### 14.5 文档依据与本次局限

本次直接对照实际 00–04 号规格的相关契约、现行 `AGENTS.md`、C6-A 审计报告，并局部核查历史源码包中 `contracts/diagnosis.py`、`contracts/enums.py`、`contracts/case.py`、`contracts/commands.py`、`case/orchestration/decision_admission.py`、`report_admission.py`、`turn_admission.py`、`finalizer.py`、`progress.py`、`diagnosis/general_diagnosis/supervisor.py` 及 `case/presentation.py`。真实实验事件及计量来源为 C6-A 报告，没有在本次重新完整回放 SQLite 或逐条核验全部实际 SDK 消息；真实消息正文不全的限制仍在。

本次进一步选择了目标生命周期映射、每 H 单主锚点默认、混合进展分类、收尾边界及停止原因优先级，均为待用户审阅的目标契约，并非历史源码已实现。未完成所有下游消费者、Provider/外部操作恢复与 SQLite 迁移能力的全面审计。54 项验收要求未执行；没有修改生产代码、Prompt、AGENTS.md、预算及阈值，没有运行付费实验。

---

**最终原则：让 Agent 给出它实际知道的最细粒度解释，让 Host 保证它的响应具有真实身份、合法依据和正确的执行边界；当不能继续时，诚实地保留认识和限制，而不是制造一个看起来成功的结案。**
