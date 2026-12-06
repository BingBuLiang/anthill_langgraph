# Anthill P1 旧 Discovery 执行链退出实施报告

**状态：实施完成，定向软件验收通过。** P1-A 至 P1-D 已完成，P1-T01 至 P1-T15 均通过。

## 1. 基线与范围

实施分支为 `codex/p1-legacy-discovery-removal`，基线为 `9034d26b81d470cb572907ea2e86024e3d78d266`，与规格一致。工作区原有的 `.gitignore` 修改保留，统计排除该文件。用户于 2026-12-06 冻结 D1 和 D2，决策已同步到 [P1 Specification](Anthill_P1_Legacy_Discovery_Execution_Removal_Specification.md)。

P1-A 在完整仓库核对了 Application、CLI、原生工具、SQLite、测试和实验脚本。P1-B 切换执行入口与预算。P1-C 删除旧模块、存储与投影契约，完成脚本和测试的消费者清理。P1-D 使用临时库、假 Docker、Mock SDK 和受控回放验收。

Application、Session 和读取协调器属于 Host，供现有 Scoping、GDA 和 HVA 执行授权读取与状态提交。Need 评价和关系派生属于确定性计算。SQLite、原始回显归档和预算 CAS 延续现有基础设施。能力定义继续服务 Gateway、解释器和 Agent 工具描述。调查目标与动作仍由所属 Agent 选择。

## 2. 正常入口、CLI 与预算

```text
diagnose → VerificationCaseApplication.start
  → 解释、核定权限、初始化 Scope / CaseContext / NetworkContext
  → 可选 capability probe（模型模式）
  → _persist_initial
      模型路径 → VERIFICATION 预算 → run_diagnosis → DiagnosisSession.start
        → ScopingRunner.initialize_scoping → 原生工具 → Gateway → 观测 / 证据
        → Scoping 结构提交与交接 → 现有 GDA/HVA
      无模型、无计划 → INITIALIZATION 预算（读取额度 0）→ CREATED
显式开发计划 → scope readiness 校验 → _verification_result

resume --diagnosis → 诊断事件及材料 checkpoint
resume --project-diagnosis → 已提交材料的本地认识投影
resume --export-graphs → 已保存终态的图导出
```

模型路径先将解释和可选探测的实际用量写入唯一一行 `VERIFICATION`。Session 启动事务核对账本内容与初始 revision，随后原子地推进 Case 到 RUNNING 并写入 attested inventory。在线读取继续沿用预留、结算和 revision CAS。无持久化路径继续使用同一份内存账本。CLI 恢复要求显式选择模式，checkpoint 和投影读取走只读 Store。

## 3. 处置矩阵和消费者闭包

路径以 `src/anthill/` 为根，脚本和测试路径以仓库为根。

