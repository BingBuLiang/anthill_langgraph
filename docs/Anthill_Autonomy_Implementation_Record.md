# 自主性整改工作记录

## 修改前审计与最终处置清单

基线 856eaf2，2026-12-13。路径同实施计划，行号按修改前工作树。入口为 entrypoints → case/application.run_diagnosis 调用点 → orchestration/diagnosis.py → scoping_runner、supervisor、verification_runner → finalizer。核对 src、tests、scripts、配置、角色指令及工具说明。下表是处置决定，实施状态另记。两个输入文档保持原样。

|项|处置|生产者 → 消费者与边界|回归定位|
|---|---|---|---|
|D01|REPLACE|scoping_runner.ModelScopingAgent → dynamic_scoping 局部历史改为角色延续，授权按调用绑定|p3_scoping_execution、scoping_recovery_replay|
|D02|REPLACE|verification_runner 构造 worker → agent._run、planner；supervisor.run 与 Scoping 共用执行循环，历史分离|hva_verification_update、interaction_c0_native_wire|
|D03|RETAIN|diagnosis.py 初始 await → 交接 → GDA → finalizer，去掉一次性阶段假设|diagnose_entry、initial_scoping_handoff|
|D04|DELETE|progress.stalled_actions/devices → turn_admission、context_projector、read_coordinator；保留精确复用与实际拒绝|realignment_p4b_execution|
|D05|DELETE|dynamic_scoping 本地阈值、重复提交计数 → 菜单、终止提示与审计脚本；保留真实资源收尾|native_controlled、initial_handoff_authority、ca_a_skill_delivery_progress|
|D06|DELETE|progress.required_stop → supervisor → projector.replanning_paths → turn_admission 派发回调；scripts/run_r2_closure_decisions、audit_workbench_handoffs 同步清理|r2_closure_replanning、p3_diagnostic_response|
|D07|DELETE|agent 构造参数、investigation 计数、连续拒绝及查阅失败 → planner、native_tools、verification_runner；保留实际资源限制|p2_material_visibility、planner_retry、run_causal_e3_c1_h|
|D08|REPLACE|supervisor.reject → 纠错提示、可用工具、停止码；仅返回具体错误与硬边界|supervisor_correction_history、r2_graceful_settlement|
|D09|DELETE|general_diagnosis/native_tools → turn_admission → scoping_runner.directed_goal；保留初始授权及真实 question/purpose|initial_scoping_handoff|
|D10|REPLACE|contracts/goals → communication.VerificationRequestPayload → verification_admission、runner、planner、report_admission、trace、epistemic_recovery；唯一正式请求加执行授权|p0_2_goal_semantics、p30_nested_resource_budget|
|D11|REPLACE|session.approved_turn/pending_scoping → turn_admission → runner；只留事务必需状态|p3_scoping_execution|
|D12|REPLACE|AgentEndpoint.execution_ref → Envelope 路由、通信存储、交付与 REPORT 核验；分开角色和执行凭据，保留配对|communication、scoping_recovery_replay|
|D13|REPLACE|turn_admission._general_handoffs → evidence_access.prepare_handoff 与交付确认；驻留时复用|scp_default_retain、p2_material_visibility|
|D14|RETAIN|context_projector → agents/workbench → 原生请求；投影去重与角色隔离|interaction_c0_native_wire|
|D15|REPLACE|decision_admission.bind_missing_entry 的 _QUALIFIED_PREFIXES → 配置缺失准入；保留 epoch、完整回显、覆盖与归档校验|p3_diagnostic_response、缺失配置测试|
|D16|REPLACE|structured_openai 原生响应 → structured 重试与预算；仅 length 可有界恢复|verifier_action_backend、SDK 测试|
|D17|RETAIN|decision_admission → report_admission 独立报告、机制版本与范围验证|causal_reasoning_c1_h_egress|
|D18|RETAIN|application、evidence_access 默认无固定读取次数，Case 总预算、权限、截止仍执行|p30_nested_resource_budget|
|D19|DELETE|contracts/scoping.ScopingReturnResult → scoping/native_tools 旧 handoff schema → dynamic_scoping 返回与结果判据；正式 initial/directed 使用专用载荷|scoping_agent、dynamic_scoping、native_controlled|
|D20|DELETE|supervisor.DiagnosisProposal → 非原生 propose 与 turn_admission 解包；正式 OpenAI、run_ctbench 均提供 propose_tools，结构化任务解释另有消费者，保留|supervisor_config_compaction、evidence_direct_actions、verifier_action_backend|

