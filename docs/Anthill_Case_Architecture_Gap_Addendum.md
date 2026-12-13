# Case 架构差距补充清单　从职责确定代码归属

2026-12-13 · 决策建议，未实施 · 沿用 [F00–F50 审计与消费者明细](Anthill_Case_Package_Architecture_Audit.md) 的 `895c128` 源码基线。以 [整体目标架构](Anthill_Target_Architecture_and_Code_Organization.md) §3–10 和 [自主性与通信目标](Anthill_Agent_Autonomy_and_Communication_Target_Design.md) 为准，对照 [1213 清理审计](Anthill_Case_Cleanup_Audit_1213.md)。不重复列出 941 个定义。原报告的符号、消费者和安全反例继续有效，目录归属、保留方式和统计按本清单解释。

整体目标架构、自主性目标和 1213 清理审计为本地 docs 资料，不在本次提交范围。

## 1. 目标目录和 Case 的终点

**Case 只拥有一次诊断的生命周期、依赖装配和最终结果。** 从 Case 入口应能定位到任务建立、启动、取消、终止、结果读取。不得再从这里寻找角色循环、授权算法、消息配对、证据检索、知识图更新、上下文选材或 SQL。

下图表示目标归属。小文件可合并到同一所有者的已有实现，不要求逐个创建。括号中为主要来源，完整分流见 §5。

```text
src/anthill/
├── case/
│   ├── application.py                 创建、启动、取消、读取结果（F02、F21、F31）
│   ├── assembly.py                    只连接已有依赖与默认启动角色（F02、F03、F21）
│   └── lifecycle.py                   终态与结果聚合（F20、F25，可并入 application）
├── agents/
│   ├── registry.py、models.py、definitions/     沿用 diagnosis/agents 的注册与资源
│   └── scoping/、general_diagnosis/、hypothesis_verification/   角色能力（F14、F23、F30、F38）
├── host/
│   ├── loop.py、session.py            沿用 turns.run_agent_turns、invoke_native、RoleSession
│   ├── executor.py                    调用、工具、结果、异常与事务边界（F17、F21–23、F28、F30、F34、F38）
│   └── permissions.py、budget.py       授权、租约、资源守恒（F04、F35–36、F41–42、F46）
├── communication/
│   └── messages.py、protocol.py、delivery.py    正式消息与交付（contracts、F26、F29–30、F34、F38、F49）
├── workbench/
│   └── workbench.py、projection.py、working_set.py、history_projection.py（F05、F12、F19 及角色投影）
├── evidence/
│   └── observations.py、ledger.py、access.py、coverage.py、applicability.py（F12、F37、F45、F47 等）
├── topology/
│   └── pool.py、relations.py、construction.py、query.py（既有结构图、F12、F19、F32–33、F50）
├── reasoning/
│   └── graph.py、claim.py、hypothesis.py、relations.py（F10–11、F18、F20、F24、F29、F40）
├── network/                           清单、只读命令、适配及协议解析（F15、F20、F22、F28、F32、F35）
├── knowledge/                         既有 Skills 资源，沿用现有权威
├── infrastructure/
│   ├── agent_backends/                SDK、传输与真实响应
│   └── storage/、导出实现              SQLite、归档 I/O、轨迹与渲染（F01、F06–08、F48–50）
├── contracts/                         仅必要的跨组件基础契约
├── entrypoints/                       输入与通用展示（F02、F13–14、F44）
└── ctbench/                           Benchmark 适配与评分（F14、F44）
```

**Case 接口边界**

- 创建时接收已解析的输入与可信环境，组装现有角色、权限、预算和存储依赖。由 Host 核定执行权，由相应领域校验知识。Case 只保存 Case 身份、任务关联、生命周期和结果，不复制这些组件的状态。
- 启动时可指定默认 Scoping，直接调用唯一 Host 执行入口。后续 REQUEST 由当前调用栈等待真实响应。Case 不持有三套 Runner，也不按角色阶段决定谁下一步调查。
- 结束时将已有决策与真实停止事实原子落盘。保留 complete、partial、abstain、取消和失败之间的区别。最终结论来自 GDA，独立报告资格来自 Reasoning，取消时 Host 负责释放资源。恢复只通过各权威的公开读取接口重新聚合。
- F00、F02、F03、F20、F21、F25、F31 只有上述片段留下。F03 若只剩参数转发就并入实际装配点。删除旧 `case/orchestration/`、`case/policies/` 空壳和反向导入，禁止旧路径 re-export。其余能力按所有者消费，不经 Case 代理。

