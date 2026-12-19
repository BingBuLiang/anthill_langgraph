# Anthill P1—P3 合并前独立审计

**合并建议为 NO-GO，离线工程门槛通过。** 审计复现并修复了 R15 的局部超时与共享存储异常分类缺陷。复测未发现仍开放的架构阻塞项。全仓仍有 22 项历史失败和 31 项跳过。真实诊断验收尚未执行，也未获得以离线结果代替该条件的确认及最终合并授权。保留整改分支，暂不合并。

## 1. 范围与可追溯基线

审计依据为工作区设计文档 v1.1（重点为 §4–10、§12–15、§18.1）、AGENTS.md、用户确认的 P0 基线、审计事项与 D01—D10、R15，以及 P1、P2、P3 实施报告和综合验收报告。仓库未找到独立的多 Agent P0 报告正文，无法核对其未转述部分。阶段报告只提供核查线索。以 Git 对象、代码、重新生成的数据库与 SDK 请求作为证据。

| 对象 | 实际提交 | 本地标签或引用 |
| --- | --- | --- |
| P0 | f576e89bd552a9bf1acad9fd9f93564ef238e76e | multi-agent-runtime-p0-baseline、feat/repair |
| P1 | 2c2388aba11a519be5683b0384ad474aa5cca71f | multi-agent-runtime-p1-accepted |
| P2 | e3244129345943b856cb937ff16aaf0f3279b099 | multi-agent-runtime-p2-accepted |
| P3 | a6508df6b21775f36cc21dbc29992f67b1626283 | multi-agent-runtime-p3-accepted |
| 审计开始 | 0fcbf474f05ed9b778114b6f23110c074e520888 | feat/multi-agent-runtime 起始 HEAD |
| 最终代码 | ca20aad046f739c02481a13423ef7aecf1b728ce | R15 修复与门槛测试 |
| 最终 HEAD | `multi-agent-runtime-final-offline-audited^{commit}` | 最终代码的直接后继，仅提交本报告 |

四个附注标签解引用与指定 SHA 逐个相符，提交链线性。初始工作区干净。P0 到审计起点为 64 文件、+2052/−453。至最终代码为 65 文件、+2116/−458，含 27 个生产文件、34 个测试文件、4 份报告。计入本文共 66 文件。未发现新增调试断点、临时脚本或测试收集配置。临时源码、日志、浏览器与数据库探针均在仓库外。未改原分支或历史 Case，未推送。

## 2. 发现和修复

| 级别 | 独立复现及影响 | 修复、证据和边界 |
| --- | --- | --- |
| BLOCKER，已修复 | 同步工具抛出 TimeoutError 会穿出 dispatch，整个调度循环退出。外部工具在 Case 截止前超时，回执为 FAILED/TIMEOUT，原代码只终止 TOOL_ERROR，HVA 又被调用。 | host/dispatch.py 在工具执行及外部提交边界处理超时，失败回执和非 Root 终止同事务写入。sync_timeout、io_timeout 修复前失败，复测后请求失败、原绑定拒绝再使用，Root 能保存弃权并结案。业务拒绝仍可纠正。 |
| BLOCKER，已修复 | 模拟 SDK 发送前权限复核读取 SQLite 失败，SDK 包装连接异常，原实现误判成 HVA 提供方失败，Root 仍可继续。外部 I/O 也有相同的宽泛异常捕获。 | infrastructure/agent_backends/structured_openai.py 保留存储异常类型及发送前标记，host/loop.py 和 dispatch.py 将共享库异常交给 Case 处理。storage 修复前失败，storage、io_storage 复测均为 STORAGE_ERROR，实例全部停止，无局部失败通知，未发送的模型请求释放预留。 |
| MINOR，已补测 | 多结果用例在第一个结果后被提示词断言拦截，原补充测试缺少多位置、重复 R1 和部分进度检查。 | tests/integration/test_hva_runtime.py 独立验证适用的 SUPPORTED 评审、未验证候选、两个结果回执、R1/R2/R1 去重、位置数 2/1、两个机制以及 complete。保留原失败用例。 |
| MINOR，记录 | 部分测试依赖 A1/A2/A3 分配顺序，旧回放测试将图标源码视为产物。 | 顺序变化会增加维护成本。未改动这些既有预期。 |

