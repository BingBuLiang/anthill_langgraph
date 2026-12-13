# Anthill Case 包专项架构审计

2026-12-13 · 基线 `895c128` · 仅审计，不授权实施

依据 [目标设计](Anthill_Agent_Autonomy_and_Communication_Target_Design.md) §2、§4–7 和 [源码审计与实施计划](Anthill_Agent_Autonomy_Source_Audit_and_Implementation_Plan.md) D01–D20。以下引用的是此次审计时的代码，行号相对该提交。代码与测试均未修改，未执行模型、回放、网络读取或付费实验。

## 结论

**最值得删的是重复做决定和重复维护状态的代码。** 最值得保留的是一次执行中跨主体、跨版本、跨事务的边界检查。建议先删无消费者的协议、旧身份兼容及专为停滞计数派生的状态，再压缩角色执行与材料交付。当前不建议把 Case 包的全部网络语义或存储实现一起拆掉。

- 按 Git 跟踪的 Python 文件统计，Case 为 **51 文件、28,422 行**，Anthill 合计 **60,530 行**，占 **46.96%**。与任务描述相差 391 行，未得到原统计的提交与口径，不推断差异来源。复算可在该提交执行 `git ls-files 'src/anthill/case/*.py' | xargs wc -l`，分母改用 `src/anthill/*.py`。物理行含注释、文档字符串及空行。
- 共 **49 个类、892 个函数定义**，包括方法、异步定义、嵌套回调、协议声明与属性访问器。941 项中 **DELETE 29、REPLACE 222、RETAIN 690**。3 个包标识和 1 个纯 schema 文件另按模块判定。函数内应彻底删除的分支也在下文单列，不能以外层函数保留为由留下分支。
- 估计 **净减约 2,800 行**，规划范围约 **1,600–4,000 行**。中值情景剩余约 25,600 行。只有一部分涉及孤立符号，更多节省依赖消除多处实现。没有证据支持把几千行领域校验算作可直接删除。
- **待解决的实质差距**有两项。其一，角色会话已有索引和部分连续性，但没有找到 Scoping/HVA 跨激活取回既往完整工具交互的对等生产路径。其二，执行失败有 STATUS 分类，但内部仍走报告对象和事件。两者都不能靠挪文件解决。下文给出反例和验证办法。不把静态反例写成已经运行的故障。

## 最小职责与执行边界

这是职责边界，不是新包或类清单。部署时保留现有基础设施，同一份语义只有一个写入点。独立能力仍可在 Case 目录提供服务，不计搬迁收益。

|最小 Case 职责|必要输入与写入|停在何处|
|---|---|---|
|初始化与生命周期|用户约束、可信 inventory、任务、起始范围、Case ID、epoch、启动与终止|保留真实期限、预算、取消和失败。症状解释与待查设备由角色决定|
|角色与授权绑定|每个 Case 三份独立 RoleSession，调用栈 await，按本次授权绑定工具和材料|不再用 Pass 或 Assignment 承载第二份认知历史。协作完成只让出执行权|
|已授权行动与提交|检查命令、选择器、权限、引用、资源和版本，执行现有 Gateway、Pool、原生工具，事务提交，记录实际交付|不维护另一套 Workbench、Graph、候选任务或调查计划。角色单轮处理保留真实区别|
|通信与结案|按消息身份、收发角色、父请求和执行凭据配对。真实报告、Host 状态、最终诊断分开保存|完整 RCA 仍要求独立 HVA 支持及适用性，Host 不裁决自由因果命题|
|恢复与审计|从相同权威存储读回知识、收据、预算、停止和终态，提供只读导出|不把复原视图写回为新事实，不将历史结果升级为本次权限|

一次正常路径为 F02 → F21 → F31.start → F30.initialize_scoping → F23 → GDA。GDA 经 F34 原子提交 REQUEST 后，F30 或 F38 读取正式请求，HVA 可在父授权下再调用 F30。需要结案时由 F20 调 F29，最终由 F25 和 F08/F49 落盘。无消息时不调用模型。下文 F 编号对应文件清单。

## 优先删除与消费者迁移

|处置对象|生产者、实际消费者和损失|直接完成方式|
|---|---|---|
|DELETE 孤立协议与签名|F43 全文件。仓库内未找到导入者。另删 F02:151–153、166 未使用的适配器协议占位。损失仅是旧接口声明及说明|调用者已使用 F02、F49。保留实际存储 CAS、事务与只读路径，不再声明第二套接口。network/environment.py:261、network/lab_smoke.py:150 仍使用真实 adapter()，明确保留|
|DELETE 同义准入入口与协议占位|F34:100–105 只声明交接标识，实际还调用 request_for 和 require_request_sources。F21:264–265 同时给出 review_turn 与 review_native_action。supervisor:1211–1220 有缺回调时的回退。删除后失去直接注入无调用身份旧回调的测试方式|直接用 ScopingRunner 与已有原生准入。**保留** F34:346–357 的 finally 清理、快照检查及真实 tool_call。同步改 test_native_tools、test_supervisor_config_compaction、test_supervisor_correction_history、test_skill_registry_and_session 的注入|
|DELETE 派生停滞账本及纯透传|F27:27–153 的 known_context、known_gaps、known_knowledge、last_round、no_progress 和 trusted_context；F27:169 同义出口。F21:154、270、291、323，F19:1191–1199，F25:110，F34:203–224、902–933，F30:1997、2052，F23:1856–1875 消费它或另算同类计数。损失为原来的差分统计序列|保留按调用的动作、错误、提交、实际新读、字节覆盖及预算事件。需要统计可从真实事件离线计算。直接绑定 hard_stop。**不删** pending_evidence_progress、verification_settlement 所表达的待确认事实，交付前不能算成功|
|DELETE 旧 span 身份回查|F12:369–395 每次还计算按 slice_digest 命名的旧键并读库。调用点 389、1105、1164、1191。损失为沿用历史 ID 的能力|直接调用 F12:164 的当前键。仍按真实 blob、slice、字节区间和已交付来源核对。禁止忽略 ID 冲突，旧引用不能静默重签。旧档案使用原版本读取|
|DELETE 空旧字段兼容|F49:729–733 弹出 candidates、suggested_next_steps，空值会被吞掉。F30:708–727 当前写端不发这两个字段|直接拒绝带旧字段的输入。仍区分真实 trace 元数据与 ScopingResult。保留正式交接和本地单独运行输出|
|DELETE 伪执行标识和失败转报告分支|F38:247–268、372–384、1985–1994，F36:333–347，F08:203 附近，F11:108 起。损失为旧失败结果复用报告接口的便利|执行状态沿现有 STATUS、错误和中断记录传回。保留请求关联、实际原因、预算、幂等及已提交认识，未签发就不产生 assignment_ref|
|DELETE 无生产用途的便捷函数|F11、F12、F13、F14、F15、F40、F49 的具体符号见明细。test_network_intent、test_task_initialization、test_symptom_type、test_evidence_access_security、test_evidence_access 等仍调用其中部分|删旧便利 API 的期待，保留原安全测试，改测真实路径。contracts/intent.py:139 仍拒绝非可信显式意图；require_goal 仍由 diagnosis/scoping/merge.py:179 使用|

删除清单不涵盖数据库失效写入、原文孤儿检查、已停止 Case 的受信预算调整或知识投影完整性检查。F49:159、554、828 和 F10:40 虽少有或没有生产调用，却各有独立运维或证据保护意义。保留能力不代表已证明所有入口都会调用它们。另需清理引用旧事件字段的离线报表，尤其是 scripts/audit_ctbench_context.py、ctbench_p2_inputs.py、run_p2_cognitive_acceptance.py、run_p3_stabilization_replay.py 及因果研究脚本。冻结历史数据和受控实验准入不改写。

## 专项一　角色循环、历史与通信

### F23、F30、F38 与角色会话

**已有共用执行点。** F23:1879、diagnosis/general_diagnosis/supervisor.py:1401 和 diagnosis/hypothesis_verification/agent.py:530 确实调用 diagnosis/agents/turns.py 的 run_agent_turns。它管循环、防重入、轮序和退出，invoke_native 管原生发送与回执。F23:543–1877 仍含很大的单轮处理，GDA 的 turn 与 HVA planner 也各自准备历史和派发。未发现需要重新建一层 Loop 的理由。按以下边界减少重复。

1. **F23 dynamic_scoping**。把 491–535 的真实交互记录、685–771 的接收及发送确认、772–1012 的消息容量装配、1013–1109 的确认、1110 起的重试逐段对照 ModelDelivery 和 invoke_native。相同的消息配对、确认和失败清理只执行一次。保留启动 HANDOFF 与定向 REPORT 的 schema 差异、精确的工具返回关联、截断丢弃、结构断言分项拒绝、真实资源最后一轮及恢复授权。禁止把有限的 SDK 传输重试当成多轮认知循环删除。
2. **F30 scoping_runner**。236、308、322 三个入口最终进入同一 _ScopingPass.run。保留最小 activation 局部变量、父租约、当次收件人和未提交结果。删除额外历史所有权。1003 已使用 F26.bind_disclosed_sources，1028–1362 又定义 scan、current_material、bind_source、validate、freeze。复用普通来源扫描、摘要、权限及 proof 合成；初始化专用的结构包含关系、支持集合、目录、Skill 与来源版本逐项保留。若 F26 不能表达相同范围，保留差异核验，不把证据降级为简单 ID 存在检查。1892–2060 的 child_read 复用 F28 读取结果，保留父子预留、截止、设备边界和拓扑更新。
3. **F38 verification_runner**。239–358 获取授权、429–557 装好执行依赖、1589 起执行读取、1896 起持久化。去 F03 纯配对壳与重复转发，沿用已签发 Assignment、VerificationHost 和 REQUEST。diagnosis/hypothesis_verification/tool.py 的 VerificationWork.run 在异常时仍提交中断和串联原始错误，不能按名称判为重复 Goal。若内联，只能在同一个 await 周围保持相同的成功、异常和取消语义。F38 的项目焦点、Loc-RIB、反证报告、同一机制的当前版本和跨主体回执过滤都必须保留。

**反例 A，身份持续不等于历史可以召回。** F31:102 建三个 RoleSession，F30:512、F21:233、F38:501 传入同一角色实例。但 F23:438–441 每次重建 history 和 delegated_history，HVA planner:170 重建 _history。turns.py 中 previous 只投影最后 16 项的工具名和处置字段，HVA planner:355–368 只补同一候选的最近 8 项范围。F21:211、282 给 GDA 绑定 recall_rows 和历史提供者，F12:2939 无回调即不可召回。F30:481、F38:448 还单独创建 SkillSessionState。

可检验反例为 Scoping 首次查询空结果后做超过 16 次工具交互，HANDOFF 后收到同权限补问，要求取回最早的查询参数和实际反馈。仅保留最后一窗的原文位置和名称摘要无法重建那次交互。HVA 换请求也有相同风险。此处未断言私有归档已丢失。应沿已有 RoleSession 原始记录引用、受保护历史及召回路径按需重验和投影。历史正文、旧凭据、Skill 当前授权与旧评价均不能直接复制。禁止为了持续性把旧 lease 或旧报告结论带入新任务。

**反例 B，STATUS 仍走报告载体。** F38:270 起若假设快照已过期，blocked 生成 `assignment_ref="unissued:…"`、零轮的 VerificationReport 并写 verification_report。F38:399 已正确用 agent_reported 区分 STATUS 和 REPORT，F34:1117–1120 也有 verification_status_delivered。问题是 F38:372–384 又能把没有 report_ref 的事件读回报告对象，F08 恢复时也把 payload 放进 report。未发现这条路径能绕过完整 RCA。建议让已有失败事实直接返回，禁止把未签发、已签发后中断和 HVA 正式提交的 UNDETERMINED 混为一类。真实报告认知内容继续只来自 HVA。

## 专项二　原文、Workbench 与共享知识

**F12 evidence_access** 不能按文件整体删除。它把检索、投影、回执、授权、预算和统计交织在一起。减法以材料的具体身份和可见时点为准。

|源码与消费者|处置和实际损失|
|---|---|
|129–291、417–601、814–1046 → 结构断言、报告及历史来源|RETAIN。原始归档、派生路由、拓扑出处、实际已交付窗口有不同适用条件。失去原始区间将无法拒绝越权引用和来源变更|
|627–813、1047–1228 → F18、F20、F29|REPLACE 相同回执筛选和范围并集逻辑。RETAIN 完整 stdout、局部引文、唯一匹配、UTF-8、摘要和事务暂存。仅命中局部引文不证明整段配置缺失|
|1250–1764、2006–2091、2522–2585 → F23:772、F34:1197、F38:631|REPLACE 交接候选多次准备。复用 select_working_set、stdout_coverage、merge_ranges、_range_gaps。保留每个角色独立接收确认与当前授权。确认可见后只准备空洞。不同接收者或新授权需另行核验|
|1765–2005、2227–2467、2600–2907 → 原生 SDK 与确认回调|REPLACE 相同候选字节计算，RETAIN 预留、实际发送、结果未知、确认、释放五种不同事实。不能因节省 token 在发送前记为 Delivered。_presented 还用于 1423、1926 的投影和计费，禁止连同进度统计整表删除|
|2935–3707、3775–3918 → look、拓扑查询、搜索与恢复|RETAIN 来源、搜索上限、命令许可、查询戳、有效空结果和有意义的再读。REPLACE 3708–3774 的重复进度比较，保留对已交付内容的差量说明。无新增事实不能触发黑名单|

**反例 C，驻留不等于可引用。** F12:1380–1399 在新激活首轮通过摘要、epoch 和现权重建可用范围，2078–2085 用本次可见集合重写角色窗口。F34:1443 起已对已确认覆盖做跳过和补缺，不应再计一遍已实现的收益。回归需分别验证同一次激活中窗口完整驻留、只覆盖中段、相同摘要但撤销授权、模型调用未确认和新角色读取五种情况。既不能重复准备整段也不能把前一接收者的回执直接转移。若一轮仅发工具结果，亦需核验是否存在没有容量、授权或版本原因就清空仍有效窗口的情形。

**F19 context_projector、F05 context_pack 与 Workbench。** F19:652–970 组织授权材料，971–1192 再按角色投影，F38:1398 起又准备验证视图。F05 负责按来源、命令能力、历史版本和冲突组筛选。diagnosis/agents/workbench.py 的 project_request、material_ranges 已负责最终渲染和材料区间。保留一个授权快照上的候选集合，将相同筛选和排序结果直接传给已有投影。不同角色、不同 epoch、事务提交后不能复用该快照。F19:326–621 的历史定位及 F26 的当前来源复核不可合并成无条件读取。F19:1201–1246 的工具可见性由 native_tools.py:116 起消费，真实预算、已登记假设和可用操作是硬条件，未发现以停滞次数禁用 verify 的现行分支。要复用执行端的实际可用额度，避免两边阈值漂移。

**F32 与 F33 不计减量。** 例如 F32:842、948、1014、1037、1086、1208、1341、1359 分别涉及 VRRP、默认网关、出口、远端下一跳、实例、连接、全量地址及网络字段。已报下一跳不证明物理直连，局部配置不证明全局缺失。自动拓扑提取和 Agent 补充断言的生产者不同，撤销已提交关系还要核对原来源和权限。不能因为都读 CLI 或都写 Topology Pool 就删除任一判据。

## 专项三　全部 Admission 的判据和替换边界

四个 admission 文件共 3,535 行。按“谁在什么时点有权做什么”拆开检查。权限在模型发送、真实读取、事务写入之间可能变化。不同时间、不同接收方的重新核验各有价值。只合并同一快照内的重复计算。

|文件和判据|入口 → 消费者|最终裁决及删除反例|
|---|---|---|
|F34:140–226 认识与版本|GDA 原生更新 → F18.commit_cognition → F24|RETAIN 当前快照、版本与写入身份。DELETE 把 rationale_only、候选文本集合再比较一次来决定进度的分支。只改理由仍是有效修订，不能由计数决定下一步|
|F34:227–330 终局|review_native_decision → F20:458 → F29:832，提交前 F34:272–290 再核验|RETAIN 两个时点。若审核后证据失效或权威报告集合发生变化，无第二次检查就可能提交过期结论。REPLACE 同一检查内重复构建事件索引|
|F34:331–739 非终局|supervisor 原生工具 → _admit_action → commit_turn → F31.accepted_request|REPLACE 多层转发、可选 tool_call 和重复动作包装。保留 action 身份、实际拒绝、REQUEST 与回合原子写入、假设 pin、来源及任务边界。不得再造待批准请求表|
|F34:740–933 批次|look 与 observe → F12、F28 → finish_action_batch|REPLACE 两处 complete 闭包的结果配对和汇总。保留每一步重新检查剩余资源和授权，禁止把整批视为预先批准。删除纯进度分类的中间集合|
|F34:934–1672 材料|note_general_delivery、prepare_general_evidence → access → 实际 wire|REPLACE 相同窗口准备和报告查找。RETAIN 引用资格、未决派发、历史来源重验、状态与正式报告分流；未确认发送不能成为已读证据|
|F35:35–184 签发与使用|F02._assemble → issue_verification_assignment → F36._check|RETAIN Task、Case、scope 及 revision、操作和设备包含、到期、撤销、预留。原始请求写了更多设备不能扩大授权。签发时通过不代表撤销后仍能读取|
|F35:185–250 读取对象|observation_target、observation_grant_target → F36、F38|REPLACE 重复目标构造，RETAIN 精确选择器、实际操作和读缓存键。没有指定 peer 不代表允许任意 peer|
|F29:27–231 报告身份|消息与提交事件 → committed_report、matches_assignment、report_audit|REPLACE 同事务内多次枚举请求、签发、发送记录。RETAIN 角色、配对、幂等、报告指纹、实际投递。仅有 tool 回执不能证明报告完整交付|
|F29:232–451 披露与适用|F19、F38、F26 → 状态可见性、披露和版本核验|RETAIN 生产时合法、现在适用、接收者可见三项。复用纯来源枚举，禁止把可见报告当作其全部原文的交付证明|
|F29:452–869 独立验证|_is_independent、proven_support、_report_authority、independent_report_gate → require_independent_reports|RETAIN 真实生产主体、完整机制覆盖、当前机制及归因、支持与反证、证据状态及采用。REPLACE 同快照材料查找。局部前提支持、新版本无对应报告、只由 GDA 自评均不得补成完整支持|
|F20:49–210 依据|F34 → bind_decision_basis → 证据、Claim、报告引用|REPLACE 重复 pin/版本查找，RETAIN 已见依据和引用闭包。报告证明的是 HVA 所评价的范围，不能给 GDA 补发原文资格|
|F20:211–457 配置|config_object_matches、bind_missing_entry、bind_response_anchor → 响应锚点|RETAIN 完整视图、设备、配置段、命令族、范围、精确捕获及反例。部分配置里没看到命令不等于缺失。REPLACE 可共享的来源和字节定位，不动网络语义|
|F20:458–744 终态|admit_response → F34、F08、F49|REPLACE 相同字段错误、引用和假设定位。RETAIN complete、partial、abstain 分别核定，强停不得包装为自主结论|

其余实际准入点也纳入清单。F22:148、182 与 F28:123、170 处理结构化读及 CLI；F40–42 决定归因和只读权限；F12:446、F31:241、F36:122、F38:755 分别核对材料访问、结构来源、租约观测和当次可见范围。F49:639 的父请求、签发事件、收发端和关联校验应保留，不能把持久化的历史签发事件当成“当前仍有权读取”的唯一证明，F30.check_action_context 与 F36.authorize_turn 仍要验证到期和撤销。F18 的图写入和 F32/F33 的拓扑提交必须在各自权限与事务中完成，不新设通用 Admission Manager。

## 减量估算与实施顺序

以 AST 定义含装饰器的范围计数，嵌套部分归最内层定义；完整删除的 F43 连同模块说明一起计。其余模块级代码不按符号重复相加。DELETE 覆盖 **389 行**，REPLACE 涉及 **12,112 行**，RETAIN 涉及 **12,881 行**，另有模块级及定义间行 **3,040 行**。涉及行数是检查范围，绝不等于可直接移除行数。DELETE 之中还需要保留部分调用效果，例如删 wrapper 仍要执行其底层动作。

|不重叠的估算组|现有行|DELETE 覆盖|REPLACE 涉及|预计净减|主要依据|
|---|---:|---:|---:|---:|---|
|F12 原文与交付|3918|44|1936|415|窗口与覆盖计算、重复身份查找、投影反馈和进度差分|
|F23、F30 Scoping|4008|6|2677|686|启动与定向历史证明合并，减少双份发送、工具记录与统计|
|F38 HVA|2041|0|1419|337|执行状态直接返回，共用现场投影、材料定位与读取后半段|
|F34 回合准入|1672|6|1431|295|原生单入口、批次汇总、接收确认和差分集合|
|F05、F19、F26 选材与历史|2561|0|1714|258|共用一次选材结果和来源遍历，扣除启动特有证明|
|F20、F29、F35、F36 其余准入与授权|2210|0|1113|167|限于单次快照索引、错误汇集及对象绑定|
|F17、F21、F25、F27、F28 运行路径|1330|59|860|212|取消全量停滞统计、透传与注入，保留实际结算|
|其余文件|10682|274|962|416|含 ports.py 整体删除、孤立工具、装配、轨迹与恢复重复解析|
|合计|28422|389|12112|2786|中值情景，约占当前 Case 的 9.8%|

中值按文件逐项判断，包含函数内 DELETE 分支和相关声明、参数、导入的移除，扣除需要保留的差异检查及直接接线。F03 的类型别名和 F40 的说明清理涉及定义外文本。其量级相当于 389 行整项覆盖加 2,397 行其他净节省。敏感性估算按重写范围只节省约 10% 或 30% 计算，得到约 1,600 到 4,000 行。该范围不是统计置信区间。**不将测试、脚本、外部模块删改或目录搬迁算入收益。** 实施时须同时报 Case 与全 src 净变化；若新增的共享代码只是复制旧逻辑，收益按零，方案作废。若为保留精确授权和历史恢复需要更多代码，接受减量更小。

建议下一次获得授权后依次处理。各批先建立以下离线反例，再删除对应旧路径，不留双轨。

1. **删除孤立入口与兼容分支。** 先核对当前 span 身份和旧字段拒绝，再删除 F43、F13 等孤立入口。检查真实 CLI、任务解释、事务、证据冲突和只读恢复。
2. **收敛执行状态及回合入口。** 用过期版本、无权限、已派发后中断、正式 UNDETERMINED、重复请求和错误关联验证分流。确认无 STATUS 能变成支持。撤销旧进度计数依赖时验证重复合法读取、无新材料查询、纠错后继续调用和真实资源耗尽。
3. **恢复独立历史，统一交付准备。** 使用跨 16 次交互、同权限再激活、权限收缩、跨角色、空结果和 SDK 未确认反例。比较实际发送的消息、覆盖、回执和扫描字节。确保无自动重播和重复扣费。
4. **压缩视图与准入代码。** 用相同及变化快照对照验证，覆盖完整配置与局部配置、精确选择器、VRRP、下一跳、反证、机制更改、终态重开。检查完整 RCA gate 的拒绝集合未缩小。保留冻结实验与历史档案，禁止题号特判。

### 阅读与验证说明

以下逐项表按文件编号列出完整定义，专题段落处理跨文件依赖和函数内部删除。定义名或方法名相同以文件、限定名和起止行区分。判断依据来自工作树静态分析、调用点、原生工具、角色绑定、持久化与脚本测试的交叉核对。未展开第三方仓库、运行时反射或实际模型行为。目录外的建议只是关联消费者处理边界，本阶段未执行。

## 文件级清单与净减明细

F 编号是本报告内的源文件定位符，路径相对 `src/anthill/case/`。行数为当前物理行。净减为设计估算中值，已扣除原地复用所需修改。一个文件可含多种处置，按下表和后附符号表的最小粒度执行。

