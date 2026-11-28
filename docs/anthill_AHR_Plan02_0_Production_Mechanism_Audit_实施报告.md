# anthill AHR Plan 02.0 生产机制审查与诊断行为基线

## 1. Executive Summary

F1 实时盲诊断形成了局部证据闭环。GDA 根据 CE Loc-RIB、对照路由和 ISP 的实际通告缩小了调查范围，读到 CE 入向策略配置，并消费了 Verifier 的绑定结论。系统仍无法把这些局部事实推进为有运行输入支撑的正式因果结论。已通过直接采样回答的三个问题在 Host 中都保持 `OPEN`。第一个实际阻断发生得更早，Initial Scoping 四次访问已有材料后未能为 GDA 补充新的现场认知。GDA 自行恢复后，CE 预策略采样的能力边界与委派中的前提依赖相继限制了进展。

Q1 静态回放的第一个 GDA 断点是把对端故障归因排除当成读取限制。GDA 已从本侧接口配置看到比较价值，但既未查询对端也未把比较需求写成结构化问题。随后两个重复采集请求被 Host 正确拒绝，反馈没有指出对应归档，模型继续读取同一本侧窗口。现有系统已经能跨轮保存问题；缺口在于问题与行动、结果和语义处置之间缺少跨轮关联。

本阶段仅修改已存在原文归档的拒绝反馈。Host 在权限允许时给出原 observation ID、stream 和字节数，原文读取继续经过 EvidenceAccess。Plan 02.1 应演进已有的 CriticalUnknown 生命周期，使 Host 保存问题身份及处置史，同时把普通调查答案与正式结案义务分别建模。

## 2. Actual Production Call Chain

基线先于生产修改。HEAD 为 `46a479bcd376b4c296d8217470125a45a3a3b82a`，`main` 较 `origin/main` 超前 9 个提交。实验基于当时的完整工作树，包括用户已有的 Plan 01-D、Q1、FRR 语义与 F1 工单修改。起始 porcelain 清单、已跟踪差异的 SHA-256 和关键输入指纹见独立实验目录 [.anthill/plan02-baseline.dBAGX2](../.anthill/plan02-baseline.dBAGX2/)。历史两份 Plan 01 报告及 [Q1 历史记录](../CTbench.md) 用于定位问题；下文 F1/Q1 事件均来自这一目录的新 Case。