故障注入集中在 tests/integration/test_agent_instances.py。测试模拟可再次写事务的瞬时 SQLite 读取异常。若数据库持续不可写，不能承诺写入终态，需要先恢复存储并按中断恢复规程处理。没有用本地通知掩盖持久化失败。

## 3. 架构、生产路径与权限

生产路径从 VerificationCaseApplication.start 到 host/runtime.run_diagnosis、loop.run_case、_turn、_invoke、OpenAIStructuredModel 和 dispatch。dispatch 从持久化 turn 取 actor 与原始调用，依据 Blueprint 工具集合和 Host 权限执行。任务预置与故障注入只在离线测试发生。生产仍为一个 Scoping、一个 Root GDA、按需多个 HVA。

| 决策 | 代码核查与结果 |
| --- | --- |
| D01 通过 | agents/registry.py 自动读取三套 TOML 与 Markdown，models.py 的冻结 Blueprint 和配置指纹保留。host/instances.create_agent 经 tx.add_instance 建档，Agent.load 核 Case、角色及指纹，Workspace 用实例键查库。生产创建均走该工厂，未发现另一套调度器或内存权威。 |
| D02 通过 | sqlite_schema.py 使用 (case_id, agent_id) 主键，owner、消息双方、请求双方、轮次和 inbox 引用实例。capability 存角色。HANDOFF 转移 owner，Scoping 保留历史，仍可响应追加 REQUEST。 |
| D03 通过 | diagnostic_tasks 和 instances 复合关联。verifier_binding 条件唯一索引限定受托 HVA，绑定不允许 @版本。首次授权、创建、消息、请求和入箱在 dispatch 保存点中完成，入箱中断回滚。 |
| D04 通过 | reasoning/graph.load_task_graph 从 actor 找任务，sqlite_store.cognition_events 按 Case 与 task_id 取事件，历史前缀再过滤，核对 producer。recover_cognition 逐任务核调用与来源。projection、recall、investigation、认知写入、报告、结果和导出使用所属任务。Scoping 仅按明确披露回查命题。无 Case 全局 Graph 加载分支。 |
| D05 通过 | communication/tools._reuse 比较双方与开放完整意图。同一版本不同 instruction 获得独立 ID，重复 Second 复用。取消、已闭合请求不挡新委托。 |
| D06 通过 | instances.ready 轮转，未完 turn 优先，end_turn 将运行实例排回队尾。open_requests.position 排队，pending、assigned_hypotheses、validate_report 限定队首。挂起实例不进入模型轮。预算始终来自 Case ledger。 |
| D07 通过 | 当前 Schema 33，P0 为 30。旧库拒绝直接打开，未迁移。当前库支持处理动作前缀、重新打开、重建图、交付、预算与终态清理。 |
| D08 通过 | Host 解析实例、任务、队首和版本。REQUEST 选择业务接收角色，REPORT 使用 request_id，INFORM 不创建无委托 HVA。多目标不唯一时拒绝，未增模型填写字段。 |
| D09 通过 | reasoning/tools 从 actor 构造 Producer。graph.record_cognition 与 retract 保留原作者检查。共享 Claim 可引用，跨作者修改或撤销被拒绝。 |
| D10 通过 | 失败实例保持 DONE 和绑定。send 拒绝不可用对象，terminate 为入站生成 FAILED，为出站生成 CANCELLED，drain_cleanup 处理 Case 剩余请求。 |
| R15 修复后通过 | 非 Root 局部上下文、模型、工具失败单独闭合，兄弟与 Root 可继续。共享预算、Case 截止、取消、异常费用和上述存储故障走全局边界。 |