## 2. 先判机制，再判移动

**RETAIN 只确认有效能力，不锁定文件、类、实现方式或位置。** 原报告标 RETAIN 的方法仍可解体或迁出。逻辑正确但位置不对用 **MOVE**；需要改变执行方式用 **REPLACE**，只将改正后的部分交给目标所有者；没有独立职责的部分 **DELETE**，连同派生字段、旧入口、提示、配置与专用测试预期一起退出。一个旧文件可以分流，不以旧类作迁移单元。

|原机制与来源|应当保留的最小事实|必须终止的路径和替代方式|
|---|---|---|
|Goal、REQUEST，F02、F30、F34、F38、contracts/goals.py|用户 Task、首次启动所需输入、正式请求的问题、目的、对象、引用和验证范围|DELETE 定向占位 Goal、同义 Proposal、请求文本去重及 approved/pending 认知副本。已删除者不得复活。启动数据不再派生后续任务。消息体归 communication，按消息 ID 幂等，允许相同问题在新事实下再次发问|
|Assignment、Assembly、VerificationWork，F03、F35–36、F38|Host 留实际受权主体、request_ref、操作与精确选择器、版本、到期、撤销、计量及租约引用|REPLACE 装配壳和执行依赖转递，删除重复题意、第二份状态与伪授权 ID。执行凭据不能替代 REQUEST。沿用现有 await、异常提交、取消清理与预算返还语义，不为一次调用建立工单|
|Runner、Pass、Session，F21、F23、F30–31、F38|Host 持有独立的 (Case, role) 会话、真实交互、当前调用上下文和防重入|REPLACE 整个角色运行骨架。复用现有 run_agent_turns、invoke_native、RoleSession。每次激活仅更换授权和请求。专属工具及专业语义归 agents，不能把大段独立循环换成三个回调继续保留|
|Admission，F20、F22、F29、F34–36、F40–42、F49|Host 管权限与预算，Network 管命令安全，Communication 管配对，Evidence 管出处，Topology 管结构，Reasoning 管论证版本及独立验证，Case 管正式终态|DELETE 万能准入入口、缺少调用身份的回退、重复快照扫描。保留执行前和提交时两个时点的检查。F34:272–290 跨事务复核不能与 F20:597 初审折叠。不得保留一个按角色转派全部规则的 Admission 类|
|报告与状态，F08、F11、F29、F34、F36、F38|正式 REPORT 必须由真实角色提交并关联 REQUEST；执行错误保留真实原因、实际授权和已提交认识|DELETE F38:247–268 的 unissued 标识与失败报告构造，以及 372–384、1985–1994 的无消息报告读写。用现有 STATUS、错误和中断路径。F34:1117 的状态交付与正式报告分开。禁止把 HVA 正式 UNDETERMINED 降格为执行失败|
|Delivery，F12、F26、F29–30、F34、F38|正式消息送达归 Communication；实际发送、未确认、收费归 Host；原文接收主体、字节、版本、摘要归 Evidence；当前显示归 Workbench|DELETE 每轮重播和多份同义送达表。消息已送达不代表附件原文已读，已展示不等于仍可引用。共同用实际发送事实和稳定引用，禁止重签他人回执|
|Progress，F17、F19、F21、F23、F25、F27、F28、F30、F34、F38|真实截止、归档失败、权限、调用预算、传输错误和客观观测统计|DELETE 用全量上下文或全图差分推断停滞、强制换设备、固定重规划、因拒绝次数关闭工具。仅保留未决派发与客观记录。不得迁出一份更名的停滞跟踪器|

**唯一 Runtime 的检验。** 沿用 `diagnosis/agents/turns.py` 的实现及 F31 已建立的三个 RoleSession，不增加第二个 Runtime。F23:1879、supervisor:1401、HVA agent:530 已共用循环入口。下一步核对真正的模型调用、执行前核权、工具派发、结果确认和异常退出是否只实现一次。角色负责给出可用专业工具和语义，不各自持有重试、历史重建与交付主链。现有注册表、角色 ID、TOML/Markdown、模型覆盖、指纹和加载校验原样贯通。同步修改 `importlib.resources`、资源打包、三角色和 Provider 的装配消费者。轮次、时限字段按实际资源语义归 Host，不能按字段名删除真实上限。