| 处置 | 文件 / 符号 | 原消费者及实际去向 |
|---|---|---|
| DELETE | `case/discovery.py` 中的 `DiscoveryPass`、`DiscoveryExecution`、`DiscoveryIncrement`、`DiscoverySkip`、`DiscoveryResolution`、`DiscoveryPersistence`、`execute_discovery`、`commit_discovery`、`run_context_discovery` | 正常和恢复入口均退出。共享读取与处理由现有 Gateway、`DiagnosisReadCoordinator.commit_read`、`ObservationInterpreter`、关系派生和 `_persist_material` 承担。 |
| DELETE | `case/discovery_planning.py`、`contracts/discovery.py` | Need 到读取计划的映射、计划和意图契约退出。Scoping 用现有工具选择读取。 |
| DELETE | `case/discovery_progress.py`、`case/discovery_records.py`、`case/discovery_state.py`、`case/discovery_persistence.py` | 旧 round、attempt、binding、lease、进展和专用事务退出。保留通用事务、预算和当前诊断事件。 |
| DELETE | `case/discovery_recovery.py`、`case/discovery_events.py` | CLI 默认恢复、旧 feedback 重建、事件消费回执退出。诊断恢复继续使用已提交诊断事件和认识状态。 |
| EXTRACT / DELETE | `case/admission.py` → `case/budget.py:reservation_key` | `orchestration/diagnosis_read.py` 直接从预算模块取键。格式仍为 `network-read:{case_id}:{request_id}`。其余旧准入实现退出，实际读请求继续走现有权限校验。 |
| REPLACE | `case/application.py` 的 `_initial_result`、`_persist_initial` 和构造参数，`orchestration/diagnosis.py`、`orchestration/session.py` | 删除 `_discover`、`resume_discovery`、`discovery_reads`、`discovery_scope`、`LAB_QUERY_SCOPE` 及旧运行输入。已播种的未解 Need 直接交付现有 Scoping。 |
| DELETE / RETAIN | `case/orchestration/read_coordinator.py` 的旧增量缓存预填 | A 阶段追加识别的消费者。删除基于 `session.discovery.increments` 的缓存预填，保留实际读取后生成的缓存、同案复用、归档检查和事务。 |
| REPLACE | `case/context_pack.py`、`contracts/context_pack.py`、`orchestration/context_projector.py`、`case/presentation.py` | 删除旧反馈、专属 `PackGap`、排序信号和观测 fallback。运行时显式交付观测，保留 focus、ReadFeedback、当前 Need、结构引用、证据和工具参数。 |
| REPLACE | `network/capabilities.py` | 移除旧 planner 消费的 `discovery_intents`。保留操作、命令、参数、解析、注册和协议域校验。 |
| REPLACE | `entrypoints/cli.py`、`entrypoints/bootstrap.py`、`case/diagnosis_trace.py` | 三个显式离线模式替代默认恢复。导出实际阶段预算、诊断与 Scoping 事件、观测、证据、评估及失效记录。 |
| REPLACE | `case/sqlite_schema.py`、`case/sqlite_store.py` | 删除七张旧表、`discovery_one_in_flight`、专属 Repository API 与反序列化。保留 inventory、预算、诊断、修复和 `topology_discoveries`。 |
| DELETE / RETAIN | `case/scoping.py`、`case/need_evaluation.py` | 移除旧循环专用的 `block_discovery_scope` 和 `resolve_need_if_sufficient`。保留种子、授权、通用 Need 状态以及新 Scoping `NEED_ANSWER` 使用的充分性评价。 |
| REPLACE | `scripts/run_ctbench.py`、`tests/integration/run_scoping_experiment.py` | 清理旧构造参数和旧表快照字段。保留当前预算、目录、原始材料、拓扑和 Scoping 结果。 |
| REPLACE | `tests/integration/ctbench_hva_fixture.py`、`tests/integration/run_hva_experiment.py` | 旧绑定消费者改用新格式 Case 的 attested inventory、受授权的原始回显和证据版本校验。脚本现通过 `--source` 显式接收新版 Q1 捕获目录。历史实验使用对应 Git 版本。 |
| RETAIN | `scoping_seed.py`、`scoping_prior.py`、`scoping_discovery.py`、`discovery_update.py`、`discovery_projection.py`、关系与路径查询模块 | 保留现行 Scoping 提交与投影、原始观测、Need 状态、关系查询和 HVA `RequestDiscoveryAction`。 |
| INVESTIGATE | Q1 HVA 实验输入、P2/P3 拓扑读写差异 | 脚本入口和软件协作已验证。当前运行未生成新的真实 Q1 Case。拓扑关系消费差异和 Scoping 调查终止条件分别移交 P2/P3。 |

仅测试旧规划、专属执行、恢复租约和消费回执的用例随机制退出。有效保障通过现行 Gateway、Case、Scoping 和诊断读取用例继续验证，包括权责边界、部分 BGP 邻居回显、归档失败、事务回滚和一次收费。

## 4. SQLite 与旧库隔离