**知识和上下文**　Topology、Evidence、Observation 以 Case 共享。只有 Scoping 的工具集合含 record_topology、correct_topology。拓扑支持项引用 Evidence，来源可追到 observation、原始范围及摘要。索引可见不赋予原文回执。host/history、context/history、projection、feedback、recall 和 checkpoint 按实例处理实际消息、历史、驻留、折叠、恢复、原始字节和 initiator。任务图共享不授予其他 Workspace 权限。Context v0.2 的压缩算法、证据生命周期和角色定义均未替换。

**结果**　formal_request、formal_reports 和 report_authority 校验已受理 REQUEST、实际交付、双方、任务、稳定绑定、精确版本和正式闭合。旧版 REPORT 保留原归属。full_support、require_selected_reports、来源时效、反证及结果再校验均保留。host/results 与 dispatch._finish 限定当前 owner，保存回执后另轮结案。既有错配、漏配、运行状态、完整、部分和弃权契约继续受原测试约束。Host 仅核验引用、资格和状态，不推断网络根因。

**模型可见面**　检查实际 MockTransport 接收到的 SDK JSON、system、工具参数、tool 消息、业务消息与投影。HVA 和多任务套件采样 85 次请求。仍可见 instance_handle、owner 和消息 sender/receiver 的 A 编号，用于区分当前主体、责任人及来源。它们与数据库实例标识取值相同，并非完全隐藏。未要求模型填入这些实例键。未发现新增 task_id、agent_id、hypothesis_id、队列位置或绑定字段泄漏。原有 backlog 表示待呈现数量。保留业务假设版本、证据、报告、覆盖范围及可操作错误。角色文件和工具输入契约无改动。

## 4. 测试变更审计

比较 P0 与最终代码的逐文件差异、断言、fixture 和 pytest 收集结果。34 文件中新增 3 个、调整 31 个。下表按主要变化分类，括号为 AST 中 assert 语句数，辅助查漏，语义判断以实际差异为准。未发现原测试 ID 消失、增加 xfail 或跳过规则、收窄收集范围、撤掉有效证据或准入检查的情况。

