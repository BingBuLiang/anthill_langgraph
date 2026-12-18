# Anthill P1–P3 综合离线验收报告

## 结论与交付

**三个阶段满足本轮离线验收条件。建议保留在整改分支，暂缓最终合并。** 验收标准为核心契约通过，既有失败无新增。全仓仍有 22 项既有失败、31 项跳过。尚未验证获批真实网络场景下的诊断质量、模型费用及生产表现。只有用户确认并完成约定的真实诊断验证后才建议考虑合并。

工作分支为 `feat/multi-agent-runtime`。开始时工作区干净。`feat/repair` 保持在基线。未推送、合并或执行 P4，未迁移旧库。依据工作区设计文档 v1.1、AGENTS.md 及用户确认的 P0 决策与基线实施。以下标签均为本地附注标签，综合报告随后的独立文档提交可通过分支 HEAD 查看。

| 阶段 | 提交 | 标签 | 交付 |
| --- | --- | --- | --- |
| P0 基线 | `f576e89bd552a9bf1acad9fd9f93564ef238e76e` | `multi-agent-runtime-p0-baseline` | 整改前源码 |
| P1 | `2c2388aba11a519be5683b0384ad474aa5cca71f` | `multi-agent-runtime-p1-accepted` | [对象、存储、Workspace 和 R15](Anthill_Multi_Agent_P1_Implementation_Report.md) |
| P2 | `e3244129345943b856cb937ff16aaf0f3279b099` | `multi-agent-runtime-p2-accepted` | [HVA 绑定、请求串行化和恢复](Anthill_Multi_Agent_P2_Implementation_Report.md) |
| P3 | `a6508df6b21775f36cc21dbc29992f67b1626283` | `multi-agent-runtime-p3-accepted` | [任务图、结果准入和多任务测试](Anthill_Multi_Agent_P3_Implementation_Report.md) |

## 对象与实际调用链

| 作用域 | 权威数据 | 访问边界 |
| --- | --- | --- |
| Case | SQLite Case、owner、Topology Pool、Evidence Pool、原始观测、预算、执行日志 | owner 是实例。概览或图中出现 E1 不授予原文回执。观察发起人取自实际调用实例。 |
| DiagnosticTask | diagnostic_tasks 与按 task_id 分区的认知提交和撤回事件 | 同任务多个实例重建同一逻辑图，短编号按图分配。E1 由 Case 解析。Scoping 无独立图，仅能按显式披露回查精确命题。 |
| Agent Instance | 实例行、角色指纹、模型轮次、收件箱、交付与检查点 | Case 内以 agent_id 唯一定位。不可变 Blueprint 可复用。历史、材料折叠、已读字节与实际交付各自独立。 |
| 验证委托 | messages、open_requests、sent、delivery、closed | 稳定绑定按 Case、Task、假设 ID 唯一。一次验证按 request_id 和精确版本闭合。每个 HVA 只消费队首，排队请求保留原文与版本。 |

1. 入口经 `host/runtime.run_diagnosis`、`dispatch.start` 和 `instances.create_agent` 建立实例，`loop.run_case` 依持久化就绪顺序轮转。`Agent.load` 根据 capability 重建并验证配置。Scoping 向 GDA 的 HANDOFF 事务设置 T0 范围并转交 owner。预先 INFORM 可提前建立空范围 T0。
2. `loop._invoke` 经 `projection.load_context`、原有 Context v0.2、预算预留、模型调用和 `confirm_delivery` 记录真实交付。Host 负责权限、引用及调度，未加入网络故障语义判断。
3. `dispatch.dispatch` 保存点内的 `communication.tools.send` 解析已交付版本，查找或创建绑定，完整意图去重，记录消息、开放关系和入箱。相同版本的不同正文分别排队。INFORM 不创建 HVA，只有唯一可确定接收方时投递。REPORT 依原请求双方返回，错误实例、未交付、已关闭或非活动请求均不可替代队首。
4. `reasoning.tools.commit_cognition`、`load_task_graph`、`statement_at`、`current_reports` 和 `results.admit_finish` 共同限定任务、实例、版本和实际证据。旧版报告可闭合原委托，不能自动证明新版。保存与正式结案独立，Root 再验选定结果并在终态清理其余实例及请求。
5. `recovery_state` 校验每个任务的生产者、原调用及来源。`loop._recover` 复查指纹、恢复执行前缀并处理不确定 I/O。终态图导出只包含根任务。Trace 可审计整个 Case，按实例分轮并按任务展示认知变化。

## v1.1 一致性审计