上述阈值位于 Python 常量、构造默认值及动态提示中，未发现 config、configs、skills 独立开关或修复入口依赖。CTBench 控制脚本使用原生 wire，历史轨迹及研究文档不重写。无外部仓库调用者证明。旧 SQLite 不迁移。

## E1

- DELETE D04–08 的行动/设备黑名单、条件路径、计数触发器、结构纠错禁用、D19 旧返回 schema、动态提示及脚本消费者。删除只复现旧收尾入口的 r2_closure_replanning、r2_closure_archive、r2_graceful_settlement 三个测试模块，历史档案未动。REPLACE 多次拒绝测试为仍可调查、空查询复用及真实预算退出。RETAIN 进度审计、权限、缓存、交付、真实预算收尾与验证准入。
- 生产 13 文件 +63/-661，脚本 4 文件 +3/-18，测试 26 文件 +124/-1023。静态搜索旧触发码与 schema 无残留。ruff check src --select F 通过。
- 以下命令统一使用 PYTHONPATH=src:scripts .venv/bin/python -m pytest -q --disable-warnings --tb=short。首次未加 scripts 有 9 个导入错误。首轮定向 9 失败、105 通过。改写旧协议断言后，diagnosis/scoping、unit/test_dynamic_scoping、initial_scoping_handoff、p30_nested_resource_budget、hva_verification_update 加连续重复交接和搜索覆盖用例共 117 通过。补查 HVA 协议纠错和交接分项后，Scoping、动态交接、连续拒绝、空查询与 GDA 重试子集 74 通过。两组有重叠，非全仓验收。DEFER 全量回归至 E5。付费调用 0。

## E2

- REPLACE D01、D02，RETAIN D03。DiagnosisSession 持有三个独立 RoleSession，run_agent_turns 负责串行推进、让出与防重入，invoke_native 统一执行原生投影、准入和确认。各角色单轮函数保留各自的工具和事务处理。初始 await 保留。私有档案保留真实报文，跨调用只投影最近 16 项工具和处置摘要，不继承旧凭据、结论、原始参数。跨请求窗口恢复在 E5 复核。
- 在 E1 的首组模块上增加 diagnosis/hypothesis_verification 共 130 通过。c1_directed_protocol、hva_verification_update 的跨委派 Claim 用例及 p2_delegated_history_identity 共 8 通过，检查第二次激活的实际 SDK 输入、交接及报告回执与授权。ruff check src --select F 通过。未付费。

## E3

- DELETE 独立 VerificationGoal、Proposal、嵌套 Verify、重复委派表和端点执行 ID。REPLACE 原生动作直接绑定 REQUEST，GDA 回合与请求原子提交，Assignment 按 request_ref 读取原请求，HVA 补问关联上游请求。更新 SQLite、恢复、检查点、投影、脚本、提示和测试消费者。RETAIN 实际角色、授权、租约、因果覆盖与 REPORT 准入。初始 Scoping 保留启动输入。SQLite 18 → 19，旧库拒开，无迁移。
- 定向验证含 nested_archive、c2_disclosure、rca_hva_admission、epistemic_recovery 共 67 通过。更新提示与脚本后非集成离线回归 1124 通过，3 项旧 GDA 契约失败留 E5。集成回归结果见 E5。付费调用 0。

## E4

- REPLACE Scoping 原文交接按接收者已确认覆盖跳过或只补空缺，保留授权、归档、失效核验、独立回执和 Workbench。全局静态路由族允许 ENTRY_PREFIX，精确条目、模糊标识、存在反例及缺少完整视图仍拒绝。length 丢弃整次响应，每次激活最多再用一次正常计费机会。过滤和拒绝不重试。
- configuration_fault_anchor、runtime_p01、p2_material_visibility 首轮 66 通过，3 个旧自由文本收尾预期失败。改为真实额度触发，连同 HVA 独立权限与截断 9 通过。GDA 两轮 SDK 核对同一 source_ref 且 prepare_handoff 只调用一次。模拟完整外观的截断调用、重复截断、拒绝、过滤、无剩余额度。付费调用 0。

## E5