| 相对 tests/ 的路径 | 分类与核查重点 | P0 → 最终 |
| --- | --- | --- |
| `diagnosis/general_diagnosis/test_l5_policy_decision.py` | 归属，构造任务图核策略证据 | 12 → 12 |
| `integration/test_agent_instances.py` | 新增，身份、指纹、Workspace、故障边界 | 0 → 36 |
| `integration/test_agent_tool_interface_consolidation.py` | 队列，两假设由两个 HVA 分别接收，读取只关联当前委托 | 56 → 60 |
| `integration/test_c1_nested_protocol.py` | 身份，嵌套收发双方和失败归属 | 16 → 16 |
| `integration/test_communication_runtime.py` | 身份，持久化实例、失败通知与恢复 | 238 → 239 |
| `integration/test_communication_v2.py` | 队列，异步兄弟可先返回，同实例仅展示队首 | 93 → 99 |
| `integration/test_configuration_fault_anchor.py` | 身份，位置来源保留真实引用人 | 54 → 54 |
| `integration/test_context_baseline.py` | 归属，逐个核对原文交付 | 73 → 73 |
| `integration/test_context_second_pass.py` | 身份，模型请求归执行主体 | 57 → 57 |
| `integration/test_context_v02.py` | 归属，checkpoint、历史及交付 | 67 → 67 |
| `integration/test_ctbench_runner.py` | 身份，轨迹分别核实例、角色和任务 | 53 → 55 |
| `integration/test_evidence_batch1.py` | 归属，恢复后选 T0 | 37 → 37 |
| `integration/test_evidence_lifecycle.py` | 归属，回执和观测发起人 | 67 → 67 |
| `integration/test_hva_runtime.py` | 新增，稳定绑定、FIFO、回滚、复验与联合结案 | 0 → 46 |
| `integration/test_interaction_correction.py` | 身份，修正事件归属 | 27 → 27 |
| `integration/test_interaction_history_completion.py` | 队列，分轮交付、重读及已关闭请求 | 49 → 55 |
| `integration/test_p27_c2_disclosure.py` | 身份，显式预置已绑定休眠接收者 | 20 → 20 |
| `integration/test_p2_material_visibility.py` | 归属，owner、initiator 和原文可见性 | 78 → 79 |
| `integration/test_q1_context_retention.py` | 归属，T0 回放和 GDA 回执 | 45 → 45 |
| `integration/test_q1_handoff.py` | 归属，拓扑回执及交接 | 43 → 43 |
| `integration/test_q37_missing_anchor_feedback.py` | 身份，以实例取历史 | 19 → 19 |
| `integration/test_r2_incremental_hypothesis.py` | 归属，按任务回放假设 | 11 → 11 |
| `integration/test_request_idempotency.py` | 身份，分发方去重、私有引用和权限 | 39 → 39 |
| `integration/test_runtime_case_entry.py` | 身份，启动、轨迹及恢复 | 80 → 85 |
| `integration/test_runtime_evaluation.py` | 归属，恢复的根任务图 | 56 → 56 |
| `integration/test_scoping_handoff.py` | 身份，按真实主体统计交接机会 | 27 → 27 |
| `integration/test_structural_rca.py` | 归属，按任务还原 RCA | 23 → 23 |
| `integration/test_structured_openai_history.py` | 身份，按当前 owner 查原生历史 | 18 → 18 |
| `integration/test_task_graph_runtime.py` | 新增，双任务、同名引用、越权、恢复与 Scoping 补查 | 0 → 63 |
| `reasoning/test_graph.py` | 归属，图构造和事件任务检查 | 33 → 35 |
| `unit/test_cognition_interface_proposals.py` | 归属，提案编译使用指定图 | 31 → 31 |
| `unit/test_context_knowledge.py` | 归属，投影图声明任务 | 43 → 43 |
| `unit/test_independent_evaluation.py` | 归属，独立评审、并行委托、授权与回放 | 99 → 100 |
| `unit/test_sqlite_domain_store.py` | 归属，Schema 版本、历史拒绝与实例外键 | 33 → 33 |

重点复查了看似删减的断言。communication_v2 的 Q2 先返回对应不同实例，另测同一实例越队 REPORT 被拒。interaction_history_completion 将一次收到两条请求拆成两轮，继续检查正文、发送方、剩余 outbound 和回忆。agent_tool_interface_consolidation 不再用一个实例的歧义解释两个实例的读取。independent_evaluation 使用合成账本和报告替身做单元级准入验证，不能单独证明路由。p27_c2_disclosure 等使用已有绑定来测披露，另有真实入口拒绝无绑定 INFORM 的测试。多任务测试注入第二个 GDA、压力和中断，后续沿用实际调度器、SQLite、SDK 组装、权限和结案。没有用这些 fixture 证明生产自动分解能力。

## 5. 历史失败逐项影响

以下 22 项均在独立 P0 和最终代码复现，分类为 DEFERRED。除了比对 ID、错误字段、回溯及对应代码，还检查了 SQLite 事件或单独运行后续场景。独立探针使用临时目录和本地 MockTransport，不改变原测试结果，不并入通过数。