| 约束 | 核查证据及结论 |
| --- | --- |
| D01、D02，A01 | SQLite 权威记录与轻量组合生效。两个实例复用同一 Blueprint，重开后身份稳定，配置变更会被拒绝。 |
| D03、D05、D06，A02–A05、A14 | 条件唯一索引和 FIFO 顺序持久化。重复请求、同版本不同正文、修订、队首与队尾取消、首次入箱回滚、重启、公平轮转通过。 |
| D04，A05、A06、A13 | 生产仅有一个调用 EpistemicState.from_events 的图加载入口。SQL 按任务查事件，历史前缀同样分区。重复完整 ID、同名 H1/C1、错误归属日志和跨任务访问均有覆盖。 |
| D07 | 最终 v33，旧库拒绝直接续跑，旧文件和原始材料保留。新库跨进程、交接前后、队列与多图恢复均有测试。 |
| D08、D09，A07、A12 | 工具未增加 agent_id、task_id。跨作者 Claim 修订、关系撤回、跨任务报告及非 Root 结案均拒绝。原有角色定义、工具入参、证据生命周期和 Context 容量及折叠算法未改。 |
| D10、R15，A11 | 非 Root 的检查点、输入容量、模型、工具局部失败形成实例终止和系统回执。失败实例保留绑定，重复委托被拒绝，兄弟实例继续。全局截止、取消和预算路径仍由 owner 终止。 |
| A08、A09 | 同一 E1 分实例计费与折叠，新增实例不重置总账。四个请求开放时重启，仅受压实例有 E1 退出记录。 |
| A10、A15 | 交接后 HVA 向原 Scoping 请求并取得报告。多任务 HVA 的 INFORM 回各自 GDA，随后 REPORT 正确闭合。 |

### 两类端到端场景

- 生产入口使用真实 Host、SQLite、Context 与离线模拟 SDK。一个 Scoping 交给一个 Root GDA，三条假设分别创建三个 HVA，修订 H1 后复用第一位验证者。Q1、Q4 对应同一假设的 v1、v2。最终保存 R1，正式结案，五实例 DONE。
- 扩展测试只在入口额外预置 T1 与第二个 GDA，后续四个 HVA 均由生产 REQUEST 创建。T0、T1 各有两个假设、两个 Claim、两条关系，同用 E1。21 轮计入一份账本。中断重开后完成四个验证，A1 结案，六个实例 DONE。对实际测试库进行 SQLite 完整性及外键检查，结果为 ok 和零违规。
- 回放专项检查发现旧界面固定使用角色名筛选。已改为实例选项并限制任务图变化。通过本机无头 Chrome 渲染离线生成物，确认六个实例选项、两任务各自的 2/2/2 图计数以及请求前快照。此检查不替代缺失 Playwright 的全部浏览器用例。

### 保留、移除与范围

移除以角色作为实例主键和默认验证者的生产寻址、Case 全局推理图加载、按角色合并的回放过滤。保留 Registry、TOML 与 Markdown、指纹、原有通信原语、证据与拓扑公共存储、原作者约束、预算、独立验证和两步结案。历史归档展示器仍有独立格式解析用途，不参与生产诊断。未新增并行生产运行时、外部队列、跨图合并、自动拆分或新压缩算法。

## 测试与基线

| 验收范围 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| P0 独立归档全仓 | 1301 | 22 | 31 |
| P1 全仓 | 1313 | 22 | 31 |
| P2 阶段全仓 | 1321 | 22 | 31 |
| P2 最终专项 | 270 | 0 | 4 |
| P3 阶段全仓 | 1328 | 22 | 31 |
| P3 最终专项 | 432 | 0 | 5 |
| 最终全仓 | 1329 | 22 | 31 |

各批次有重叠。P2 和 P3 阶段全仓运行后补充的专项均包含在最终全仓。测试收集由 1354 增至 1382，原有 ID 全部存在。新增 28 项包括 8 项实例、7 项 HVA、3 项多任务及回访、1 项任务图重放、9 项 Schema 保护。最终全仓包含所有基线失败，无排除参数。


### 遗留失败与复核

将 22 项失败逐一与基线对照，失败用例 ID 相同，错误摘要开头在归一化旧库预期版本后相同。跳过原因按文件与数量对照相同。未改动 Prompt 或以删除、跳过、放宽既有断言的方式消除失败。因排队和多实例契约变化，原先假设所有验证请求一起呈现的 fixture 已改为逐项验证请求、作者、顺序和结果。