## 3. 将上下文作为一条完整生产链审查

**旧边界问题**　F05 选材，F19 再拼装，F12 既管原文又管驻留及查询，F23、F30、F34、F38 分别安排交付，最后 `diagnosis/agents/workbench.py` 再整理实际输入。只在各处去重仍会留下多个决定“这一轮显示什么”的地点。目标只允许 Workbench 维护每个角色的活动工作集，同一实现、独立状态。ContextPack 可以是本轮不可变输入，不承担存储、决策和跨轮调度。

|顺序|唯一责任与现有来源|跨边界只传什么|
|---|---|---|
|1 绑定|Host 从 RoleSession 和当前调用取得真实历史、授权、剩余资源及正式消息引用。来源为 F21、F26、F31、turns.py|当前主体、授权限制、已确认历史与消息引用，不能把会话对象整体交给知识组件|
|2 核实|Evidence 从 F12 抽取读取、原文定位、出处、有效期、覆盖与引文。Topology 提供结构查询，Reasoning 提供版本和论证，Knowledge 提供 Skill|各权威按公开接口返回有范围、来源和版本的可用数据。保留 Discoverable、Authorized、Delivered、Applicable 四种独立事实|
|3 投影|Workbench 合并 F05.build_context_pack、F19.pack/model_input/recall_rows、F12.select_working_set、现有 project_request/material_ranges 和各角色的装配段|同一份当前视图、选中区间和引用。策略不放入 Agent、Provider 或权限模块。当前视图不能授予动作或证据资格|
|4 执行|Host 使用 invoke_native 和 ModelDelivery 的真实发送与确认路径。Provider 负责 SDK 原始响应与传输完整性|实际提交的载荷、结果或失败。截断动作不可执行，恢复受额度约束，未确认不得伪造已读|
|5 确认与再用|Host 保存真实交互，Communication 确认消息，Evidence 确认本主体实际区间，Workbench 据此更新驻留|按实际收到的范围增量更新。相同授权且已驻留时不重做 HANDOFF；只补缺失区间。授权收缩、容量压力、版本变化才允许淘汰或重验|

**保留差异，消除副本。** 初次 Scoping 的结构支持、命令目录和 Skill 来源仍须核验。复用 F26 通用来源证明时，F30:1028–1362 的特有校验不能省掉。F12:1926 的计费与 F34 的未决发送不能随统计一起删。F12:2078–2085 当前以最近一轮可见集合重写窗口索引，须验证一次无正文投影不会自动清空合法驻留。F21:211、282 目前主要为 GDA 绑定召回，F23:438–441 与 HVA planner:170 为调用局部历史。上一轮工具名、最近 16 项摘要或 8 项验证范围不能代替可恢复交互。目标为复用原始记录按权限恢复，而非自动携带旧授权、完整对话或上一验证结论。

**不在本清单定算法。** 此处只确定所有者、输入输出与负例。具体 SCP 排序、容量分配、淘汰次序、历史压缩和角色视图细则等待 Workbench 专项确认。不能把现有算法或临时数值当成目标契约。

## 4. 行数分账与目标组件来源

采用 F00–F50 的 28,422 行工作树基线。1213 审计的 28,813 行来自更早的归档。两个版本相差的 391 行不能再计为本次收益。以下是便于复核的**单一规划情景**，无源代码变更，实际删除、重写、迁移均为零。

|互斥项目|估算行数|计算口径|
|---|---:|---|
|直接删除|391|原 29 项 DELETE 的不重叠范围 389 行，加上移空后的 F16、F39 包标识各 1 行。恰与两个基线差值相同，来源不同|
|重写净减|2,397|沿用原估算 2,786 减 389，按重写前减重写后计算，已抵扣必要接线。删除混合函数内的错误分支只计入此项|
|迁出 Case|24,884|按下表分配给 Case 外的有效实现，含整改后迁出的部分，不再重复计入净减|
|最终留在 Case|750|F00 1、F02 410、F03 14、F20 55、F21 110、F25 105、F31 55|

校验式为 **28,422 = 391 + 2,397 + 24,884 + 750**。Case 目录预计减少 27,672 行，其中净消除的原 Case 代码约 2,788 行。其余 24,884 行仍有职责。对外部消费者的实际新增、删除和重复实现合并尚无 diff，不能据此宣称全仓已净减 2,788 行。若按原报告敏感性估算，净减仍以约 1,600–4,000 行理解。750 行不是验收上限。