| 序号和测试 | 原因、后续核实及生产影响 |
| --- | --- |
| 1 agent_roles / methodology [scoping] | “增量记录拓扑”精确计数为 0，预期 1。原提示文本已不同，拓扑写权限与来源校验仍在。 |
| 2 methodology [general] | 禁止工具名的断言命中 record_hypotheses、save_diagnosis 等。属于真实的提示风格差异，不能只解释成同义词。未放宽工具权限。 |
| 3 methodology [verifier] | 命中 record_evidence、record_claims。和第 2 项一样，方法论提示风格与测试不一致，实际推理质量待实测。 |
| 4 separates_grounded_locations | FaultLocation 字段检查通过，故障位置依据等固定措辞缺失。位置、证据与输出约束由生产准入和配置故障测试独立覆盖。 |
| 5 scoping_prompt_requires_direct_evidence | “不开展故障诊断，不生成 Claim 或 Hypothesis”整句不匹配。生产工具集合仍不允许 Scoping 写认知图。 |
| 6 shared_graph_beyond_assignment | 两版本 GDA 的 record_claims 均为 INVALID_ACTION，故无 GROUNDS。合法流程另测 HVA 从未交付拒绝、检查 E1 到引用 E1/E2、拒绝向 H2 越权写边，GDA 看见 Claim 未获得 E2 原文，修订及旧版回查通过。 |
| 7 ctbench_production_runtime_exports_sqlite_events | HTML 内嵌 JS 图标模板含 &lt;svg，目录未生成独立 SVG。两版本对失败现场继续调用 summarize，均为 execution、HANDOFF_ATTEMPTS_EXHAUSTED，5 个请求与 5 个样本相符，缺失哈希 0。消息数、工具字节、user 字节及测试密钥检查通过。预期为停止样本，不证明成功诊断。 |
| 8 saved_faults_on_wire_and_at_exit [multi] | 首个 R1 后中文提示断言失败。独立增强的联合结果场景覆盖后续业务断言，未改变原措辞或原断言。不能据此证明联合反事实推理质量。 |
| 9、10、11 q1_frozen_dispatch [False，77/79/80] | 三个回滚副本都是 v25，P0 要求 30，当前要求 33，在 dispatch 之前拒绝。符合 D07，原冻结调用的历史行为未被当前版本重新验证。 |
| 12、13、14 q1_frozen_dispatch [True，77/79/80] | fixture 转写先触发 SaveDiagnosis 校验。各有四个 locations 来源和两个顶层来源使用旧 span 标识，另有位置列表连带错误。当前需要 E 编号或合法 Claim 引用。旧载荷不能直接提交，未放宽来源或自动迁移。 |
| 15 exact_scope_prompt_and_independent_action_order | “结构路径不能证明实际转发”断言先失败。独立验证真实 system 等于注册文本、工具 schema、两个 call 的回执顺序、5 轮及一次网络读取预算，两版本通过。 |
| 16 q1_sdk_replay_retains_observations | GDA 无 record_claims 权限，只有一个 Hypothesis。对两版本重放实际离线材料，核对拒绝和假设成功、读取顺序、example0、E1/E2/E3 交付。原脚本的双节点预期不符合现有角色分工。 |
| 17 sdk_body_limit_folds_only_before_transport | 两版本在 60000 字节限制下分别只显示 O1、O2 的 0–3900 窗口，预期 0–7800。独立执行四轮，最大请求分别为 55503、55473 字节，实际回执与窗口一致，无模型失败。需继续读取剩余内容，可能增加轮次。 |
| 18 q1_handoff_select_by_command_and_diagnose | 同批 GDA 写 Claim 被拒而写 Hypothesis 成功，原脚本预期全部执行。独立沿用 28 轮输入，明确核两种结果，继续验证 HVA 的 E1 正文、REPORT、PARTIAL 保存及 R1 结案，两版本通过。 |
| 19 topology_advice_on_actual_sdk_once_per_new_batch [scoping-True] | 物理连接限制的中文整句不匹配。两版本独立核查第 2、4 轮提示计数 3、6，6 次读、7 轮、末 3 次仅 handoff，未自动写节点。 |
| 20 test_current_complete | 完成归档 v25 被拒，无法用当前工具重建该历史案例的精确统计。当前库完成回放已另测。 |
| 21 test_current_stopped_with_saved_candidate | 同为 v25，旧停止轨迹不可直接加载。新库的异常退出、已存未选结果和恢复由 closure 其他参数及中断测试覆盖。 |
| 22 test_sdk_request_and_provider_usage_match_original_records | v25 在读取前被拒，无法确认旧归档逐条 usage。新库 CTBench 和请求采样验证了当次归档，不能代替历史用量核验。 |