|编号|文件|现有行|净减|处置组合|直接消费链或使用边界|
|---|---|---:|---:|---|---|
|F00|`__init__.py`|1|0|RETAIN|Python 导入器|
|F01|`agent_trajectory.py`|131|0|RETAIN|离线轨迹导出命令|
|F02|`application.py`|883|28|DELETE/REPLACE/RETAIN|entrypoints、run_ctbench、run_diagnosis|
|F03|`assembly.py`|29|15|REPLACE|application._assemble、VerificationRunner、diagnosis|
|F04|`budget.py`|458|0|RETAIN|三个执行路径、VerificationHost、SQLite|
|F05|`context_pack.py`|807|48|REPLACE/RETAIN|projector.pack、application._context、verifier_pack|
|F06|`diagnosis_graph_export.py`|159|0|RETAIN|离线图导出入口|
|F07|`diagnosis_graph_svg.py`|420|0|RETAIN|diagnosis_graph_export|
|F08|`diagnosis_trace.py`|389|17|REPLACE/RETAIN|DiagnosisSession、application.recover_diagnosis、脚本|
|F09|`diagnosis_visualization.py`|39|0|RETAIN|图导出消费者|
|F10|`epistemic_history.py`|143|0|RETAIN|HVA 提交、报告准入、恢复|
|F11|`epistemic_recovery.py`|380|16|DELETE/REPLACE/RETAIN|application.recover_diagnosis、图导出|
|F12|`evidence_access.py`|3918|415|DELETE/REPLACE/RETAIN|Scoping、GDA、HVA、history_authority、各准入点|
|F13|`intent.py`|95|35|DELETE/RETAIN|presentation._intent_lines、意图测试|
|F14|`interpretation.py`|1044|25|DELETE/REPLACE/RETAIN|application._start、entrypoints.input、scoping、presentation|
|F15|`inventory.py`|167|12|DELETE/RETAIN|application、策略、适配器|
|F16|`orchestration/__init__.py`|1|0|RETAIN|Python 导入器|
|F17|`orchestration/action_executor.py`|109|12|REPLACE/RETAIN|diagnosis 向 GDA 提供执行回调|
|F18|`orchestration/cognition.py`|686|0|RETAIN|GDA 更新、HVA Claim、恢复与结案|
|F19|`orchestration/context_projector.py`|1246|188|REPLACE/RETAIN|三个角色、Workbench、look/recall|
|F20|`orchestration/decision_admission.py`|744|48|REPLACE/RETAIN|review_native_decision、finalizer|
|F21|`orchestration/diagnosis.py`|327|33|REPLACE/RETAIN|application、真实入口|
|F22|`orchestration/diagnosis_read.py`|209|12|REPLACE/RETAIN|read_coordinator、Scoping/HVA 读取|
|F23|`orchestration/dynamic_scoping.py`|1929|330|REPLACE/RETAIN|_ScopingPass.run、RoleSession、ModelDelivery|
|F24|`orchestration/epistemic_state.py`|132|0|RETAIN|cognition、projector、各类准入与恢复|
|F25|`orchestration/finalizer.py`|143|4|REPLACE/RETAIN|run_diagnosis、终态读取|
|F26|`orchestration/history_authority.py`|508|22|REPLACE/RETAIN|各角色历史、消息、阅读与回放|
|F27|`orchestration/progress.py`|170|116|DELETE/REPLACE/RETAIN|diagnosis、各执行器、finalizer|
|F28|`orchestration/read_coordinator.py`|581|47|REPLACE/RETAIN|GDA 单读与批读、委派读取复用|
|F29|`orchestration/report_admission.py`|869|92|REPLACE/RETAIN|projector、HVA、决策、恢复|
|F30|`orchestration/scoping_runner.py`|2079|356|DELETE/REPLACE/RETAIN|run_diagnosis、GDA 委派、HVA 补问|
|F31|`orchestration/session.py`|480|32|REPLACE/RETAIN|全部编排路径|
|F32|`orchestration/structural_assertions.py`|1662|0|RETAIN|Scoping.prepare_assertions、拓扑提交|
|F33|`orchestration/topology_update.py`|256|0|RETAIN|Scoping.submit_removals、拓扑持久化|
|F34|`orchestration/turn_admission.py`|1672|295|DELETE/REPLACE/RETAIN|supervisor、diagnosis、projector|
|F35|`orchestration/verification_admission.py`|250|9|REPLACE/RETAIN|application._assemble、VerificationHost、读取策略|
|F36|`orchestration/verification_host.py`|347|18|REPLACE/RETAIN|HVA 工作器、嵌套 Scoping、VerificationRunner|
|F37|`orchestration/verification_material.py`|62|0|RETAIN|HVA、观测可见性检查|
|F38|`orchestration/verification_runner.py`|2041|337|REPLACE/RETAIN|GDA.verify、HVA、消息存储、恢复|
|F39|`policies/__init__.py`|1|0|RETAIN|Python 导入器|
|F40|`policies/fault_targets.py`|134|12|DELETE/RETAIN|假设写入、决策和报告准入|
|F41|`policies/permissions.py`|209|0|RETAIN|Gateway、历史重验、读取准入|
|F42|`policies/resolution.py`|242|0|RETAIN|application、入口|
|F43|`ports.py`|158|158|DELETE|未找到 src、scripts 导入|
|F44|`presentation.py`|396|0|RETAIN|entrypoints、finalizer、CTBench 输出|
|F45|`references.py`|164|0|RETAIN|决策、各角色、历史回放|
|F46|`scoping.py`|198|0|RETAIN|application、action_executor、读取|
|F47|`short_references.py`|185|0|RETAIN|模型输入、工具参数、历史交互|
|F48|`sqlite_schema.py`|110|0|RETAIN|SQLiteDomainStore|
|F49|`sqlite_store.py`|929|54|DELETE/REPLACE/RETAIN|application、session、各提交点和离线导出|
|F50|`topology_export.py`|130|0|RETAIN|离线导出命令|

## 逐类、逐函数明细

起止行按 AST 的 class/def 到正文末行，包含嵌套范围，不能把这些行数相加。每行的判断与本文件开头的有效能力、删除损失、复用方案合读。类的处置针对容器本身，方法和内层函数单列。RETAIN 保留该语义，不要求保留今天的文件或函数边界。REPLACE 指替换该定义中的重复路径，专项明确的 DELETE 分支必须消失。

引用位置以 F编号或相对 src/anthill 的路径加行号表示，scripts、tests 从仓库根定位。模块依赖列为源码中的模块路径命中，测试只举最多三个定位点。符号列为静态调用、访问、回调绑定等复核线索，同名属性不据此单独证明运行时对象类型。局部函数限于外层词法范围，通用名称、协议、注册回调和隐式构造优先结合文件消费链理解。无命中不等于无外部使用。

### F00 · `__init__.py`

包标识。保留包边界，无业务状态。

消费链涉及Python 导入器。

RETAIN 模块级内容，无类或函数定义。

### F01 · `agent_trajectory.py`

轨迹提取、排版与导出。删去会丢动作轨迹图。只读，不承担调度，不能用移出目录计算减量。

消费链涉及离线轨迹导出命令。
模块引用可查 `scripts/run_ctbench`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|24–28|`_text`|RETAIN|轨迹提取、排版与导出|F01:36、F01:41、F01:42、F01:53、F01:54、F01:55、F01:57、F01:59、F01:60、F01:61、F01:62、F01:63、F01:67、F01:73、F01:87|
|31–74|`_steps`|RETAIN|轨迹提取、排版与导出|F01:122|
|77–115|`_svg`|RETAIN|轨迹提取、排版与导出|F01:130|
|118–131|`export_agent_trajectory`|RETAIN|轨迹提取、排版与导出|scripts/run_ctbench:356|

### F02 · `application.py`

环境协议、初始化、恢复和最小授权装配。保留清单、用户约束、适配器、恢复和初始化事务。压缩委派装配参数及 Assembly 构造，保留租约签发和失败释放。

消费链涉及entrypoints、run_ctbench、run_diagnosis。
模块引用可查 `entrypoints/bootstrap`、`scripts/run_p3_stabilization_replay`、`scripts/audit_workbench_handoffs`、`scripts/run_ctbench`。
测试可查 `tests/integration/test_c3_report_authority`、`tests/integration/test_r2_incremental_hypothesis`、`tests/integration/test_c1_nested_protocol`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|140–148|`class DiagnosisTopology`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:158|
|142–142|`DiagnosisTopology.lab_name`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:323、639、850、877|
|145–145|`DiagnosisTopology.devices`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:438、575、591、640、746|
|148–148|`DiagnosisTopology.device_capabilities`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:643|
|151–153|`class DiagnosisAdapter`|DELETE|只由本文件未使用的 adapter 类型签名引用|F02:166|
|153–153|`DiagnosisAdapter.device_platforms`|DELETE|去协议占位，保留真实适配器平台事实|仅协议中声明|
|156–174|`class DiagnosisSession`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:168、F02:178、F02:408、F02:565、F02:585、F02:602、F02:743、F02:757、F02:777、F02:874|
|158–158|`DiagnosisSession.topology`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:323、438、575、591、639–643|
|161–161|`DiagnosisSession.snapshot`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:880–882|
|164–164|`DiagnosisSession.inventory_source_ref`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:641|
|166–166|`DiagnosisSession.adapter`|DELETE|实际诊断走 gateway，不删除网络实现及 lab_smoke 入口|未见 Case 协议调用；真实方法仍有消费者|
|168–168|`DiagnosisSession.with_raw_outputs`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:303|
|170–174|`DiagnosisSession.gateway`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:675|
|177–178|`class DiagnosisEnvironment`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:199|
|178–178|`DiagnosisEnvironment.connect`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:303|
|181–883|`class VerificationCaseApplication`|RETAIN|环境协议、初始化、恢复和最小授权装配|entrypoints/bootstrap:74|
|196–261|`VerificationCaseApplication.__init__`|RETAIN|环境协议、初始化、恢复和最小授权装配|宿主类构造|
|263–270|`VerificationCaseApplication.start`|RETAIN|环境协议、初始化、恢复和最小授权装配|entrypoints/cli:226|
|272–373|`VerificationCaseApplication._start`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:265、F02:267|
|375–393|`VerificationCaseApplication.recover_diagnosis`|RETAIN|环境协议、初始化、恢复和最小授权装配|entrypoints/cli:263、scripts/audit_workbench_handoffs:50、scripts/run_p3_stabilization_replay:319|
|383–391|`VerificationCaseApplication.recover_diagnosis.project`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:393|
|403–528|`VerificationCaseApplication._interpret`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:335|
|530–558|`VerificationCaseApplication._contract`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:341|
|560–578|`VerificationCaseApplication._initialize_scope`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:346|
|580–594|`VerificationCaseApplication._initial_topology`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:349|
|596–710|`VerificationCaseApplication._initial_result`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:358|
|714–726|`VerificationCaseApplication._persist_initial`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:647|
|730–741|`VerificationCaseApplication._persist_material`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:684|
|743–752|`VerificationCaseApplication._policy_for`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:765|
|754–769|`VerificationCaseApplication._resolve_policy`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:430、F02:498|
|772–871|`VerificationCaseApplication._assemble`|REPLACE|按文件方案收敛，保留环境协议、初始化、恢复和最小授权装配|F02:680|
|874–883|`VerificationCaseApplication._context`|RETAIN|环境协议、初始化、恢复和最小授权装配|F02:352、diagnosis/hypothesis_verification/planner:352、diagnosis/hypothesis_verification/planner:720|

### F03 · `assembly.py`

装配返回值和可调用类型。Assembly 仅配对 assignment 和 host。去通用类型壳，签发处直接交付绑定的执行依赖；不得新增任务记录，保留权限签发。

消费链涉及application._assemble、VerificationRunner、diagnosis。
模块引用可查 `F02`、`F21`、`F38`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|14–18|`class Assembly`|REPLACE|去配对壳，直接传已有授权与 Host|F02:782、F02:871、F03:28、F38:413|

### F04 · `budget.py`

额度余额、保护、预留、提交和返还。删除会造成并发超支、错退或把无限额当零。授权预算与 Provider 计量是不同约束。

消费链涉及三个执行路径、VerificationHost、SQLite。
模块引用可查 `F49`、`F12`、`F08`、`F02`、`F03`、`F05`、`diagnosis/agents/structured`、`infrastructure/agent_backends/structured_openai`、`F36`、`F23`、`F35`、`F31`、`F21`、`F22`、`F30`、`F28`、`F34`、`F19`。
测试可查 `tests/unit/test_protocol_knowledge`、`tests/unit/test_native_openai_tools`、`tests/unit/test_context_pack`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|6–8|`wire_balance`|RETAIN|保留无限余额表达、稳定键和保护额度|F12:1936、F12:2483、F23:433、F23:485、F28:356、F28:498、F30:715、F34:1424、infrastructure/agent_backends/structured_openai:322、infrastructure/agent_backends/structured_openai:830|
|14–16|`reservation_key`|RETAIN|保留无限余额表达、稳定键和保护额度|F22:31|
|19–22|`protected_resources`|RETAIN|保留无限余额表达、稳定键和保护额度|F02:793、F02:794、F04:30、F19:1244、F21:139、F21:142、F34:1232、F36:105|
|25–41|`set_protected_resources`|RETAIN|保留无限余额表达、稳定键和保护额度|F02:630、F02:634、F02:830、F02:857、F21:143、F21:286、F21:287、F21:306、F21:307、F21:319、F21:320、F36:108|
|45–458|`class BudgetLedger`|RETAIN|校验额度、使用、预留的一致性|F36:281、F02 初始化|
|181–268|`BudgetLedger.__post_init__`|RETAIN|校验额度、使用、预留的一致性|宿主类构造|
|271–300|`BudgetLedger._validate_amounts`|RETAIN|校验额度、使用、预留的一致性|F04:33、F04:198、F04:202、F04:212、F04:214、F04:334、F04:380、F04:412|
|302–320|`BudgetLedger.available`|RETAIN|可预留额度与剩余总额不能混淆|F19.verification_calls、F30.scoping_availability|
|322–328|`BudgetLedger.remaining`|RETAIN|可预留额度与剩余总额不能混淆|F04:319、F04:353|
|330–337|`BudgetLedger.reserve_lease`|RETAIN|先预留防并发超支与租约冒用|F35:129|
|339–357|`BudgetLedger._reserve`|RETAIN|先预留防并发超支与租约冒用|F04:337、F04:381|
|359–381|`BudgetLedger.reserve`|RETAIN|先预留防并发超支与租约冒用|F17.review_scope、F12.dispatch_working_set|
|383–431|`BudgetLedger.commit`|RETAIN|按真实消耗结算和释放余量|F28:381、452|
|433–458|`BudgetLedger.release`|RETAIN|按真实消耗结算和释放余量|F36:98、F12:1942|

### F05 · `context_pack.py`

从共享材料选取可见事实、关系及来源。保留来源排序、冲突组、epoch、主体及能力匹配。复用已筛选的来源索引，消除 pack 与角色投影各自重复求取同一集合的部分。不得把图裁剪当作事实删除。

消费链涉及projector.pack、application._context、verifier_pack。
模块引用可查 `knowledge/protocols`、`knowledge/__init__`、`F02`、`F30`、`F38`、`F19`、`F27`。
测试可查 `tests/unit/test_protocol_knowledge`、`tests/unit/test_context_pack`、`tests/unit/test_p2_hypothesis_lineage`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|63–66|`class ContextPackEvidence`|RETAIN|只接受受限证据读取能力|F05:74、F05:616|
|64–64|`ContextPackEvidence.active_for_case`|RETAIN|只接受受限证据读取能力|F05:125|
|66–66|`ContextPackEvidence.get`|RETAIN|只接受受限证据读取能力|F05:634|
|69–459|`build_context_pack`|REPLACE|在授权快照内复用已筛选来源|F02:700、F19:798、F38:1446|
|150–157|`build_context_pack.source_order`|REPLACE|在授权快照内复用已筛选来源|F05:191|
|245–256|`build_context_pack.evidence_key`|REPLACE|在授权快照内复用已筛选来源|F05:263、F05:273、F05:293|
|258–263|`build_context_pack.fact_rank`|RETAIN|保护来源优先顺序及关系冲突|F05:265|
|462–475|`_has_relation_conflict`|RETAIN|保护来源优先顺序及关系冲突|F05:174、F05:539|
|478–485|`_selection_tokens`|RETAIN|保护来源优先顺序及关系冲突|F05:167、F05:185、F05:224、F05:225、F05:261、F05:536|
|488–576|`_select_relation_groups`|RETAIN|保护来源优先顺序及关系冲突|F05:142|
|579–583|`_observed_command`|RETAIN|从已观测操作和版本匹配|F05:373、F05:589|
|586–594|`_observation_key`|RETAIN|从已观测操作和版本匹配|F05:153、F05:252、F05:364|
|597–598|`_normalized`|RETAIN|从已观测操作和版本匹配|F05:117、F05:121、F05:122、F05:141、F05:145、F05:362、F05:485、F05:665、F05:668、F05:674|
|601–611|`_epoch_match`|RETAIN|从已观测操作和版本匹配|F05:243、F05:288、F05:736、F27:71、F30:279、F30:819、F30:1612|
|614–637|`_select_evidence`|REPLACE|复用同一快照已筛选的证据集|F05:276|
|640–654|`_capability_for`|RETAIN|能力、主体匹配与证据摘要|F05:669、F05:713|
|657–674|`_evidence_matches`|RETAIN|能力、主体匹配与证据摘要|F05:270、F05:289、F05:629|
|677–684|`_subject_parts`|RETAIN|能力、主体匹配与证据摘要|F05:665|
|687–743|`_summarize_evidence`|RETAIN|能力、主体匹配与证据摘要|F05:302|
|746–755|`_shared_source_counts`|RETAIN|共享来源不能误计成独立证据|F05:300、F05:766|
|758–807|`_evidence_lineage`|RETAIN|共享来源不能误计成独立证据|F05:299|

### F06 · `diagnosis_graph_export.py`

一致快照、图序列化及原子写出。删去会失去只读重建和原子输出。不可把导出文件当作第二份权威图。

消费链涉及离线图导出入口。
模块引用可查 `entrypoints/cli`、`F01`、`F50`、`scripts/run_ctbench`。
测试可查 `tests/integration/test_c3_report_authority`、`tests/integration/test_p3_diagnostic_response`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|21–89|`load_snapshot`|RETAIN|一致快照、图序列化及原子写出|F06:111|
|92–100|`export_graphs`|RETAIN|一致快照、图序列化及原子写出|entrypoints/cli:244、entrypoints/cli:256、scripts/run_ctbench:343|
|103–144|`_export_graphs`|RETAIN|一致快照、图序列化及原子写出|F06:98、entrypoints/cli:231、entrypoints/cli:257|
|147–148|`serialize`|RETAIN|一致快照、图序列化及原子写出|F01:126、F06:105、F06:122、F06:136、F50:122|
|151–159|`write_atomic`|RETAIN|一致快照、图序列化及原子写出|F01:126、F01:130、F06:105、F06:122、F06:123、F06:134、F50:128、F50:129|

### F07 · `diagnosis_graph_svg.py`

SVG 安全转义、层次布局与连线。图形渲染无诊断决策权。不能用迁出渲染代码虚报业务减量。

消费链涉及diagnosis_graph_export。
模块引用可查 `F50`、`F06`。
测试可查 `tests/unit/test_diagnosis_visualization`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|45–53|`xml_text`|RETAIN|SVG 安全转义、层次布局与连线|F07:62、F07:413、F07:419、F50:43、F50:47、F50:72|
|56–57|`columns`|RETAIN|SVG 安全转义、层次布局与连线|F07:65、F07:72、F07:80|
|60–83|`wrap`|RETAIN|SVG 安全转义、层次布局与连线|F07:183、F07:185、F07:186、F07:188、F07:227、F50:53、F50:96|
|86–87|`style_for`|RETAIN|SVG 安全转义、层次布局与连线|F07:228、F07:300|
|90–115|`layers`|RETAIN|SVG 安全转义、层次布局与连线|F07:122|
|118–401|`render_svg`|RETAIN|SVG 安全转义、层次布局与连线|F06:121|
|404–405|`port`|RETAIN|SVG 安全转义、层次布局与连线|F07:287、F07:289|
|408–420|`add`|RETAIN|SVG 安全转义、层次布局与连线|F07:244、F07:245、F07:251、F07:264、F07:266、F07:277、F07:278、F07:279、F07:280、F07:281、F07:282、F07:283、F07:302、F07:315、F07:335、F07:338、F07:358、F07:371、F07:373、F07:379、F07:391、F07:394、F07:398|

### F08 · `diagnosis_trace.py`

事件留痕与终态轨迹恢复。保留动作、调用、来源与异常。用 primitive 和已提交消息引用区分执行状态与真实报告，消除无 report_ref 的报告反序列化依赖。

消费链涉及DiagnosisSession、application.recover_diagnosis、脚本。
模块引用可查 `entrypoints/bootstrap`、`entrypoints/cli`、`F01`、`F12`、`F02`、`F31`、`F21`、`F29`、`scripts/run_p3_s5_verification`、`scripts/run_causal_e3_c2_p1`、`scripts/run_ctbench`、`scripts/run_causal_e3_c1_h`、`scripts/run_p2_cognitive_acceptance`、`scripts/prepare_causal_reasoning_e0`、`scripts/run_r2_closure_decisions`。
测试可查 `tests/unit/test_structural_assertion_transactions`、`tests/unit/test_initial_native_delivery_contract`、`tests/unit/test_evidence_access_security`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|22–59|`runtime_source_identity`|RETAIN|事件留痕与终态轨迹恢复|F02:328、scripts/prepare_causal_reasoning_e0:382、scripts/run_causal_e3_c1_h:710、scripts/run_causal_e3_c2_p1:317、scripts/run_causal_e3_c2_p1:337、scripts/run_p2_cognitive_acceptance:354、scripts/run_p3_s5_verification:219、scripts/run_r2_closure_decisions:232|
|62–94|`derive_trace_action_tag`|RETAIN|事件留痕与终态轨迹恢复|F01:69、F08:127|
|97–152|`class DiagnosisTrace`|RETAIN|事件留痕与终态轨迹恢复|F02:305、F29:526|
|98–105|`DiagnosisTrace.__init__`|RETAIN|事件留痕与终态轨迹恢复|宿主类构造|
|107–108|`DiagnosisTrace.record`|RETAIN|事件留痕与终态轨迹恢复|F02:456、662、F38:266|
|110–152|`DiagnosisTrace.append`|RETAIN|事件留痕与终态轨迹恢复|F08:108、F30:708、F38:399、1985、F27:152|
|155–239|`recover_verification_tasks`|REPLACE|按文件方案收敛，保留事件留痕与终态轨迹恢复|F08:381|
|242–389|`recover_diagnosis_trace`|REPLACE|按文件方案收敛，保留事件留痕与终态轨迹恢复|F02:393、entrypoints/cli:271|

### F09 · `diagnosis_visualization.py`

认识图展示裁剪。只影响可读视图，不改变推理关系与归因。

消费链涉及图导出消费者。
模块引用可查 `F06`。
测试可查 `tests/unit/test_diagnosis_visualization`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|3–39|`cognition_svg_view`|RETAIN|认识图展示裁剪|F06:121|

### F10 · `epistemic_history.py`

知识投影摘要、检查点和报告材料有效性。保留知识正文完整性检查能力。integrity_ok 暂无直接调用，不能据此声称恢复已校验摘要。核实恢复端比较再合并。

消费链涉及HVA 提交、报告准入、恢复。
模块引用可查 `F11`、`F31`、`F38`、`F29`。
测试可查 `tests/integration/test_report_admission_replay`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|28–45|`class KnowledgeProjection`|RETAIN|知识投影摘要、检查点和报告材料有效性|F10:53、F31:417、F38:1926|
|34–38|`KnowledgeProjection.capture`|RETAIN|知识投影摘要、检查点和报告材料有效性|F10:44|
|40–45|`KnowledgeProjection.integrity_ok`|RETAIN|知识投影摘要、检查点和报告材料有效性|未见静态引用|
|48–143|`class EpistemicCommit`|RETAIN|知识投影摘要、检查点和报告材料有效性|F11:125、F29:569、F38:1899、F38:1918、F38:1921|
|61–95|`EpistemicCommit.validate_commit`|RETAIN|知识投影摘要、检查点和报告材料有效性|F38:1909|
|96–143|`EpistemicCommit.validate_report_material`|RETAIN|知识投影摘要、检查点和报告材料有效性|F10:89、F29:720|