估算方法为先扣除原报告的文件级净减，再按主要函数职责分配余量。单一去向直接取余量，混合文件按职责段粗估次要去向，将余数放入主要去向。整数用于核算，不代表已逐行确定迁移位置。在本情景中，重写净减为正的文件合计 2,398 行，净增 1 行，抵扣后净减 2,397 行。F15 的直接删除范围 13 行大于旧估算净减 12 行，因此将 1 行差额保守计为重写净增。尚未冻结的 Workbench 算法不预支额外收益。实施后另按提交核对纯移动、删除、重写新增和全仓净变化。

|代码|目标组件|来自本轮 Case 的行数|Case 以外的配套来源与实际调用方|
|---|---|---:|---|
|H|host|6147|turns.py、原生 ModelDelivery 的执行部分及三角色实际调用链，按真实业务能力调用领域公开接口|
|W|workbench|4216|diagnosis/agents/workbench.py、角色的投影和历史折叠，接收 Host 授权上下文|
|E|evidence|3049|既有 observations、ledger、coverage、applicability，向 Workbench 和引用校验提供真实材料|
|R|reasoning|2406|既有 E–C–H 契约，供 GDA、HVA、完整结案与恢复使用|
|T|topology|2388|既有结构图与查询实现，供结构更新、路径和 Workbench 使用|
|I|infrastructure|1956|现有 Provider、SQLite、归档与外部导出适配器，仅实现 I/O|
|M|communication|1917|contracts/communication.py 和 goals.py 中消息部分。Host 执行传递，协议持有正式关联|
|U|entrypoints|1085|CLI、bootstrap、input 消费输入候选及展示，不能直接授权|
|N|network|775|现有适配器、操作定义与协议解析，保留真实命令限制|
|A|agents|730|既有角色定义、能力和提示，注册不等于授权|
|B|ctbench|215|Benchmark 适配、评分与脚本，禁止修改诊断决策|
|C|case|750|只保留装配、启动、生命周期、取消、恢复结果和终态|

以上数字只追踪原 Case 的来源。既有 knowledge、contracts、网络和其他包自身的代码不纳入分母。迁移后不得让 contracts 接收组件内部状态，也不得将技术存储变成业务协议权威。

## 5. F00–F50 增量对照表

路径相对原 case/。主要符号按责任分配，其余嵌套函数随对应能力走；原表 DELETE 及本清单明确删除的分支优先，绝不随外层迁出。处置栏可并列，分配栏使用 §4 的组件代码和预估行数。重写列为净减少，负数表示净新增。为避免把动作和目标混淆，处置栏使用完整英文名称。