六项旧库失败中，续跑拒绝符合 D07。只读回放也受版本限制，属于现实的历史可用性限制，建议保留对应原版本及只读副本。三项旧来源失败发生得更早，须与数据库版本分开处理。提示文本差异可能影响模型行为，不能从离线结果推断没有影响。

## 6. 验收记录

通过 git archive 分别提取源码和测试，以各副本的 src 为 PYTHONPATH，使用同一虚拟环境、同一组本地捕获和不同 pytest 临时目录。全仓使用 `.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs`，未加筛选或排除规则。另跑 collect-only。

| 运行 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| P0 独立副本 | 1301 | 22 | 31 |
| 审计起点独立副本 | 1329 | 22 | 31 |
| 最终代码独立副本 | 1333 | 22 | 31 |
| 最终代码仓库工作区 | 1333 | 22 | 31 |
| 实例、HVA、任务图三个门槛文件 | 22 | 0 | 0 |

P0 收集的 1354 个 ID 全部保留，新增 32 个，最终 1386 个。全仓 pytest 因上述失败返回非零。31 项跳过中，28 项缺历史捕获、私有证据或未配置对应归档路径，3 项缺 Playwright。未联网补装或访问设备。补充检查不改写跳过计数。

| 生产路径的可核对证据 | 实际结果 |
| --- | --- |
| three.db | 1 Scoping、1 GDA、3 HVA，14 次 invoked 对应 14 次 provider_request。Q1–Q4 闭合，H1 第二版复用原实例。5 个 DONE，0 个开放请求。 |
| tasks.db | 两个 GDA、T0/T1 各两个 HVA，报告前中断重开，21 次调用、4 次闭合。局部 H1/H2/C1/C2 各自独立，六实例共用一个 E1，各有回执，单实例压力折叠未污染其他实例。跨图请求、读取、引用和报告资格被拒。根任务结果 1 个，全部 DONE，0 个开放请求。 |
| joint.db | 10 次调用，2 个正式评审、2 次结果保存、1 次结案，三个实例 DONE，0 个开放请求。 |
| FIFO、失败与结束 | 重开顺序 Q1、Q3、Q2。同一 HVA 依次处理 Q1、Q2，兄弟得到安全轮次。取消队首或队尾各保留另一项。失败时 Q3 仍推进。Root 结案时未完请求以 CASE_TERMINAL 取消。 |
| 数据与静态 | 对最终副本临时目录 569 个 user_version=33 的 SQLite 文件逐个只读执行 integrity_check 和 foreign_key_check，全部 ok、无外键违规。排除非 v33 样本。变更 Python 文件 Ruff F 类、3 个变更 JS 的 node --check、Git diff --check 均通过。 |
| 回放 | 本机 Chrome 禁用外部域名解析，加载新生成的 tasks.db 回放。选择器含六个实例，两任务各显示 2 个假设、2 个 Claim、2 条关系，Claim 内容均属选中任务。未代替完整 Playwright 覆盖。 |

## 7. 合并前剩余条件

离线验证支持统一的多实例多任务底座。不承诺生产自动拆分任务、跨图合并或真实网络诊断表现。尚未评估真实设备覆盖、多根因发现率、独立验证质量、重复读取、时延和实际费用。建议先授权真实诊断并验收，或明确批准以离线结果作为合并依据。获得最终合并授权后，重新检查 feat/repair 是否仍为已验收提交的祖先，再考虑 fast-forward。未执行 P4、真实诊断、合并或远端操作。