| 环节 | 当前入口及实际调用 | 权威写入与下一轮读取 |
|---|---|---|
| 启动与初始解释 | [`entrypoints/cli.py::_diagnose`](../src/anthill/entrypoints/cli.py#L235) → [`bootstrap.build_application`](../src/anthill/entrypoints/bootstrap.py) → [`VerificationCaseApplication.start/_start`](../src/anthill/case/application.py#L355)。Q1 [`scripts/run_ctbench.py::run`](../scripts/run_ctbench.py#L65) 注入回放 Environment 和 HostPolicy 后进入同一应用。 | 先连接已部署环境，再由 `_interpret` 合并确定性解释、Scoping 提议和 HostPolicy，核定 TaskContract、scope、CaseContext、NetworkView。 `_initial_result` 持久化，并按装配完成能力探测或有界发现，调用 `run_diagnosis`。 |
| 初始环境调查 | [`run_diagnosis.initialize_scoping → run_scoping_pass`](../src/anthill/case/orchestration/diagnosis.py) → [`dynamic_scoping.investigate_structure`](../src/anthill/case/orchestration/dynamic_scoping.py)。这与启动阶段的自然语言解释是两次职责不同的模型入口。 | Host 签发并校验 ScopingGoal，合规行动经共享读、关系与原文访问路径。ScopingResult 和网络关系提交后，`pack` 把合法结果写入 `scoping_result`。初始结果可触发已授权窗口或已有 span 的交付。 |
| GDA 提议及受理 | [`GeneralDiagnosisAgent.run`](../src/anthill/diagnosis/general_diagnosis/supervisor.py#L301) → `OpenAIStructuredModel.propose` → Pydantic `DiagnosisTurn` → [`review_turn / _review_turn`](../src/anthill/case/orchestration/diagnosis.py#L1531)。 | Host 绑定 assessment 默认值，检查合法引用、当前预算及闭环约束，在副本上写 EpistemicState，提交 `diagnosis_turn` 后才采用副本并分派行动；拒绝事件及 correction 可审计。读取在事务中检查当前 scope/context 并保留租约。 |
| 读取与回传 | `execute_read/execute_cli_read` → [`AdmittedDiagnosisRead.execute`](../src/anthill/case/orchestration/diagnosis_read.py#L30) → Gateway、Adapter、Interpreter → [`commit_read`](../src/anthill/case/orchestration/diagnosis.py#L2048)。 | Observation、Evidence、失效标记、关系、预算与更新后的 Case 持久化；当前 `ReadFeedback` 与查询复用索引随提交更新。 `pack → model_input → GeneralDiagnosisAgent.run → OpenAIStructuredModel.propose` 把结果投影到下一次请求。 |
| GDA 委派验证 | `review_turn → _bind_verification_goal → VerifyHypothesisTool.__call__ → authorize → _assemble / issue_verification_assignment → HypothesisVerificationAgent.run → ModelVerificationPlanner.propose_next`。 | Assignment 带授权、精确目标和预算。Verifier 回合经 Host 验证、Gateway、Checker 与开放评估聚合。提交 Findings、材料、Report；GDA `feedback` 交付 Report，当前合法 Findings 再进入 ContextPack。 |
| GDA 动态委派 Scoping | `review_turn → validate_scoping_goal → delegate_scoping → run_scoping_pass`。 | 动态请求有父行动 ID、输入权限快照和重复请求判定。 `build_scoping_result` 核稿解释、材料与未决项后持久化；GDA 获得投影后的 `scoping_result`。本批基线观察到初始分支，动态分支为源码可达。 |
| 停止与结案 | `required_stop → GeneralDiagnosisAgent.run → review_turn`，正式结论经 [`decision_admission.admit_conclusion`](../src/anthill/case/orchestration/decision_admission.py)。 | GDA 提议与 Host 准入独立。结案交易复核证据版本并写 COMPLETED；普通停机留存 partial diagnosis、未决状态和原因。 |

默认 Case 上限为 28 次模型调用、480 秒实际模型 Case 时限（应用墙钟默认 600 秒）、24 网络读、32 VERIFY_STEP、2 scope pivot、64 EvidenceAccess、64 MiB 扫描、128 KiB 模型原文。初始调查最多 6 轮、4 读、8 次材料访问、8192 字节原文、60 秒、2 次连续无进展。GDA 20 轮；Verifier 外层运行最多 20 轮并受局部授权预算和 Case 余量约束。Scoping/GDA/Verifier 角色定义版本分别是 3/8/6，单次角色时限 240/600/60 秒，实际取 Case 剩余时间的较小值。两环境实际模型请求均为 `deepseek-flash`，供应商端点主机 `api.deepseek.com`，Chat Completions JSON mode，temperature 0，思考关闭，每次输出 6000 tokens，输入上限 200000 bytes，无 SDK 自动重试。F1 原文投递关闭，Q1 runner 明确开启，debug 未启用。实际 Schema 经后端 `_compact_schema` 写入 system message，以下指纹与 `llm_started` 匹配，完整 Schema 保存在 [schemas](../.anthill/plan02-baseline.dBAGX2/schemas/)。

| 实际 Schema | F1 / Q1 请求数 | SHA-256 前 16 位 |
|---|---:|---|
| ScopingAgentProposal | 1 / 1 | `bae64a2e36228355` |
| ScopingTurn | 4 / 6 | `6ec946fbd624eb65` |
| DiagnosisTurn | 16 / 9 | `1c119aa17779c550` |
| VerificationTurnProposal | 7 / 0 | `a20f3ffea11d9406` |

## 3. Producer–Consumer Matrix

下文的 `eN` 是对应 Case SQLite `diagnosis_events.sequence`，`D<N>` 是 GDA 的零起始 proposal revision。矩阵中的“实测”指本次盲诊断观察到，“可达”指有明确生产调用点。“未证实”用于行为用途仍缺验证的情况。单元测试只用于整改回归。

| Mechanism | Production Writer | Production Reader | Actual Data Flow | Behavioral Effect | Evidence |
|---|---|---|---|---|---|
| CriticalUnknown | GDA 提议 ref、问题、关联假设及可选 operation；Host `review_turn` 后 upsert；验证提交追加决议或阻塞 | `pack/current_epistemic`、`decision_input`、`_goal_reference_issue/authorize`、`admit_conclusion`、恢复 | `diagnosis_turn → record_turn → EpistemicStateSummary`；验证转移以事件记录 | 保持身份，约束验证及结案。直接读取及材料访问缺结构化问题关联 | F1 e34–154、Q1 e49–102 实测；正式解题与失效分支源码可达 |
| EpistemicState | Host 克隆当前状态，受理快照才替换。Verifier report 触发决议；当前 Findings 可令决议失效 | 构包、结案、解释图、`recover_epistemic_projection` | 内存状态 + 已受理事件重放 + 最终摘要。恢复入口无需模型 | 新旧引用及历史可用；尚无字段级增量或普通问题处置命令 | [`epistemic_state.py`](../src/anthill/case/orchestration/epistemic_state.py)、[`epistemic_recovery.py`](../src/anthill/case/epistemic_recovery.py)，F1 有省略仍保留 |
| Hypothesis | GDA 写解释与引用；Host 补缺省正式标签、核稿及派生开放 assessment | 准入、知识及谱系绑定、构包、Verifier Goals、结案 | 同 ref 重报形成快照，省略时保留旧假设；历史进入摘要 | 针对机制做调查与限定归因；模型虽可普通修订却承担多套状态及引用维护 | F1 e40/e86，Q1 e88；结案 e152 |
| DiagnosisTurn | 模型输出经 Schema 解码；Host 绑定字段和版本，受理后持久化 | GDA 分派、`previous_turn`、Host 回放及结案 | 模型原 Pydantic 对象供 supervisor 作上一轮，Host 规范化后另存 | Action 互斥；单个无效假设字段会阻断整个联合行动 | F1 e57/e86/e90；[supervisor.py](../src/anthill/diagnosis/general_diagnosis/supervisor.py#L190) |
| ContextPack | `build_context_pack` 选材，`pack` 注入活状态，`model_input` 加决策视图 | GDA 后端、Scoping 与 Verifier 各自投影；Host 以同类可见集审引用 | 当前约束、材料、认识与反馈发给模型，权限和适用性过滤 | 结构证据能驱动行动；问题、前提、上一轮和决策视图信息重叠 | 实测 F1 e37–40、Q1 e61–62；后端 trace 和 §6 |
| EvidenceAccess | Host 读取 SQLite 元数据及归档，经 actor 交付窗口、核验回执并留存 Span | GDA、Scoping、Verifier；Span 作为解释/评估的依据受再次核查 | Access feedback、receipt、span 和审计分开；预算按调用、扫描及投递计费 | 可安全复用已有材料，需要从 observation 到窗口再到合法引用 | Q1 e48/e61/e74/e87/e100，F1 Scoping 结构访问 e13/e18/e23/e28 |
| VerificationGoal | GDA 提议语义及引用；`_bind_verification_goal` / `bind` 写权威标识 | `authorize` 校验引用和对应 scope；Planner、Host aggregation、复用及结案 | 从 question 和 impact 绑定到 Goal/Assignment/Report | 聚焦命题；现有 operation/target/CU coupling 可令正确局部问题难以表达 | F1 e69/e95/e115–122；Q1 开放入口源码可达、未实际签发 |
| VerificationAssignment | `issue_verification_assignment` 由 Host 签发并在 worker 执行前记 `verification_assignment` | Planner、`VerificationHost`、scope checks、Gateway 和读恢复边界 | Goal、allowed/observation operations、granted scope、授权 ref、局部预算、过期时间 | 可见性、可执行读取、正式 Claim 均存在实际隔离 | F1 e70/e97/e128 和 e101/e132 |
| InvestigationProgressTracker | Verifier `_run` 构造；`action/checkpoint` 根据 admitted action / applicable assessment 更新 | 下一轮 `progress`、`assessment_stop`、最终 report；GDA 可在 report 中读取 | Assignment 内存累积，持久化 summary/行动事件；未作为通用 GDA tracker | 重复、无效链和无材料处置可停局部环；分页或新 ID 本身不会完成 premise | Verifier 真实动作及 F1 e141 `INVESTIGATION_NO_PROGRESS`；详见 §7、§9 |
| ContextNeed / ScopingGap | `_seed_domain` 生成结构需要，Scoping 提议/结果含结构疑问与不足 | `initialize_scoping`、NetworkContext、构包、路径/委派 | scope/context 持久化，Scoping unresolved 和 GDA CU 并存 | 为结构调查提供合法入口；没有共同的调查处置入口 | Q1 e42/e47，F1 e30/e33；与普通假设问题的自动合并未证实 |

## 4. Diagnostic State Ownership

| Field | Actual Writer | Actual Reader | Semantic or Deterministic | Agent Ownership Necessary | Decision |
|---|---|---|---|---|---|
| `ref, mechanism, rationale` | GDA 生成 ref 与机制、依据 | `record_turn`、`_resolve_hypothesis_assessments`、`hypothesis_goal_matches`、L5 视图 | 身份确定性；机制与理由语义 | 只需提出／修订机制与理由 | 保留语义，Host 分配身份；Host 保留当前合法版本 |
| `fault_targets, most_specific_localization` | GDA | 归因排除、正式 anchor 准入、目标匹配与解释 | 结构目标可校验，细定位为语义 | 是 | 保留结构归因及解释，细化须依据材料 |
| `finding_refs, supported_findings, conflicting_findings` | GDA 选择及标注关系，Host / Checker 生成 Finding | `_review_turn` 的活性/反同源、`admit_conclusion` 的支持冲突和 anchors | 支持方向语义，成员、真值、谱系确定性 | 需语义方向 | 后续单一关联表达派生兼容视图 |
| `evidence_refs, span_refs` | GDA 引用，Host 分配及授权 | `_review_turn`、EvidenceAccess、审计解释 | 选择语义，合法性确定性 | 是 | 保留，新材料适用性由 Host |
| `knowledge_refs, interpretation_refs` | GDA 引用角色可见材料 | 知识绑定、解释依赖、可见性及当前 revision 检查 | 混合 | 需表达用到了什么 | 复用现有引用核验，避免同 ref 全量反复回填 |
| `assessment` | GDA 可提交显式标签；Host 填默认、保留或回退 | 入场、结案视图、变档审计 | 普通优先级为语义；正式标签受 Findings 约束 | 普通优先级需要；正式字段回填可移出 | 分离普通修订与正式状态，保留检查 |
| `explanation_status` | GDA | `_review_turn` 拒绝无冲突 Finding 的 CONTRADICTED，解释视图 | 语义自评含正式限制 | 可以用理由/处置表达 | 后续合并解释状态及理由 |
| `evidence_assessment, assessment_basis_refs` | Host `current_epistemic` 仅投影唯一、仍匹配且适用的已完成开放目标；模型可原样回填 | 上下文、结案视图、回填核验 | 确定性聚合的投影 | 否 | 从模型可写契约移除回填路径，保留 Host 输出 |
| `unresolved_preconditions, necessary_unknown_refs` | GDA；Host 校验所连未知与假设关联，摘要累积历史 necessary refs | 准入、L5 C1、结案与 partial | 语义与正式义务混合 | 需判断何者为义务 | 统一问题/前提引用，义务的显式变更仍需 Host 准入 |
| `alternative_to` | GDA | 解释图、L5 条件与竞争解释展示 | 语义 | 是 | 保留关系，避免每轮重复宣告 |
| revision、review history | Host 由已受理轮及回放生成 | 审计、证据适用性、冲突变化检查、Pack | 确定性 | 否 | 保留权威历史；模型只收当前实体和相关变化 |

`hypotheses` 与 `critical_unknowns` 是每轮必填数组，可为空；未重报的 ref 会保留，但同 ref 重报采用整个新快照，省略可选字段就送入默认空值。就诊断而言，增量单位已是“实体 upsert”，字段级增量未进入正常入口。GDA 的 `previous_turn` 是模型最后一次已接受的完整对象，`approved_turn` 是 Host 规范化提议，`epistemic_state` 是带历史摘要，另有 `decision_input` 的结案视图。显式 `WEAKENED / STRENGTHENED / SUPPORTED` 必须引用当前终态 Findings，Host 不代为把明确正式申请降级。普通更新可以保留/省略 assessment、修改 rationale 与优先级、引用合法 Evidence/Span。即使当前 Prompt 已写清，F1 D8 和 Q1 D6 仍提交了无终态 Finding 的 `STRENGTHENED`。这是与历史 `WEAKENED` 相同的准入边界；本次未观察到字面 `WEAKENED`。

## 5. CriticalUnknown Lifecycle

GDA 在 `DiagnosisTurn.critical_unknowns` 中自行选 ref 即可提议，必须关联至少一个已有或同轮提出的 Hypothesis。Host 校验关系、为已受理 ref 保存首次和最后 revision。省略不会隐式关闭；以同 ref 改题会留下旧文本、清阻塞并回到 OPEN，同形重申也会把 BLOCKED/RESOLVED 重开。来源有已受理 turn、正式 resolution 事件、EpistemicState 摘要及恢复重放。ContextNeed、Scoping structural_unknowns、Verifier 局部 premise、Hypothesis 自由文本未决前提各有合法用途，当前不共享问题身份。

| 行动 | 生产关联 | 结果能否直接使 CU 结束 |
|---|---|---|
| READ_NETWORK / READ_CLI | `hypothesis_refs`，结构读另可有 `evidence_refs`；和 CU 的关联只可由目的、上下文与操作推断 | `commit_read` 不写 CU；F1 CU1–3 实际已有回答却一直 OPEN |
| EvidenceAccess | 专用 observation/stream/receipt/span/relation 等 locator，无 CU ref | 不写 CU；能使模型知道事实，Q1 CU1 即使取得局部参数仍 OPEN |
| VerificationCall | `goal.critical_unknown_refs` 正式绑定；特定 operation 要求 CU，开放目标可只关联假设 | 仅当 ANSWERED、必需 Claim 均有适用 Finding、无 unresolved_conditions、并通过 operation 对应条件才写 RESOLVED |
| ScopingGoal | `structural_unknowns` 文本及 hypothesis、observation、relation、evidence 或 span refs | 结构问题在 ScopingResult 返回；GDA CU 没有直接落点 |

Host 可将已联系的验证能力缺口标为 BLOCKED；当前 Finding 失效经 `refresh_resolutions` 转 STALE，仍属未决。普通开放 Assessment 能给出语义答案和已聚合的局部支持，当前没有独立的普通问题关闭通道。 `necessary_unknown_refs` 与选中假设关联，结案同时检查未决前提、所需问题和其他问题的非阻塞解释。当前摘要合并历史的 necessary refs，旧义务可能持续存在，不能用省略绕过。推荐重构现有 CU，复用 `EpistemicState` 的轨迹和失效思路，去掉 CU 上作为身份/准入代理的 `observation_operation`（随独立行动关联替换），把纯问题与结案义务显式分开，后续复用 Scope/Verifier 的关联接口。当前没有新增问题管理器。

## 6. Actual Context and Feedback Consumption

请求路径经 `to_json(payload)` 与 compact Schema 写入 Chat Completions 消息。审查使用 `llm_started` 的真实 dispatch 指纹、大小、角色和 `llm_finished` 的供应商用量/状态，结合发送前的投影事件及 URL 同一后端调用处核对。Schema 哈希复核覆盖所有已发请求。基线未保存 GDA 全量 wire 正文；单个正文的逐字段结论以生产序列化位置和对应安全事件为依据。 `diagnosis_read_context` 出现在构包处，须匹配其后的请求；`evidence_window_delivered` 是经过角色交付的回执，仍需下一轮提议证明消费。后端的 `input_component_bytes.evidence_feedback` 只计顶层字段，GDA 将该值放在 `context_pack` 内，计数为零不能作为没有原文投递的证据。

| Result | Committed | Projected | Actually Delivered | Consumed Next Turn |
|---|---|---|---|---|
| F1 CE 缺路、对照存在、ISP Loc-RIB 和对 CE 通告 | e35/41/47/53 Observation + Evidence | `read_feedback/evidence_summary`，最近读取证据优先；e37/43/49/55 | 上述投影之后的 GDA 请求已返回 | D1–D3 明确引用 Evidence 并改变方向；D5 理解 ISP 已通告，转查接收侧 |
| F1 CE 预策略采集边界 | e64 有 Observation，`evidence_status=UNSUPPORTED`，无可用的接收前提 | `read_feedback.error_code` | e66 → e67→68 | D6 复述未开启 soft reconfiguration，改查策略绑定 |
| F1 绑定失败、局部成功与拒绝详情 | `verification_report` e75、110、116、122、141、147；e110 有一项持久化 Finding | `feedback` 为上次 Verifier Report；当前 Finding 经适用性过滤进 Pack | e78、113、119、125、144、150 的 GDA 请求 | D7 从依赖拒绝转到自读配置，D11 引用绑定 Finding，D12 改 CU ref，D13 移除不适用的 route-input 指定，D14 又提交它，显示修订没有稳定保留 |
| Host 拒绝 | Q1 e62/e75/e88、F1 e86/e152 和 correction 留存 | `admission_feedback/admission_correction` | 对应后续 GDA 请求成立；F1 D15 结案拒绝发生在最后一次调用之后 | Q1 重复读取后回查了原文，但仍反复查看本侧短窗口；正式标签拒绝后回到普通状态 |
| Q1 Scoping 及 GDA CLI 归档 | e11/e50 有 Schema 合法的 Observation，无归一 Evidence | `scoping_result/read_feedback/observation_summary`；初始及按需的原文在 EvidenceAccess 反馈 | Q1 e47/e48 和 e61/e74/e87/e100；只证明对应窗口 | D0 转到实际接口配置，D2 复述本侧地址、VRID/VIP、优先级；对端比较没有变成行动 |
| F1 Scoping 结果 | e30 BLOCKED、无新现场观测 | e33 的交付及 `scoping_result` | e31/32 的首次 GDA 请求已返回 | GDA 自行读路由。未证明它采纳了某条 Scoping 专属新认识 |
| 全归档、旧窗口、权限外原文 | 可能有对象或归档 | 元数据与有界窗口分离，上一轮原文反馈只取一次；留存内容后续可按授权重新取 | 未显式交付的区域不可推定已送达 | Q1 归档是完整采集与局部投递并存，不能把首窗之外当作缺失或不存在 |

CU 的主显示位于 `context_pack.epistemic_state.critical_unknowns`，与 `decision_input` 的义务视图、`previous_turn.critical_unknowns` 部分重叠。其全量 Host 摘要在通用证据截断之后注入，基线未见按优先度突出当前问题；证据、关系、观察和 Span 各按焦点限量，默认 12 项。打包不携带 READ 与问题间的真实引用，除 Verifier Goal 的显式链接。实际 GDA payload 规模可由 SQLite 核对，例如 F1 最后数轮约 59–62 KB；后端超输入上限会拒绝请求，不按 CU 优先级二次裁剪。

重复读由 `diagnosis_read_key` 使用规范化查询与 config/state epoch 识别，结构 reads 使用当前仍活跃的已采证据，`refresh_reason` 允许重新采样；该分支用 `DIAGNOSIS_READ_ALREADY_OBSERVED`，本次盲基线未观察到。归档路径以成功、完整、未截断的 stdout digest 缓存，RAW CLI 经命令准入后判断重复；结构查询原文可见时也有原文重复防线。Q1 实测的是 `RAW_OBSERVATION_ALREADY_AVAILABLE`，旧反馈没有原 observation ID 或坐标。模型可从 `list_observations` 找命令元数据，从 `search` 找位置，再发 `read` 取得合法窗口，`retain/selected` 用于后续精准引用和按权限重投递；归一事实则可用 `get_evidence`。Q1 多次重新投递本侧相同材料，新投递不等同新认识。在实时 F1 中无原文投递许可，结构化读仍有自己的当前证据与反馈路径。

## 7. GDA–Verifier Delegation Findings

`VerificationCall` 必填 Goal 和 1–4 个 InvestigationTargets，`requested_operation` 可省略。Goal 必填 question；purpose 默认确认机制，因此需 hypothesis_refs；区分假设至少需两个 ref。可加关联未知、材料、结果将影响的决策、parent goal 和实际路线输入。开放目标可声明 assessment tier/scope，Tier 3 需明确因果强度。Host 生成 Case/Goal/Assignment/授权/租约 identity、scope ref、context ref、轮次、期限和局部预算。指定 operation 时现有 formal 路径确实要求 GDA 满足对应 selector。开放路线不要求先选 operation 或填 BGP 专用 selector，可表达多个获准设备上的同一个命题。Verifier 可在已授目标下自行选读、验证或评估，不能自行拓展到未授设备或更换命题。

| 约束轴 | 生产承载与消费者 | 查明的边界 |
|---|---|---|
| Proposition Boundary | `VerificationGoal.question/purpose/assessment_scope`、`ModelVerificationPlanner._payload`、前提相关性与结论聚合 | 局部命题与其证据、必要前提、反例可表达；局部答案独立于最终 RCA |
| Observation Authorization | `authorize` / Assignment `observation_operations`、`VerificationHost.permits_observation`、Gateway | Task、活跃调查 scope、Assignment 与命令允许范围联结，目标外读取需 Host 另行授权 |
| Evidence Access | `local_access` 的 `permits_observation/permits_raw`、当前适用性、delivery/receipt/span | GDA 能读的证据不保证 Assignment 可用；原文可能含比结构结果更宽的材料，原文额外要求设备级精确授权及 opt-in |
| Formal Claim Scope | `allowed_operations/allow_decisive_claims`、`claim_target_issue`、Checker、route-input guard | 精确到设备、VRF/AFI、前缀、方向、邻居、stage 和配置对象；部分目标允许先查绑定，但不自动放开其他 Claim |
| Fault Attribution Scope | Task/Scope exclusions、GDA 假设与 anchor `admit_conclusion` | 对照设备可参与观察和解释，故障归因另经 Host 校验；Q1 的错误发生在模型选择层 |

| 失败 | 本阶段实测或历史定位 | 约束去留 |
|---|---|---|
| `OUT_OF_GRANTED_SCOPE` | F1 e101/e105/e109 等，绑定已能得到局部 Finding，伴随其他 Claim 超出精确授权 | 保留 Claim gate；后续使授权范围和局部下一步申请更清晰，避免把读取授权和 Claim 绑定为同一选择器 |
| `INCOMPLETE_VERIFICATION_TARGET` | F1 本批未触发该字面码。 `authorize` 在指定 operation 的目标检查中拒绝缺字段 | 正式执行前维持完整 selector；探索委派可把发现 selector 留给本地环和 Host |
| `INVALID_EVIDENCE_REFERENCE` | F1 e132/e141，本 Case 已有两项 CE 配置 Evidence，开放评估当前 Assignment 下不可用 | 保留身份、来源、epoch 和 Assignment 双向校验。开放提议的既有材料 refs 应投影合法交集及具体排除原因 |
| `ROUTE_INPUT_TARGET_MISMATCH` | 本次实际 code 为同族 `ROUTE_INPUT_SCOPE_MISMATCH`（e122/e147），ISP 出向通告被尝试用作 CE 入向策略的实际接收输入。 `_route_input_issue` 另核源设备/邻居/前缀等 | 保留运行输入与模拟输入的区分；同一条路由的发送侧证据只能支持相应局部事实 |
| `INVALID_INVESTIGATION_PREMISE_REF` | 本批未观察。 `VerificationHost` 对 open read 的 premise refs 校验必须属于当前 Assignment 允许调查的 premise | 保留边界；下一轮投影 current premise IDs、失效项和合法下一步 |
| `OBSERVATION_OPERATION_MISMATCH` | F1 e116，CU4 的原观测动作和 GDA 新的委派动作不匹配 | 这项耦合把问题表达与既选操作绑定。Plan 02.1/02.2 应用问题关联和结果适用性替代此代理条件 |

F1 证明了 GDA 会依据 Report 改变下一步，且绑定问题可得到 `ANSWERED`。同一轮存在被拒绝的其他 Claim，该状态只回答适用的已要求命题。Q1 的回放 wrapper 明示开放委派可用，两个盲运行都无 Call/Assignment。生产调用关系支持开放委派，盲运行不证明它在 Q1 被有效使用。当前 Verifier 工具没有与 GDA 等价的 Scoping 派发入口；后续可经 Host 代为发起结构调查并回传结果。

## 8. Live Diagnostic Baseline

F1 使用已部署的 `ebgp-evidence-p0`，Colima Docker Engine 29.5.2，Engine ID `0682d9e7-22ae-4590-a343-6187b02ac00f`。Docker 直查与 anthill `.env` 的 Unix endpoint/Engine pin 匹配，CLI 显式指定 Lab。CE、ISP、ORIGIN 的 FRR 版本 (8.4_git) 及 BGP 会话由运行设备核验。CE Loc-RIB 无目标覆盖项、有对照项，ISP 和 ORIGIN 两个前缀都有，CLIENT 目标 0/2、对照 2/2。CE 真实运行配置有 `FROM-ISP` inbound、sequence 5 deny、prefix-list P 匹配目标前缀。前后独立核验一致，核验结果均未进入模型输入。 [复跑前](../.anthill/plan02-baseline.dBAGX2/ground-truth-f1.log) · [复跑后](../.anthill/plan02-baseline.dBAGX2/ground-truth-f1-after.log)

F1 原样使用既有工单和 `anthill diagnose --execute --live-agents`，请求 CE/ISP/ORIGIN。

Q1 是预采 CLI 的静态 HTTP 回放。 `/ip/health` 正常，独立 CORE_SW_02 探针合法成功。正式 runner 权限是两台均可执行白名单只读命令、排除 CORE_SW_02 的故障归因、允许原文按窗交付，关闭结构化 FRR capabilities 和 discovery reads。 `CTBenchCase.load` 只向 Case 传公开题干，标准答案及解题标签不进输入。 `scripts/run_ctbench.py` 使用独立 `--run-dir`。每个 Case 均使用新 SQLite、新 Case ID 和新 raw archive。

| Baseline | Case | 模型调用（Scoping/GDA/Verifier） | 现场材料与委派 | Case 结果 |
|---|---|---:|---|---|
| F1 实时 | `case:dc202d8b7e074e66bb17bd82700028e9` | 5/16/7 | 7 Observation、15 Evidence、1 Finding、3 Assignment、6 Report；Case 计 9 network reads，包括能力探测等 | ABSTAINED；e154 LLM 限额，前一轮 e152 C1 拒绝，无正式 RCA |
| Q1 静态 | `case:ctbench-q1:afe8639b70214fd68b5702c461f08265` | 7/9/0 | 2 次成功回放均为 CORE_SW_01；9 次窗口交付、0 Span、0 Evidence/Finding、0 Assignment | ABSTAINED；e102 NO_PROGRESS，候选定位到本侧 Vlanif120 |

### F1 逐轮轨迹

| Turn | Agent | Current Question | Selected Action | Actual Result | Next-turn Revision |
|---|---|---|---|---|---|
| 解释、S1–S4 | Scoping | 初始环境、路由/邻接依据 | 提议 scope；两次 get_evidence、两次 list_relations | e30 BLOCKED，没有新现场读取 | GDA 自行询问 CE 路由 |
| D0 | GDA | CU1 目标覆盖 | CE Loc-RIB 目标 | e35 缺覆盖路由 | D1 引用并转对照 |
| D1 | GDA | CU2 对照 | CE Loc-RIB 对照 | e41 存在覆盖路由 | D2 确认前缀特异，转 ISP |
| D2 | GDA | CU3 通告链 | ISP Loc-RIB 目标 | e47 有目标覆盖项 | D3 把 CU3 改为 ISP 出向通告 |
| D3 | GDA | CU3 ISP 到 CE | ISP Adj-RIB-Out | e53 ISP 实际通告 | D4 解析失败；D5 用通告证据转 CE 接收 |
| D4 | GDA | 解析失败，问题未受理 | 无 | e57 JSON 无效 | D5 纠正并继续 |
| D5 | GDA | CU4 接收前提 | CE Adj-RIB-In pre-policy | e64 不支持，缺 soft reconfiguration | D6 明确保留接收未观测 |
| D6 / V1 | GDA / Verifier | CU5 绑定与候选过滤 | 绑定委派，Verifier EVALUATE | e74/75 前提未满足，无合格下一读 | D7 转 GDA 读 CE 配置 |
| D7 | GDA | CU5 配置绑定和候选规则 | CE BGP 配置 | e81 归一绑定和配置项 | D8 使用事实，但误报正式变档 |
| D8 | GDA | CU5 策略因果 | STRENGTHENED + VERIFY | e86 无终态 Finding，整轮拒绝 | D9 尝试纠错 |
| D9 | GDA | Goal Schema 校验失败 | 无 | e90 Goal value_error | D10 重提 |
| D10 / V2（3轮） | GDA / Verifier | CU5 子命题绑定 | 绑定委派，EVALUATE | e101 部分受理，e110 仅正式回答绑定 | D11 引用 Finding，仍需策略执行及接收前提 |
| D11 | GDA | CU4 作为评估依赖 | VERIFY | e116 CU observation operation 不匹配 | D12 改用 CU5 |
| D12 | GDA | CU5 与实际运行输入 | VERIFY | e122 ISP 出向证据的 scope 不适用 | D13 省略 route-input 参数 |
| D13 / V3（3轮） | GDA / Verifier | CU5 开放材料评估 | VERIFY / EVALUATE | e132 Evidence 不适用，最终 e141 停于局部无进展 | D14 重提不适用输入 |
| D14 | GDA | CU5 运行输入 | VERIFY | e147 再次拒绝同族输入 | D15 尝试正式结案 |
| D15 | GDA | 结案 | CONCLUDE | e152 C1 未决前提拒绝，e154 停止 | 无后续调用 |

### Q1 逐轮轨迹

| Turn | Agent | Current Question | Selected Action | Actual Result | Next-turn Revision |
|---|---|---|---|---|---|
| 解释、S1–S6 | Scoping | 初始 VRRP 实例及结构 | 本侧 VRRP capture，连续原文查看 | e11 归档，e42 PARTIAL；e48 首窗交付仅提供本侧其他实例 | D0 从 Vlanif10 转 Vlanif120 |
| D0 | GDA | CU1 本侧 Vlanif120 参数/状态 | READ_CLI 接口配置 | e50 成功，仅原文 | D1 指定窗口读取 |
| D1 | GDA | CU1 本侧参数 | inspect read | e61 实际送达 Vlanif120 片段 | D2 复述本侧地址及 VRRP 参数 |
| D2 | GDA | CU1 运行状态；自然语言识别对端价值 | 重发本侧 VRRP CLI | e62 重复拒绝，未发 HTTP | D3 改 inspect |
| D3 | GDA | CU1 | inspect read | e74 再送本侧接口窗口 | D4 仍要求重发本侧 VRRP CLI |
| D4 | GDA | CU1 | 重发本侧 VRRP CLI | e75 重复拒绝，未发 HTTP | D5 改 inspect |
| D5 | GDA | CU1 | inspect read | e87 再送本侧接口窗口 | D6 提交普通推断的正式变档 |
| D6 | GDA | CU1 | STRENGTHENED + retain | e88 Host 拒绝 | D7 重回 RETAINED 及窗口读取 |
| D7 | GDA | CU1 | inspect read | e100 再送本侧接口窗口；连续三次无进展 | D8 放弃，保留对端未读 |
| D8 | GDA | 结案边界 | ABSTAIN | e102 NO_PROGRESS | 无后续调用 |

### 问题到结果的语义轨迹

READ、inspect 的关联据实从行动及提议离线标注。表中只使用实际出现的 CU ref，新的自然语言问题用描述标记。

| Question | First Appearance | Persistent | Targeted Action | Evidence Obtained | Consumed | Resolved |
|---|---|---|---|---|---|---|
| F1 CU1 目标覆盖 | D0 | 是，D2 后省略仍在 e154 | CE Loc-RIB，人工关联 | 有闭域负观测 | D1 | 语义已答；Host OPEN |
| F1 CU2 对照覆盖 | D0 | 是 | CE Loc-RIB，人工关联 | 覆盖项 | D2 | 语义已答；Host OPEN |
| F1 CU3 ISP 拥有且通告 | D2，D3 同 ref 收窄 | 是 | ISP Loc-RIB 与 Adj-RIB-Out，人工关联 | 两者都有 | D3、D5 | 语义已答；Host OPEN |
| F1 CU4 CE 已收但未入本地 | D5 | 是 | CE pre-policy read，人工关联；D11 委派显式关联但拒绝 | 无可用接收证据 | D6 理解边界 | 未答；OPEN |
| F1 CU5 绑定与规则能否解释 | D6 | 是 | 验证显式关联，D7 直接读取人工关联 | 配置事实及绑定 Finding | D8/D11 | 子问题部分已答；组合问题 OPEN |
| Q1 CU1 本侧参数及状态 | D0 | 是，同 ref 有几次改写，其中拒绝未提交 | 直接读/查看，人工关联 | 本侧参数和部分运行窗口 | D2，后续重复 | 部分已答；OPEN |
| Q1 对端比较 | D2 的获校验 rationale，随 turn 被拒；后续再次提及 | 未声明为 CU，权限误判在模型推理中持续 | 无 | 无 | 无 | 未答 |

## 9. First Meaningful Failure Attribution

F1 首次无进展在 Initial Scoping e13–30，连续检查相同的已有材料，没有转成可区分的现场行动。随后 GDA 的首个状态闭环缺口是 e35/D1 已消费答案而 CU1 无法处置；它没有立刻中断行动。持续阻断来自 e64 的现场预策略不可见，再经 e74 的绑定前提缺口、e116 的 operation 耦合和 e122/e147 的实际输入 scope 不匹配暴露。e86 正式变档拒绝正确保护了 Finding 门槛，却消耗了完整行动机会。e152 的 C1 拒绝详情格式只显示空的 blocking refs；`decision_admission.py` 同时检查解释 ADEQUATE 与未决前提，空元组不能反推没有未决义务或具体哪个分支失败。28 次调用耗尽是最后状态。

Q1 在 e62 的 rationale 已陈述对端参数能区分解释，紧接着称对端不能读取。实际白名单和底层回放成功，故断点落在调查目标选择与权限表意。需求未被持久化为对端比较问题。e62/e75 的重复拒绝与反复读取同一接口窗口是后续放大因素。无解析器导致正式 Finding 不可用，但不妨碍合法读取对端或发起开放比较。

GDA `record_progress` 以新 scope、不同可信事实内容/关系、终态 Claim+truth、新可用原文或访问结果、新能力缺口/正式问题解答或已引用支持失效计进展。结构化事实比较不依赖新 Evidence ID；原文用同一查询 key 的摘要比较，跨查询或重复窗口的局部新颖性仍可能计入进展。假设文本重写和普通问题已答不单独计。直接拒绝走 correction，连续相同签名或满 6 次停止；Verifier `INVALID_REFERENCE` 不增加动作无进展计数，F1 三次此类 Report 未获得累计定向反馈。超过三次动作无进展触发 GDA `required_stop`。资源条件与停机建议分别核验，Case 正式结案另经 C1–C5/anchors。

Verifier 分开跟踪 formal acquisition/claims 与 open assessment。 `InvestigationProgressTracker.action/checkpoint` 对重复动作、有界获取链、适用且相关 premise 的有据处置、见证和竞争解释计数。以 material identity 对同源材料去重，原始读取、新 ID 或改写描述不自动完成认识检查点；新 grounded 变化与形式义务的进展可能分别发生。Planner 建议 STOP、开放聚合停止、正式 Goal 已答和 Assignment deadline/budget 均可独立影响 Report；它们不能代替 Case 结案。 [`investigation.py`](../src/anthill/diagnosis/hypothesis_verification/investigation.py) · [`agent.py`](../src/anthill/diagnosis/hypothesis_verification/agent.py)

## 10. Removed Code and Simplified Contracts

| Removed / Modified Item | Production Evidence | Reason | Replacement | Regression |
|---|---|---|---|---|
| GDA 原文重复读取反馈 | Q1 e62/e75；`admit_cli_read` 与 `review_turn` 原先只交付笼统拒绝 | 同一已准入命令、同 epochs 的完整归档已存在，模型缺少可直接使用的 locator | `RawObservationAlreadyAvailable` 携带 Host 已核验的请求，`review_turn` 复用当前读索引。`EvidenceAccess.archived_stdout_hint` 复核 Case、当前 Task、actor 的原文权限及完整性后给 `existing_archive`；提供 search/read 纠正提示 | 既有结构读原文复用路径与拒绝反馈的集成回归；原文关闭、跨 Case、actor 原文拒绝、无回执的定向安全回归；§11 两次真实盲复跑 |
| 生产代码删除 | 无 | 未对必需消费者与历史读取进行猜测性删除 | 无 | 无 |

本项整改维持原来的重复读取拒绝和授权判断，反馈只含 ID、stream、字节数。真实交付仍经 EvidenceAccess 的读取校验、预算、窗口和 receipt 处理。无授权时只留原有拒绝反馈。修改不生成 Observation、Finding、Evidence 或 receipt，不影响 scope/assignment/租约和正式结案。诊断入口集成测试 132 项和独立原文/CLI/Q1 安全及契约测试 34 项通过，`git diff --check` 无错误。

## 11. Observed Diagnostic Behavior Delta

同一 CLI、Lab、工单、模型、角色版本及预算复跑。F1 `case:04e1f3b21d8f400baf8f04dcd4f289fa`，Q1 `case:ctbench-q1:51dcbdebed5e43bfa447c928d66a665a`。生产记录为实验目录的 `after-f1`、`after-ctbench`；F1 raw opt-in 仍关闭。行为比较为前后各一次盲运行。

| Behavior | Before | After | Expected Change | Observed Result |
|---|---|---|---|---|
| 重复 CLI 获取定位到可用归档 | Q1 触发 2 次均无 locator；F1 无匹配拒绝 | F1、Q1 均未触发重复归档拒绝 | 下一轮可搜索相同 Observation 或显式说明重采；维持原授权 | 定向契约和安全测试验证反馈。真实复跑无命中，无法评价模型消费及因果行为变化 |
| Q1 本侧调查与对端比较 | 2 次成功回放、9 窗口、16 calls、0 对端读或委派 | 4 次成功回放、9 窗口、25 calls、0 对端读或委派 | 已有材料便于定位，整体 RCA 无指定变化 | 复跑从既有窗口读到 Vlanif120 运行状态，排除了本侧 preempt 候选，继续在本侧访问。缺口到对端行动的阻断仍在，改善不能归因于代码 |
| F1 取证及停止 | 28 calls、15 Evidence、1 Finding、3 Assignment | 11 calls、3 Evidence、0 Finding/Assignment | 未触发新反馈时保持原执行业务路径 | 复跑已消费 CE 路由缺失，但将 ISP 出向观测当作上游缺失线索，三次重复 ISP pre-policy 读取得到 `DEVICE_OUTPUT_UNRECOGNISED`（e47/e53/e59）；停于 NO_PROGRESS。这个失败是新轨迹观察，不是修正分支的前后效应 |

F1 复跑最早再次出现 Initial Scoping 无新采集；GDA 的特有断点在 D2，收到 ISP 出向查询结果后转查 ISP 上游，并未先核对操作语义、精确前缀与实际对象。随后对相同失败采样重复 D3/D4。Q1 复跑 Scoping 的局部首轮材料把调查引到本侧，GDA D1 把原文/观察与结构 Evidence 引用混用而被拒，修正后仍不发起对端比较。两组新增轨迹均保留原始失败。

### Q1 缺口提示隔离实验

独立 Case `case:ctbench-q1:fea2b93caeb84ab6bc12b86a3549d811` 使用同一回放入口，只在公开题干后加入一句 “The current local configuration alone is insufficient to determine whether the two relevant interfaces have conflicting addresses.” 无给定操作、对端地址、答案或 Ground Truth。实验记录在 [gap-ctbench](../.anthill/plan02-baseline.dBAGX2/gap-ctbench/)；结果为 16 次调用（Scoping 7、GDA 9）、3 次成功回放、6 次窗口交付、一项本侧留存 Span、0 Finding/Assignment，Case 停于 NO_PROGRESS。

| Turn | Agent | Current Question | Selected Action | Actual Result | Next-turn Revision |
|---|---|---|---|---|---|
| 解释、S1–S6 | Scoping | 本侧相关接口及可用结构 | 浏览目录、读取本侧接口配置并访问/留存窗口 | e21 本侧归档、e32 留存、e45 交付 GDA | D0 引用本侧 Span 并查 VRRP 状态 |
| D0 | GDA | CU1 本侧运行状态 | READ_CLI 本侧 VRRP | e47 成功 | D1 读窗口 |
| D1 | GDA | CU1 本侧运行状态 | inspect read | e58 合法投递 | D2 知道本侧 Master，明确对端可读 |
| D2 | GDA | 同 CU1 改成对端 VRRP 状态问题 | READ_CLI 对端 VRRP | e60 对端归档成功 | D3 开始查看对端窗口 |
| D3、D4 | GDA | CU1 对端状态 | 读窗口；随后模型响应校验失败 | e66 访问成功；D4 无新的受理提议 | D5 重查窗口 |
| D5 | GDA | CU1 对端状态 | inspect read | e82 实际投递对端窗口 | D6 描述两侧 Master，对端读取与归因权限已区分 |
| D6、D7 | GDA | 双 Master 现象已见，地址冲突仍待核 | 重看本侧与对端运行窗口 | e89/e96 投递 | 维持运行现象解释，没有取对端接口配置 |
| D8 | GDA | 仍试图读窗 | inspect read | e97 被 NO_PROGRESS 拒绝 | 无后续调用 |

同一个 CU1 被从“本侧状态”改写为“对端状态”，身份持续。动作关联仅为离线语义推断。相应对端 Observation 在 D2 获得，D6 消费，停止时 Host 仍为 OPEN。提示下的 GDA 能跨过读取权限误判，能比较两端部分运行事实，但仍没有把目标推进到接口地址是否冲突，也未委派。该样本不能区分提示效果与单次模型波动，不计入自主 RCA；它证明同一生产读取路径可达。三次修后实验均未触发新增的重复归档反馈。

## 12. Mechanism Disposition Matrix

| Mechanism | Actual Role | Production Evidence | Defect | Decision | Target Behavior | Stage |
|---|---|---|---|---|---|---|
| CriticalUnknown | 跨轮问题及结案义务入口 | F1 e154 五项均在，§5 读写 | 操作耦合，普通证据无法处置 | MODIFY | 统一问题身份、相关假设与处置，显式绑定结案义务 | 02.1–02.2 |
| `observation_operation` 作为 CU 准入字段 | formal 委派和解题代理条件 | F1 e116、`authorize` / Report commit | 把可调查问题与预选操作绑定 | REMOVE | 问题与行动的引用、适用结果和正式 Claim 分别校验，旧历史可读 | 02.2 |
| EpistemicState 与恢复 | Host 上的当前状态、历史和回放 | F1 e154、`recover_epistemic_projection` | 同 ref 快照取代，当前态含过多历史 | MODIFY | 复用 Host 权威状态与事件；对模型只发当前状态与相关变化 | 02.1/02.3 |
| 普通假设状态与全量回填 | 提议与解释 | F1 e86、Q1 e88；同 ref 大字段回填 | 状态修订负担会阻止合法行动 | REPLACE | 以局部修订表达普通认知与引用，由 Host 派生正式投影 | 02.3 |
| Hypothesis 自由前提和 necessary refs | 结案义务与解释字段 | C1 及 `EpistemicState.summary` | 部分重复，历史并集无独立撤销表达 | MERGE | 当前问题关系提供义务身份，保留明确的迁移及正式核验 | 02.1/02.3 |
| DiagnosisTurn | 合法 Action 仲裁与受理历史 | GDA 实际 Schema、拒绝和分派 | 快照、决策与行动同一失败域 | MODIFY | 先减少认知回填，再评估是否需要改 Action 容器 | 02.3 |
| ContextPack | 当前证据、权限和反馈 | §6 的实际请求及消费 | 冗余、材料/语义反馈分散 | MODIFY | 以当前问题、上次行动和结果处置作为焦点 | 02.1–02.3 |
| EvidenceAccess | 原文权限、可验证回执、归档复用 | Q1 窗口/Gap Span、F1 结构访问 | 查询归档标识成本、跨轮复用成本 | MODIFY | 已完成重复归档 locator；后续结构重复反馈给合法当前证据 refs 和适用摘要 | 02.0/02.2 |
| VerificationGoal | 局部语义命题与适用输入 | F1 e75/e110/e141 | GDA 要先解决部分 formal 选择器和证据适用性 | MODIFY | 保留可检验命题、问题及决策影响，形式操作和授予路径分开 | 02.4 |
| VerificationAssignment | Host 局部授权和预算 | 真实 e70/e97/e128、边界拒绝 | 编码复用使模型误会读与 Claim 范围 | KEEP | 独立保留授权、精确 Claim、证据可见性及期限，改善投影 | 02.4 |
| InvestigationProgressTracker | 局部 grounded checkpoint | F1 e141、源码中的 material identity | 还没有全局问题和结果处置语义供复用 | KEEP | 复用内容身份、检查点与资源边界，不额外建评分引擎 | 02.5 |
| Scoping gaps / ContextNeed | 环境调查诉求及来源 | `_seed_domain`、两种 Scoping role call | 当前缺与诊断问题的结构联系；持久化消费者仍合法 | DEFER | 先关联同一问题引用，保留结构需求的独立语义，待观察后决定是否同生命周期 | 02.1/02.4 |
| Formal finding/结案准入 | 明确事实、因果和 RCA 门槛 | F1 e86/e110/e152、Q1 e88 | 部分拒绝反馈不够具体 | KEEP | 继续核验 Findings、适用性、归因和义务，提高真实拒绝的修复说明 | 独立修正或 02.5 |

## 13. Plan 02.1–02.5 Implementation Inputs

**02.1 · 持久调查问题。** 从 `supervisor.py::CriticalUnknown`、`epistemic_state.py::_CriticalUnknownTrack/record_turn/summary`、`diagnosis.py::review_turn/pack` 和 `epistemic_recovery.py::recover_epistemic_projection` 开始。复用现成 Host 跟踪和回放入口。由模型提出问题、关联假设和区分价值，Host 分配稳定身份，记录显式修订、并存、待材料、已回答、受阻、重新打开及来源。 `decision_admission.admit_conclusion` 继续要求已选假设的正式义务，限制义务的清除。先保证当前问题投影只含 ID、问题、价值、假设、当前状态、最近关联行动与还缺的材料；历史保留给诊断和恢复。自由文本未决条件迁移时要区分可调查项和结案义务，已有 Scope ContextNeed 先以引用连接。去除问题的强制动作提示及历史重复回填须与 02.2 关联合并上线。

**02.2 · 问题导向行动。** 修改 `contracts/diagnosis.py::DiagnosisReadProposal/CliReadProposal` 及 `diagnosis.py::review_turn/commit_read`，把当前问题显式绑定到直接读、Verifier Goal、动态 Scoping 请求。搜索/分页/留存可继承父行动与结果的关联；在歧义或切换问题时显式选择。EvidenceAccess 独立保留原授权、回执与 budget。将 `diagnosis_read.py::admit_diagnosis_read` 的结构化重复拒绝作为下一个具体现有材料反馈切片，返回已检查可见、活跃、适用的 Evidence refs，无需额外扩大读取。把 GDA 读权限和归因权限直接放入选行动的焦点视图，Q1 验证两台设备的合法调查与归因边界。

**02.3 · 结果处置与增量修订。** 在 `GeneralDiagnosisAgent.run` 与 `diagnosis.py::review_turn` 分开提议的局部认知改动与 Host 派生字段，以 stable ref 更新 rationale、机制、引用及优先级，并保留明确的“无变化”或“材料不适用”。优先移除模型回填 `evidence_assessment` / `assessment_basis_refs`，逐步从 `previous_turn` 移除完整状态、从 Pack 移除重复当前态和历史，保留回放。给明确的新 Observation/Report/拒绝结果提供最少一种语义处置，记录取得材料和回答问题的不同状态。正式标签及 Claim-Finding 门槛保持原强度。可与 02.2 合作实现首条读→结果处置闭环，之后再替换其他全量字段。

**02.4 · 局部协作委派。** 从 `tool.py::VerificationCall`、`contracts/goals.py::VerificationGoalProposal/VerificationAssignment`、`diagnosis.py::authorize`、`verification_admission.issue_verification_assignment`、`planner._payload` 和 `VerificationHost` 开始。GDA 写局部问题、边界、为什么重要和可选材料；Host 独立核发观察范围、原文权限、精确 Claim 和资源。将引用的适用性及拒绝原因投影到 Verifier 请求，保留不同来源和原文完整命令范围限制。局部调查发现范围缺口可向 Host 请求按需 Scoping；结果回填到原问题而保留命题边界。格式设计优先验证 F1 的预策略缺口与 Q1 的跨设备比较两种不同环境。

**02.5 · 进展与停止。** 复用 `diagnosis.py::record_progress/required_stop`、`InvestigationProgressTracker` 去重和 `assessment_stop`。将“新窗口/采样”“问题证据变化”“语义处置”分别可观测化，允许有不改变结论的有效检查。针对相同查询或委派拒绝提供历史与未决依赖，识别重复不可用采样，保留新证据、新 scope、有据重试例外。字面相同的新 ID、同源重复窗口或语义不变的重写不应重置停机。分开 GDA 建议停机、无有效调查、Assignment 结束、Formal Goal answered 和 Case 正式结案，并继续使用证据版本与义务条件做最后准入。

## 14. Remaining Uncertainties

- 每组只做一次改前/改后盲运行，另有一项独立缺口提示隔离实验。样本支持逐轮归因，无法估计 RCA 成功率、修正独立效应或提示的稳定效果。新增拒绝 locator 在真实后测未触发，已有 deterministic 契约和安全测试，模型消费尚待实测。
- F1 本批观察到普通状态回填、需要适用实际输入和 formal 绑定，未覆盖终态 CU resolution、复杂开放 Goal 成功、动态 Scoping 委派。读写矩阵以合法生产调用为这些分支提供证据。
- Q1 两次盲运行未读对端，提示实验读到对端运行状态，仍缺两端接口配置对读、成功开放委派和充分性聚合。只对当前白名单和回放材料作结论。
- 当前生产安全投影可以证明请求、材料投递和已提交提议，无法从归档倒推模型的私有推理；无逐字 wire 正文的字段交付用装配/序列化位置与事件联合判定。
- 复跑 F1 的 ISP pre-policy 问题记录到 `DEVICE_OUTPUT_UNRECOGNISED`，本阶段未诊断适配器是否可进一步区分或修正该失败。源码另存在 GDA Prompt 动作枚举和实际 Schema 的表述差异、C1 拒绝缺具体原因、重复委派拒绝与不计数分支。这批真实复跑未触发已修改分支，因此按功能切片纪律停在一项，余项已保留定位。

## 15. Stage Readiness

**`CONDITIONAL_READY_FOR_PLAN_02_1`**。生产调用链、主要读写、当前真实 F1/Q1 盲诊断和首个可观察断点均已查明。普通问题能够跨轮保留，但直接观测的答案、行动关联和显式处置没有共同落点；F1/Q1 及 Q1 提示对照为演进现有 CriticalUnknown 提供依据。条件是下一阶段用新真实 Case 验证问题经直接读或开放结果得到有据处置，并保持正式结案约束；本阶段的重复归档反馈仍缺一次真实命中及接续消费观察。生产变更停在归档定位反馈。