|ID|旧文件|处置|原行|直接删|重写净减|迁出|留 Case|目标分配|主要函数和边界|
|---|---|---|---:|---:|---:|---:|---:|---|---|
|F00|`__init__.py`|RETAIN|1|0|0|0|1|C 1|仅包标识|
|F01|`agent_trajectory.py`|MOVE|131|0|0|131|0|I 131|_steps、_svg、export_agent_trajectory → 轨迹导出，保留 run_ctbench 调用|
|F02|`application.py`|RETAIN/DELETE/REPLACE/MOVE|883|4|24|445|410|C 410、U 105、W 60、I 60、H 220|start、_start、recover_diagnosis 的生命周期 → C，输入解析 → U，_assemble 的授权与预留 → H，_context → W，初始化落库 → I。删未用适配器协议占位|
|F03|`assembly.py`|REPLACE|29|0|15|0|14|C 14|只保留装配连接。去 Assembly 配对壳，签发在 H，Case 不持有活动租约副本|
|F04|`budget.py`|MOVE|458|0|0|458|0|H 458|BudgetLedger、reserve_lease、commit、release 和保护资源 → H.budget|
|F05|`context_pack.py`|REPLACE/MOVE|807|0|48|759|0|E 160、T 80、W 519|build_context_pack 的选材与上下文 → W，_select_evidence 的适用性 → E，结构关系合法性 → T|
|F06|`diagnosis_graph_export.py`|MOVE|159|0|0|159|0|I 159|load_snapshot、export_graphs、write_atomic → 只读导出，图语义从 R/T 读取|
|F07|`diagnosis_graph_svg.py`|MOVE|420|0|0|420|0|I 420|layers、render_svg → SVG 渲染|
|F08|`diagnosis_trace.py`|REPLACE/MOVE|389|0|17|372|0|M 65、R 45、I 262|DiagnosisTrace.append → I，recover_verification_tasks 只按 M 还原消息与执行关联，认识适用性查 R|
|F09|`diagnosis_visualization.py`|MOVE|39|0|0|39|0|W 39|cognition_svg_view → 图展示投影，I 只渲染|
|F10|`epistemic_history.py`|MOVE|143|0|0|143|0|E 40、R 103|EpistemicCommit.validate_commit → R，validate_report_material 的观测来源校验 → E|
|F11|`epistemic_recovery.py`|DELETE/REPLACE/MOVE|380|8|8|364|0|E 100、M 50、R 214|recover_epistemic_projection → R，原始材料有效性 → E，报告关联 → M。删 _observed_material|
|F12|`evidence_access.py`|DELETE/REPLACE/MOVE|3918|44|371|3503|0|W 1300、H 400、T 250、E 1553|Receipt、quote_span、stdout_coverage → E，select_working_set、恢复与去重 → W，派发和预算 → H，_topology 查询 → T。删旧身份兼容及二次准备|
|F13|`intent.py`|DELETE/MOVE|95|35|0|60|0|U 60|derive_network_intents → 用户输入展示，删除无生产用途的推断、晋升入口，保留可信来源校验|
|F14|`interpretation.py`|DELETE/REPLACE/MOVE|1044|17|8|1019|0|H 160、A 120、B 100、U 639|draft_interpretation、目标与通用格式 → U，显式安全约束核定 → H，Scoping 提示与领域解释 → A，评测格式 → B。删 interpret_task 透传|
|F15|`inventory.py`|DELETE/REPLACE/MOVE|167|13|-1|155|0|N 155|AttestedInventory、attested_inventory、别名与能力事实 → N，删除未用的两个取值方法|
|F16|`orchestration/__init__.py`|DELETE|1|1|0|0|0|—|移空后删除旧 orchestration 包标识，禁止 re-export|
|F17|`orchestration/action_executor.py`|REPLACE/MOVE|109|0|12|97|0|H 97|inspect_evidence、execute_load_skill、review_scope → H.executor，删除独立进度转发|
|F18|`orchestration/cognition.py`|REPLACE/MOVE|686|0|0|686|0|W 150、H 65、R 471|stage_cognition、commit_cognition 的端点和版本 → R，cognition_view → W，真实主体与事务执行 → H|
|F19|`orchestration/context_projector.py`|REPLACE/MOVE|1246|0|188|1058|0|T 150、R 110、M 90、H 110、W 598|pack、model_input、recall_rows → W，query_path → T，认识版本 → R，报告披露 → M，真实 action_availability → H。删进度驱动菜单|
|F20|`orchestration/decision_admission.py`|RETAIN/REPLACE/MOVE|744|0|48|641|55|E 135、N 90、C 55、R 416|admit_response 的论证与完整性 → R，bind_decision_basis 的来源 → E，配置族匹配 → N，正式结果装配 → C|
|F21|`orchestration/diagnosis.py`|RETAIN/REPLACE/MOVE|327|0|33|184|110|C 110、H 184|run_diagnosis 只在 C 建立、启动、取消及收尾。调用模型、settlement_calls、begin_settlement 与执行反馈 → H|
|F22|`orchestration/diagnosis_read.py`|REPLACE/MOVE|209|0|12|197|0|N 65、R 28、H 104|admit_diagnosis_read、admit_cli_read 的权限 → H，命令和 AFI → N，假设绑定 → R|
|F23|`orchestration/dynamic_scoping.py`|REPLACE/MOVE|1929|0|330|1599|0|A 335、W 420、M 180、T 105、H 559|investigate_structure 不保留独立循环。turn 的通用执行 → H，角色工具 → A，prepare → W，交接 → M，结构事实 → T|
|F24|`orchestration/epistemic_state.py`|MOVE|132|0|0|132|0|R 132|EpistemicState、record_hypothesis、record_cognition、版本历史 → R，唯一认识状态|
|F25|`orchestration/finalizer.py`|RETAIN/REPLACE/MOVE|143|0|4|34|105|I 34、C 105|finalize_diagnosis 的终态互斥及结果聚合 → C，persist_stop 的存储操作 → I，去停滞参数|
|F26|`orchestration/history_authority.py`|REPLACE/MOVE|508|0|22|486|0|E 135、M 95、W 55、H 201|bind_disclosed_sources 的主体检查 → H，原文摘要 → E，combine_source_proofs 与消息披露 → M，投影关联 → W|
|F27|`orchestration/progress.py`|DELETE/REPLACE/MOVE|170|59|57|54|0|H 54|hard_stop 分开报告归档失败与真实资源耗尽。删 trusted_context、停滞账本、required_stop 同义入口，待确认事实由真实派发保存|
|F28|`orchestration/read_coordinator.py`|REPLACE/MOVE|581|0|47|534|0|N 100、E 85、T 45、H 304|prepare_read、commit_read 的执行与资源 → H，厂商映射 → N，原文归档资格与复用 → E，拓扑提交 → T|
|F29|`orchestration/report_admission.py`|REPLACE/MOVE|869|0|92|777|0|R 310、E 95、H 45、M 327|committed_report、report_matches_delivery → M，independent_report_gate → R，原文来源 → E，真实执行主体核对 → H|
|F30|`orchestration/scoping_runner.py`|DELETE/REPLACE/MOVE|2079|6|350|1723|0|M 355、W 320、T 240、A 145、H 663|initialize_scoping 仅启动，delegate_scoping、discover_for_verification 经 M 关联；_ScopingPass.run 的通用执行 → H，历史投影 → W，结构断言 → T，角色能力 → A。删全图进度差分|
|F31|`orchestration/session.py`|RETAIN/REPLACE/MOVE|480|0|32|393|55|C 55、W 65、M 45、R 35、H 248|DiagnosisSession.start 的 Case 状态变化 → C，RoleSession、真实历史及现权 → H，驻留 → W，accepted_request 配对 → M，认识状态 → R|
|F32|`orchestration/structural_assertions.py`|MOVE|1662|0|0|1662|0|N 310、E 175、T 1177|commit_structural_assertion 的结构关系 → T，VRRP、接口、路由字段解析 → N，原文定位与覆盖 → E|
|F33|`orchestration/topology_update.py`|MOVE|256|0|0|256|0|E 55、T 201|commit_topology_removals 与撤销适用性 → T，已交付原文核验 → E|
|F34|`orchestration/turn_admission.py`|DELETE/REPLACE/MOVE|1672|6|289|1377|0|M 275、W 330、R 200、E 100、H 472|_admit_action、批次执行 → H，REQUEST 与消息确认 → M，prepare_general_evidence、_general_handoffs → W，认识写入与终局重验 → R，区间覆盖 → E。删旧回退与重复状态|
|F35|`orchestration/verification_admission.py`|REPLACE/MOVE|250|0|9|241|0|N 55、H 186|issue_verification_assignment、_check_assignment → H，observation_target 的操作与精确选择器规范化 → N|
|F36|`orchestration/verification_host.py`|REPLACE/MOVE|347|0|18|329|0|M 45、H 284|VerificationHost 中授权、收费、撤销、返还 → H，receive_report 配对 → M，删除为失败补写认知报告字段的路径|
|F37|`orchestration/verification_material.py`|MOVE|62|0|0|62|0|E 62|capture_is_exact → E.coverage，保留 Loc-RIB、VRF、AFI、peer 等约束|
|F38|`orchestration/verification_runner.py`|REPLACE/MOVE|2041|0|337|1704|0|M 305、W 360、R 185、E 140、A 130、H 584|authorize、investigate 的真实执行 → H，execute_verification 和 prepare_report 的消息语义 → M，verifier_pack → W，submit_claims → R，投影来源 → E，独立验证工具 → A。删伪 assignment 和局部历史所有权|
|F39|`policies/__init__.py`|DELETE|1|1|0|0|0|—|移空后删除旧 policies 包标识，不建立兼容命名空间|
|F40|`policies/fault_targets.py`|DELETE/MOVE|134|11|1|122|0|R 122|ensure_hypothesis_fault_targets、ensure_decision_fault_target → R。删除未用名称枚举，读取权限仍由 H 核定|
|F41|`policies/permissions.py`|MOVE|209|0|0|209|0|H 209|ReadPermissionPolicy.check → H.permissions。设备与配置授权不能由工具可见性代替|
|F42|`policies/resolution.py`|MOVE|242|0|0|242|0|H 242|resolve_policy、HostPolicy、有效授权交集 → H.permissions|
|F43|`ports.py`|DELETE|158|158|0|0|0|—|删除 DiagnosisApplication、CaseRepository 两个孤立协议及其方法声明，真实事务能力不删|
|F44|`presentation.py`|MOVE|396|0|0|396|0|B 115、U 281|render_task_initialization、render_diagnosis_result、render_diagnosis_stop → U，scoring_locators、scoring_line → B|
|F45|`references.py`|MOVE|164|0|0|164|0|T 45、R 35、E 84|resolve_evidence、来源错误 → E，topology_version、note_topology_delivery → T，bind_delivered_version 的认识版本检查 → R|
|F46|`scoping.py`|MOVE|198|0|0|198|0|H 198|initialize_scope、grant_exact_targets、revise_scope → H.permissions。调查焦点不生成新权限|
|F47|`short_references.py`|MOVE|185|0|0|185|0|H 55、E 130|CaseReferences 的稳定材料身份 → E，原生调用短名展开 → H。保留 scripts/run_p2_cognitive_acceptance.py 使用的 restore_material_ids|
|F48|`sqlite_schema.py`|MOVE|110|0|0|110|0|I 110|SQLite DDL、版本约束及唯一索引 → I.storage|
|F49|`sqlite_store.py`|DELETE/REPLACE/MOVE|929|28|26|875|0|M 85、H 45、I 745|SQLiteDomainStore、DomainTransaction、CAS → I，append_communication 中消息一致性 → M，真实授权 → H。删旧字段吞入与闲置分页|
|F50|`topology_export.py`|MOVE|130|0|0|130|0|I 35、T 95|拓扑对象标签、关系和展示数据 → T，export_topology 文件输出 → I|