- DELETE D20 的 DiagnosisProposal、非原生提案调用和解包分支，测试模型改走原生工具，保留有真实入口的结构化任务解释。删除 test_p0_2_goal_semantics.py 的旧任务合同，原生 REQUEST 与 RCA 测试继续核验真实委派与准入。ScopingGoal 只承载启动输入。没有新增调度器、工单或兼容入口。
- RETAIN D17、D18。完整 RCA 仍核对独立报告、实际交付、目标机制版本、范围、证据与采纳。授权、选择器、预算、超时、执行租约、归档摘要、epoch 与回执继续独立核验。测试 test_p27_c3_resources 使用合法的整数秒参数，保留关闭截止时间时长程执行断言。真实环境和付费调用均为 0。
- REPLACE 会话恢复。三条路径为 dynamic_scoping → run_agent_turns、supervisor → run_agent_turns、hypothesis_verification/agent → run_agent_turns，实际模型调用共用 agents/turns.invoke_native。角色单轮处理器负责各自投影、工具执行和事务。Case 内私有交互索引、正式消息、已确认工作窗口分角色保存。最近 16 个工具结果摘要、同一候选最近 8 项验证范围是投影上限，不是调查或记忆寿命上限。上一目标评价不转作新目标支持。活跃会话沿用内存与当前调用栈，未实现跨进程续跑。
- 仅保存上一可见窗口的观测 ID、字节区间和摘要。再次激活时核对本次权限、有效性和摘要并签发新回执。test_evidence_access 覆盖同权、撤权、过期、摘要变化。test_r1_multihop_integration 两次授予同一组设备，第二次允许看到先前合法读取的原文，仍须单独验证第二个目标。test_hva_verification_update 检查新版本不沿用旧报告支持。跨授权与嵌套定向组 61 通过。
- 历史数据只供离线对照。scripts/ctbench_p2_inputs 和 run_p3_stabilization_replay 允许只读解析第 18 版档案，生产库严格使用第 19 版。历史报告不能变成新 Case 的准入依据。未改两份依据文档，未增加题号分支。

### 验收与限制

- 临时快照相邻批次的 src/anthill 源文件增删量为 E2 +80/−68，E3 +353/−590，E4 +64/−14，E5 +428/−432。各批会继续删改前批内容。相对基线最终 src 39 文件 +1020/−1704，scripts 7 文件 +18/−30，tests 68 文件 +592/−1345，合计净减 1449 行，不含本记录及用户原有变动。
- 离线入口使用 test_runtime_p01.run_case 与 test_p2_cognitive_acceptance 的 run_ctbench、MockTransport，执行生产 Host、SDK 适配、SQLite、恢复、准入。禁止真实调用，未运行 tests/e2e 的 live Containerlab。测试范围为 tests/unit、contracts、diagnosis、verification、integration。集成分组 118 个模块 869 通过、14 跳过，另 4 个慢模块分开执行。跳过包含可选私有档案和参数化不适用分支。长测和定向回归之间有代码修改，不将重复运行累加为全量通过。
- 早期回归发现三项旧提案期望、历史库解码、截止时间类型、跨激活原文可见性不符，已分别改写或修复并复测。并发测试期间 test_concurrent_first_open_initializes_one_schema 曾出现 SQLite 读取异常，后续非集成复跑通过。未改动与本任务无关的数据库初始化逻辑，竞态原因未确认。
- 历史精确回放的原反例为 test_r1_multihop_integration 中旧 HANDOFF 转换后预期请求 24 发生 HVA/GDA 错位。实际进入 scripts/run_p3_stabilization_replay.py 的请求总数断言并失败，没有出现预期异常。删掉对自然错位轮次的依赖，改为在有效交接后明确送入错误角色记录，断言拒绝。原归档完整序列未证明可复现，不以此证明诊断效果。历史档案及生产分派均未为该样例改写。
- git diff --check、compileall 和 Ruff F（src 与改动的脚本、测试）通过。Pyright 未全绿。相同配置下分析基线 35 个改动前 Python 文件报 997 项，修改后加 turns.py 共 36 个文件报 852 项。按文件名、诊断首行和出现次数对照未见新增项。该对照不能证明所有行级错误均为旧问题。

### 分组汇总

|范围|通过|说明|
|---|---:|---|
|unit、contracts、diagnosis、verification|1132|非集成复跑|
|integration 常规 118 模块|869|另有 14 跳过|
|test_p2_cognitive_acceptance|16|10 + 6，模拟传输|
|test_p27_c3_resources|2|含修正参数后单独复跑的一例|
|test_scoping_recovery_replay|5|含修正离线读取后单独复跑的两例|
|test_r1_multihop_integration|5|含显式错配输入及跨激活复核|

分组共 2029 项通过，14 项跳过。最后的组合回归含非集成、11 个定向模块和完整多跳模块，共 1278 通过。随后针对类型收窄、工具调用、历史恢复和 SDK 分支，复跑非集成与 8 个定向模块共 1214 通过，另跑多跳业务路径、独立 RCA 与配置定位 50 通过。各组有重叠，最后一次源码改动后未从头重跑所有慢模块。保留上述静态类型、并发首开与历史序列复现限制。