旧 schema 版本范围为 1–8。新版以 `user_version=9` 初始化完整 schema。初始化前先用只读预检识别不兼容文件，避开 WAL 切换和伴随文件创建。版本为 0 且有 WAL 文件的路径也会被拒绝，因为旧 schema 可能仍在未 checkpoint 的 WAL 中。并发首次创建在 `BEGIN IMMEDIATE` 内复核并初始化，schema 提交后启用 WAL。

在临时数据库核验了旧版 0、1 和 8、DELETE 与 WAL 两种模式、旧 DDL 仅存在于 WAL 的情况，以及未来版本拒绝。对比数据库及其归档和伴随文件的字节。新库通过 `sqlite_master` 精确检查当前表集合、旧表和索引缺失，以及 `PRAGMA foreign_key_check`。实际诊断库重开后能读取 Case、inventory、Scoping 结果、证据和账本。

## 5. P1-T01 至 P1-T15

| 验收 | 结果 | 验证依据 |
|---|---|---|
| T01 有 open Need 的模型启动 | PASS | `test_scoping_partial_stdout_commit_and_bounded_repair` 经 OpenAI SDK 的 MockTransport 到 Scoping 首轮。初始 Need 在工具输入可见且 SQLite 仍为 PENDING。首轮前无读命令，账本 revision 为 0，只有解释消耗。 |
| T02 无 open Need 的模型启动 | PASS | `test_probe_runs_without_context_need_and_toggle` 核对空 Need、保留的探测、Scoping 启用及原有跳过路径。 |
| T03 读取、归档与提交 | PASS | `test_initial_scoping_owns_open_need_and_shares_probe_budget` 读取后提交结构记录。重开数据库读取原始 stdout、证据和该结构引用。Mock SDK 用例另验证部分 stdout、来源范围和 GDA 交付。 |
| T04 未授权、超时及归档失败 | PASS | `test_permission_failures_do_not_dispatch` 和 `test_scoping_timeout_and_archive_failure_settle_the_dispatched_read`。被拒绝的操作零派发，已派发的失败各结算一笔，未生成可用的伪证据。 |
| T05 探测与单账本 | PASS | 关闭和开启探测各运行一次。探测事件可区分，首次 Scoping 工具前的 revision 和用量与最终账本一致。 |
| T06 无模型初始化 | PASS | `test_initialization_preserves_an_answerable_need_without_reading` 以有可调查 Need 的场景返回 CREATED，保留目录、范围、能力和 PENDING Need，诊断读取额度为 0。 |
| T07 显式验证计划 | PASS | `test_output_spec_shapes_the_presentation_without_inventing_a_conclusion` 通过正常 CLI 运行验证计划。空范围由 `test_empty_scope_refuses_device_level_verification` 在派发前拒绝。 |
| T08 CLI 模式 | PASS | 缺模式、旧 `--execute` 与多个模式组合均被 argparse 拒绝。三个保留模式通过 CLI 读取实际记录和输出。 |
| T09 新库创建与重开 | PASS | `test_new_schema_only_creates_current_tables` 以及跨进程、并发首次打开、诊断库重开测试。外键检查通过。 |
| T10 旧库拒绝 | PASS | `test_refuses_legacy_schema_without_touching_database_or_archive` 和 WAL 专项覆盖只读、读写、字节完整性与拒绝前未打开写连接。 |
| T11 ContextPack 与工具 | PASS | ContextPack focus、证据裁剪、ReadFeedback、结构引用、操作参数测试，以及 Mock SDK wire schema 和响应。旧字段缺失，正式工具能力可消费。 |
| T12 checkpoint、投影、图与 Repair | PASS | `test_diagnosis_checkpoint_modes_read_scoping_records_locally`、`test_offline_export_reads_terminal_sqlite_and_keeps_other_view_on_error` 和 `test_containerlab_pipeline_loads_dotenv_and_selects_stages`。 |
| T13 HVA scoped discovery | PASS | `test_native_verification_discovers_structure_and_resumes` 覆盖原生工具注册、授权读取和返回 HVA 后继续原委派。 |
| T14 删除闭包 | PASS | 十个指定模块、构造参数、动态消费者、持久化 API、配置和旧恢复入口已移除。静态扫描、CLI 构建、Mock SDK 实际工具派发和 SQLite schema 检查共同验证。 |
| T15 预算错误路径 | PASS | `test_session_start_rejects_budget_revised_after_initialization` 检测并发修改。Scoping journal 注入失败使观测、证据、关系和事件回滚，实际派发费用结算一次。GDA 准入与提交故障回归继续通过。 |