### F11 · `epistemic_recovery.py`

依据归档重建可用认识。删除孤立的观测进度键。复用运行态的纯版本和适用性判据，保留离线快照解析、拒绝过期及证据闭包。

消费链涉及application.recover_diagnosis、图导出。
模块引用可查 `F02`、`F06`。
测试可查 `tests/integration/test_report_admission_replay`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|46–53|`_observed_material`|DELETE|无消费者的进度键，保留观测摘要与 epoch|未见静态引用|
|56–380|`recover_epistemic_projection`|REPLACE|按文件方案收敛，保留依据归档重建可用认识|F02:386、F06:44|
|172–215|`recover_epistemic_projection.observation_issue`|RETAIN|依据归档重建可用认识|F11:236、F11:261、F11:279、F11:302、F11:346|
|219–241|`recover_epistemic_projection.evidence_issue`|REPLACE|按文件方案收敛，保留依据归档重建可用认识|F11:276、F11:311|
|258–292|`recover_epistemic_projection.raw_material`|RETAIN|依据归档重建可用认识|F11:303、F11:309、F11:366|
|306–315|`recover_epistemic_projection.cognition_material`|REPLACE|按文件方案收敛，保留依据归档重建可用认识|F11:321、F11:325、F11:331、F11:354|
|317–323|`recover_epistemic_projection.hypothesis_report`|REPLACE|按文件方案收敛，保留依据归档重建可用认识|F11:325|

### F12 · `evidence_access.py`

原文交付、恢复、窗口、引证与查询。保留原始字节、回执和检索。只收敛重复准备、身份分支、反馈与重复计量实现，详见专项。

消费链涉及Scoping、GDA、HVA、history_authority、各准入点。
模块引用可查 `F02`、`infrastructure/agent_backends/structured_openai`、`F26`、`F23`、`F31`、`F18`、`F30`、`F32`、`F38`、`F34`、`F19`、`F29`、`F33`、`scripts/run_p3_stabilization_replay`。
测试可查 `tests/unit/test_structural_assertion_transactions`、`tests/unit/test_evidence_access_security`、`tests/unit/test_reference_association_projection`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|90–101|`coverage_principal`|RETAIN|区分角色覆盖与实际接收者回执|F31:208|
|110–125|`projection_basis`|RETAIN|区分角色覆盖与实际接收者回执|F34:1368、F38:673|
|129–161|`class Receipt`|RETAIN|区分角色覆盖与实际接收者回执|F12:164、F12:336、F12:340、F12:350、F12:351、F12:369、F12:387、F12:721、F12:735、F12:797、F12:1250、F12:1275、F12:1290、F12:1340、F12:1766、F12:1827、F12:1833、F12:1837、F12:2908、F12:3022、F12:3463|
|143–147|`Receipt.source`|RETAIN|区分角色覆盖与实际接收者回执|F12:151、F12:154|
|150–151|`Receipt.locator`|RETAIN|区分角色覆盖与实际接收者回执|F12:750、F12:753、F12:772、F12:773、F12:792、F12:845、F12:1368、F12:1467、F12:1470、F12:1475、F12:1481、F12:1534、F12:1542、F12:1654、F12:1849、F12:2054、F12:2055、F12:2057、F12:2060、F12:2061、F12:2063、F12:2157、F12:2905|
|153–154|`Receipt.covers`|DELETE|无调用，覆盖由 _receipt_coverage 等按范围核对|未见静态引用|
|156–161|`Receipt.audit`|RETAIN|区分角色覆盖与实际接收者回执|F12:786、1258、1354、2885、3586|
|164–168|`_retained_span_id`|RETAIN|稳定身份与拓扑来源定位|F12:385|
|171–289|`topology_source_lookup`|RETAIN|稳定身份与拓扑来源定位|F12:1027、F19:147、F29:530|
|192–196|`topology_source_lookup.scan`|RETAIN|稳定身份与拓扑来源定位|F12:275|
|198–213|`topology_source_lookup.capture`|RETAIN|稳定身份与拓扑来源定位|F12:251|
|215–279|`topology_source_lookup.verify`|RETAIN|稳定身份与拓扑来源定位|F12:284|
|281–287|`topology_source_lookup.resolve`|RETAIN|稳定身份与拓扑来源定位|F12:289|
|292–3900|`class EvidenceAccess`|REPLACE|绑定本次授权和窗口账本|F12:1235、F12:1236、F12:1237、F12:3088|
|293–367|`EvidenceAccess.__init__`|REPLACE|绑定本次授权和窗口账本|宿主类构造|
|369–385|`EvidenceAccess._span_identity`|DELETE|删旧 ID 探测与复用，直接用 _retained_span_id|F12:389、F12:1105、F12:1164、F12:1191|
|387–395|`EvidenceAccess._window_evidence_ref`|REPLACE|直接取当前 span 身份，保留冲突拒绝|F12:1343、F12:1664、F12:1848、F12:2455、F12:2886、F12:3031|
|397–401|`EvidenceAccess.spans`|RETAIN|定位已见区间，拒绝越权及过期|F19:829|
|403–404|`EvidenceAccess.has_span`|RETAIN|定位已见区间，拒绝越权及过期|F12:401|
|406–412|`EvidenceAccess.visible_span`|RETAIN|定位已见区间，拒绝越权及过期|F12:404、F12:1006、F38:583、F38:964、F38:1414、F38:1872|
|414–415|`EvidenceAccess._span`|RETAIN|定位已见区间，拒绝越权及过期|F12:410|
|417–444|`EvidenceAccess.resolve_span`|RETAIN|定位已见区间，拒绝越权及过期|F12:415、F12:629、F12:667、F12:717、F12:834、F12:1214、F19:283、F20:136、F26:382、F26:458、F30:804、F33:85、F38:1026|
|446–447|`EvidenceAccess._admits`|RETAIN|定位已见区间，拒绝越权及过期|F12:453、F12:471、F12:2383、F12:3062、F12:3792|
|449–466|`EvidenceAccess._raw_ref`|RETAIN|定位已见区间，拒绝越权及过期|F12:428、F12:611、F12:663、F12:727、F12:837、F12:980、F12:1014、F12:1064、F12:1206、F12:1211、F12:1278、F12:2096、F12:2390、F12:2406、F12:2421、F12:2447、F12:2626、F12:3789、F12:3799、F12:3808、F26:364、F26:452、F26:460、F26:466、F26:474、F30:1306、F30:1324、F30:1333|
|468–485|`EvidenceAccess._route_source`|RETAIN|路由投影必须绑定底层观测和版本|F12:489、F12:497、F12:560|
|487–492|`EvidenceAccess.projection_is_current`|RETAIN|路由投影必须绑定底层观测和版本|F12:3075、F19:724、F30:1440、F30:1622、F31:277、F32:498、F33:76、F38:810、F38:1146|
|494–501|`EvidenceAccess.route_projection_bytes`|RETAIN|路由投影必须绑定底层观测和版本|F38:743|
|503–539|`EvidenceAccess._route_record`|RETAIN|路由投影必须绑定底层观测和版本|F12:579|
|542–550|`EvidenceAccess._route_version`|RETAIN|路由投影必须绑定底层观测和版本|F12:478、F12:510、F12:553、F12:563、F29:707|
|552–553|`EvidenceAccess._route_id`|RETAIN|路由投影必须绑定底层观测和版本|F12:492、F12:524、F12:565|
|555–600|`EvidenceAccess.publish_route_projection`|RETAIN|路由投影必须绑定底层观测和版本|F38:1775|
|593–595|`EvidenceAccess.publish_route_projection.commit`|RETAIN|路由投影必须绑定底层观测和版本|F12:597|
|602–625|`EvidenceAccess.archived_stdout_hint`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F19:400、F19:793、F19:935、F23:805、F23:1789、F30:1733、F34:1478、F34:1497、F38:226、F38:586、F38:610、F38:750、F38:1431、F38:1486、F38:1676|
|627–632|`EvidenceAccess.delivered_span`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F34:1084、F34:1136|
|634–652|`EvidenceAccess._delivered`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F12:442、F12:632、F12:668|
|654–678|`EvidenceAccess.verified_span_source`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F12:1165、F30:805|
|680–701|`EvidenceAccess.span_citation_receipts`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F12:718、F20:150|
|703–710|`EvidenceAccess.complete_stdout_receipts`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F20:257|
|712–719|`EvidenceAccess.citation_receipts`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F18:654、F38:939|
|721–733|`EvidenceAccess._current_receipt_source`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F12:777、F12:848、F12:966、F12:1137、F12:1255、F12:1357、F12:2160|
|735–756|`EvidenceAccess._scan_receipt`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F12:783、F12:1256、F12:2208|
|758–795|`EvidenceAccess.delivered_answer_receipts`|RETAIN|统一有效回执遍历，保留调用方的覆盖要求|F12:800、F12:939、F12:1124、F12:2446、F12:2641、F12:2903、F12:2931、F33:94、F34:1079、F38:1226|
|797–802|`EvidenceAccess.confirmed_stdout_receipt`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F12:811、F19:271、F23:1028、F26:386、F26:463、F30:1565、F30:1631、F32:535、F33:98、F38:1018|
|804–812|`EvidenceAccess.confirmed_stdout_locators`|REPLACE|统一有效回执遍历，保留调用方的覆盖要求|F38:2019|
|814–900|`EvidenceAccess._scoping_assertion_material`|RETAIN|结构证据需已见、可用且定位准确|F12:908、F12:919|
|826–830|`EvidenceAccess._scoping_assertion_material.archive_stamp`|RETAIN|结构证据需已见、可用且定位准确|F12:860、F12:885|
|902–911|`EvidenceAccess.scoping_assertion_windows`|RETAIN|结构证据需已见、可用且定位准确|F32:471、F32:616|
|913–932|`EvidenceAccess.scoping_route_support`|RETAIN|结构证据需已见、可用且定位准确|F32:1311、F32:1629|
|934–955|`EvidenceAccess.raw_cognition_issue`|RETAIN|结构证据需已见、可用且定位准确|F19:294、F38:1033|
|957–971|`EvidenceAccess.topology_receipt_problem`|RETAIN|结构证据需已见、可用且定位准确|F33:106|
|973–996|`EvidenceAccess.stdout_coverage`|REPLACE|按接收方与摘要计算缺口|F30:649、F33:173、F34:1505、F34:1516|
|998–1003|`EvidenceAccess.permits_topology_window`|RETAIN|拓扑可见性不能授予原文|F12:1007、F30:1441、F30:1623、F32:497、F33:77、F33:86|
|1005–1009|`EvidenceAccess.permits_topology_span`|DELETE|无生产调用的转接，保留实际拓扑来源授权|仅测试|
|1011–1021|`EvidenceAccess._topology_capture`|RETAIN|拓扑可见性不能授予原文|F12:1000|
|1023–1024|`EvidenceAccess.topology_raw_observation`|RETAIN|拓扑可见性不能授予原文|F19:273、F38:1020|
|1026–1034|`EvidenceAccess.topology_sources`|RETAIN|拓扑可见性不能授予原文|F12:938、F12:1024、F12:1042|
|1036–1045|`EvidenceAccess.confirmed_topology_fact`|RETAIN|拓扑可见性不能授予原文|F23:1076|
|1047–1116|`EvidenceAccess.quote_span`|RETAIN|精确引文、暂存与原子提交|F12:1205|
|1119–1199|`EvidenceAccess.stage_receipt_span`|RETAIN|精确引文、暂存与原子提交|F12:1209|
|1201–1214|`EvidenceAccess.resolve_anchor_span`|DELETE|无调用的三路分派，底层精确引文和 span 核验保留|未见静态引用|
|1216–1218|`EvidenceAccess.commit_staged_spans`|RETAIN|精确引文、暂存与原子提交|F38:1906|
|1220–1221|`EvidenceAccess.discard_staged_spans`|RETAIN|精确引文、暂存与原子提交|F34:356、F34:726|
|1223–1226|`EvidenceAccess.staged_spans_committed`|DELETE|仅测试使用，保留真实提交与确认，复查测试内模拟|仅测试|
|1229–1231|`EvidenceAccess.raw_bytes`|RETAIN|字节上限与活动窗口身份|F12:1235、F12:1893、F12:2309、infrastructure/agent_backends/structured_openai:844|
|1234–1238|`EvidenceAccess.projection_bytes`|RETAIN|字节上限与活动窗口身份|F12:1417|
|1241–1244|`EvidenceAccess.window_key`|RETAIN|字节上限与活动窗口身份|F12:1737、F12:1738、F12:1745、F12:1751、F12:1811、F12:1885、F12:2132、F12:2256、F12:2303、F38:891、F38:931|
|1246–1248|`EvidenceAccess.raw_turn_capacity`|RETAIN|字节上限与活动窗口身份|F12:1329、F12:2116、F12:3417、F23:1471、F30:1732、F34:1466、F34:1482、F38:601|
|1250–1273|`EvidenceAccess._active_window`|REPLACE|字节上限与活动窗口身份|F12:1376、F12:1493|
|1275–1291|`EvidenceAccess._window_receipt`|REPLACE|字节上限与活动窗口身份|F12:1446、F12:1898、F12:1966、F12:2279、F12:2370|
|1293–1313|`EvidenceAccess._working_piece`|RETAIN|字节上限与活动窗口身份|F12:1503、F12:1597、F12:1636、F12:1688|
|1315–1763|`EvidenceAccess.select_working_set`|REPLACE|合并重复候选准备，保持优先级与容量约束|F23:980、F34:1369、F38:678|
|1340–1343|`EvidenceAccess.select_working_set.links`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1365、F12:1522|
|1345–1354|`EvidenceAccess.select_working_set.reject_window`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1496、F12:1515|
|1356–1360|`EvidenceAccess.select_working_set.require_current`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1491、F12:1513、F12:1525|
|1362–1371|`EvidenceAccess.select_working_set.tier_for`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1464、F12:1517、F12:1528|
|1374–1377|`EvidenceAccess.select_working_set.active_window`|REPLACE|合并重复候选准备，保持优先级与容量约束|F12:1413、F12:1596|
|1530–1540|`EvidenceAccess.select_working_set.rank`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1555、F12:1560、F12:1757|
|1546–1727|`EvidenceAccess.select_working_set.choose`|REPLACE|合并重复候选准备，保持优先级与容量约束|F12:1729、F12:1733、F12:1736、F12:1741|
|1655–1669|`EvidenceAccess.select_working_set.choose.presentation`|RETAIN|合并重复候选准备，保持优先级与容量约束|F12:1671、F12:1690|
|1765–1825|`EvidenceAccess._annotate_window_delivery`|REPLACE|确认前后分账，保留重试和未决范围|F12:1716、F12:1725|
|1827–1831|`EvidenceAccess._historical_ranges`|RETAIN|确认前后分账，保留重试和未决范围|F12:1835|
|1833–1835|`EvidenceAccess._charge_ranges`|RETAIN|确认前后分账，保留重试和未决范围|F12:1462、F12:1617、F12:1643、F12:1703、F12:1913、F12:1968、F12:2281、F12:2911|
|1837–1841|`EvidenceAccess._record_principal_coverage`|RETAIN|确认前后分账，保留重试和未决范围|F12:2039|
|1843–1849|`EvidenceAccess.note_committed_references`|RETAIN|确认前后分账，保留重试和未决范围|F18:685|
|1851–1857|`EvidenceAccess.release_projection`|RETAIN|确认前后分账，保留重试和未决范围|F12:1860、F21:250|
|1859–1865|`EvidenceAccess.release_working_set`|RETAIN|确认前后分账，保留重试和未决范围|F30:552、F30:587、F38:2025|
|1867–1868|`EvidenceAccess._raw_reservation_key`|RETAIN|确认前后分账，保留重试和未决范围|F12:1942、F12:1975、F12:2033|
|1870–1887|`EvidenceAccess.unconfirmed_dispatch_windows`|RETAIN|确认前后分账，保留重试和未决范围|F12:1554、F12:2262、F34:1448|
|1889–1929|`EvidenceAccess.first_delivery_charge`|REPLACE|确认前后分账，保留重试和未决范围|F12:1935、F12:1958|
|1931–1936|`EvidenceAccess.preview_first_delivery_remaining`|REPLACE|确认前后分账，保留重试和未决范围|F34:1411、F38:695|
|1938–1946|`EvidenceAccess.release_raw_dispatch`|RETAIN|确认前后分账，保留重试和未决范围|F12:1854、F12:1957、F12:1978|
|1948–1994|`EvidenceAccess.dispatch_working_set`|REPLACE|确认前后分账，保留重试和未决范围|F23:1006、F34:1648、F38:705|
|1996–2004|`EvidenceAccess.planned_new_handoff`|RETAIN|确认前后分账，保留重试和未决范围|F34:1401|
|2006–2090|`EvidenceAccess.confirm_working_set`|REPLACE|确认前后分账，保留重试和未决范围|F23:1022、F34:997、F38:1203|
|2056–2058|`EvidenceAccess.confirm_working_set.overlaps_range`|RETAIN|确认前后分账，保留重试和未决范围|F12:2059、F12:2062|
|2092–2093|`EvidenceAccess.current_range`|DELETE|无调用的范围转接，保留当前字节校验|未见静态引用|
|2095–2101|`EvidenceAccess._require_current_stdout`|RETAIN|按授权恢复，保留终局单次约束|F12:610、F12:1389、F12:1512、F12:2110、F12:2126、F12:2247、F12:2335、F12:2573|
|2103–2112|`EvidenceAccess.require_confirmed_restore`|RETAIN|按授权恢复，保留终局单次约束|F12:1452、F12:1487、F34:536|
|2114–2142|`EvidenceAccess.settlement_restore_options`|RETAIN|按授权恢复，保留终局单次约束|F12:2366、F34:1380|
|2144–2164|`EvidenceAccess._receipt_coverage`|REPLACE|按流和摘要求并集与未读空洞|F12:706、F12:994、F12:1072、F12:2111、F12:2197、F12:2287、F12:3545、F12:3562|
|2167–2174|`EvidenceAccess.merge_ranges`|RETAIN|按流和摘要求并集与未读空洞|F12:1090、F12:1802、F12:1814、F12:2221、F12:2259、F12:2264、F12:2285、F12:3551、F23:1037、F29:652、F34:1393、F34:1528|
|2177–2191|`EvidenceAccess._range_gaps`|RETAIN|按流和摘要求并集与未读空洞|F12:699、F12:708、F12:1150、F12:1462、F12:1574、F12:1575、F12:1616、F12:1642、F12:1702、F12:1793、F12:1797、F12:1916、F12:1967、F12:2025、F12:2070、F12:2136、F12:2164、F12:2260、F12:2269、F12:2280、F12:3337、F12:3563|
|2193–2224|`EvidenceAccess._range_feedback`|RETAIN|按流和摘要求并集与未读空洞|F12:2093、F12:3437、F12:3539|
|2227–2235|`EvidenceAccess._wire_archives`|RETAIN|实际发送与材料核对，禁止未发送即确认|F12:2364、F12:2415|
|2237–2325|`EvidenceAccess.observe_stdout_delivery`|REPLACE|实际发送与材料核对，禁止未发送即确认|F34:1570|
|2327–2340|`EvidenceAccess.authorize_observe_stdout`|REPLACE|实际发送与材料核对，禁止未发送即确认|F34:1595|
|2342–2411|`EvidenceAccess.authorize_wire`|REPLACE|实际发送与材料核对，禁止未发送即确认|F23:1147、F34:1594、F38:1304、diagnosis/agents/structured:504、diagnosis/agents/structured:505、infrastructure/agent_backends/structured_openai:536|
|2413–2440|`EvidenceAccess.annotate_wire`|RETAIN|实际发送与材料核对，禁止未发送即确认|F34:1562、F38:514|
|2417–2425|`EvidenceAccess.annotate_wire.describe`|RETAIN|实际发送与材料核对，禁止未发送即确认|F12:2433、F12:2435|
|2442–2466|`EvidenceAccess.delivered_windows`|RETAIN|实际发送与材料核对，禁止未发送即确认|F12:2121、F38:1546|
|2468–2477|`EvidenceAccess._epoch`|RETAIN|保持版本、费用、游标与反馈隔离|F12:441、F12:463、F12:474、F12:664、F12:729、F12:856、F12:988、F12:1015、F12:1042、F12:1067、F12:1283、F12:1390、F12:2099、F12:2480、F12:2570、F12:2645、F12:2711、F12:3024、F12:3042|
|2479–2480|`EvidenceAccess._epoch_snapshot`|RETAIN|保持版本、费用、游标与反馈隔离|F12:688、F12:730、F12:862、F12:1289、F12:2562、F12:2565、F12:2627、F12:2708、F12:3319、F12:3462、F12:3686|
|2482–2483|`EvidenceAccess.remaining`|RETAIN|保持版本、费用、游标与反馈隔离|F12:1945、F12:1993、F12:2579、F12:2613、F12:2621、F12:2623、F12:2636、F12:2649、F12:2666、F12:2681、F12:3638、F12:3688|
|2486–2489|`EvidenceAccess.rejection_code`|RETAIN|保持版本、费用、游标与反馈隔离|F23:1733、F38:1788|
|2492–2497|`EvidenceAccess.exhausted_empty_search`|RETAIN|保持版本、费用、游标与反馈隔离|F17:52、F34:834|
|2500–2501|`EvidenceAccess.has_pending_raw`|RETAIN|保持版本、费用、游标与反馈隔离|F17:56、F34:837|
|2503–2507|`EvidenceAccess.take_feedback`|REPLACE|交付准备只生成一次候选，派发前重验|F17:43、F19:827、F34:1178、F38:641、F38:1468、F38:1787|
|2509–2520|`EvidenceAccess.detach_feedback`|REPLACE|交付准备只生成一次候选，派发前重验|F12:2526、F12:2532、F23:1739、F23:1802、F34:839、F38:1789|
|2522–2536|`EvidenceAccess.prepare_handoff`|REPLACE|交付准备只生成一次候选，派发前重验|F12:1394、F34:1543、F38:588|
|2538–2584|`EvidenceAccess.revalidate_detached`|REPLACE|交付准备只生成一次候选，派发前重验|F23:789、F34:1253、F34:1546、F38:650、F38:660|
|2586–2588|`EvidenceAccess.knows_cursor`|RETAIN|交付准备只生成一次候选，派发前重验|F34:763、F38:1092|
|2590–2591|`EvidenceAccess.cursor_refs`|RETAIN|交付准备只生成一次候选，派发前重验|F23:568|
|2593–2598|`EvidenceAccess.discard_feedback`|RETAIN|交付准备只生成一次候选，派发前重验|F12:3380、F12:3626、F23:1287、F23:1316、F34:1150、F38:615|
|2600–2693|`EvidenceAccess.prepare_delivery`|REPLACE|交付准备只生成一次候选，派发前重验|F12:2575、F34:1246、F38:642|
|2695–2791|`EvidenceAccess._prepare_raw_delivery`|REPLACE|交付准备只生成一次候选，派发前重验|F12:2662|
|2794–2802|`EvidenceAccess._feedback_observation_id`|RETAIN|交付准备只生成一次候选，派发前重验|F12:2557、F12:2704、F12:2928|
|2804–2812|`EvidenceAccess.bind_topology_citation`|RETAIN|只确认真实发送的材料与版本|F30:827、F30:1470|
|2814–2816|`EvidenceAccess.confirm_topology_versions`|RETAIN|只确认真实发送的材料与版本|F12:2845、F12:2847、F23:1025、F34:998、F38:1201|
|2818–2906|`EvidenceAccess.delivered`|REPLACE|只确认真实发送的材料与版本|F12:2012|
|2908–2919|`EvidenceAccess._new_coverage_bytes`|RETAIN|只确认真实发送的材料与版本|F12:2002、F12:2882、F12:3468、F12:3766|
|2921–2933|`EvidenceAccess.delivered_inspected_evidence`|RETAIN|只确认真实发送的材料与版本|F34:1012、F34:1051、F38:1209|
|2935–2988|`EvidenceAccess._recall_page`|RETAIN|按需召回需复查来源、范围和游标|F12:2997、F12:3534|
|2990–3000|`EvidenceAccess._revalidate_recall`|RETAIN|按需召回需复查来源、范围和游标|F12:2349、F12:2660|
|3002–3007|`EvidenceAccess._cursor`|RETAIN|按需召回需复查来源、范围和游标|F12:2982、F12:3137、F12:3194、F12:3212、F12:3297、F12:3860、F12:3862|
|3009–3046|`EvidenceAccess._window`|RETAIN|按需召回需复查来源、范围和游标|F12:3498、F12:3517、F12:3841、F12:3892|
|3048–3077|`EvidenceAccess._resolve_pool_evidence`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:567、F12:1039、F12:1060、F12:2644|
|3061–3068|`EvidenceAccess._resolve_pool_evidence.permitted`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:3072|
|3080–3084|`EvidenceAccess._projected_feedback`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:1237、F12:1419、F12:1922、F12:2828、F12:3088、F12:3756|
|3087–3090|`EvidenceAccess._projection_size`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:1236、F12:1928|
|3092–3115|`EvidenceAccess.require_command_disclosures`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:3096、F12:3115、F26:334、F30:1271|
|3117–3300|`EvidenceAccess._topology`|RETAIN|保留池来源、命令披露与拓扑查询边界|F12:2667、F12:3532|
|3302–3329|`EvidenceAccess._query_stamp`|RETAIN|同查询复用受当前知识和已见范围限制|F12:2612、F12:2665、F12:2684、F12:3406|
|3331–3339|`EvidenceAccess._query_ranges_visible`|RETAIN|同查询复用受当前知识和已见范围限制|F12:1776、F12:2825、F12:3347|
|3341–3359|`EvidenceAccess._reused_query`|RETAIN|同查询复用受当前知识和已见范围限制|F12:3407|
|3361–3706|`EvidenceAccess.execute`|REPLACE|保留检索与真实记账，去派生停滞计算|F12:2528|
|3480–3482|`EvidenceAccess.execute.account`|RETAIN|保留检索与真实记账，去派生停滞计算|F12:3486、F12:3511、F12:3528|
|3620–3621|`EvidenceAccess.execute.commit`|RETAIN|保留检索与真实记账，去派生停滞计算|F12:3624|
|3708–3751|`EvidenceAccess.topology_progress`|REPLACE|用已确认差量做只读统计，保留缓存新鲜度|F12:2668、F12:2848、F12:3763、F23:1026、F23:1050|
|3753–3773|`EvidenceAccess._progress`|REPLACE|用已确认差量做只读统计，保留缓存新鲜度|F12:3691、diagnosis/hypothesis_verification/investigation:71|
|3775–3783|`EvidenceAccess._sources`|RETAIN|原流、扫描额度、恢复字节及错误|F12:2556、F12:2701、F12:3318、F12:3405|
|3785–3808|`EvidenceAccess._select_stream`|RETAIN|原流、扫描额度、恢复字节及错误|F12:3780|
|3811–3813|`EvidenceAccess._restore_near_match`|RETAIN|原流、扫描额度、恢复字节及错误|F12:2785、F12:3855|
|3815–3900|`EvidenceAccess._read`|RETAIN|原流、扫描额度、恢复字节及错误|F12:3527、network/raw_outputs:183、network/raw_outputs:190、network/raw_outputs:206|
|3822–3825|`EvidenceAccess._read.read`|RETAIN|原流、扫描额度、恢复字节及错误|F12:3887、F12:3889、F12:3891|
|3903–3904|`_substantive_text`|RETAIN|原流、扫描额度、恢复字节及错误|F12:1055、F12:1184、F12:1661、F12:2001、F12:2881、F12:3032、F12:3768|
|3907–3918|`_access_code`|RETAIN|原流、扫描额度、恢复字节及错误|F12:1066、F12:1267、F12:1346、F12:1448、F12:1457、F12:1600、F12:2579、F12:2636、F12:2649、F12:2675、F12:3627|