## 6. 迁移闭合与验证清单

以下是实施验收条件，未宣称已经通过。按依赖顺序替换，单批同时更新生产消费者和测试，不双写、不留旧导入出口。

- [ ] **注册与资源**　同步角色注册、实际解释器资源名、打包配置、Provider 和入口导入。三个稳定 ID 可载入，模型覆盖和指纹一致，未知或重复 ID 仍拒绝。CLI、导出命令、恢复脚本及测试 patch 路径无旧包依赖。
- [ ] **执行与历史**　调用点只能到达一个 run_agent_turns。脚本化入口覆盖 HANDOFF 后补问、HVA 嵌套请求、跨 16 次交互取回最早空结果、不同版本连续验证、同角色拒绝重入、取消及等待零消耗。更换授权时不可复用旧授权凭据。
- [ ] **通信与报告**　按消息身份去重，允许新请求重复文本。错误关联、未签发、已中断和正式未决分别验证。独立 HVA 支持须真实、已交付、授权合法、来源有效、当前适用且覆盖所选完整机制。有效完整反证不可绕过，局部支持或自评不能替代。恢复与提交核对同一权威消息及版本。
- [ ] **知识和投影**　修改选材策略只需改 Workbench 内部。Host、三角色、Case 和 Evidence 不另写策略。验证完整驻留、中间空洞、无正文轮次、撤权、版本失效、失败未确认和跨角色交付。图或报告可依法消费不要求重读全部底层原文，不能借此新增原文资格。
- [ ] **存储与依赖**　Case 装配 Host，Host 调用各公开能力，Workbench 读取授权领域视图。知识组件不得反向导入 Runner 或 Host Loop，Workbench 不依赖 Case 编排，SQLite 不决定业务准入。将 F26/F29/F34 等当前直接访问 session/tx 的判据按所属组件拆开，由调用者传同一事务中的必要事实，不能用循环 import、私有字段或新中间层掩盖依赖。保留原子性、CAS、幂等和旧库拒绝。
- [ ] **安全与专项回归**　保留网络只读、精确选择器、租约撤销、预算、截止、异常释放、配置反例、原文归档和摘要。离线验证命令族缺失必须有完整适用视图，截断工具调用不能执行，恢复不得超支。既有历史场景只作对照，不添加题号特判，不启动付费实验。

**与 1213 编号的衔接**　D01–D09、D11–D16 按现行 F 表处理，已退出的门控、重复 Goal 和旧校验不再计删除量。D10 由 §3 接管。D17–D19、D21–D24 按原表删除便利 API、失效进度键及协议声明，保留仍有效的底层安全判据。D20 与 D25 有真实脚本消费者，应迁移并同步更新调用。未决的 Workbench 精细算法保持待确认。以上不授权改动 Repair、放宽独立验证契约或实施新运行机制。