### T01、T03、T05 调用和计费摘要

下表为临时测试数据库中实际计数。所有账本均为 `VERIFICATION`，结束时待结算预留均为 0。

| 轨迹 | 首轮 Scoping 工具前 | 实际派发及提交 | 终态用量 |
|---|---|---|---|
| Mock SDK + CTBench 受控回放 | revision 0，`LLM_CALL=1`，`NETWORK_READ=0`，Need 为 PENDING | 两个 `read_cli` 执行，第三个因 Scoping 局部额度未派发。回显归档后调用 `submit_discovery_update` 并交接。 | revision 15，`LLM_CALL=5`，`NETWORK_READ=2` |
| Containerlab 假 Docker，探测关闭 | revision 0，`LLM_CALL=1`，`NETWORK_READ=0` | `read_network(CE, READ_BGP_PEER_STATUS)` 一次，剩余读取额度 7。提交结构记录后交接，网络视图 revision 2。 | revision 7，`LLM_CALL=4`，`NETWORK_READ=1` |
| Containerlab 假 Docker，探测开启 | revision 0，`LLM_CALL=1`，`NETWORK_READ=1` | 一次单独记录的探测，随后 Scoping 读取一次，剩余读取额度 6。提交结构记录后交接，网络视图 revision 2。 | revision 7，`LLM_CALL=4`，`NETWORK_READ=2` |

## 6. 免费回归与基线差异

基线从 `9034d26` 独立快照运行 `ANTHILL_LIVE_LAB=0 python -m pytest -q`，结果为 2234 通过、46 失败、1 跳过。38 项失败来自本阶段删除的 `test_discovery_runtime.py`。完整代码切换后的首轮结果为 2187 通过、8 失败、1 跳过。

### 既有失败待处理清单

下表八项均可在 `9034d26` 和 P1 最终回归复现。状态均为待处理，排期另行决定。

| 编号 | 用例 | 待调查项 |
|---|---|---|
| B01 | `tests/diagnosis/test_agent_roles.py::test_packaged_role_uses_full_prompt[diagnosis.verifier]` | HVA 打包提示词与测试预期不一致。 |
| B02 | `tests/integration/test_diagnose_entry.py::test_p1a_scoping_host_admission_and_partial_stops[bad-relation]` | 无效关系场景的实际停止码为 `SCOPING_CLOSING_LIMIT`，用例预期为 `SCOPING_INVALID_MODEL_OUTPUT`。 |
| B03 | `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[True]` | 完整结案场景读取 `read_feedback` 时失败。 |
| B04 | `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[False]` | 部分结案场景读取 `read_feedback` 时失败。 |
| B05 | `tests/unit/test_device_config_capability.py::test_permission_policy_allows_bgp_by_default` | BGP 配置段的默认授权与用例预期不一致。 |
| B06 | `tests/unit/test_p4_a_1_open_goal_and_assessments.py::test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | HVA 共享采集的设备范围检查拒绝了用例预期可读的请求。 |
| B07 | `tests/unit/test_raw_outputs.py::test_committed_case_authority_and_legacy_observations` | 原始回显读取触发 BGP 配置段的任务权限拒绝。 |
| B08 | `tests/verification/test_plan_admission.py::test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | 测试观察到一次验证计划，预期中的设备读取未派发。 |