### F13 · `intent.py`

从 Task 读取已声明意图。保留展示用户意图。删除测试专用的意图构造及级别变更入口，损失仅为无生产接线的便捷 API，不能删任务目标或约束。

消费链涉及presentation._intent_lines、意图测试。
模块引用可查 `F44`、`F05`。
测试可查 `tests/unit/test_network_intent`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|29–56|`derive_network_intents`|RETAIN|从 Task 读取已声明意图|F05:431、F44:175|
|59–81|`propose_inferred_intent`|DELETE|仅测试创建推断意图，保留 contracts.intent 可信来源限制|仅测试|
|84–95|`promote_intent`|DELETE|删除测试用晋升写口，禁止提升为 EXPLICIT 的校验仍保留|仅测试|

### F14 · `interpretation.py`

任务候选、症状与显式约束解析。保留协议域、命名、限制、输出格式和模型补缺。删除严格便捷入口，测试调用 draft_interpretation 后按需 require_goal。删去两个透传方法，直接复用已有 _merge_cli_exclusions，仍对草案和正式解释分别求值。

消费链涉及application._start、entrypoints.input、scoping、presentation。
模块引用可查 `knowledge/protocols`、`knowledge/__init__`、`entrypoints/input`、`F46`、`F02`、`diagnosis/scoping/merge`、`diagnosis/scoping/gaps`、`F42`、`F19`。
测试可查 `tests/unit/test_task_initialization`、`tests/unit/test_protocol_knowledge`、`tests/unit/test_symptom_type`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|387–419|`class UserTaskConstraints`|RETAIN|用户限制与冲突拒绝|F02:759、F14:416、F14:441、F14:446、F14:462、F14:463、F14:468、F14:503、F14:508、F14:967、F14:1001、F42:155、diagnosis/scoping/merge:65、diagnosis/scoping/merge:242、diagnosis/scoping/merge:243、diagnosis/scoping/merge:245、diagnosis/scoping/merge:268|
|416–419|`UserTaskConstraints.no_self_contradiction`|RETAIN|用户限制与冲突拒绝|Pydantic 校验|
|422–458|`class TaskInterpretation`|RETAIN|保留明确任务和已核定症状|F02:412、F02:442、F02:534、F14:512、F14:534、F14:580、diagnosis/scoping/merge:122|
|446–458|`TaskInterpretation.constraints_with_exclusions`|REPLACE|直接用已有 _merge_cli_exclusions|F02:500|
|461–473|`_merge_cli_exclusions`|RETAIN|拒绝范围合并只产候选|F14:458、F14:510|
|476–541|`class TaskInterpretationDraft`|RETAIN|允许解释草案存在缺口|F02:406、F14:544、F14:570、diagnosis/scoping/gaps:82、diagnosis/scoping/merge:100、diagnosis/scoping/merge:118、diagnosis/scoping/merge:171、entrypoints/input:62、entrypoints/input:79|
|508–510|`TaskInterpretationDraft.constraints_with_exclusions`|REPLACE|直接用已有 _merge_cli_exclusions|F02:433|
|512–541|`TaskInterpretationDraft.require_goal`|RETAIN|要求必要目标，保留未决缺口|F02:516、F02:527、F14:596、diagnosis/scoping/merge:179|
|544–577|`draft_interpretation`|RETAIN|要求必要目标，保留未决缺口|F02:291、F14:596、entrypoints/input:75|
|580–596|`interpret_task`|DELETE|仅测试便捷函数，直接 draft_interpretation(...).require_goal()|仅测试|
|599–604|`_sentences`|RETAIN|原始症状、任务限制和对象线索|F14:562、F14:610|
|607–624|`scoping_task_limits`|RETAIN|原始症状、任务限制和对象线索|F19:991|
|627–647|`_symptoms`|RETAIN|原始症状、任务限制和对象线索|F14:563|
|650–657|`_symptom_label`|RETAIN|原始症状、任务限制和对象线索|F14:633|
|660–690|`classify_symptom_type`|RETAIN|原始症状、任务限制和对象线索|F14:644、F14:714|
|693–715|`accept_symptom_type`|RETAIN|原始症状、任务限制和对象线索|diagnosis/scoping/merge:153、diagnosis/scoping/merge:216|
|718–733|`object_hints`|RETAIN|原始症状、任务限制和对象线索|F14:643、F14:777、F14:980|
|736–751|`_unique_objects`|RETAIN|原始症状、任务限制和对象线索|F14:733|
|754–762|`normalize_device_name`|RETAIN|规范设备、提取种子和协议域|F46:33、F46:47、diagnosis/scoping/gaps:98、diagnosis/scoping/gaps:101、diagnosis/scoping/gaps:112|
|765–782|`extract_seeds`|RETAIN|规范设备、提取种子和协议域|F02:555、F46:41、diagnosis/scoping/gaps:113|
|785–834|`infer_protocol_domains`|RETAIN|规范设备、提取种子和协议域|F46:35、diagnosis/scoping/gaps:124|
|837–912|`_output_spec`|RETAIN|保留用户输出要求、限制和报送上下文|F14:564|
|915–932|`_formatting_constraints`|RETAIN|保留用户输出要求、限制和报送上下文|F14:882|
|935–962|`_closed_reason_set`|RETAIN|保留用户输出要求、限制和报送上下文|F14:883|
|965–1007|`_constraints`|RETAIN|保留用户输出要求、限制和报送上下文|F14:566|
|1010–1030|`_reported_context`|RETAIN|保留用户输出要求、限制和报送上下文|F14:575|
|1033–1044|`_context_kind`|RETAIN|保留用户输出要求、限制和报送上下文|F14:1020|

### F15 · `inventory.py`

可信库存、别名及有效期。删除无引用的成员检查和能力取值便捷方法。能力表、UNKNOWN 语义和可信来源均保留。

消费链涉及application、策略、适配器。
模块引用可查 `network/topology_query`、`F49`、`F02`、`F31`、`F21`、`F30`。
测试可查 `tests/unit/test_topology_query`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|36–41|`class DeviceCapabilityApplicability`|RETAIN|可信库存、别名及有效期|F15:85、F15:112、F15:117、F15:118、F15:128、F15:146、F15:150、F30:1849|
|44–60|`class EndpointAlias`|RETAIN|可信库存、别名及有效期|F15:84、F15:127|
|57–60|`EndpointAlias.ordered_validity`|RETAIN|可信库存、别名及有效期|Pydantic 校验|
|63–118|`class AttestedInventory`|RETAIN|可信库存、别名及有效期|F15:130、F15:152、F21:86、F31:93、F49:853、F49:858、F49:860、F49:865、F49:867、network/topology_query:416|
|90–103|`AttestedInventory.canonical_device_names`|RETAIN|可信库存、别名及有效期|Pydantic 校验|
|105–108|`AttestedInventory.mentions`|DELETE|无读取者的成员检查，保留清单身份和别名验证|未见静态引用|
|110–118|`AttestedInventory.capability_applicability`|DELETE|无生产调用，保留能力表和 UNKNOWN 语义|未见静态引用|
|121–159|`attested_inventory`|RETAIN|可信库存、别名及有效期|F02:638|

### F16 · `orchestration/__init__.py`

编排包标识。不创建调度主体。

消费链涉及Python 导入器。

RETAIN 模块级内容，无类或函数定义。

### F17 · `orchestration/action_executor.py`

执行 look、Skill 与范围修订。保留实际失败、真实执行结果和范围修订。去掉纯统计用的重复进度传递，调用 session 和 access 已有入口。

消费链涉及diagnosis 向 GDA 提供执行回调。
模块引用可查 `F21`、`F34`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|28–109|`class DiagnosisActionExecutor`|REPLACE|按文件方案收敛，保留执行 look、Skill 与范围修订|F21:215、F34:742|
|32–61|`DiagnosisActionExecutor.inspect_evidence`|REPLACE|按文件方案收敛，保留执行 look、Skill 与范围修订|F21:241、F34:833|
|63–75|`DiagnosisActionExecutor.execute_load_skill`|REPLACE|按文件方案收敛，保留执行 look、Skill 与范围修订|F21:240、F34:824|
|77–109|`DiagnosisActionExecutor.review_scope`|REPLACE|按文件方案收敛，保留执行 look、Skill 与范围修订|F21:237|
|97–99|`DiagnosisActionExecutor.review_scope.persist_scope`|RETAIN|执行 look、Skill 与范围修订|F17:102|

### F18 · `orchestration/cognition.py`

E–C–H 版本、图视图与原子写入。写权限、版本固定、关系端点、依据闭包和幂等均有直接损失。视图裁剪和写入校验不能相互替代。

消费链涉及GDA 更新、HVA Claim、恢复与结案。
模块引用可查 `F10`、`F11`、`F20`、`F38`、`F34`、`F19`、`F29`。
测试可查 `tests/integration/test_c5_harness`、`tests/integration/test_p3_recorded_response`、`tests/integration/test_p3_s5_verification`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|47–50|`_project_relations`|RETAIN|稳定标识、版本信息和实际交付|F18:242、F18:323|
|53–55|`_allocate_ref`|RETAIN|稳定标识、版本信息和实际交付|F18:373|
|58–59|`topology_ref`|RETAIN|稳定标识、版本信息和实际交付|F10:120、F11:307、F18:114、F18:229、F18:259、F18:297、F18:396、F18:603、F19:260、F19:612、F20:117、F20:685、F20:697、F29:426、F29:460、F29:632、F29:721、F29:726、F38:937、F38:944、F38:1007|
|62–63|`evidence_pin`|RETAIN|稳定标识、版本信息和实际交付|F10:142、F11:314、F19:296、F20:163、F29:690、F38:1035|
|66–76|`note_cognition_delivery`|RETAIN|稳定标识、版本信息和实际交付|F34:941、F34:1133、F38:1151|
|79–83|`material_binding`|RETAIN|稳定标识、版本信息和实际交付|F18:91、F29:251、F29:384|
|86–91|`_versions`|RETAIN|依据闭包有界，循环不能自证|F18:95|
|94–95|`_current`|RETAIN|依据闭包有界，循环不能自证|F18:109、F18:110、F18:125、F18:195、F18:196、F18:219、F18:221、F18:292、diagnosis/hypothesis_verification/planner:451、diagnosis/hypothesis_verification/planner:664|
|98–118|`_grounded`|RETAIN|依据闭包有界，循环不能自证|F18:169、F18:597|
|121–126|`_valid_relations`|RETAIN|依据闭包有界，循环不能自证|F18:168、F18:597|
|129–150|`_with_evaluation_grounds`|RETAIN|保留多方评价与实际证据方向|F18:240|
|153–334|`cognition_view`|RETAIN|保留多方评价与实际证据方向|F11:325、F19:321、F19:593、F38:1525|
|337–609|`stage_cognition`|RETAIN|校验写入端点、角色及已见版本|F18:641|
|364–374|`stage_cognition.allocate`|RETAIN|校验写入端点、角色及已见版本|F18:447、F18:506|
|376–384|`stage_cognition.claim_ref`|RETAIN|校验写入端点、角色及已见版本|F18:387、F18:511|
|386–388|`stage_cognition.claim_pin`|RETAIN|校验写入端点、角色及已见版本|F18:393、F18:413、F18:530|
|390–398|`stage_cognition.source`|RETAIN|校验写入端点、角色及已见版本|F18:460、F18:488、F18:532、F18:556|
|400–416|`stage_cognition.target`|RETAIN|校验写入端点、角色及已见版本|F18:463、F18:489、F18:562|
|418–425|`stage_cognition.grounds`|RETAIN|校验写入端点、角色及已见版本|F18:458、F18:498、F18:552|
|427–443|`stage_cognition.add_hypothesis`|RETAIN|候选可未评估，归因对象合法|F18:448、F18:487|
|612–613|`_request_digest`|RETAIN|真实动作幂等与原子提交|F18:586、F18:636|
|616–686|`commit_cognition`|RETAIN|真实动作幂等与原子提交|F34:192、F38:1050|
|677–679|`commit_cognition.persist`|RETAIN|真实动作幂等与原子提交|F18:681|

### F19 · `orchestration/context_projector.py`

授权视图、图投影、报告披露和历史定位。压缩重复选材和历史构造，保留查询与来源重验。消除对连续停滞指标的模型输入依赖。

消费链涉及三个角色、Workbench、look/recall。
模块引用可查 `F26`、`F25`、`F21`、`F30`、`F38`、`F34`。
测试可查 `tests/integration/test_rca_hva_admission`、`tests/integration/test_direct_conclude_e2e`、`tests/integration/test_task_relative_scoping_projection`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|77–117|`require_shareable_report_wire`|RETAIN|按实际 wire 核验报告可披露性|F19:314、F26:436、F38:1294|
|85–89|`require_shareable_report_wire.include`|RETAIN|按实际 wire 核验报告可披露性|F19:92、F19:96、F19:99、F19:103|
|91–96|`require_shareable_report_wire.include_feedback`|RETAIN|按实际 wire 核验报告可披露性|F19:108|
|121–124|`class ScopingContext`|RETAIN|持有视图所需引用|F19:130、F21:152|
|128–1246|`class DiagnosisContextProjector`|REPLACE|持有视图所需引用|F19:421、F19:424、F21:151、F25:24、F30:202、F34:112、F38:179|
|138–154|`DiagnosisContextProjector.topology_sources`|RETAIN|授权结构、路径查询和缓存有效期|F19:180、F19:727|
|156–181|`DiagnosisContextProjector.structural_projection`|RETAIN|授权结构、路径查询和缓存有效期|F19:184、F19:261、F19:498、F19:728、F19:1109、F21:154、F30:1655、F38:1369、F38:1456|
|183–184|`DiagnosisContextProjector.read_relation_projection`|RETAIN|授权结构、路径查询和缓存有效期|F19:227、F21:145、F21:205、F34:1603|
|186–217|`DiagnosisContextProjector.topology_query_stamp`|RETAIN|授权结构、路径查询和缓存有效期|F12:3310、F12:3314、F21:212、F30:465、F38:493|
|219–233|`DiagnosisContextProjector.query_path`|RETAIN|授权结构、路径查询和缓存有效期|F21:205|
|235–238|`DiagnosisContextProjector.current_path_evidence`|RETAIN|授权结构、路径查询和缓存有效期|F19:231、F30:1650、F38:1362|
|240–253|`DiagnosisContextProjector.current_epistemic`|REPLACE|复用认识和证据绑定，保留当前版本|F19:672、F34:429|
|255–256|`DiagnosisContextProjector.supervisor_pack`|REPLACE|复用认识和证据绑定，保留当前版本|F21:228|
|258–296|`DiagnosisContextProjector.cognition_material`|REPLACE|复用认识和证据绑定，保留当前版本|F19:306、F19:311、F19:314、F19:322、F19:377、F19:540、F19:544、F19:594、F19:1137、F19:1141、F19:1169|
|298–308|`DiagnosisContextProjector.hypothesis_report`|REPLACE|复用认识和证据绑定，保留当前版本|F19:323、F19:595|
|310–311|`DiagnosisContextProjector.can_disclose_report`|RETAIN|展示与发送前核验不是同一次授权|F19:301、F19:539、F19:1188、F21:236、F34:1096|
|313–314|`DiagnosisContextProjector.authorize_report_wire`|RETAIN|展示与发送前核验不是同一次授权|F34:1592|
|316–324|`DiagnosisContextProjector.cognition_graph`|RETAIN|展示与发送前核验不是同一次授权|F19:244、F19:256|
|326–331|`DiagnosisContextProjector._recall_hypothesis`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F19:554、F19:600|
|333–349|`DiagnosisContextProjector._recall_producing_batch`|RETAIN|复用召回材料定位，仍逐项核对交付与现权|F19:372、F19:566|
|351–382|`DiagnosisContextProjector._recall_claim_permitted`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F19:579、F19:602|
|384–402|`DiagnosisContextProjector._recall_observation`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F19:486、F19:494|
|405–425|`DiagnosisContextProjector._interaction_selectors`|RETAIN|复用召回材料定位，仍逐项核对交付与现权|F19:421、F19:424、F19:448、F19:463|
|427–473|`DiagnosisContextProjector._recall_interactions`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F19:524、F19:527|
|475–529|`DiagnosisContextProjector.recall_rows`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F12:2202、F12:2629、F12:2939、F12:2941、F19:962、F21:211|
|482–483|`DiagnosisContextProjector.recall_rows.put`|RETAIN|复用召回材料定位，仍逐项核对交付与现权|F19:487、F19:491、F19:495、F19:518、F19:522、F19:525、F19:528|
|531–620|`DiagnosisContextProjector._recall_cognition`|REPLACE|复用召回材料定位，仍逐项核对交付与现权|F19:522、F19:620|
|622–650|`DiagnosisContextProjector.exact_replay_commands`|RETAIN|命令清单与实际可用能力|F21:209、F30:462、F38:488|
|652–968|`DiagnosisContextProjector.pack`|REPLACE|减少多次 pack 和重复裁剪，Workbench 最后排版|F19:256|
|750–767|`DiagnosisContextProjector.pack.context_material_visible`|RETAIN|减少多次 pack 和重复裁剪，Workbench 最后排版|F19:821|
|971–998|`DiagnosisContextProjector.scoping_model_input`|REPLACE|减少多次 pack 和重复裁剪，Workbench 最后排版|F30:1802|
|1000–1012|`DiagnosisContextProjector.decision_input`|REPLACE|减少多次 pack 和重复裁剪，Workbench 最后排版|F19:1051|
|1014–1029|`DiagnosisContextProjector.initial_handoff`|RETAIN|减少多次 pack 和重复裁剪，Workbench 最后排版|F19:1081、F34:969、F34:1588、F34:1626|
|1031–1192|`DiagnosisContextProjector.model_input`|REPLACE|减少多次 pack 和重复裁剪，Workbench 最后排版|F21:280|
|1194–1199|`DiagnosisContextProjector.investigation_progress`|REPLACE|只保留交付未决事实|F19:1191、F34:1408|
|1201–1239|`DiagnosisContextProjector.action_availability`|REPLACE|与执行侧共享硬资源事实，菜单不能授予执行权|F19:1190|
|1241–1246|`DiagnosisContextProjector.verification_calls`|REPLACE|与执行侧共享硬资源事实，菜单不能授予执行权|F19:1228|

### F20 · `orchestration/decision_admission.py`

决策依据、配置锚点和最终答复准入。复用版本解析、错误归集及证据绑定，保留完整与部分结案的不同判据和配置领域解析。

消费链涉及review_native_decision、finalizer。
模块引用可查 `F34`、`F19`。
测试可查 `tests/unit/test_configuration_anchor_contract`、`tests/integration/test_p3_recorded_response`、`tests/integration/test_report_admission_replay`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|49–57|`evidence_version`|REPLACE|复用精确版本与已交付依据解析|F19:1006、F19:1051、F34:152、F34:392、F34:789、F34:1210|
|60–75|`bind_source`|REPLACE|复用精确版本与已交付依据解析|F20:148、F20:165|
|78–188|`bind_decision_basis`|REPLACE|复用精确版本与已交付依据解析|F20:322、F20:539、F20:655、F20:699|
|191–208|`_index_cited_claims`|RETAIN|已引用 Claim 的闭包不能按文本匹配|F20:739|
|211–216|`config_object_matches`|RETAIN|配置对象、完整视图、命令族及反例|F20:399、F20:420|
|225–316|`bind_missing_entry`|RETAIN|配置对象、完整视图、命令族及反例|F20:355|
|230–232|`bind_missing_entry.issue`|RETAIN|配置对象、完整视图、命令族及反例|F20:241、F20:249、F20:259、F20:276、F20:279、F20:296、F20:301、F20:304、F20:314|
|319–455|`bind_response_anchor`|REPLACE|复用已核实来源，保留锚点与归因限制|F20:571|
|458–744|`admit_response`|REPLACE|统一字段错误与引用查找，分别核对各类出口|F34:254|
|473–478|`admit_response.error`|REPLACE|统一字段错误与引用查找，分别核对各类出口|F20:496、F20:500、F20:515、F20:522、F20:529、F20:532、F20:578、F20:588、F20:592、F20:610、F20:616、F20:625、F20:632、F20:639、F20:642、F20:650、F20:662、F20:682、F20:689|
|480–516|`admit_response.check`|REPLACE|统一字段错误与引用查找，分别核对各类出口|F20:539、F20:569、F20:570、F20:574、F20:596、F20:655、F20:699|
|518–534|`admit_response.hypothesis`|REPLACE|统一字段错误与引用查找，分别核对各类出口|F20:566、F20:622、F20:647、F20:668|
|536–542|`admit_response.citations`|REPLACE|统一字段错误与引用查找，分别核对各类出口|F20:558、F20:653、F20:665|