| 基线问题 | 数量 | 本轮核查 |
| --- | ---: | --- |
| test_diagnosis_closure.py 的 multi Prompt 文本 | 1 | 专门新增 test_two_verified_results_with_shared_claim 验证两位 HVA 引用同一 Claim 后的双结果结案，绕开对 Prompt 措辞的依赖，原测试仍运行。 |
| 其他角色、K5 与拓扑指引文本 | 7 | 保留原定义、权限和文本断言。 |
| 旧 v25 SQLite 归档 | 6 | 冻结调用 3 项、Trace 回放 3 项。继续按 D07 拒绝，预期版本从 30 更新至 33。 |
| 历史 SaveDiagnosis 来源格式 | 3 | 保留原引用校验，未引入旧格式回退。 |
| Context、Q1 保留与回执 | 4 | 既有 GROUNDS 为空、认知节点数、字节窗口长度、工具回执断言。保留 GDA 的工具授权范围。另经合法 HVA 写入、同任务关系共享、实际材料交付和折叠恢复路径复核。 |
| CTBench 回放 HTML 的 SVG | 1 | 已在该断言前核验实例、角色、任务；保留原 SVG 断言。 |

31 项跳过中 28 项需要私有证据、归档路径或冻结材料，3 项缺少 Playwright。没有调用真实模型或网络设备。测试期间 pytest-asyncio 对默认 fixture loop scope 未显式设置发出弃用警告。

#### 失败用例 ID

- `tests/diagnosis/test_agent_roles.py::test_diagnosis_prompt_separates_grounded_locations_from_task_output`
- `tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.general]`
- `tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.scoping]`
- `tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.verifier]`
- `tests/diagnosis/test_agent_roles.py::test_scoping_prompt_requires_direct_evidence_without_q1_specific_example`
- `tests/integration/test_context_baseline.py::test_shared_graph_beyond_assignment_without_raw_delivery`
- `tests/integration/test_ctbench_runner.py::test_ctbench_production_runtime_exports_sqlite_events`
- `tests/integration/test_diagnosis_closure.py::test_saved_faults_on_wire_and_at_exit[multi]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-77-3524]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-79-3494]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-80-3494]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-77-3524]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-79-3494]`
- `tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-80-3494]`
- `tests/integration/test_k5_b_prompt_wire.py::test_exact_scope_prompt_and_independent_action_order`
- `tests/integration/test_q1_context_retention.py::test_q1_sdk_replay_retains_observations_and_allows_correction`
- `tests/integration/test_q1_context_retention.py::test_sdk_body_limit_folds_only_before_transport`
- `tests/integration/test_q1_interaction_contract.py::test_q1_handoff_select_by_command_and_diagnose`
- `tests/integration/test_scoping_topology_discovery_feedback.py::test_topology_advice_on_actual_sdk_once_per_new_batch[diagnosis.scoping-True]`
- `tests/integration/test_trace_replay.py::RequestArchiveTest::test_sdk_request_and_provider_usage_match_original_records`
- `tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_complete`
- `tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_stopped_with_saved_candidate`

## 文件清单

截至 P3 标签，相对 P0 共 63 个文件，其中生产代码与模板 26 个、测试 34 个、阶段报告 3 个。下表按 Git 实际差异生成，另加本综合报告一份。每列标记该阶段相对上一阶段的新增或修改。