最终文件以同一环境分四组跑完整套件，合计 2195 通过、8 失败、1 跳过。对照基线的失败用例 ID，8 项全部一致，新增失败为 0。定向验收的一组 31 项通过，另一组 9 项通过，保留的两个 Mock SDK Scoping 场景和两个 probe 模式已单独重复验证。

收尾时复测了 SQLite、无模型初始化、CLI 恢复、Scoping 启动和读取错误路径，共 28 项通过。

已执行 `compileall -q src/anthill tests scripts`、变更 Python 文件的 `ruff check --select F`、`git diff --check`、源码/测试/脚本消费者搜索，以及 CLI 和实验脚本帮助检查。所有测试均以免费软件回归方式运行。跳过项是需要显式启用的真实 Containerlab E2E。

## 7. 代码减法

统计口径为 `git diff --numstat` 中的产品源码、脚本和测试。规格及实施报告分别记录，原有 `.gitignore` 修改不计入。

| 范围 | 文件数 | 新增行 | 删除行 | 净变化 |
|---|---:|---:|---:|---:|
| 产品源码 | 29 | 78 | 4080 | −4002 |
| 测试及测试侧实验脚本 | 33 | 420 | 2949 | −2529 |
| 操作脚本与 README | 2 | 16 | 106 | −90 |
| 合计 | 64 | 514 | 7135 | −6621 |

产品源码删除量中，3116 行来自完整移除的十个模块。其余源码减法来自退出入口、Schema 和 Repository API、反馈投影及旧缓存消费者。

## 8. 后续边界

`submit_discovery_update`、`contracts/scoping_discovery.py` 的独立候选类型、`topology_discoveries`、`visible_discoveries` 和当前结构引用属于运行中的 Scoping 提交/消费路径。HVA 的 `RequestDiscoveryAction`、`VerificationHost._discovery_reads` 和相应回归仍用于已有 scoped discovery 或验证读取。历史文档和负向断言保留其历史或测试语义。

P2 的下一项交付是统一 Topology Pool 的专项实施规格，范围包括拓扑双轨和 `FIND_PATH` 消费边界。代码实施以 P2 规格正式冻结为前提。真实独立 Scoping 能力需在 P4 验收。Q1 HVA 实验脚本已检查入口和源码，尚未使用新生成的真实 Q1 捕获目录运行。

### P3 待审查事项

| 事项 | P1 后的实际行为 | P3 审查范围 |
|---|---|---|
| Capability probe 的职责边界 | `VerificationCaseApplication._probe_live_capabilities` 在启用的 Containerlab 模型路径上，按任务允许的设备和操作发起 BGP 摘要探测。派发计入 Case 读取预算并单独记录。结果进入能力目录与探测问题记录。 | 核对何时需要基础设施探测、目标和操作的最小授权、一次探测可支持的能力结论、预算和失败反馈，以及能力目录如何影响 Scoping 的动作可用性。 |
| Initial Scoping skip 条件 | `ScopingRunner.initialize_scoping` 在初始调查关闭时直接返回。没有可授权的初始调查设备或归档失败时记录跳过。没有可用读取且没有可复用的当前材料时也会跳过。 | 明确区分配置禁用、权限与归档硬边界、缺少初始种子、读取预算或能力不足及材料复用。审查各条件下的结果和交接反馈。与固定边界、空 frontier、预算和终止条件一并评审。 |

## 9. AGENTS.md 架构一致性与退出判断

已按 `AGENTS.md` §1–§5 核对 P1 调用链。Scoping 负责开放调查决策，Host 负责权限、预算、派发和持久化。诊断原始观测经现有 Gateway 和归档路径交付，GDA/HVA 可直接消费证据。现有拓扑表示按 §4.2 移交 P2，GDA/HVA 和修复的职责及授权边界仍按原契约执行。Capability probe 和初始 Scoping skip 按 §8 的交接事项在 P3 审查。

已按 §6–§8 核对旧执行链删除闭包、工作区保护和软件验收。P1-A 至 P1-D 完成，P1-T01 至 P1-T15 通过。八项既有全量回归失败已登记为后续事项。