### F21 · `orchestration/diagnosis.py`

创建一次 Case 执行上下文并串行等待。保留启动、完整性交接、中断和终态。合并参数转发及旧进度注入，不再装配独立停滞跟踪主体。

消费链涉及application、真实入口。
模块引用可查 `F02`、`diagnosis/agents/native_tools`、`F36`、`F31`、`F30`、`F38`、`F28`、`F34`。
测试可查 `tests/unit/test_hypothesis_fault_target_admission`、`tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/unit/test_diagnosis_read_reuse`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|72–327|`run_diagnosis`|REPLACE|按文件方案收敛，保留创建一次 Case 执行上下文并串行等待|F02:663|
|138–139|`run_diagnosis.settlement_calls`|RETAIN|创建一次 Case 执行上下文并串行等待|F21:188、F21:271|
|141–144|`run_diagnosis.begin_settlement`|RETAIN|创建一次 Case 执行上下文并串行等待|F21:272|
|226–228|`run_diagnosis.prepare_diagnosis_input`|REPLACE|按文件方案收敛，保留创建一次 Case 执行上下文并串行等待|F21:234|

### F22 · `orchestration/diagnosis_read.py`

读取规范化、命令与授权绑定。共享相同的目标及版本绑定，区分 CLI 与结构化请求，保留真实读取和 AFI 唯一性。

消费链涉及read_coordinator、Scoping/HVA 读取。
模块引用可查 `diagnosis/agents/native_tools`、`F36`、`F31`、`F30`、`F38`、`F28`、`F34`。
测试可查 `tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/unit/test_diagnosis_read_reuse`、`tests/diagnosis/general_diagnosis/test_p0a_direct_read`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|22–59|`class AdmittedDiagnosisRead`|RETAIN|读取规范化、命令与授权绑定|F22:160、F22:173、F22:193、F22:209、F28:134、F28:180、F28:256、F28:260、F28:297、F28:552、F31:117、F31:118|
|30–31|`AdmittedDiagnosisRead.lease`|RETAIN|读取规范化、命令与授权绑定|F28:381、452|
|33–59|`AdmittedDiagnosisRead.execute`|RETAIN|读取规范化、命令与授权绑定|F28:373|
|62–65|`class DiagnosisReadAlreadyObserved`|RETAIN|读取规范化、命令与授权绑定|F28:287、F34:705|
|63–65|`DiagnosisReadAlreadyObserved.__init__`|RETAIN|读取规范化、命令与授权绑定|宿主类构造|
|68–80|`reusable_read_feedback`|RETAIN|读取规范化、命令与授权绑定|F28:216、F28:277|
|83–94|`unique_afi_from_prefix`|RETAIN|读取规范化、命令与授权绑定|F22:99|
|97–104|`bind_unique_afi`|RETAIN|读取规范化、命令与授权绑定|F22:110、F36:215|
|107–113|`diagnosis_read_request`|RETAIN|读取规范化、命令与授权绑定|F22:166、F38:1115、diagnosis/agents/native_tools:332|
|116–145|`bind_read_hypotheses`|REPLACE|按文件方案收敛，保留读取规范化、命令与授权绑定|F22:163、F22:197、F38:1103|
|148–173|`admit_diagnosis_read`|REPLACE|按文件方案收敛，保留读取规范化、命令与授权绑定|F28:144、F38:1629|
|176–179|`diagnosis_read_key`|RETAIN|读取规范化、命令与授权绑定|F28:118、F28:214、F28:224、F28:262、F28:519、F30:1573、F38:1344、F38:1644、F38:1852、F38:1886|
|182–209|`admit_cli_read`|REPLACE|按文件方案收敛，保留读取规范化、命令与授权绑定|F28:183、F38:1617|

### F23 · `orchestration/dynamic_scoping.py`

Scoping 单轮模型、工具、交接与收据。删除连续无进展累计及专用比较。合并模型准备、记录和确认的重复骨架。保留拓扑提交、纠错、真实收尾和交接差异。

消费链涉及_ScopingPass.run、RoleSession、ModelDelivery。
模块引用可查 `entrypoints/bootstrap`、`F02`、`F21`、`F30`、`F28`、`scripts/run_p3_stabilization_replay`、`scripts/run_ctbench`、`scripts/run_p2_cognitive_acceptance`、`scripts/audit_workbench_replay`、`scripts/run_r2_closure_decisions`。
测试可查 `tests/unit/test_initial_native_delivery_contract`、`tests/unit/test_dynamic_scoping`、`tests/integration/test_c3_report_authority`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|94–104|`_scoping_issue`|RETAIN|可纠正的结构错误与已存在解析结果|F23:541、F23:1317、F23:1401、F23:1680、F23:1706、F23:1725、F23:1727、F23:1738、F23:1751、F23:1764、F23:1771|
|107–120|`_assertion_rejection`|RETAIN|可纠正的结构错误与已存在解析结果|F23:1604|
|123–152|`_invalid_assertion`|RETAIN|可纠正的结构错误与已存在解析结果|F23:1542|
|155–198|`_present_parser_updates`|RETAIN|可纠正的结构错误与已存在解析结果|F23:824|
|159–169|`_present_parser_updates.derived_here`|RETAIN|可纠正的结构错误与已存在解析结果|F23:185、F23:187|
|201–207|`_issue_code`|RETAIN|可纠正的结构错误与已存在解析结果|F23:1772、F23:1841|
|211–246|`class ScopingLimits`|RETAIN|保留真实预算、超时和交接容量|F23:249、F23:251、F23:255|
|233–246|`ScopingLimits.__post_init__`|RETAIN|保留真实预算、超时和交接容量|宿主类构造|
|261–273|`scoping_archive_record_limit`|RETAIN|保留真实预算、超时和交接容量|F23:434|
|287–298|`_return_only_input`|RETAIN|保留真实预算、超时和交接容量|F23:608、F23:1140|
|301–337|`_handoff_evidence_card`|RETAIN|保留已见来源、连接结构和撤销说明|F23:986|
|340–370|`_device_connections`|RETAIN|保留已见来源、连接结构和撤销说明|F23:871|
|347–354|`_device_connections.add`|RETAIN|保留已见来源、连接结构和撤销说明|F23:360、F23:362、F23:365、F23:369|
|373–375|`_removal_rejected`|RETAIN|保留已见来源、连接结构和撤销说明|F23:1456、F23:1670、F23:1688|
|378–1881|`investigate_structure`|REPLACE|直接复用角色会话与原生执行，保留启动/定向差异|F30:510|
|445–447|`investigate_structure.note_archive_failure`|RETAIN|归档失败或来源失效不得静默放行|F23:666、F23:747、F23:1207|
|449–451|`investigate_structure.verify_sources`|REPLACE|归档失败或来源失效不得静默放行|F23:657、F23:1212|
|471–474|`investigate_structure.start_handoff`|RETAIN|真实剩余资源和截止时间|F23:560、F23:1134|
|476–481|`investigate_structure.time_left`|RETAIN|真实剩余资源和截止时间|F23:489、F23:550、F23:593、F23:1113、F23:1136、F23:1280、F23:1293、F23:1343、F23:1516|
|483–489|`investigate_structure.remaining_resources`|RETAIN|真实剩余资源和截止时间|F23:602、F23:876、F23:1130|
|491–516|`investigate_structure.record`|REPLACE|共用实际交互记录，保留工具结果配对|F23:528、F23:693、F23:737、F23:759、F23:1610、F23:1633|
|518–528|`investigate_structure.record_result`|REPLACE|共用实际交互记录，保留工具结果配对|F23:533、F23:1777|
|530–534|`investigate_structure.add_result`|REPLACE|共用实际交互记录，保留工具结果配对|F23:539、F23:1251、F23:1255、F23:1352、F23:1404、F23:1462、F23:1655、F23:1693、F23:1707、F23:1715、F23:1829|
|536–541|`investigate_structure.skip_budget`|RETAIN|实际限额和失败|F23:1481、F23:1741|
|543–1877|`investigate_structure.turn`|REPLACE|去停滞累计，保留原生动作、材料确认与真实资源出口|F23:1414、F23:1415、F23:1469、F23:1476、F23:1477、F23:1483、F23:1488、F23:1514、F23:1664、F23:1666、F23:1698、F23:1702、F23:1722、F23:1723、F23:1730、F23:1734、F23:1735、F23:1748、F23:1754、F23:1879|
|654–661|`investigate_structure.turn.authorize_current`|RETAIN|去停滞累计，保留原生动作、材料确认与真实资源出口|F23:1157|
|685–705|`investigate_structure.turn.receive_response`|REPLACE|复用 ModelDelivery 与实际调用归档|F23:1158、F23:1216|
|707–715|`investigate_structure.turn.validate_history`|RETAIN|复用 ModelDelivery 与实际调用归档|F23:1159|
|717–724|`investigate_structure.turn.current_wire_results`|RETAIN|复用 ModelDelivery 与实际调用归档|F23:713、F23:728、F23:770、F23:781|
|726–770|`investigate_structure.turn.on_sent`|REPLACE|复用 ModelDelivery 与实际调用归档|F23:1158|
|772–995|`investigate_structure.turn.prepare`|REPLACE|合并已选材料装配，保留预算及工具关联|F23:1151|
|869–886|`investigate_structure.turn.prepare.encode`|RETAIN|合并已选材料装配，保留预算及工具关联|F23:888、F23:890、F23:895、F23:924、F23:928、F23:939、F23:955、F23:960、F23:969、F23:979、F23:990、F23:995|
|907–918|`investigate_structure.turn.prepare.show_associations`|RETAIN|合并已选材料装配，保留预算及工具关联|F23:938、F23:941、F23:948、F23:968、F23:973|
|922–974|`investigate_structure.turn.prepare.choose_graph`|RETAIN|有界拓扑展示|F23:977、F23:982|
|944–948|`investigate_structure.turn.prepare.choose_graph.show`|RETAIN|有界拓扑展示|F23:954、F23:959、F23:964、F23:972|
|997–1011|`investigate_structure.turn.dispatch`|RETAIN|有界拓扑展示|F23:1151|
|1013–1108|`investigate_structure.turn.confirm`|REPLACE|回执落在实际发送载荷上|F23:1150|
|1110–1141|`investigate_structure.turn.retry`|REPLACE|复用传输重试，保留收费和上下文复核|F23:1150|
|1143–1147|`investigate_structure.turn.validate_material`|RETAIN|复用传输重试，保留收费和上下文复核|F23:1154|
|1884–1929|`build_scoping_result`|RETAIN|正式交接与执行事实分开|F30:613|

### F24 · `orchestration/epistemic_state.py`

唯一假设历史和认识提交索引。版本、机制版本和评价修订用途不同。删除会导致旧报告跨机制误用，不复制第二份 H。

消费链涉及cognition、projector、各类准入与恢复。
模块引用可查 `F11`、`F31`、`F18`。
测试可查 `tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/integration/test_c5_harness`、`tests/integration/test_p3_recorded_response`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|13–37|`class HypothesisSnapshot`|RETAIN|唯一假设历史和认识提交索引|F24:42、F24:45、F24:59、F24:63、F24:81|
|20–21|`HypothesisSnapshot.ref`|RETAIN|唯一假设历史和认识提交索引|F24:21、F24:68、F24:80、F24:91、F24:106、F24:107、F24:109、F24:112|
|24–25|`HypothesisSnapshot.mechanism`|RETAIN|唯一假设历史和认识提交索引|F24:25、F24:75|
|28–29|`HypothesisSnapshot.fault_targets`|RETAIN|唯一假设历史和认识提交索引|F24:29、F24:76|
|32–33|`HypothesisSnapshot.rationale`|RETAIN|唯一假设历史和认识提交索引|F24:33|
|36–37|`HypothesisSnapshot.evidence_assessment`|RETAIN|唯一假设历史和认识提交索引|F18:277、F19:250、F19:694、F24:37、F24:79|
|41–46|`class _HypothesisTrack`|RETAIN|唯一假设历史和认识提交索引|F24:52、F24:68|
|45–46|`_HypothesisTrack.current`|RETAIN|唯一假设历史和认识提交索引|F24:61、69、120–124|
|49–132|`class EpistemicState`|RETAIN|唯一假设历史和认识提交索引|F11:73、F18:86、F18:94、F18:99、F18:121、F18:154、F18:338、F18:352、F31:104、F31:468|
|50–57|`EpistemicState.__init__`|RETAIN|唯一假设历史和认识提交索引|宿主类构造|
|59–61|`EpistemicState.hypothesis`|RETAIN|唯一假设历史和认识提交索引|F24:21、F24:25、F24:29、F24:33、F24:37、F24:101|
|63–65|`EpistemicState.hypothesis_at`|RETAIN|唯一假设历史和认识提交索引|F19:328|
|67–81|`EpistemicState.record_hypothesis`|RETAIN|唯一假设历史和认识提交索引|F18:443、F24:99|
|83–115|`EpistemicState.record_cognition`|RETAIN|唯一假设历史和认识提交索引|F11:99、F18:596|
|117–128|`EpistemicState.summary`|RETAIN|唯一假设历史和认识提交索引|F11:243、F19.current_epistemic|
|131–132|`EpistemicState.hypothesis_refs`|RETAIN|唯一假设历史和认识提交索引|F34:215、574、581|

### F25 · `orchestration/finalizer.py`

停止快照与结案事务。保留真实停止原因和正式响应互斥。只删与旧进度派生计数的参数依赖。

消费链涉及run_diagnosis、终态读取。
模块引用可查 `F21`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|21–143|`finalize_diagnosis`|REPLACE|按文件方案收敛，保留停止快照与结案事务|F21:288、F21:321|
|38–41|`finalize_diagnosis.persist_stop`|RETAIN|停止快照与结案事务|F25:118|

### F26 · `orchestration/history_authority.py`

发送材料的来源捕获、重验和证明冻结。复用该实现替代启动阶段的重复遍历，新增差异处理已在净额抵扣。保留按接收方核权及来源缺口拒绝。

消费链涉及各角色历史、消息、阅读与回放。
模块引用可查 `F30`、`F38`、`F34`、`F29`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|25–493|`bind_disclosed_sources`|REPLACE|共用来源遍历，不省收件方复核|F30:1007、F34:1601、F38:1307|
|65–97|`bind_disclosed_sources.source`|RETAIN|验证原始出处和披露资格|F26:154、F26:252|
|148–197|`bind_disclosed_sources.scan`|REPLACE|合并重复索引，保留不同 wire 结构|F26:151、F26:196、F26:200、F26:207|
|204–208|`bind_disclosed_sources.argument_pairs`|RETAIN|参数与材料对应，恢复不能越权|F26:215|
|260–261|`bind_disclosed_sources.denied`|RETAIN|参数与材料对应，恢复不能越权|F26:285、F26:293、F26:332、F26:336、F26:345、F26:348、F26:359、F26:362、F26:366、F26:375、F26:384、F26:390、F26:396、F26:403、F26:407、F26:424、F26:426、F26:429、F26:435、F26:448、F26:454、F26:465、F26:473、F26:480|
|263–286|`bind_disclosed_sources.records`|RETAIN|参数与材料对应，恢复不能越权|F26:290、F26:294|
|288–294|`bind_disclosed_sources.snapshot`|RETAIN|参数与材料对应，恢复不能越权|F26:302、F26:335|
|318–441|`bind_disclosed_sources.verify`|REPLACE|按当前权限复核并冻结真实来源|F26:446、F26:492、F26:493|
|443–490|`bind_disclosed_sources.freeze`|REPLACE|按当前权限复核并冻结真实来源|F26:492|
|496–497|`material_digest`|RETAIN|摘要与多来源合并不能掩盖缺口|F26:482、F26:483、F29:312、F29:320、F30:1346、F30:1347|
|500–508|`combine_source_proofs`|RETAIN|摘要与多来源合并不能掩盖缺口|F30:371、F30:942、F34:606、F38:1932|

### F27 · `orchestration/progress.py`

硬停止和事实统计。保留归档失败及真实资源判定、确认未决和原始事件。删除全量上下文差分、停滞状态和同义透传。

消费链涉及diagnosis、各执行器、finalizer。
模块引用可查 `F21`、`F30`、`F17`、`F38`、`F28`、`F34`、`F19`。
测试可查 `tests/integration/test_r2_q37_robustness`、`tests/integration/test_realignment_p4b_execution`、`tests/integration/test_p3_diagnostic_response`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|27–170|`class ProgressAndStallTracker`|REPLACE|按文件方案收敛，保留硬停止和事实统计|F17:30、F19:131、F21:145、F28:99、F30:203、F34:113、F38:173|
|42–98|`ProgressAndStallTracker.trusted_context`|DELETE|删全量集合差分，child_read 直接依据本次已归档变化|F21:154、F27:117、F30:1997、F30:2052|
|101–152|`ProgressAndStallTracker.record_progress`|REPLACE|按文件方案收敛，保留硬停止和事实统计|F17:58、F17:74、F17:86、F17:94、F17:108、F28:572、F30:752、F34:224、F34:932、F34:1022、F34:1437、F38:267、F38:2033|
|154–167|`ProgressAndStallTracker.hard_stop`|RETAIN|硬停止和事实统计|F27:170、F34:782、F34:873|
|169–170|`ProgressAndStallTracker.required_stop`|DELETE|直接绑定 hard_stop，保留真实停止|F21:270|

### F28 · `orchestration/read_coordinator.py`

读取准备、缓存、归档、预算与持久化。合并结构化和 CLI 的共同后半段、简化统计回传。保留缓存资格、网络错误、命令目录和原子提交。