| 路径 | P1 | P2 | P3 |
| --- | --- | --- | --- |
| `docs/Anthill_Multi_Agent_P1_Implementation_Report.md` | 新增 |  |  |
| `docs/Anthill_Multi_Agent_P2_Implementation_Report.md` |  | 新增 |  |
| `docs/Anthill_Multi_Agent_P3_Implementation_Report.md` |  |  | 新增 |
| `src/anthill/communication/tools.py` | 修改 | 修改 |  |
| `src/anthill/context/cognition.py` | 修改 |  | 修改 |
| `src/anthill/context/feedback.py` |  |  | 修改 |
| `src/anthill/context/history.py` | 修改 |  |  |
| `src/anthill/context/projection.py` | 修改 | 修改 | 修改 |
| `src/anthill/context/recall.py` | 修改 |  | 修改 |
| `src/anthill/host/dispatch.py` | 修改 |  | 修改 |
| `src/anthill/host/executor.py` | 修改 |  |  |
| `src/anthill/host/history.py` | 修改 | 修改 | 修改 |
| `src/anthill/host/instances.py` | 新增 | 修改 | 修改 |
| `src/anthill/host/loop.py` | 修改 |  |  |
| `src/anthill/host/policy.py` | 修改 |  | 修改 |
| `src/anthill/host/report_authority.py` | 修改 | 修改 | 修改 |
| `src/anthill/host/results.py` | 修改 |  | 修改 |
| `src/anthill/infrastructure/agent_trajectory.py` | 修改 |  |  |
| `src/anthill/infrastructure/diagnosis_graph_export.py` | 修改 |  | 修改 |
| `src/anthill/infrastructure/storage/sqlite_schema.py` | 修改 | 修改 | 修改 |
| `src/anthill/infrastructure/storage/sqlite_store.py` | 修改 | 修改 | 修改 |
| `src/anthill/reasoning/graph.py` | 修改 |  | 修改 |
| `src/anthill/reasoning/investigation.py` | 修改 | 修改 |  |
| `src/anthill/reasoning/tools.py` | 修改 |  | 修改 |
| `src/anthill/trace_replay/runtime.py` | 修改 |  | 修改 |
| `src/anthill/trace_replay/runtime_changes.py` |  |  | 修改 |
| `src/anthill/trace_replay/templates/context-data.js` |  |  | 修改 |
| `src/anthill/trace_replay/templates/context.js` |  |  | 修改 |
| `src/anthill/trace_replay/templates/replay.js` |  |  | 修改 |
| `tests/diagnosis/general_diagnosis/test_l5_policy_decision.py` |  |  | 修改 |
| `tests/integration/test_agent_instances.py` | 新增 |  |  |
| `tests/integration/test_agent_tool_interface_consolidation.py` | 修改 | 修改 |  |
| `tests/integration/test_c1_nested_protocol.py` | 修改 |  |  |
| `tests/integration/test_communication_runtime.py` | 修改 |  | 修改 |
| `tests/integration/test_communication_v2.py` | 修改 | 修改 | 修改 |
| `tests/integration/test_configuration_fault_anchor.py` | 修改 |  |  |
| `tests/integration/test_context_baseline.py` | 修改 |  |  |
| `tests/integration/test_context_second_pass.py` | 修改 |  |  |
| `tests/integration/test_context_v02.py` | 修改 |  |  |
| `tests/integration/test_ctbench_runner.py` | 修改 |  |  |
| `tests/integration/test_evidence_batch1.py` | 修改 |  | 修改 |
| `tests/integration/test_evidence_lifecycle.py` | 修改 |  |  |
| `tests/integration/test_hva_runtime.py` |  | 新增 | 修改 |
| `tests/integration/test_interaction_correction.py` | 修改 |  | 修改 |
| `tests/integration/test_interaction_history_completion.py` | 修改 | 修改 |  |
| `tests/integration/test_p27_c2_disclosure.py` | 修改 |  |  |
| `tests/integration/test_p2_material_visibility.py` | 修改 |  |  |
| `tests/integration/test_q1_context_retention.py` | 修改 |  |  |
| `tests/integration/test_q1_handoff.py` | 修改 |  |  |
| `tests/integration/test_q37_missing_anchor_feedback.py` | 修改 |  |  |
| `tests/integration/test_r2_incremental_hypothesis.py` | 修改 |  |  |
| `tests/integration/test_request_idempotency.py` | 修改 |  |  |
| `tests/integration/test_runtime_case_entry.py` | 修改 |  |  |
| `tests/integration/test_runtime_evaluation.py` |  |  | 修改 |
| `tests/integration/test_scoping_handoff.py` | 修改 |  |  |
| `tests/integration/test_structural_rca.py` | 修改 |  |  |
| `tests/integration/test_structured_openai_history.py` | 修改 |  |  |
| `tests/integration/test_task_graph_runtime.py` |  |  | 新增 |
| `tests/reasoning/test_graph.py` | 修改 |  | 修改 |
| `tests/unit/test_cognition_interface_proposals.py` |  |  | 修改 |
| `tests/unit/test_context_knowledge.py` |  |  | 修改 |
| `tests/unit/test_independent_evaluation.py` | 修改 | 修改 | 修改 |
| `tests/unit/test_sqlite_domain_store.py` | 修改 | 修改 | 修改 |

## 复核与待办

```bash
git diff --check multi-agent-runtime-p0-baseline multi-agent-runtime-p3-accepted
git diff --name-status multi-agent-runtime-p0-baseline multi-agent-runtime-p3-accepted
.venv/bin/python -B -m pytest -p no:cacheprovider --collect-only -q
.venv/bin/python -B -m pytest -p no:cacheprovider -q --tb=short -rfEs
```

变更 Python 文件的 Ruff F 类检查、三个变更模板的 Node 语法检查以及 Git 空白检查通过。原设计文档与角色定义未修改。各阶段专项复核命令收录于对应报告。

1. 历史归档继续使用原版本和独立路径。今后如需跨版本导入，应另行定义可验证、非破坏性的转换方案。
2. 对既有 Prompt 断言与测试角色授权不一致、旧引用格式和回放展示问题分项处理。补齐私有归档与浏览器依赖后复核跳过用例。
3. 当前为单循环轮转。多实例共用预算，尚无高负载、长链路成本或真实根因召回率结论。生产仅开放一个根诊断任务。多 GDA 分配及跨图协作留待后续单独授权。
4. 当前停在综合离线验收。经用户检查并明确批准后，再执行约定的真实诊断实验，评估质量与成本并决定合并。未执行任何远端操作。