消费链涉及GDA 单读与批读、委派读取复用。
模块引用可查 `F21`、`F30`、`F38`、`F34`。
测试可查 `tests/integration/test_realignment_p2_native_history`、`tests/integration/test_realignment_p3_recall`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|65–75|`_cli_admission_issue`|RETAIN|读取准备、缓存、归档、预算与持久化|F30:1938、F34:676|
|78–92|`_complete_stdout_digest`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:117、F28:528、F30:1751|
|95–581|`class DiagnosisReadCoordinator`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F21:146、F30:204、F34:114、F38:174|
|96–121|`DiagnosisReadCoordinator.__init__`|RETAIN|读取准备、缓存、归档、预算与持久化|宿主类构造|
|123–168|`DiagnosisReadCoordinator.prepare_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F30:1907、F34:571|
|170–194|`DiagnosisReadCoordinator.prepare_cli_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F30:1917、F34:579|
|196–210|`DiagnosisReadCoordinator._observation_is_reusable`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:225|
|212–252|`DiagnosisReadCoordinator.committed_read_feedback`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:278、F38:1649|
|254–293|`DiagnosisReadCoordinator.bind_reusable_read`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:168、F28:194|
|295–537|`DiagnosisReadCoordinator.commit_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F28:559、F30:2000、F38:1751|
|336–340|`DiagnosisReadCoordinator.commit_read.persist_reuse`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:359|
|418–430|`DiagnosisReadCoordinator.commit_read.locate`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:433、F28:435|
|456–463|`DiagnosisReadCoordinator.commit_read.persist_read`|RETAIN|读取准备、缓存、归档、预算与持久化|F28:501|
|539–542|`DiagnosisReadCoordinator.execute_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F21:238|
|544–547|`DiagnosisReadCoordinator.execute_cli_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F21:239|
|549–581|`DiagnosisReadCoordinator._execute_admitted_read`|REPLACE|按文件方案收敛，保留读取准备、缓存、归档、预算与持久化|F28:542、F28:547|

### F29 · `orchestration/report_admission.py`

报告来源、交付、独立性与完整 RCA 准入。同一快照只构造一次消息和事件查找。合并重复查找及无引用报告分支，不合并不同主体的资格判定。

消费链涉及projector、HVA、决策、恢复。
模块引用可查 `F08`、`F10`、`F11`、`diagnosis/general_diagnosis/supervisor`、`diagnosis/hypothesis_verification/agent`、`F26`、`F36`、`F25`、`F20`、`F38`、`F34`、`F19`、`scripts/run_p3_stabilization_replay`、`scripts/run_causal_e3_c1_h`、`scripts/run_p2_cognitive_acceptance`。
测试可查 `tests/integration/test_c3_report_authority`、`tests/integration/test_rca_hva_admission`、`tests/integration/test_r1_cross_scope_authorization`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|27–28|`report_ref`|RETAIN|真实报告与提交引用一一对应|F29:130、F29:364|
|31–51|`report_wire`|RETAIN|真实报告与提交引用一一对应|F19:542、F19:1182、F26:181、F29:75、F29:104、F29:110、F29:220、F38:1184、F38:1299、F38:1523、diagnosis/general_diagnosis/supervisor:137、scripts/run_p2_cognitive_acceptance:516|
|54–71|`committed_report`|REPLACE|单次事务内共用消息读取，状态另行处理|F11:121、F29:95、F29:404、F29:571、F29:776、F38:380、scripts/run_causal_e3_c1_h:689|
|74–75|`report_delivery_digest`|RETAIN|确认摘要与原始事件不能伪造|F29:83、F34:1101|
|78–84|`report_delivery_record_matches`|RETAIN|确认摘要与原始事件不能伪造|F11:89、F29:103、F29:787|
|87–106|`project_report_audit_events`|REPLACE|确认摘要与原始事件不能伪造|F08:333、F25:130、scripts/run_p2_cognitive_acceptance:430|
|109–110|`report_matches_delivery`|RETAIN|确认摘要与原始事件不能伪造|F34:1096、diagnosis/general_diagnosis/supervisor:825|
|113–123|`verification_request`|REPLACE|按事实索引请求与签发记录，保留精确配对|F10:82、F11:137、F29:574、F29:588|
|126–141|`matches_assignment`|RETAIN|按事实索引请求与签发记录，保留精确配对|F10:82、F11:137、F29:574、F36:341|
|144–167|`report_assignment_started`|REPLACE|按事实索引请求与签发记录，保留精确配对|F10:86、F10:90、F11:129、F11:140、F29:575|
|170–178|`report_fingerprint`|RETAIN|保留幂等和真实原生提交识别|F20:725、F29:189、F29:225、F29:433、diagnosis/hypothesis_verification/agent:505|
|181–194|`native_report_action`|RETAIN|保留幂等和真实原生提交识别|F10:83、F11:141、F29:576|
|197–203|`delivered_report_refs`|REPLACE|只索引确认交付的真实报告|F19:83、F19:307、F19:536、F19:1132、F20:671、F25:45、F29:440、F34:1087、scripts/run_p3_stabilization_replay:255|
|206–229|`report_audit`|REPLACE|只索引确认交付的真实报告|F11:368、F25:57|
|232–243|`_current_subject`|RETAIN|版本与适用性独立于可见性|F29:250、F29:581|
|246–256|`report_is_current`|RETAIN|版本与适用性独立于可见性|F11:330、F19:542、F20:679、F25:48、F29:428、F29:446|
|259–364|`require_report_disclosure_sources`|REPLACE|共享来源枚举，按不同接收方分别重验|F29:406、F38:1291|
|267–268|`require_report_disclosure_sources.deny`|RETAIN|共享来源枚举，按不同接收方分别重验|F29:272、F29:276、F29:297、F29:302、F29:306、F29:316、F29:321、F29:324、F29:332、F29:336、F29:344、F29:349、F29:351、F29:358|
|292–362|`require_report_disclosure_sources.check`|RETAIN|共享来源枚举，按不同接收方分别重验|F29:360、F29:364|
|367–409|`report_disclosable`|REPLACE|共享来源枚举，按不同接收方分别重验|F19:114、F19:311、F29:448、F29:736|
|377–395|`report_disclosable.check`|RETAIN|共享来源枚举，按不同接收方分别重验|F29:389、F29:398|
|412–433|`hypothesis_report_pin`|RETAIN|保留评价范围和机制版本|F11:318、F19:303|
|436–449|`applicable_reports`|REPLACE|复用已核验事件集合|F19:1136、F29:760、F38:828|
|452–461|`_is_independent`|RETAIN|独立主体、真实支持和生产端拓扑来源|F29:444、F29:795|
|464–476|`proven_support`|RETAIN|独立主体、真实支持和生产端拓扑来源|F29:824|
|502–541|`_producer_topology`|RETAIN|独立主体、真实支持和生产端拓扑来源|F29:722|
|544–728|`_report_authority`|REPLACE|共用同一快照的事件索引，保留检查点和来源校验|F29:741、F29:806|
|609–620|`_report_authority.producer_observation`|RETAIN|共用同一快照的事件索引，保留检查点和来源校验|F29:662、F29:694、F29:723|
|731–745|`pending_report_disclosable`|REPLACE|复用已有权威判据，不能以可见替代完整 RCA 资格|F19:113、F19:540、F19:1168|
|748–829|`independent_report_gate`|REPLACE|复用已有权威判据，不能以可见替代完整 RCA 资格|F11:353、F19:1140、F25:54、F29:756、F29:840|
|832–869|`require_independent_reports`|REPLACE|复用已有权威判据，不能以可见替代完整 RCA 资格|F20:597、F34:282|

### F30 · `orchestration/scoping_runner.py`

启动与定向 Scoping、权限、读取及提交通信。共用请求来源和交付机制。删除重复历史扫描和专为进度比较产生的状态，保留启动拓扑可见性和精确父授权。

消费链涉及run_diagnosis、GDA 委派、HVA 补问。
模块引用可查 `F21`、`F38`。
测试可查 `tests/integration/test_k5_a_r_handoff`、`tests/integration/test_interaction_c0_native_wire`、`tests/integration/test_task_relative_scoping_projection`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|108–196|`_initial_handoff_refs`|RETAIN|保留拓扑种子、来源和可见边选材|F30:623|
|150–153|`_initial_handoff_refs.take`|RETAIN|保留拓扑种子、来源和可见边选材|F30:166、F30:170、F30:191、F30:195|
|173–181|`_initial_handoff_refs.edge_rank`|RETAIN|保留拓扑种子、来源和可见边选材|F30:189|
|200–382|`class ScopingRunner`|REPLACE|同一角色激活，保留接收方与父授权|F21:156、F30:387、F38:180|
|216–218|`ScopingRunner.__post_init__`|RETAIN|同一角色激活，保留接收方与父授权|宿主类构造|
|220–234|`ScopingRunner.directed_report`|RETAIN|同一角色激活，保留接收方与父授权|F30:736、F34:1619、F38:568、F38:1275|
|236–255|`ScopingRunner.initialize_scoping`|REPLACE|同一角色激活，保留接收方与父授权|F21:164|
|257–261|`ScopingRunner.delegation_source_allowed`|RETAIN|请求来源与空引用合法性|F30:314、F30:318、F34:590|
|263–286|`ScopingRunner.require_request_sources`|RETAIN|请求来源与空引用合法性|F30:314、F30:317、F30:336、F34:589|
|288–306|`ScopingRunner.request_for`|REPLACE|直接使用已提交的 REQUEST，保留父作用域|F30:354、F34:598|
|308–320|`ScopingRunner.delegate_scoping`|REPLACE|直接使用已提交的 REQUEST，保留父作用域|F21:242|
|322–382|`ScopingRunner.discover_for_verification`|REPLACE|直接使用已提交的 REQUEST，保留父作用域|F38:562|
|333–336|`ScopingRunner.discover_for_verification.authorize`|RETAIN|直接使用已提交的 REQUEST，保留父作用域|F30:338、F30:381|
|367–369|`ScopingRunner.discover_for_verification.persist`|RETAIN|直接使用已提交的 REQUEST，保留父作用域|F30:376|
|384–2079|`class _ScopingPass`|REPLACE|只持本次执行依赖，删重复会话和记账装配|F30:255、F30:315、F30:378|
|385–418|`_ScopingPass.__init__`|REPLACE|只持本次执行依赖，删重复会话和记账装配|宿主类构造|
|420–762|`_ScopingPass.run`|REPLACE|只持本次执行依赖，删重复会话和记账装配|F30.initialize_scoping、delegate_scoping、discover_for_verification|
|693–704|`_ScopingPass.run.persist_result`|RETAIN|交接事务及真实回执|F30:724|
|735–737|`_ScopingPass.run.load_report`|RETAIN|交接事务及真实回执|F30:738|
|764–775|`_ScopingPass.validate_directed_wire`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:534、F30:778|
|777–786|`_ScopingPass.confirm_directed_wire`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:535|
|788–791|`_ScopingPass.validate_handoff_sources`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:700、F30:935、F30:957、F30:977|
|793–829|`_ScopingPass._validate_handoff_refs`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:791、F30:880|
|831–929|`_ScopingPass.prepare_initial_handoff`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:532|
|931–946|`_ScopingPass.validate_handoff`|REPLACE|共用交接载荷来源核验，保留具体收件人|F30:531|
|948–957|`_ScopingPass.authorize_directed_report`|RETAIN|交付时重新验证授权|F30:732|
|959–977|`_ScopingPass.authorize_handoff_projection`|RETAIN|交付时重新验证授权|F30:744|
|979–982|`_ScopingPass.parent_budget`|RETAIN|租约计量和上下文有效性|F30:1683、F30:1914、F30:1923|
|984–988|`_ScopingPass.charge_model_call`|RETAIN|租约计量和上下文有效性|F30:528|
|990–1001|`_ScopingPass.check_action_context`|RETAIN|租约计量和上下文有效性|F30:520、F30:768、F30:848、F30:933、F30:1014、F30:1261|
|1003–1026|`_ScopingPass.bind_delegated_history`|REPLACE|通用来源证明加启动专属结构检查|F30:547、F30:1408|
|1013–1015|`_ScopingPass.bind_delegated_history.authorize`|RETAIN|通用来源证明加启动专属结构检查|F30:1025、F30:1026|
|1017–1023|`_ScopingPass.bind_delegated_history.freeze`|RETAIN|通用来源证明加启动专属结构检查|F30:1025|
|1028–1361|`_ScopingPass.bind_history_authority`|REPLACE|通用来源证明加启动专属结构检查|F30:543|
|1049–1107|`_ScopingPass.bind_history_authority.scan`|REPLACE|通用来源证明加启动专属结构检查|F30:1052、F30:1104、F30:1111|
|1113–1164|`_ScopingPass.bind_history_authority.current_material`|REPLACE|通用来源证明加启动专属结构检查|F30:1199、F30:1258、F30:1272|
|1166–1176|`_ScopingPass.bind_history_authority.contains`|RETAIN|通用来源证明加启动专属结构检查|F30:1170、F30:1174、F30:1212、F30:1281|
|1178–1195|`_ScopingPass.bind_history_authority.bind_source`|REPLACE|通用来源证明加启动专属结构检查|F30:1197、F30:1237|
|1232–1238|`_ScopingPass.bind_history_authority.bind_support`|REPLACE|通用来源证明加启动专属结构检查|F30:1241|
|1260–1317|`_ScopingPass.bind_history_authority.validate`|REPLACE|通用来源证明加启动专属结构检查|F30:1320、F30:1359、F30:1360、F30:1361|
|1319–1357|`_ScopingPass.bind_history_authority.freeze`|REPLACE|通用来源证明加启动专属结构检查|F30:1359|
|1363–1389|`_ScopingPass.submit_removals`|RETAIN|撤销和结构补充依据及事务|F30:521|
|1391–1452|`_ScopingPass.committed_removal_feedback`|RETAIN|撤销和结构补充依据及事务|F30:545|
|1412–1446|`_ScopingPass.committed_removal_feedback.authorize`|RETAIN|撤销和结构补充依据及事务|F30:1449、F30:1452|
|1454–1555|`_ScopingPass.prepare_assertions`|RETAIN|撤销和结构补充依据及事务|F30:522|
|1467–1470|`_ScopingPass.prepare_assertions.bind_version`|RETAIN|撤销和结构补充依据及事务|F30:1480|
|1472–1510|`_ScopingPass.prepare_assertions.evaluate`|RETAIN|撤销和结构补充依据及事务|F30:1513、F30:1521、F30:1537|
|1512–1553|`_ScopingPass.prepare_assertions.apply`|RETAIN|撤销和结构补充依据及事务|F30:1555|
|1557–1573|`_ScopingPass.material_identity`|REPLACE|按实际已交付材料取身份，去专用进度键|F30:541、F30:1561、F30:1567|
|1575–1580|`_ScopingPass.semantic_state`|DELETE|只为进度前后比较遍历全图，已有提交结果|F30:540|
|1582–1592|`_ScopingPass.material_refs`|RETAIN|保留授权材料、查询和父边界|F19:447、F30:530、network/path_reconstruction:71、network/path_reconstruction:223、network/path_reconstruction:224、network/path_reconstruction:413|
|1594–1636|`_ScopingPass.delivered_material_observation`|RETAIN|保留授权材料、查询和父边界|F30:571|
|1638–1646|`_ScopingPass.permits_observation`|RETAIN|保留授权材料、查询和父边界|F30:459、F30:466、F30:577、F30:816、F30:974、F30:1009、F30:1126、F30:1141、F30:1163、F30:1341、F30:1374、F30:1426、F30:1476、F30:1585、F30:1601、F30:1656、F30:1746、F30:1888、F30:1998、F30:2053|
|1648–1652|`_ScopingPass.query_path`|RETAIN|保留授权材料、查询和父边界|F30:464|
|1654–1658|`_ScopingPass.relation_projection`|RETAIN|保留授权材料、查询和父边界|F27:53、F30:452、F30:588、F30:799、F30:1009、F30:1143、F30:1344、F30:1366、F30:1461、F30:1470、F30:1650、F30:1805、F30:1998、F30:2039|
|1660–1668|`_ScopingPass.seconds`|RETAIN|保留授权材料、查询和父边界|F30:436、F30:449、F30:525、F30:1651、F30:1713、F30:1911、F30:1920、F30:2001|
|1670–1709|`_ScopingPass.scoping_availability`|REPLACE|复用余额计算，保留父子预留与启动保护|F30:450、F30:524、F30:1717、F30:1723、F30:1731|
|1711–1737|`_ScopingPass.initial_block`|RETAIN|真实资源、足迹、只读目录和审计|F30:504|
|1739–1761|`_ScopingPass.advance_footprint`|RETAIN|真实资源、足迹、只读目录和审计|F30:1375、F30:1479、F30:2004|
|1763–1769|`_ScopingPass.permits_catalog_request`|RETAIN|真实资源、足迹、只读目录和审计|F30:462|
|1771–1778|`_ScopingPass.permits_scope_request`|RETAIN|真实资源、足迹、只读目录和审计|F30:1641、F30:1764、F30:1925|
|1780–1795|`_ScopingPass.audit`|RETAIN|真实资源、足迹、只读目录和审计|F30:497、F30:527、F30:553、F30:745、F30:781|
|1797–1799|`_ScopingPass.prepare_model_pack`|REPLACE|复用角色授权视图，保留选材差异|F30:515|
|1801–1827|`_ScopingPass.model_input`|REPLACE|复用角色授权视图，保留选材差异|F30:516|
|1829–1856|`_ScopingPass.read_operations`|RETAIN|复用角色授权视图，保留选材差异|F30:529、F30:1723、F30:1889、F30:1902|
|1858–1890|`_ScopingPass.child_pack`|REPLACE|复用角色授权视图，保留选材差异|F30:612、F30:1725、F30:1799、F30:1898|
|1892–2059|`_ScopingPass.child_read`|REPLACE|共享读取提交与原文反馈，独立执行父级核权|F30:517|
|1967–1972|`_ScopingPass.child_read.reserve`|RETAIN|先预留后执行，不重复扣款|F30:1988|
|2061–2079|`_ScopingPass.child_load`|RETAIN|技能权限与已交付内容|F30:518|

### F31 · `orchestration/session.py`

Case 状态、角色会话、访问边界和技能。保留当前授权、独立历史及数据库上下文检查。合并同一时点的证据选择和准入材料准备。

消费链涉及全部编排路径。
模块引用可查 `F26`、`F25`、`F21`、`F18`、`F30`、`F32`、`F17`、`F38`、`F28`、`F34`、`F19`、`F27`、`F33`。
测试可查 `tests/unit/test_structural_assertion_transactions`、`tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/integration/test_p27_c2_disclosure`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|73–79|`class _QueryPath`|RETAIN|Case 状态、角色会话、访问边界和技能|F31:184|
|74–79|`_QueryPath.__call__`|RETAIN|Case 状态、角色会话、访问边界和技能|实例调用契约|
|83–480|`class DiagnosisSession`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F21:111|
|136–142|`DiagnosisSession.read_seconds`|RETAIN|Case 状态、角色会话、访问边界和技能|F21:204、F28:559、F30:1662、F38:713|
|144–164|`DiagnosisSession.persist_failure`|RETAIN|Case 状态、角色会话、访问边界和技能|F21:308|
|160–162|`DiagnosisSession.persist_failure.fail`|RETAIN|Case 状态、角色会话、访问边界和技能|F31:164|
|166–170|`DiagnosisSession.persist_budget`|RETAIN|Case 状态、角色会话、访问边界和技能|F12:595、F12:788、F12:896、F12:1116、F12:1273、F12:1946、F12:1994、F12:2045、F12:2218、F12:2619、F12:2692、F12:3621、F12:3680、F17:99、F21:144、F25:40、F25:118、F28:385、F28:463、F30:704、F30:1972、F31:162、F31:205、F34:288、F34:629、F38:344、F38:1910|
|172–216|`DiagnosisSession.local_access`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F21:203、F30:447、F38:433|
|219–222|`DiagnosisSession.active_evidence_ids`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F17:82、F25:94、F38:383、F38:1683|
|224–226|`DiagnosisSession.readable_devices`|RETAIN|Case 状态、角色会话、访问边界和技能|F31:226、F31:230|
|228–239|`DiagnosisSession.delegation_authority`|RETAIN|Case 状态、角色会话、访问边界和技能|F19:1212、F30:259、F30:294、F30:442、F30:1033、F30:1262、F30:1774、F38:183、F38:298|
|241–252|`DiagnosisSession.permits_relation_source`|RETAIN|Case 状态、角色会话、访问边界和技能|F19:153、F19:176、F19:275、F19:284、F19:390、F19:697、F19:747、F20:137、F21:210、F21:213、F27:51、F30:261、F30:1639、F31:272、F31:319、F34:1473、F34:1495、F34:1602|
|254–258|`DiagnosisSession.bind_cognition_version`|RETAIN|Case 状态、角色会话、访问边界和技能|F19:266、F34:198、370|
|260–285|`DiagnosisSession.resolve_general_evidence`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F19:291、F20:141、F20:157、F31:292|
|287–297|`DiagnosisSession.current_general_evidence`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F28:142、F38:293|
|300–309|`DiagnosisSession._pre_policy_view_key`|RETAIN|Case 状态、角色会话、访问边界和技能|F31:318、F31:347|
|311–330|`DiagnosisSession.pre_policy_view_status`|RETAIN|Case 状态、角色会话、访问边界和技能|F31:341、F31:348|
|332–343|`DiagnosisSession.network_view_capabilities`|RETAIN|Case 状态、角色会话、访问边界和技能|F19:889、F19:913、F38:1518|
|345–354|`DiagnosisSession.require_available_network_view`|RETAIN|Case 状态、角色会话、访问边界和技能|F28:167、F30:1812、F30:1841、F38:722、F38:1118、F38:1643|
|356–368|`DiagnosisSession.refresh_projection_evidence`|REPLACE|按文件方案收敛，保留 Case 状态、角色会话、访问边界和技能|F21:227、F30:849、F30:934、F30:1798、F34:190、F34:239、F34:339、F34:391、F34:788、F34:1202、F34:1639、F38:800、F38:1614、F38:1827|
|370–382|`DiagnosisSession.require_current_read_context`|RETAIN|Case 状态、角色会话、访问边界和技能|F18:679、F19:195、F28:337、F28:457、F30:368、F30:696、F30:1969、F31:390、F31:460、F32:604、F33:230、F34:150、F34:622、F38:343、F38:1587、F38:1647、F38:1904|
|384–390|`DiagnosisSession.require_current_model_context`|RETAIN|Case 状态、角色会话、访问边界和技能|F30:335、F30:987、F30:994、F32:358、F34:145、F34:787、F34:994、F34:1204、F34:1646|
|392–449|`DiagnosisSession.load_skill`|RETAIN|Case 状态、角色会话、访问边界和技能|F17:69、F30:2064、F38:1597|
|452–453|`DiagnosisSession.general_actor`|RETAIN|Case 状态、角色会话、访问边界和技能|F21:204、F30:963|
|455–465|`DiagnosisSession.accepted_request`|RETAIN|Case 状态、角色会话、访问边界和技能|F30:310、F38:365|
|467–480|`DiagnosisSession.start`|RETAIN|Case 状态、角色会话、访问边界和技能|F21:150|

### F32 · `orchestration/structural_assertions.py`

结构补充的领域语义、定位及真实材料绑定。逐种保留接口、VRRP、路由上下文、远端身份和来源。删去会把线索升级为事实或拒绝有效结构，不能拿领域分支凑减量。

消费链涉及Scoping.prepare_assertions、拓扑提交。
模块引用可查 `F30`。
测试可查 `tests/unit/test_structural_assertion_transactions`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|62–66|`_failure`|RETAIN|精确可纠正错误及独立分项|F32:434、F32:440、F32:454、F32:465、F32:886、F32:908、F32:934、F32:937、F32:942、F32:954、F32:958、F32:967、F32:994、F32:998、F32:1008、F32:1010、F32:1019、F32:1023、F32:1033、F32:1042、F32:1046、F32:1067、F32:1077、F32:1082、F32:1088、F32:1094、F32:1096、F32:1100、F32:1107、F32:1113、F32:1126、F32:1131、F32:1163、F32:1165、F32:1211、F32:1222、F32:1228、F32:1233、F32:1252、F32:1267、F32:1275、F32:1285、F32:1290、F32:1303、F32:1307、F32:1309、F32:1313、F32:1317、F32:1319、F32:1338、F32:1362、F32:1367、F32:1376、F32:1380、F32:1393、F32:1408、F32:1423、F32:1434、F32:1442、F32:1457、F32:1459、F32:1477、F32:1487、F32:1494、F32:1509、F32:1524、F32:1530、F32:1533、F32:1537、F32:1552、F32:1555、F32:1561、F32:1570、F32:1575、F32:1586、F32:1591|
|98–115|`independent_assertion_parts`|RETAIN|精确可纠正错误及独立分项|F30:1536|
|118–123|`_mac`|RETAIN|MAC、地址和 VRRP 字段身份|F32:168、F32:793、F32:830、F32:1071、F32:1430、F32:1431|
|126–153|`_address_fields`|RETAIN|MAC、地址和 VRRP 字段身份|F32:157、F32:674、F32:1374、F32:1386|
|156–158|`_matches_address`|RETAIN|MAC、地址和 VRRP 字段身份|F32:1402、F32:1404、F32:1420|
|161–181|`_vr_value`|RETAIN|MAC、地址和 VRRP 字段身份|F32:286、F32:297、F32:823、F32:862、F32:979、F32:984、F32:1098、F32:1138|
|184–199|`_citation_segments`|RETAIN|原文区间、对象归属及行定位|F32:715|
|202–203|`_owner`|RETAIN|原文区间、对象归属及行定位|F32:317、F32:397、F32:407、F32:415、F32:438、F32:504、F32:520、F32:521、F32:654、F32:696、F32:735、F32:743、F32:757、F32:771、F32:952、F32:963、F32:1017、F32:1040、F32:1120、F32:1238、F32:1241、F32:1311、F32:1518、F32:1584、F32:1630|
|206–209|`_token`|RETAIN|原文区间、对象归属及行定位|F32:311、F32:313、F32:317、F32:319|
|212–225|`_source_lines`|RETAIN|原文区间、对象归属及行定位|F32:522、F32:1520|
|228–273|`_locator`|RETAIN|原文区间、对象归属及行定位|F32:414|
|276–305|`_vrrp_locator`|RETAIN|路由与实例定位，不能按名称猜测|F32:246、F32:262|
|308–319|`_mentions`|RETAIN|路由与实例定位，不能按名称猜测|F32:522|
|322–323|`_route_label`|RETAIN|路由与实例定位，不能按名称猜测|F32:1300、F32:1528|
|326–341|`_route`|RETAIN|路由与实例定位，不能按名称猜测|F32:1305|
|344–1662|`commit_structural_assertion`|RETAIN|结构提交的角色、设备和来源权限|F30:1474|
|373–380|`commit_structural_assertion.current`|RETAIN|结构提交的角色、设备和来源权限|F32:477、F32:488、F32:579、F32:611|
|382–388|`commit_structural_assertion.real_device`|RETAIN|结构提交的角色、设备和来源权限|F32:397、F32:401、F32:415|
|390–417|`commit_structural_assertion.locate`|RETAIN|结构提交的角色、设备和来源权限|F32:432、F32:446|
|419–429|`commit_structural_assertion.locator_hint`|RETAIN|区分定位缺口与无来源断言|F32:435、F32:455|
|457–465|`commit_structural_assertion.unavailable_source`|RETAIN|区分定位缺口与无来源断言|F32:475、F32:479、F32:485、F32:493、F32:500|
|503–505|`commit_structural_assertion.local_basis`|RETAIN|区分定位缺口与无来源断言|F32:518、F32:1185、F32:1232、F32:1366、F32:1581|
|510–525|`commit_structural_assertion.explicit`|RETAIN|区分定位缺口与无来源断言|F32:1185、F32:1214、F32:1581|
|527–538|`commit_structural_assertion.anchor`|RETAIN|来源覆盖和已解析结构复用|F32:1597|
|542–545|`commit_structural_assertion.source`|RETAIN|来源覆盖和已解析结构复用|F32:1156、F32:1182、F32:1190、F32:1278、F32:1280、F32:1295、F32:1334、F32:1465、F32:1526、F32:1593、F32:1605|
|547–558|`commit_structural_assertion.covered`|RETAIN|来源覆盖和已解析结构复用|F32:586、F32:728、F32:749|
|560–593|`commit_structural_assertion.qualified_parser`|RETAIN|来源覆盖和已解析结构复用|F32:660、F32:678、F32:700、F32:785、F32:859、F32:867、F32:1065、F32:1075、F32:1122、F32:1139、F32:1169、F32:1178、F32:1289、F32:1414、F32:1432、F32:1557|
|595–617|`commit_structural_assertion.check_sources`|RETAIN|来源覆盖和已解析结构复用|F32:685、F32:1626|
|633–641|`commit_structural_assertion.reuse`|RETAIN|来源覆盖和已解析结构复用|F32:662、F32:681|
|688–702|`commit_structural_assertion.cited_interface_state`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:1559|
|704–707|`commit_structural_assertion.reason`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:1188、F32:1210、F32:1266、F32:1590|
|712–718|`commit_structural_assertion.cited_segments`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:721、F32:742|
|720–731|`commit_structural_assertion.linux_fields`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:735、F32:760|
|733–737|`commit_structural_assertion.linux_rows`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:792、F32:1419、F32:1444|
|739–752|`commit_structural_assertion.vrrp_blocks`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:872、F32:903、F32:972、F32:1145、F32:1246|
|754–788|`commit_structural_assertion.cited_default_routes`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:956、F32:1021、F32:1044|
|790–795|`commit_structural_assertion.cited_neighbor_macs`|RETAIN|接口状态、Linux、VRRP 和路由原文语义|F32:965、F32:1026、F32:1070|
|797–811|`commit_structural_assertion.relation_validation`|RETAIN|关系参数与资格|F32:1278、F32:1465|
|813–840|`commit_structural_assertion.relation_parameters`|RETAIN|关系参数与资格|F32:1001、F32:1028、F32:1080|
|842–912|`commit_structural_assertion.resolve_vrrp`|RETAIN|VRRP 实例与地址归属边界|F32:915、F32:923|
|848–851|`commit_structural_assertion.resolve_vrrp.fits`|RETAIN|VRRP 实例与地址归属边界|F32:855|
|948–1012|`commit_structural_assertion.default_gateway`|RETAIN|默认路由、本地出口和邻居证据|F32:1258|
|1014–1035|`commit_structural_assertion.local_default_egress`|RETAIN|默认路由、本地出口和邻居证据|F32:1260|
|1037–1084|`commit_structural_assertion.remote_next_hop`|RETAIN|默认路由、本地出口和邻居证据|F32:1262|
|1086–1171|`commit_structural_assertion.vr_instance`|RETAIN|实例身份与关系端点|F32:1201|
|1173–1190|`commit_structural_assertion.ensure`|RETAIN|实例身份与关系端点|F32:1226、F32:1331|
|1208–1222|`commit_structural_assertion.link_issue`|RETAIN|连接证据和远端身份冲突|F32:1269、F32:1292|
|1341–1357|`commit_structural_assertion.complete_address_capture`|RETAIN|完整地址与具体字段覆盖|F32:1414|
|1359–1460|`commit_structural_assertion.check_network_field`|RETAIN|完整地址与具体字段覆盖|F32:1497|
|1625–1632|`commit_structural_assertion.check`|RETAIN|事务提交前重验来源与 CAS|F32:1636、F32:1649|
|1648–1653|`commit_structural_assertion.persist`|RETAIN|事务提交前重验来源与 CAS|F32:1660|

### F33 · `orchestration/topology_update.py`

基于来源和权限的拓扑撤销。撤销和新增的适用性不同。保留已交付版本、真实来源和事务，不允许无权覆盖。

消费链涉及Scoping.submit_removals、拓扑持久化。
模块引用可查 `F30`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|27–256|`commit_topology_removals`|RETAIN|基于来源和权限的拓扑撤销|F30:1370|
|46–53|`commit_topology_removals.current`|RETAIN|基于来源和权限的拓扑撤销|F33:64、F33:86、F33:99|
|55–112|`commit_topology_removals.delivered`|RETAIN|基于来源和权限的拓扑撤销|F33:119|
|114–121|`commit_topology_removals.basis`|RETAIN|基于来源和权限的拓扑撤销|F33:160|
|123–127|`commit_topology_removals.source_devices`|RETAIN|基于来源和权限的拓扑撤销|F33:145|
|129–139|`commit_topology_removals.locate`|RETAIN|基于来源和权限的拓扑撤销|F33:177|
|143–152|`commit_topology_removals.check_scope`|RETAIN|基于来源和权限的拓扑撤销|F33:162|
|229–243|`commit_topology_removals.persist`|RETAIN|基于来源和权限的拓扑撤销|F33:252|

### F34 · `orchestration/turn_admission.py`

GDA 行动、消息和证据的执行准入。压缩重复入口、批量记账和窗口准备，删除非原生回退接口及停滞统计专用代码，保留快照、来源、正式消息与提交。

消费链涉及supervisor、diagnosis、projector。
模块引用可查 `F21`。
测试可查 `tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/integration/test_runtime_p1b`、`tests/integration/test_p3_recorded_response`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|93–97|`class _AdmissionVerdict`|RETAIN|准入错误与真实结果|F34:539、F34:545、F34:552、F34:723|
|100–105|`class _ScopingAdmission`|DELETE|仅声明单属性，无法表达实际使用接口，直接用 ScopingRunner|F34:115|
|102–102|`_ScopingAdmission.delivered_scoping_id`|DELETE|删协议占位，保留真实接收确认|仅协议声明|
|105–105|`_ScopingAdmission.delivered_scoping_id`|DELETE|删协议占位，保留真实接收确认|仅协议声明|
|110–1672|`class TurnAdmissionService`|REPLACE|合并动作回调，保留快照与批次事实|F21:216|
|140–157|`TurnAdmissionService._require_response_snapshot`|RETAIN|发送时的认识快照必须仍然适用|F34:191、F34:199、F34:243、F34:273、F34:341、F34:1640|
|159–178|`TurnAdmissionService._reasoning_rejection`|REPLACE|统一错误定位与原生提交，不丢幂等键|F34:202、F34:261、F34:324、F34:343|
|180–225|`TurnAdmissionService.review_reasoning`|REPLACE|统一错误定位与原生提交，不丢幂等键|F21:266|
|227–329|`TurnAdmissionService.review_native_decision`|REPLACE|统一错误定位与原生提交，不丢幂等键|F21:269、F34:386|
|272–288|`TurnAdmissionService.review_native_decision.validate_snapshot`|RETAIN|提交事务内复核快照|F34:300|
|331–344|`TurnAdmissionService.review_native_action`|REPLACE|收敛到带调用身份的原生准入入口|F21:265|
|346–356|`TurnAdmissionService.review_turn`|REPLACE|收敛到带调用身份的原生准入入口|F21:264、F34:344、F34:814、F34:879|
|359–371|`TurnAdmissionService.bind_hypothesis`|RETAIN|使用已见假设版本|F34:374、F34:440|
|373–374|`TurnAdmissionService.bind_read_hypothesis_version`|RETAIN|使用已见假设版本|F34:576、F34:583|
|376–738|`TurnAdmissionService._admit_action`|REPLACE|只绑定已解析行动，删二次转换及冗余进度分类|F34:351|
|615–629|`TurnAdmissionService._admit_action.commit_turn`|RETAIN|请求与回合原子提交|F34:652|
|740–848|`TurnAdmissionService.execute_pool_batch`|REPLACE|共享批次结果收集，分别检查 look 和 observe|F21:257|
|776–778|`TurnAdmissionService.execute_pool_batch.complete`|REPLACE|共享批次结果收集，分别检查 look 和 observe|F34:802、F34:809、F34:812、F34:817、F34:829、F34:843|
|850–900|`TurnAdmissionService.execute_observe_batch`|REPLACE|共享批次结果收集，分别检查 look 和 observe|F21:260|
|866–868|`TurnAdmissionService.execute_observe_batch.complete`|REPLACE|共享批次结果收集，分别检查 look 和 observe|F34:877、F34:882、F34:894|
|902–932|`TurnAdmissionService.finish_action_batch`|REPLACE|按真实结果结束批次，移除停滞统计|F21:263|
|934–1174|`TurnAdmissionService.note_general_delivery`|REPLACE|共用交付确认，保留各角色凭证和实际消息|F21:246|
|1176–1178|`TurnAdmissionService.take_general_evidence`|REPLACE|沿用 access 反馈，不重复准备原文|F21:243、F34:1184|
|1180–1195|`TurnAdmissionService.action_receipt`|RETAIN|保留原生操作回执|F21:277、F34:898|
|1197–1426|`TurnAdmissionService.prepare_general_evidence`|REPLACE|按未读空洞交付，保留截断和预算限制|F21:247|
|1305–1320|`TurnAdmissionService.prepare_general_evidence.graph_view`|RETAIN|按未读空洞交付，保留截断和预算限制|F34:1329、F34:1336、F34:1338、F34:1343、F34:1352、F34:1357|
|1322–1358|`TurnAdmissionService.prepare_general_evidence.fits_windows`|REPLACE|按未读空洞交付，保留截断和预算限制|F34:1370、F34:1374|
|1428–1441|`TurnAdmissionService.settle_unconfirmed_progress`|REPLACE|未确认不能记成已交付，移除统计闭包|F21:318、F34:1407|
|1443–1556|`TurnAdmissionService._general_handoffs`|REPLACE|复用同一覆盖计算，保留来源和空洞|F34:1277|
|1461–1462|`TurnAdmissionService._general_handoffs.pin_capture`|RETAIN|复用同一覆盖计算，保留来源和空洞|F34:1488|
|1558–1577|`TurnAdmissionService.annotate_general_wire`|REPLACE|复用同一覆盖计算，保留来源和空洞|F21:254|
|1579–1584|`TurnAdmissionService.require_directed_reports`|RETAIN|发送前核验报告及真实材料|F34:980、F34:1591、F34:1615|
|1586–1595|`TurnAdmissionService.authorize_general_material`|RETAIN|发送前核验报告及真实材料|F21:255|
|1597–1633|`TurnAdmissionService.bind_general_history`|REPLACE|共享来源证明、派发及计费|F21:281、F34:938|
|1613–1630|`TurnAdmissionService.bind_general_history.validate`|RETAIN|共享来源证明、派发及计费|F34:1632、F34:1633|
|1635–1640|`TurnAdmissionService.authorize_general_wire`|REPLACE|共享来源证明、派发及计费|F21:253|
|1642–1667|`TurnAdmissionService.dispatch_general_evidence`|REPLACE|共享来源证明、派发及计费|F21:248|
|1669–1672|`TurnAdmissionService.record_correction`|REPLACE|只留真实纠错事件|F21:279|

### F35 · `orchestration/verification_admission.py`

签发验证授权、约束选择器和预算。统一同一请求目标的规范化。严格包含、撤销、版本、授权缩窄和到期不可删除。

消费链涉及application._assemble、VerificationHost、读取策略。
模块引用可查 `F02`、`F11`、`F36`、`F22`、`F30`、`F38`。
测试可查 `tests/unit/test_p4_provenance_granularity`、`tests/unit/test_investigation_target`、`tests/unit/test_route_query_semantics`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|35–130|`issue_verification_assignment`|RETAIN|签发验证授权、约束选择器和预算|F02:837|
|133–166|`_check_assignment`|RETAIN|签发验证授权、约束选择器和预算|F36:62|
|185–203|`_read_target`|REPLACE|按文件方案收敛，保留签发验证授权、约束选择器和预算|F35:243|
|215–228|`observation_grant_target`|REPLACE|按文件方案收敛，保留签发验证授权、约束选择器和预算|F36:156、F36:160、F36:206、F38:232|
|231–243|`observation_target`|REPLACE|按文件方案收敛，保留签发验证授权、约束选择器和预算|F30:260、F30:1777、F36:139、F38:229|
|246–250|`read_option_key`|RETAIN|签发验证授权、约束选择器和预算|F11:49、F22:179|

### F36 · `orchestration/verification_host.py`

租约实际执行与报告接收。删除对无正式报告结果的认知字段补写，复用已有额度计算，保留独立核权与退还。

消费链涉及HVA 工作器、嵌套 Scoping、VerificationRunner。
模块引用可查 `F02`、`diagnosis/hypothesis_verification/agent`、`F31`、`F21`、`F30`、`F38`、`F28`。
测试可查 `tests/unit/test_p4_provenance_granularity`、`tests/unit/test_p4_a_1_open_goal_and_assessments`、`tests/unit/test_p4_a_4_investigation_progress`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|31–347|`class VerificationHost`|RETAIN|租约实际执行与报告接收|F02:782、F02:859、F21:94、F28:302、F30:323、F30:392、F31:111、F38:176、F38:413、diagnosis/hypothesis_verification/agent:50|
|32–59|`VerificationHost.__init__`|RETAIN|租约实际执行与报告接收|宿主类构造|
|60–76|`VerificationHost._check`|RETAIN|租约实际执行与报告接收|F36:79、F36:112、F36:243、F36:252、F36:278、F36:288|
|78–83|`VerificationHost.begin`|RETAIN|租约实际执行与报告接收|diagnosis/hypothesis_verification/agent:90|
|85–95|`VerificationHost.close`|RETAIN|租约实际执行与报告接收|diagnosis/hypothesis_verification/agent:100|
|97–99|`VerificationHost.cancel_unstarted`|RETAIN|租约实际执行与报告接收|F38:318、F38:327、F38:334、F38:354|
|101–109|`VerificationHost._return_protection`|RETAIN|租约实际执行与报告接收|F36:95、F36:99|
|111–120|`VerificationHost.remaining_seconds`|RETAIN|租约实际执行与报告接收|F30:339、1667、F38:713、HVA agent:133、257|
|122–163|`VerificationHost.permits_observation`|RETAIN|租约实际执行与报告接收|F30:1768、F38:1641、F36:190、220、253|
|165–240|`VerificationHost.executable_read_targets`|RETAIN|租约实际执行与报告接收|F38:719|
|242–246|`VerificationHost.authorize_turn`|RETAIN|租约实际执行与报告接收|F30:334、954、1001、F38:1820、HVA agent:119、337|
|248–249|`VerificationHost.charge_model_call`|RETAIN|租约实际执行与报告接收|F30:988、F38:1833|
|251–269|`VerificationHost.charge_read`|RETAIN|租约实际执行与报告接收|F30:1993、F38:1719|
|271–272|`VerificationHost.refund_read`|RETAIN|租约实际执行与报告接收|F28:379、F28:442|
|274–285|`VerificationHost.access_budget`|RETAIN|租约实际执行与报告接收|F30:455、F38:437|
|287–289|`VerificationHost.note_spans`|RETAIN|租约实际执行与报告接收|F38:1786|
|291–292|`VerificationHost.report_spans`|RETAIN|租约实际执行与报告接收|diagnosis/hypothesis_verification/agent:230、diagnosis/hypothesis_verification/agent:566|
|295–302|`VerificationHost.revise_scope`|RETAIN|租约实际执行与报告接收|F17:106|
|304–309|`VerificationHost.resource_usage`|REPLACE|按文件方案收敛，保留租约实际执行与报告接收|F30:438、F30:606、F30:1678、diagnosis/hypothesis_verification/agent:172、diagnosis/hypothesis_verification/agent:262、diagnosis/hypothesis_verification/agent:519、diagnosis/hypothesis_verification/agent:541|
|311–313|`VerificationHost.remaining_budget`|REPLACE|按文件方案收敛，保留租约实际执行与报告接收|F28:354、F30:346、982、F38:1803、1811、HVA agent:165、261|
|315–323|`VerificationHost._remaining`|RETAIN|租约实际执行与报告接收|F36:258、F36:312、F36:327|
|325–330|`VerificationHost._charge`|RETAIN|租约实际执行与报告接收|F36:249、F36:269|
|333–347|`VerificationHost.receive_report`|REPLACE|按文件方案收敛，保留租约实际执行与报告接收|diagnosis/hypothesis_verification/agent:111|

### F37 · `orchestration/verification_material.py`

Loc-RIB 精确捕获判据。删去会把更具体前缀或错误表视为精确捕获，须保护 AFI、VRF、peer 和视图。

消费链涉及HVA、观测可见性检查。
模块引用可查 `F38`。
测试可查 `tests/unit/test_verification_material_registry`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|9–62|`capture_is_exact`|RETAIN|Loc-RIB 精确捕获判据|F38:231、F38:784|

### F38 · `orchestration/verification_runner.py`

验证请求执行、现场投影和提交。删除伪 assignment 标识，失败沿执行状态返回。合并重复投影、材料确认与进度键生成，不削弱独立验证。

消费链涉及GDA.verify、HVA、消息存储、恢复。
模块引用可查 `F21`。
测试可查 `tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/unit/test_verification_material_registry`、`tests/integration/test_runtime_p03`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|122–167|`_request_reference_issue`|RETAIN|请求引用必须实际可用|F38:291|
|171–406|`class VerificationRunner`|REPLACE|授权与执行结果分开，复用 Case 内会话|F21:221、F38:412|
|181–204|`VerificationRunner.approved_focus`|RETAIN|焦点只是提示，核实已知引用|F38:321|
|206–211|`VerificationRunner.warn_cue`|RETAIN|焦点只是提示，核实已知引用|F38:332|
|213–237|`VerificationRunner.locate_cues`|RETAIN|焦点只是提示，核实已知引用|F38:309|
|239–357|`VerificationRunner.authorize`|REPLACE|执行失败不构造认知报告，保留拒绝原因|F38:397|
|247–268|`VerificationRunner.authorize.blocked`|REPLACE|执行失败不构造认知报告，保留拒绝原因|F38:274、F38:284、F38:296、F38:307、F38:312、F38:314、F38:316、F38:319、F38:335|
|342–344|`VerificationRunner.authorize.persist_assignment`|RETAIN|执行失败不构造认知报告，保留拒绝原因|F38:350|
|359–406|`VerificationRunner.execute_verification`|REPLACE|按已提交请求执行并保证幂等|F21:235|
|409–2041|`class _VerificationAssignmentSession`|REPLACE|精简执行依赖，租约和回滚不可删|F38:320|
|410–427|`_VerificationAssignmentSession.__init__`|REPLACE|精简执行依赖，租约和回滚不可删|宿主类构造|
|429–556|`_VerificationAssignmentSession.create_work`|REPLACE|精简执行依赖，租约和回滚不可删|F38:324|
|558–572|`_VerificationAssignmentSession.discover_verifier_structure`|RETAIN|父级约束下直接嵌套请求|F38:552|
|574–592|`_VerificationAssignmentSession.stage_verifier_handoff`|REPLACE|复用交付与上下文构造|F38:567、F38:602、F38:1705、F38:1762|
|594–602|`_VerificationAssignmentSession.start_verification`|RETAIN|复用交付与上下文构造|F38:554|
|604–611|`_VerificationAssignmentSession.reference_cues`|REPLACE|复用交付与上下文构造|F34:480、F38:309、F38:329、F38:330、F38:602、F38:1406、F38:1436|
|613–617|`_VerificationAssignmentSession.clear_verifier_feedback`|REPLACE|复用交付与上下文构造|F38:507、F38:550|
|619–629|`_VerificationAssignmentSession.private_tool_feedback`|RETAIN|复用交付与上下文构造|F38:529|
|631–699|`_VerificationAssignmentSession.prepare_verifier_evidence`|REPLACE|复用窗口和派发逻辑，保留 HVA 独立回执|F38:504|
|663–668|`_VerificationAssignmentSession.prepare_verifier_evidence.fits_windows`|REPLACE|复用窗口和派发逻辑，保留 HVA 独立回执|F38:679|
|701–709|`_VerificationAssignmentSession.dispatch_verifier_evidence`|REPLACE|复用窗口和派发逻辑，保留 HVA 独立回执|F38:505|
|711–713|`_VerificationAssignmentSession.verifier_seconds`|REPLACE|直接读取已核定授权与剩余额度|F38:435、F38:518、F38:1363、F38:1594、F38:1615、F38:1754、F38:1822|
|715–723|`_VerificationAssignmentSession.executable_read_targets`|REPLACE|直接读取已核定授权与剩余额度|F38:520、F38:524、F38:727|
|725–753|`_VerificationAssignmentSession.executable_path`|RETAIN|路径、目标和观测可用性|F38:325|
|755–767|`_VerificationAssignmentSession.permits_observation`|REPLACE|路径、目标和观测可用性|F38:440、F38:494、F38:564、F38:774、F38:794、F38:811、F38:1309、F38:1370、F38:1388、F38:1519、F38:1661、F38:2008|
|769–786|`_VerificationAssignmentSession.permits_raw`|RETAIN|路径、目标和观测可用性|F12:462、F12:1032、F19:211、F38:441、F38:563、F38:1498、F38:2008|
|788–790|`_VerificationAssignmentSession.observation_is_fresh`|RETAIN|路径、目标和观测可用性|F12:475、F12:1033、F12:1392、F12:2472、F38:442、F38:494、F38:775、F38:807、F38:1129、F38:1309、F38:1370、F38:1391、F38:1457、F38:1519、F38:1662|
|792–794|`_VerificationAssignmentSession.visible_rows`|REPLACE|共享可见集合，独立核权|F38:741、F38:1097、F38:1128、F38:1415、F38:1930|
|796–813|`_VerificationAssignmentSession.resolve_report_evidence`|RETAIN|不可直接引用其他主体原文|F38:1030|
|815–819|`_VerificationAssignmentSession.bind_cognition_version`|REPLACE|共享纯版本解析和事件过滤|F38:899、F38:1013、F38:1057、F38:1084|
|821–835|`_VerificationAssignmentSession.relevant_counter_reports`|REPLACE|共享纯版本解析和事件过滤|F38:950、F38:1299、F38:1523|
|837–866|`_VerificationAssignmentSession.project_foreign_receipts`|RETAIN|过滤其他主体凭证|F38:914、F38:1183、F38:1298、F38:1522、F38:1525|
|849–855|`_VerificationAssignmentSession.project_foreign_receipts.replace_receipt`|RETAIN|过滤其他主体凭证|F38:859|
|857–864|`_VerificationAssignmentSession.project_foreign_receipts.project`|RETAIN|过滤其他主体凭证|F38:861、F38:863、F38:866|
|868–1004|`_VerificationAssignmentSession.prepare_report`|REPLACE|只为真实报告绑定材料，不替 Agent 评价|F38:511、F38:546|
|1006–1035|`_VerificationAssignmentSession.cognition_material`|REPLACE|复用证据定位，按本次租约重新核权|F38:829、F38:934、F38:1055、F38:1056、F38:1292、F38:1295、F38:1311、F38:1526|
|1037–1062|`_VerificationAssignmentSession.submit_claims`|RETAIN|Claim 与事务权限|F38:547|
|1044–1047|`_VerificationAssignmentSession.submit_claims.validate_transaction`|RETAIN|Claim 与事务权限|F38:1059|
|1064–1084|`_VerificationAssignmentSession.bind_read_hypothesis_version`|REPLACE|按精确假设版本绑定|F38:1106、F38:1621、F38:1634|
|1086–1122|`_VerificationAssignmentSession.preflight_reads`|RETAIN|真实读取预检|F38:510|
|1124–1147|`_VerificationAssignmentSession.visible_evidence`|REPLACE|复用材料筛选与回执登记，保持主体隔离|F38:729、F38:1403、F38:1632|
|1150–1166|`_VerificationAssignmentSession.note_graph_delivery`|REPLACE|复用材料筛选与回执登记，保持主体隔离|F38:1178、F38:1181|
|1168–1260|`_VerificationAssignmentSession.note_verifier_delivery`|REPLACE|复用材料筛选与回执登记，保持主体隔离|F38:503|
|1262–1280|`_VerificationAssignmentSession.require_discovery_reports`|RETAIN|补问报告和材料披露复核|F38:1293、F38:1316|
|1282–1304|`_VerificationAssignmentSession.authorize_verifier_material`|RETAIN|补问报告和材料披露复核|F38:515|
|1306–1329|`_VerificationAssignmentSession.bind_verifier_history`|REPLACE|共享历史来源校验与真实差量|F38:527|
|1314–1316|`_VerificationAssignmentSession.bind_verifier_history.validate`|RETAIN|共享历史来源校验与真实差量|F38:1326、F38:1328、F38:1329|
|1318–1324|`_VerificationAssignmentSession.bind_verifier_history.freeze`|RETAIN|共享历史来源校验与真实差量|F38:1326|
|1331–1357|`_VerificationAssignmentSession.note_new_material`|REPLACE|共享历史来源校验与真实差量|F38:1215|
|1359–1364|`_VerificationAssignmentSession.verifier_path`|RETAIN|租约内路径、结构和缺口|F38:486|
|1366–1374|`_VerificationAssignmentSession.verifier_relations`|RETAIN|租约内路径、结构和缺口|F38:492、F38:524、F38:638、F38:734、F38:1008、F38:1310、F38:1361|
|1376–1396|`_VerificationAssignmentSession.unavailable_goal_material`|RETAIN|租约内路径、结构和缺口|F38:1510|
|1398–1570|`_VerificationAssignmentSession.verifier_pack`|REPLACE|复用可见 pack，只叠加本次授权目标|F38:508|
|1439–1444|`_VerificationAssignmentSession.verifier_pack.permitted_context_material`|REPLACE|复用可见 pack，只叠加本次授权目标|F38:1462|
|1572–1587|`_VerificationAssignmentSession.check_verifier_context`|RETAIN|实际执行前检查上下文|F38:549、F38:869、F38:1042、F38:1821|
|1589–1765|`_VerificationAssignmentSession.investigate`|REPLACE|共享读取执行后半段，保留请求权限和失败结算|F38:544|
|1767–1775|`_VerificationAssignmentSession.stage_loc_rib_projection`|RETAIN|路由投影与本角色读取|F38:1703、F38:1760|
|1777–1798|`_VerificationAssignmentSession.inspect_verifier`|RETAIN|路由投影与本角色读取|F38:542|
|1801–1808|`_VerificationAssignmentSession.remaining_case_resources`|REPLACE|共享额度读取，区分 Case 与租约|F38:519、F38:694|
|1810–1817|`_VerificationAssignmentSession.remaining_assignment_resources`|REPLACE|共享额度读取，区分 Case 与租约|F38:517、F38:1828|
|1819–1823|`_VerificationAssignmentSession.check_verifier_dispatch`|RETAIN|实际发送、授权及收费|F38:513、F38:1826|
|1825–1829|`_VerificationAssignmentSession.authorize_verifier_model_call`|RETAIN|实际发送、授权及收费|F38:512、F38:1832|
|1831–1833|`_VerificationAssignmentSession.charge_verifier_model_call`|RETAIN|实际发送、授权及收费|F38:516|
|1835–1839|`_VerificationAssignmentSession.material_identity`|REPLACE|按已有材料身份统计，不再做第二套键|F38:545、F38:1350|
|1841–1893|`_VerificationAssignmentSession.progress_material_key`|REPLACE|按已有材料身份统计，不再做第二套键|F38:1838|
|1896–1910|`_VerificationAssignmentSession.persist_verification`|RETAIN|检查点、归档与提交原子性|F38:1968|
|1912–1940|`_VerificationAssignmentSession.capture_checkpoint`|RETAIN|检查点、归档与提交原子性|F38:1948|
|1942–2041|`_VerificationAssignmentSession.commit`|REPLACE|状态与正式报告分开，保留异常释放与部分提交|F38:556|
|1967–1971|`_VerificationAssignmentSession.commit.persist_checkpoint`|RETAIN|状态与正式报告分开，保留异常释放与部分提交|F38:1981、F38:1993|

### F39 · `policies/__init__.py`

策略包标识。不新增策略层。

消费链涉及Python 导入器。

RETAIN 模块级内容，无类或函数定义。

### F40 · `policies/fault_targets.py`

故障归因边界。删除孤立的名称枚举，保留真实对象合法性和排除集。允许观测不等于允许归因。

消费链涉及假设写入、决策和报告准入。
模块引用可查 `F46`、`F31`、`F20`、`F18`。
测试可查 `tests/unit/test_task_initialization`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|52–64|`fault_search_targets`|RETAIN|故障归因边界|F31:235、F46:71、F46:192|
|67–83|`ensure_fault_target_allowed`|RETAIN|故障归因边界|F40:120、F40:134|
|86–96|`excluded_fault_targets_named`|DELETE|删除孤立的名称枚举，保留真实对象合法性和排除集|未见静态引用|
|99–120|`ensure_hypothesis_fault_targets`|RETAIN|故障归因边界|F18:440、F20:527|
|123–134|`ensure_decision_fault_target`|RETAIN|故障归因边界|F20:569|

### F41 · `policies/permissions.py`

只读权限、命令及配置分区。真实安全边界。允许集和拒绝集不能由模型建议替代。

消费链涉及Gateway、历史重验、读取准入。
模块引用可查 `ctbench/session`、`network/gateway`、`network/environment`、`F49`、`F12`、`F02`、`F11`、`F26`、`F36`、`F31`、`F29`。
测试可查 `tests/unit/test_p4_provenance_granularity`、`tests/unit/test_evidence_pipeline`、`tests/unit/test_p2_provenance`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|6–209|`class ReadPermissionPolicy`|RETAIN|只读权限、命令及配置分区|F26.bind_disclosed_sources、F36.permits_observation|
|106–125|`ReadPermissionPolicy.__init__`|RETAIN|只读权限、命令及配置分区|宿主类构造|
|128–132|`ReadPermissionPolicy.for_task`|RETAIN|只读权限、命令及配置分区|F02:677、F02:792、F11:158、F12:2373、F12:3059、F26:46、F29:606、F31:248、F49:117|
|135–137|`ReadPermissionPolicy.supported_operations`|RETAIN|只读权限、命令及配置分区|tests/unit/test_case_runtime:220，策略可观测性|
|140–142|`ReadPermissionPolicy.denied_operations`|RETAIN|只读权限、命令及配置分区|tests/unit/test_case_runtime:221，策略可观测性|
|145–147|`ReadPermissionPolicy.allowed_config_sections`|RETAIN|只读权限、命令及配置分区|未确认生产读者，保留冻结策略审查能力|
|150–152|`ReadPermissionPolicy.denied_config_sections`|RETAIN|只读权限、命令及配置分区|未确认生产读者，保留冻结策略审查能力|
|154–209|`ReadPermissionPolicy.check`|RETAIN|只读权限、命令及配置分区|F26:346、F36:136|

### F42 · `policies/resolution.py`

用户与 Host 约束合成。保留授权交集、冲突拒绝和清单核验。工具菜单不能代替授权。

消费链涉及application、入口。
模块引用可查 `F02`、`F11`、`scripts/audit_workbench_handoffs`、`scripts/run_ctbench`。
测试可查 `tests/unit/test_task_initialization`、`tests/integration/test_c3_report_authority`、`tests/integration/test_containerlab_gateway`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|53–54|`_normalize`|RETAIN|用户与 Host 约束合成|F42:145、F42:182、F42:183、F42:185、F42:194、F42:204、F42:232、F42:233|
|57–59|`_normalize_operations`|RETAIN|用户与 Host 约束合成|F42:219、F42:221、F42:240、F42:241|
|62–94|`class HostPolicy`|RETAIN|用户与 Host 约束合成|F02:200、F02:743、F11:63、F42:89、F42:130、F42:144、F42:154、scripts/audit_workbench_handoffs:48、scripts/run_ctbench:322|
|89–94|`HostPolicy.no_conflict`|RETAIN|用户与 Host 约束合成|Pydantic 校验|
|97–124|`class EffectivePolicy`|RETAIN|用户与 Host 约束合成|F02:412、F02:535、F02:761、F42:119、F42:158、F42:228|
|119–124|`EffectivePolicy.no_conflict`|RETAIN|用户与 Host 约束合成|Pydantic 校验|
|127–148|`default_lab_host_policy`|RETAIN|用户与 Host 约束合成|F02:745|
|151–242|`resolve_policy`|RETAIN|用户与 Host 约束合成|F02:763|

### F43 · `ports.py`

孤立 Protocol 声明。删无调用者的两个抽象协议及方法声明。实际实现由 VerificationCaseApplication 和 DomainTransaction 提供，事务、CAS 与真实入口完整保留。

消费链涉及未找到 src、scripts 导入。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|7–24|`class DiagnosisApplication`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|
|24–24|`DiagnosisApplication.start`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|
|27–158|`class CaseRepository`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|
|111–123|`CaseRepository.get`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|
|125–138|`CaseRepository.create`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|
|140–158|`CaseRepository.replace`|DELETE|删无调用者的两个抽象协议及方法声明|无协议消费者|

### F44 · `presentation.py`

初始化展示、答案格式和评分定位。删除会丢失用户格式约束与终态输出。展示不是认知门控。

消费链涉及entrypoints、finalizer、CTBench 输出。
模块引用可查 `F08`、`F02`、`F25`、`F20`。
测试可查 `tests/unit/test_capability_transparency`、`tests/unit/test_diagnosis_output_projection`、`tests/integration/test_ctbench_runner`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|45–133|`render_task_initialization`|RETAIN|初始化展示、答案格式和评分定位|F02:691|
|136–157|`_network_context_lines`|RETAIN|初始化展示、答案格式和评分定位|F44:126|
|160–166|`_ref_line`|RETAIN|初始化展示、答案格式和评分定位|F44:148|
|169–195|`_intent_lines`|RETAIN|初始化展示、答案格式和评分定位|F44:104|
|198–239|`_capability_transparency_lines`|RETAIN|初始化展示、答案格式和评分定位|F44:105|
|242–263|`_output_spec_line`|RETAIN|初始化展示、答案格式和评分定位|F44:94|
|266–268|`_join`|RETAIN|初始化展示、答案格式和评分定位|F44:87、F44:88、F44:89、F44:90、F44:91、F44:118、F44:119、F44:120、F44:121、F44:217、F44:221、F44:226、F44:233|
|271–286|`requested_destination`|RETAIN|初始化展示、答案格式和评分定位|F44:349|
|289–293|`scoring_locators`|RETAIN|初始化展示、答案格式和评分定位|F20:442、F44:301|
|296–328|`scoring_line`|RETAIN|初始化展示、答案格式和评分定位|F20:574、F44:346|
|298–299|`scoring_line.issue`|RETAIN|初始化展示、答案格式和评分定位|F44:307、F44:312、F44:317、F44:322、F44:327|
|331–393|`render_diagnosis_result`|RETAIN|初始化展示、答案格式和评分定位|F08:325、F25:70|
|395–396|`render_diagnosis_stop`|RETAIN|初始化展示、答案格式和评分定位|F08:329、F25:75|

### F45 · `references.py`

引用解析、版本绑定与拓扑交付。保留明确错误、已见版本和非唯一拒绝。作为统一事实核验点使用。

消费链涉及决策、各角色、历史回放。
模块引用可查 `F12`、`F44`、`diagnosis/hypothesis_verification/planner`、`F26`、`F23`、`F31`、`F20`、`F18`、`F22`、`F30`、`F38`、`F34`、`F19`、`F29`。
测试可查 `tests/unit/test_reference_association_projection`、`tests/unit/test_diagnosis_read_hypothesis_authority`、`tests/unit/test_configuration_anchor_contract`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|39–56|`class ReferenceIssue`|RETAIN|引用解析、版本绑定与拓扑交付|F45:65、F45:67、F45:69、F45:71、F45:97、F45:100、F45:132、F45:134、F45:136|
|40–49|`ReferenceIssue.__init__`|RETAIN|引用解析、版本绑定与拓扑交付|宿主类构造|
|51–56|`ReferenceIssue.feedback`|RETAIN|引用解析、版本绑定与拓扑交付|F34:171、507、704|
|59–71|`require_reference`|RETAIN|引用解析、版本绑定与拓扑交付|F12:423、F12:439、F29:430、F45:88、F45:98、F45:106|
|74–109|`resolve_evidence`|RETAIN|引用解析、版本绑定与拓扑交付|F31:269、F30:813、F38:804|
|112–137|`bind_delivered_version`|RETAIN|引用解析、版本绑定与拓扑交付|F12:2809、F12:3270、F31:255、F38:816|
|140–141|`canonical_ref`|RETAIN|引用解析、版本绑定与拓扑交付|F12:2805、F18:377、F18:391、F18:401、F18:466、F18:497、F18:502、F18:600、F19:261、F19:416、F19:419、F19:479、F19:499、F19:534、F20:102、F20:519、F20:562、F20:571、F22:125、F26:91、F30:537、F30:825、F34:361、F34:808、F38:897、F38:937、F38:1008、F38:1065|
|144–145|`topology_version`|RETAIN|引用解析、版本绑定与拓扑交付|F12:2810、F12:3271、F18:63、F19:264、F19:502、F26:227、F26:485、F29:348、F29:725、F30:1211、F30:1350、F38:1011、F45:156|
|148–150|`_topology_rows`|RETAIN|引用解析、版本绑定与拓扑交付|F45:154、F45:161|
|153–157|`present_topology_versions`|RETAIN|引用解析、版本绑定与拓扑交付|F12:3206、F12:3235、F12:3241、F12:3284、F19:515、F19:1109、F30:1805、F38:637|
|160–164|`note_topology_delivery`|RETAIN|引用解析、版本绑定与拓扑交付|F12:2816、F34:946、F34:1060、F38:1197|

### F46 · `scoping.py`

初始范围和精确授权修订。范围属于真实权限，保留目标选择器、修订与拒绝越界。

消费链涉及application、action_executor、读取。
模块引用可查 `F02`、`F14`、`diagnosis/scoping/gaps`、`F17`。
测试可查 `tests/unit/test_task_initialization`、`tests/unit/test_symptom_type`、`tests/unit/test_sqlite_domain_store`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|23–87|`initialize_scope`|RETAIN|初始范围和精确授权修订|F02:572|
|90–147|`grant_exact_targets`|RETAIN|初始范围和精确授权修订|F02:786|
|150–198|`revise_scope`|RETAIN|初始范围和精确授权修订|F17.review_scope|

### F47 · `short_references.py`

短引用投影与展开。保留可逆映射、预览及历史参数处理。不能用短名推断真实身份或跨角色授权。

消费链涉及模型输入、工具参数、历史交互。
模块引用可查 `F08`、`scripts/run_p2_cognitive_acceptance`。
测试可查 `tests/unit/test_sqlite_domain_store`、`tests/integration/test_structural_feedback_k5ar`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|28–31|`_short_name`|RETAIN|短引用投影与展开|F47:131、F47:159|
|34–57|`_visit`|RETAIN|短引用投影与展开|F47:47、F47:50、F47:62、F47:110、F47:123、F47:131、F47:183|
|60–62|`restore_material_ids`|RETAIN|短引用投影与展开|scripts/run_p2_cognitive_acceptance:459|
|65–185|`class CaseReferences`|RETAIN|短引用投影与展开|F08:103|
|66–71|`CaseReferences.__init__`|RETAIN|短引用投影与展开|宿主类构造|
|73–91|`CaseReferences._allocate`|RETAIN|短引用投影与展开|F47:112|
|93–127|`CaseReferences._project`|RETAIN|短引用投影与展开|F47:135、F47:138|
|98–101|`CaseReferences._project.collect`|RETAIN|短引用投影与展开|F47:110|
|116–120|`CaseReferences._project.shorten`|RETAIN|短引用投影与展开|F47:123|
|129–131|`CaseReferences.history_arguments`|RETAIN|短引用投影与展开|F19:447|
|133–135|`CaseReferences.preview`|RETAIN|短引用投影与展开|infrastructure/agent_backends/structured_openai:440|
|137–185|`CaseReferences.project`|RETAIN|短引用投影与展开|infrastructure/agent_backends/structured_openai:544|
|157–183|`CaseReferences.project.resolve`|RETAIN|短引用投影与展开|F47:185|
|158–181|`CaseReferences.project.resolve.expand`|RETAIN|短引用投影与展开|F47:183|

### F48 · `sqlite_schema.py`

SQLite DDL 与 schema 版本。保留约束、唯一性和版本拒绝。无类或函数也在审计范围。

消费链涉及SQLiteDomainStore。
模块引用可查 `F49`、`scripts/run_p3_stabilization_replay`、`scripts/ctbench_p2_inputs`。
测试可查 `tests/unit/test_open_topology_store`、`tests/unit/test_sqlite_domain_store`、`tests/integration/test_causal_reasoning_c2_p0`。

RETAIN 模块级内容，无类或函数定义。

### F49 · `sqlite_store.py`

事务、CAS、消息、观测、回执及恢复。去空旧字段兼容及无消费分页，复用同一事务的父请求核验。保留运维、失效、预算 CAS 与只读完整性能力。

消费链涉及application、session、各提交点和离线导出。
模块引用可查 `entrypoints/bootstrap`、`entrypoints/cli`、`F12`、`F08`、`F02`、`F50`、`F10`、`F06`、`F47`、`F11`、`F25`、`F31`、`F21`、`F18`、`F30`、`F32`、`F17`、`F38`、`F28`、`F34`、`F29`、`F33`、`scripts/run_p3_stabilization_replay`、`scripts/run_p3_s5_verification`、`scripts/audit_workbench_handoffs`、`scripts/run_causal_e3_c2_p1`、`scripts/audit_ctbench_context`、`scripts/run_ctbench`、`scripts/run_p0_evidence_experiment`、`scripts/run_causal_e3_c1_h`、`scripts/run_p2_cognitive_acceptance`、`scripts/ctbench_p2_inputs`。
测试可查 `tests/unit/test_open_topology_store`、`tests/unit/test_raw_outputs`、`tests/unit/test_structural_assertion_transactions`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|62–192|`class SQLiteDomainStore`|RETAIN|库模式、只读与事务隔离|entrypoints/bootstrap:82、entrypoints/cli:270|
|69–90|`SQLiteDomainStore.__init__`|RETAIN|库模式、只读与事务隔离|宿主类构造|
|92–93|`SQLiteDomainStore.raw_outputs`|RETAIN|原始字节授权、摘要及孤儿审计|F49:137、F49:155、F49:161、F49:190|
|95–121|`SQLiteDomainStore.authorized_raw_ref`|RETAIN|原始字节授权、摘要及孤儿审计|F12:201、F12:452、F12:469、F49:136、F49:154、scripts/ctbench_p2_inputs:85|
|123–148|`SQLiteDomainStore.read_raw_output`|RETAIN|原始字节授权、摘要及孤儿审计|F12:670、F12:743、F12:1176、F12:3509、F12:3823、F20:365、F20:374、scripts/ctbench_p2_inputs:86|
|150–157|`SQLiteDomainStore.search_raw_output`|RETAIN|原始字节授权、摘要及孤儿审计|F12:3834|
|159–167|`SQLiteDomainStore.orphan_raw_digests`|RETAIN|原始字节授权、摘要及孤儿审计|仅测试|
|169–180|`SQLiteDomainStore._connect`|RETAIN|连接及写事务生命周期|F49:83、F49:186|
|183–192|`SQLiteDomainStore.transaction`|RETAIN|连接及写事务生命周期|F49:102、F49:162|
|195–873|`class DomainTransaction`|RETAIN|连接及写事务生命周期|F49:183、F49:190|
|198–205|`DomainTransaction.__init__`|RETAIN|连接及写事务生命周期|宿主类构造|
|207–211|`DomainTransaction._one`|RETAIN|连接及写事务生命周期|F49:214、F49:303、F49:307、F49:485、F49:546、F49:557、F49:600、F49:745、F49:798|
|213–215|`DomainTransaction.get`|RETAIN|Case 读取、CAS 与完成状态原子性|F49:234、260、316、658、834、F12:851|
|217–220|`DomainTransaction.case_ids`|RETAIN|Case 读取、CAS 与完成状态原子性|scripts/audit_ctbench_context:37|
|222–230|`DomainTransaction.create`|RETAIN|Case 读取、CAS 与完成状态原子性|F02:723|
|232–249|`DomainTransaction.replace`|RETAIN|Case 读取、CAS 与完成状态原子性|F28:458、F25:41、F34:623、F31:478|
|251–288|`DomainTransaction.complete`|RETAIN|Case 读取、CAS 与完成状态原子性|F08:150|
|290–299|`DomainTransaction._replace_case`|RETAIN|Case 读取、CAS 与完成状态原子性|F49:249、F49:287|
|301–311|`DomainTransaction.scope`|RETAIN|范围和独立版本检查|F49:272、F49:328、F49:659|
|313–324|`DomainTransaction.create_scope`|RETAIN|范围和独立版本检查|F02:724|
|326–346|`DomainTransaction.replace_scope`|RETAIN|范围和独立版本检查|F17:98、F28:340、F28:462、F32:1653、F33:243|
|348–351|`DomainTransaction.material_index`|RETAIN|材料引用与观察索引|F47:76、F49:355、scripts/run_p2_cognitive_acceptance:429|
|353–362|`DomainTransaction.material_names`|RETAIN|材料引用与观察索引|F47:88|
|364–373|`DomainTransaction.material_watermarks`|RETAIN|材料引用与观察索引|F19:196|
|375–379|`DomainTransaction.observations`|RETAIN|材料引用与观察索引|F49:165|
|381–386|`DomainTransaction.observation`|RETAIN|材料引用与观察索引|F49:109|
|388–415|`DomainTransaction.observation_page`|DELETE|无分页调用者，保留真实观察读取和授权检索|未见静态引用|
|417–445|`DomainTransaction.span`|RETAIN|稳定 span、归档与原始观测|F49:457|
|447–452|`DomainTransaction.spans`|RETAIN|稳定 span、归档与原始观测|F11:244、F06:67、F12:400|
|454–477|`DomainTransaction.retain_span`|RETAIN|稳定 span、归档与原始观测|F12:1218|
|479–492|`DomainTransaction.append_observation`|RETAIN|稳定 span、归档与原始观测|F02:737|
|494–526|`DomainTransaction._require_archive_available`|RETAIN|稳定 span、归档与原始观测|F49:480|
|528–539|`DomainTransaction.evidence`|RETAIN|证据写入、失效及审计|F49:284|
|541–552|`DomainTransaction.append_evidence`|RETAIN|证据写入、失效及审计|F02:739、F12:594|
|554–564|`DomainTransaction.mark_evidence_invalid`|RETAIN|证据写入、失效及审计|仅测试|
|566–575|`DomainTransaction.append_invalidation`|RETAIN|证据写入、失效及审计|F02:741、F49:563|
|577–583|`DomainTransaction.invalidations`|RETAIN|证据写入、失效及审计|F11:261、281、F12:210、438、F08:387|
|585–590|`DomainTransaction.case_invalidations`|RETAIN|证据写入、失效及审计|F11:164、F29:524、F31:366|
|593–605|`DomainTransaction.append_diagnosis_event`|RETAIN|事件顺序与消息定位|F08:148、F49:288、F49:844|
|607–612|`DomainTransaction.diagnosis_events`|RETAIN|事件顺序与消息定位|F49:680、F49:700、F49:844|
|614–626|`DomainTransaction.communication`|RETAIN|事件顺序与消息定位|F19:1021、F29:58、F29:114、F30:227、F30:770、F31:461、F38:1270、F38:1288、F49:671、F49:685|
|628–637|`DomainTransaction.communication_sent`|RETAIN|事件顺序与消息定位|F30:358|
|639–716|`DomainTransaction.append_communication`|REPLACE|共享父消息查找，保留幂等和真实角色核对|F30:369、F30:703、F34:626、F38:1971|
|718–741|`DomainTransaction.scoping_results`|REPLACE|移除弹出旧字段分支，拒绝旧输入|F30:362|
|744–767|`DomainTransaction.topology`|RETAIN|拓扑与预算版本单调，运维调整须授权|F49:771|
|769–795|`DomainTransaction.replace_topology`|RETAIN|拓扑与预算版本单调，运维调整须授权|F02:725、F28:460、F32:1651、F33:241|
|797–803|`DomainTransaction.budget`|RETAIN|拓扑与预算版本单调，运维调整须授权|F31:473、F49:814、832|
|805–809|`DomainTransaction.create_budget`|RETAIN|拓扑与预算版本单调，运维调整须授权|F02:726|
|811–826|`DomainTransaction.replace_budget`|RETAIN|拓扑与预算版本单调，运维调整须授权|F31:167|
|828–851|`DomainTransaction.extend_verification_budget`|RETAIN|拓扑与预算版本单调，运维调整须授权|未见静态引用|
|853–858|`DomainTransaction.inventory`|RETAIN|可信清单和库版本拒绝|F49:872|
|860–865|`DomainTransaction.inventories`|RETAIN|可信清单和库版本拒绝|F11:294、F11:338、F19:168、F19:197、F29:537|
|867–873|`DomainTransaction.append_inventory`|RETAIN|可信清单和库版本拒绝|F31:479|
|875–884|`_schema_version`|RETAIN|可信清单和库版本拒绝|F49:78、F49:86|
|887–898|`_enable_wal`|RETAIN|持久化及并发 CAS 检查|F49:90|
|901–903|`_budget_payload`|RETAIN|持久化及并发 CAS 检查|F49:808、F49:817、F49:842|
|906–919|`_check_budget_successor`|RETAIN|持久化及并发 CAS 检查|F49:820|
|922–924|`_next_revision`|RETAIN|持久化及并发 CAS 检查|F49:233、F49:259、F49:327|
|927–929|`_check_cas`|RETAIN|持久化及并发 CAS 检查|F49:235、F49:261、F49:299、F49:346、F49:816、F49:826、F49:833|

### F50 · `topology_export.py`

拓扑渲染及只读导出。保留领域标签和节点连线。无权改变拓扑。

消费链涉及离线导出命令。
模块引用可查 `entrypoints/cli`、`scripts/run_ctbench`。
测试可查 `tests/unit/test_topology_export`。

|行|定义|处置|依据或须保留能力|消费者定位|
|---|---|---|---|---|
|14–18|`_object_label`|RETAIN|拓扑渲染及只读导出|F50:60、F50:69、F50:100|
|21–111|`_render`|RETAIN|拓扑渲染及只读导出|F50:123|
|42–43|`_render.text`|RETAIN|拓扑渲染及只读导出|F50:52、F50:54、F50:62、F50:63、F50:64、F50:97、F50:102、F50:108|
|45–54|`_render.card`|RETAIN|拓扑渲染及只读导出|F50:60、F50:85、F50:88|
|56–60|`_render.node_card`|RETAIN|拓扑渲染及只读导出|F50:76、F50:79、F50:105|
|114–130|`export_topology`|RETAIN|拓扑渲染及只读导出|entrypoints/cli:235、scripts/run_ctbench:413|
