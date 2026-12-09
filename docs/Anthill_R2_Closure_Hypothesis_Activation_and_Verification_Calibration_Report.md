# Anthill R2-Closure · Hypothesis Activation & Verification Calibration

## 交付结论

**R2-Closure 工程验收通过。** 本轮在原有生产 Host、原生 Function Calling、Evidence Pool 与 SQLite 上完成候选生成说明、状态感知 Replanning、HVA 验证尺度和定向集成。历史前缀在新 Case 重建真实交付。免费续演验证了候选登记、判别委派、独立报告、认识修订及合法终止。两份最新真实档案的结案均为 PARTIAL。真实 GDA 的自主候选质量及真实 HVA 的评价尺度仍待各自实验。所有本轮验收和入口试运行的真实 Provider 请求为 0，费用 USD 0。

## 实施基线

分支 `feat/repair`，开工 HEAD `30cde24560953454b83072ed4b0597a64c785c14`，初始暂存区为空。保留用户修改的 `.gitignore` 和 `tests/unit/test_skill_registry_and_session.py`、九个 Repair 文件的已有删除及未跟踪的 `docs/archive_gda/`。Skills、真实轨迹和原文档案保持原状。两份最新真实运行的 SDK Trace 都标记相同开工 HEAD 和运行包哈希，工作树带已有更改。

| 指纹 | 开工 | 最终 |
| --- | --- | --- |
| 运行包 SHA-256 | `063bd94939826d7a25bc98b434eb485c898572dedd037210bb9aaa666b0923d1` | `213847485ec456770fd5c01e5d9fa0f85f51af9b55ffa67f66d4e88b3b4e5745` |
| GDA Prompt | `311a18c11fae6d0e37b3ae8b7b5593f6c8c02666b2f753066bd6b8ee92faf615` | `3329989c196b280147e5489adc36e1b72e58154c4cefc2eec3bb4927d127ca52` |
| HVA Prompt | `367c208263cb6059970f50ecd7b50d4d69522be99304befedae630dd27697cff` | `7c35c17ad09c491b983c6effcf9cc1d857e1228301df73ef87090f9c401fa865` |
| Scoping Prompt | `b8454a4c96da878ddcf58bbd3ad885487a41d190925864cdaf73aa0661b40a4a` | 同开工 |
| GDA TOML | `e07d4aaf053cec9a404274b610a77810cbff7f45c097ec6819097ad836412e85` | `5c32d2417b9bb45c7c93569e82a42d79235bad19e82c8a295ae97278f10ea5e3` |
| HVA TOML | `43acb25ae065c1bc57ad692d1b3a0d80326d9a109468e45c6f05f0f97c152547` | `1ebd900546408f53aac3d3d91a8200fca69192197438ac79aaf61edae4bd1bc4` |
| Scoping TOML | `bd9fe699be5b8852d7892cd19459f3dfdcdcd1cc0913043cc88784f1f86cafff` | 同开工 |
| Skills 聚合 SHA-256 | `f4778416d3fe63dd0fec69141b61144ba589e40744c32084f663aff10444477f`（16 文件） | 同开工 |

运行包哈希由 `runtime_source_identity()` 从加载源码计算。目录指纹使用排序后的相对路径、NUL 与文件 SHA-256 二进制摘要。Skill Git tree 为 `547883f25f1edf63659a2656e425541cfbc0cea9`。TOML 和实验脚本位于运行包哈希覆盖范围之外。配置版本 Scoping 17、GDA 42 → 43、HVA 29 → 30。两份历史 SDK 的实际模型均为 `deepseek-flash`、温度 0、关闭 thinking、每响应最大 6000 tokens。

生产 Case 上限为 36 次模型调用、600 秒、24 次物理读取、64 次 Evidence Access、64 MiB 归档扫描、128 KiB 模型原文和 2 次 Scope Pivot。初始 Scoping 局部限额 8 调用 / 8 读取 / 24 次 Evidence Access / 24 KiB / 180 秒。定向 Scoping 现行局部限额 12 调用 / 4 读取 / 12 次 Evidence Access / 60 秒。GDA TOML 为 20 轮、600 秒，HVA TOML 为 20 轮、300 秒。实际 HVA 分配按 Goal、租约和父级剩余额度核定，Case 起始保留 2 次调用和 24 KiB 原文给独立验证，另保留 1 次 GDA 收尾调用。预算、Scoping 和角色保护无改动。

R2 历史全量为 1356 passed、1 skipped，阶段检查点为 `44f07e0`、`f014bb9`、`b82c1bd`、`6106abe`，联合检查点为 `30cde24`。实际开工基线在隔离检出上恢复用户工作区的已有改动，首次隔离全量 1353 passed、1 skipped，另三项需 Git 读取历史 Prompt。恢复 Git 对象读取后原三项全部通过，合计 1356 passed、1 skipped。最初在活动树启动的基线因随后更新 Prompt 与测试而失去一致性，该批次不计入结果。

## 历史事实

| 事实 | Q1 20261209-111337 | Q37 20261209-111656 |
| --- | ---: | ---: |
| 总 / Scoping / GDA LLM_CALL | 21 / 7 / 14 | 18 / 7 / 11 |
| hypothesize / verify / HVA Assignment / REPORT | 0 / 0 / 0 / 0 | 0 / 0 / 0 / 0 |
| 正式依据 Span | 8 | 7 |
| 初次 Replanning | diagnosis:6 / SDK 0014 | diagnosis:5 / SDK 0013 |
| 初次 SETTLEMENT | diagnosis:7 / SDK 0015 | diagnosis:6 / SDK 0014 |
| 正式决定 / CaseStatus / 结案拒绝 | PARTIAL / COMPLETED / 0 | PARTIAL / COMPLETED / 0 |

两次都有合法的开放调查机会和原文。Q1 的公开观测含有双 Master 状态和相同的实际配置地址。Q37 在未成功加载相应 Skill 的情况下也没有登记 H。档案可核对模型实际收到的材料和采取的动作，内部选择动机仍未知。

## RC-A 候选生成

两次最新的 `hypothesize` 实际 SDK 说明为 “Save candidates with a mechanism, rationale and permitted fault targets. Evidence is optional.” 必填父字段 `hypotheses`，子字段 `mechanism`、`rationale`、`fault_targets`，`grounds` 可选。GDA 收到的字段只要求候选对象，Host 实际准入检查合法设备、归因边界和显式引用，并允许 UNASSESSED。无需 Claim、独立结论或配置锚点。仍保留对目录、找不到的来源、真实外 Case Span 和排除设备的拒绝。生产测试证明观察发生后可以登记非种子目标，后续同时可取证并委派。

修改后的说明为 “Register a tentative causal explanation for the symptoms while important conditions are still unresolved. Use the returned reference to guide investigation or request independent verification.” `verify` 在得到合法 H 引用后可检查未评价候选的实质未知，让 HVA 自主确定调查。GDA Prompt 合并证据尺度描述，原 4227 字节，现 4254 字节。SDK 工具定义为 `hypothesize` 1325 → 1312 字节、`verify` 3019 → 2987 字节。计算使用紧凑 UTF-8 JSON，去掉说明在参数根节点的重复。纯参数结构保持一致。历史 `revise` 为 1684 字节，`respond` 随 CTBench 任务输出类别而变化，本次保持原有分支。工具和 Prompt 的表达摩擦已确认，真实策略变化仍需实验。[RC-A 报告](Anthill_R2_Closure_A_Hypothesis_Tool_Semantics_Report.md)

## RC-B 可行动的 Replanning

历史 SDK 的实际提示是 “The previous rounds made no observable progress. Choose another available action or finish with respond and choose abstain.” Trace 另记录当前材料或报告的通用修订建议及不同的新观测，这两行没有投影到 SDK。两次 S2 的停滞计数都为 3，且没有 H、REPORT 或保留 Span。GDA 当轮可调用 `hypothesize`。历史 Q1 / Q37 在该次已派发请求后实际还有 19 / 20 个可用 LLM_CALL、13 / 15 个物理读取、44 / 45 个 Evidence Access。原文分别 13 / 10 个窗口。下一次请求均已进入 SETTLEMENT。

新请求将条件路径直接写在 `investigation_progress.conditional_paths`，Trace 保存同一列表。零 H 时使用当前合法观测引导可选的候选登记。已有 H 时按真实材料和委派能力提示验证，当前有适用的已交付 REPORT 时提示重新衡量候选。只有实际开放的工具才会被建议。新 H 会触发进展 RESET，重复机制及归因对象的登记不会因为新 ID 或新理由获得 RESET。拒绝保留独立记录。复用既有一次开放机会，无候选时仍按原来的条件进入 SETTLEMENT。[RC-B 报告](Anthill_R2_Closure_B_State_Aware_Replanning_Report.md)

## RC-C 独立验证尺度

HVA Prompt 的既有命题分解、独立读取、反证检查、Claim 与 Relation 保留。新段落明确可结合实际配置、操作观测、协议语义和判别性对照评价；观测能力限制自身没有方向性。全机制评价需要覆盖能改变因果或归因的条件。只影响精度的限制可列在 `rationale`，实质未决写进 `unresolved`。实际 REPORT 工具说明支持材料已经足够时完成报告。Prompt 从 4036 字节增至 4773 字节。

V1 用匹配的 passive 配置、接口运行状态、空邻居表和同进程对照建立充分间接支持，带合法配置锚点提交 COMPLETE。V2 的配置和邻居来自不同进程，没有活跃绑定，可保存 FULL_MECHANISM 的 PROVISIONAL 或 UNDETERMINED，也能保存 PREMISE_ONLY 的 SUPPORTED，三个分支均触发完整 RCA 缺独立支持保护。V3 的有效例外和活动 Hello 定时器提供反证，GDA 收到后修订 REFUTED，C07 仍拦截完整结案。每组由真实 Assignment、独立 HVA Receipt、带依据的 Claim、REPORT 和 SQLite 恢复证明工程支持。报告判断为 Mock 控制，Skills 指纹相同。[RC-C 报告](Anthill_R2_Closure_C_Verification_Calibration_Report.md)

## RC-D 生产链与专项实验

原始 SDK 回复分别从两份历史档案重放至 S2。以相同设备、命令、内容和字节范围绑定到新 Case，重建各自 Receipt。S0、S1、S3 由归档 SDK 及实际 SQLite 交付核对。Q1 续演完成暂定 H、唯一 Goal、HVA 独立 Claim / Relation / REPORT、GDA 采用和修订，提交 PARTIAL。Q37 两组无 H 的停滞续演分别提交合法 PARTIAL 和 ABSTAIN。COMPLETE 在 C 正例和 R1 历史成功回放中验证。C07 原子窗、独立授权、引用合法性、执行失败或预算耗尽时的 STOPPED / FAILED 保持。没有修改两份真实档案的结论。[RC-D 报告](Anthill_R2_Closure_D_Targeted_Integration_and_Decision_Experiments_Report.md)

GDA 对照入口冻结 Q1 的 SDK 0014。Baseline 使用实际历史 Prompt、工具说明、通用提示；Treatment 使用本轮实现。两组实际 SDK 保持原文、工具能力、任务授权、资源、模型和设置一致。每组三个独立运行，每次 2–3 个测量调用，首个合法 Goal 后停止 GDA 观测。需要单独授权最多 18 次真实 GDA 调用。材料质量、实际判别价值和失败类型与调用数一并记录。HVA 使用 V1、V2、V3 独立入口，建议的三次各 5 调用，共最多 15 次 HVA 调用，需要独立授权。两类 CLI 都经过同步、异步外部 HTTP 拦截下的实际离线启动。冻结指纹、费用估算、计量指标、停止和归因限制见专项报告。[实验设计与入口](Anthill_R2_Closure_D_Targeted_Integration_and_Decision_Experiments_Report.md)

## 联合验收矩阵

表中的批次对应下一节实际执行命令及审计文件。RC-A、RC-B、RC-C 的阶段命令及 basetemp 同样见各专项报告。

| ID | 测试函数 | 生产链证据 | 批次 |
| --- | --- | --- | --- |
| RC-T01 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | 原生注册表到 GDA SDK，工具与系统正文 | A、RC 联合 |
| RC-T02 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | 观测后准入未评价 H，随后实际读取 | A、RC 联合 |
| RC-T03 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | 无 Claim/REPORT 时创建，必填字段检查 | A、RC 联合 |
| RC-T04 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | 非种子中间设备归因入图 | A、RC 联合 |
| RC-T05 | `test_replanning_wire_guides_legal_investigation_or_close[empty]` | H 写入之后 SDK 开放 verify | B、RC 联合 |
| RC-T06 | `test_tentative_hypothesis_guides_follow_up_and_independent_revision` | GDA 在 H 后实际读取中间设备 | A、RC 联合 |
| RC-T07 | `test_replanning_wire_guides_legal_investigation_or_close[empty]` | SDK 有条件候选建议 | B、RC 联合 |
| RC-T08 | `test_latest_real_prefix_replays_through_host_and_continues` | 历史无 Span，重建实际确认窗口后建议候选 | RC 联合 |
| RC-T09 | `test_replanning_wire_guides_legal_investigation_or_close[candidate]` | 已有候选时 SDK 建议独立验证 | B、RC 联合 |
| RC-T10 | `test_replanning_wire_guides_legal_investigation_or_close[report]` | 送达适用报告后建议重新衡量并完成修订 | B、RC 联合 |
| RC-T11 | `test_replanning_wire_guides_legal_investigation_or_close` | SDK 菜单、建议与 Settlement 匹配 | B、RC 联合 |
| RC-T12 | `test_latest_real_prefix_replays_through_host_and_continues[q1-partial]` | 实际 SDK 指引，随后开放动作获准 | RC 联合 |
| RC-T13 | `test_replanning_wire_guides_legal_investigation_or_close[empty]` | 进展事件 NEW_COMMITTED_KNOWLEDGE，计数清零 | B、RC 联合 |
| RC-T14 | `test_repeated_candidate_and_rationale_only_edits_do_not_reset_stall` | Trace 验证重复与无效提交行为 | B、RC 联合 |
| RC-T15 | `test_accepted_open_goal_with_no_read_budget_is_blocked_without_handoff` 和 `test_latest_real_prefix_replays_through_host_and_continues` | REQUEST 分别明确阻塞或实际 Assignment | 全量、RC 联合 |
| RC-T16 | `test_hva_calibrates_report_on_distinct_delivered_material` | REPORT 保存、适用、实际 GDA 交付 | C、RC 联合 |
| RC-T17 | `test_hva_calibrates_report_on_distinct_delivered_material[v1-full_mechanism-SUPPORTED]` | 独立配置与运行来源、合法完整机制评价 | C、RC 联合 |
| RC-T18 | `test_hva_calibrates_report_on_distinct_delivered_material[v2-full_mechanism-PROVISIONAL]` | 接口观测缺匹配信息，保留实质未知 | C、RC 联合 |
| RC-T19 | `test_hva_calibrates_report_on_distinct_delivered_material` | PROVISIONAL/UNDETERMINED 均保存、交付 | C、RC 联合 |
| RC-T20 | `test_hva_calibrates_report_on_distinct_delivered_material[v2-premise-SUPPORTED]` | 局部覆盖不能满足独立 REPORT gate | C、RC 联合 |
| RC-T21 | `test_complete_cannot_bypass_authoritative_refutation`、V3 | C07 送达及原子保护、独立反证和修订 | C、全量 |
| RC-T22 | `test_latest_real_prefix_replays_through_host_and_continues[q37-partial]` | 零 H，正式 Span、SQLite PARTIAL | RC 联合 |
| RC-T23 | `test_latest_real_prefix_replays_through_host_and_continues[q37-abstain]` | 零 H，正式 SQLite ABSTAIN | RC 联合 |
| RC-T24 | `test_latest_successful_q1_archived_cognition_replays_through_production` 和 `test_hva_calibrates_report_on_distinct_delivered_material` | 配置锚点、独立 REPORT 准入正反例 | R1、C |
| RC-T25 | `test_settlement_uses_receiver_coverage_and_real_remaining_budget` | 只允许合法有限恢复及 respond | B、R2 |
| RC-T26 | `test_latest_real_prefix_replays_through_host_and_continues` | 历史 SDK/SQLite/原文，新 Case 交付并核对 S2 | RC 联合 |
| RC-T27 | `test_latest_real_prefix_replays_through_host_and_continues[q1-partial]` | Trace/SQLite 的 Replanning → HVA → Revision | RC 联合 |
| RC-T28 | `test_initial_scoping_bounded_handoff_preserves_small_captures_and_folded_large_archive`、`test_applicable_slices_cross_roles_once_and_empty_search_is_not_progress`、`test_one_topology_reaches_scoping_gda_hva_and_sqlite_with_variable_assistance` | 源码、SDK 原文、Skill 和 SQLite 拓扑 | R2、R1 |
| RC-T29 | `test_child_budget_preserves_parent_terminal_call` 和 `test_latest_real_prefix_replays_through_host_and_continues` | 子租约保护和生产总额度核对 | B、RC 联合 |
| RC-T30 | `test_frozen_gda_comparison_replays_both_provider_payloads` | 两组 SDK 验证模型参数、预算、覆盖、工具和受控 Goal 边界 | RC 联合、CLI |
| RC-T31 | `test_hva_calibrates_report_on_distinct_delivered_material` | 三组输入指纹及入口，独立 Assignment 评价链 | C、RC 联合、CLI |
| RC-T32 | 上述各实际函数及 CLI | 外部 HTTP 同步/异步保护与 MockTransport 的执行审计 | 全部 |

## 回归和静态检查

从仓库根执行。阶段执行和最终 SDK/SQLite/Trace 位于 `.anthill/ctbench/r2-closure-free/`。

```bash
export OPENAI_API_KEY=anthill-free-regression
export ANTHILL_STABILIZATION_Q1_REPLAY=1
export ANTHILL_R1_Q37_ARCHIVE=.anthill/ctbench/20261209-082017-Q37
export ANTHILL_R1_Q1_ARCHIVE=.anthill/ctbench/20261209-005213-Q1
rc_audit=.anthill/ctbench/r2-closure-free
rc_tests=tests/integration

.venv/bin/python scripts/run_r1_guarded_regression.py "$rc_audit/r2-regression-http.json" -q --tb=short \
  "$rc_tests/test_r2_graceful_settlement.py" "$rc_tests/test_r2_evidence_retrieval.py" \
  "$rc_tests/test_r2_incremental_hypothesis.py" "$rc_tests/test_r2_scoping_resource_allocation.py" \
  "$rc_tests/test_r2_q37_robustness.py" --basetemp="$rc_audit/r2-regression"

.venv/bin/python scripts/run_r1_guarded_regression.py "$rc_audit/rc-integration-final-http.json" -q --tb=short \
  "$rc_tests/test_r2_incremental_hypothesis.py" "$rc_tests/test_r2_closure_replanning.py" \
  "$rc_tests/test_r2_closure_verification_calibration.py" "$rc_tests/test_r2_closure_archive.py" \
  --basetemp="$rc_audit/rc-integration-final"

.venv/bin/python scripts/run_r1_guarded_regression.py "$rc_audit/r1-regression-http.json" -q --tb=short \
  "$rc_tests/test_r1_cross_scope_authorization.py" "$rc_tests/test_r1_skill_discovery.py" \
  "$rc_tests/test_r1_topology_extraction.py" "$rc_tests/test_r1_hybrid_topology_construction.py" \
  "$rc_tests/test_r1_multihop_integration.py" --basetemp="$rc_audit/r1-regression"

.venv/bin/python scripts/run_r1_guarded_regression.py "$rc_audit/s5-s6-http.json" -q --tb=short \
  "$rc_tests/test_p3_s5_verification.py" "$rc_tests/test_p3_s6_cognitive_integrity.py" \
  --basetemp="$rc_audit/s5-s6"

.venv/bin/python scripts/run_r1_guarded_regression.py "$rc_audit/regression-http.json" -q --tb=short \
  -o junit_family=legacy --junitxml="$rc_audit/regression.xml" --basetemp="$rc_audit/regression"
```

| 批次 | 结果 |
| --- | --- |
| RC-A | 30 passed，真实外 Case Span 补测 5 passed |
| RC-B | 13 passed |
| RC-C | 30 passed |
| RC-D | 5 passed |
| RC 联合 | 19 passed |
| R2 | 13 passed |
| R1 | 18 passed |
| S5/S6 | 13 passed |
| 最终全量 | 1374 passed、1 skipped，0 failures，约 6 分 15 秒 |

全量唯一跳过项为 `test_live_lab_discovery`，需要启用 `ANTHILL_LIVE_LAB` 和已部署的 Containerlab。新增 RC 文件通过仓库 Ruff 规则。既有代码和脚本的修改文件通过与 R2 同口径的 Ruff `F,B020`，编译与 diff 空白检查通过。

```text
External HTTP attempts: 0
Real Provider requests: 0
Real Provider cost: USD 0
```

## Git 检查点

| 阶段 | 提交 | 含测试及文档的增删行数 |
| --- | --- | --- |
| RC-A | `5d7a4d7` | +111 / −7 |
| RC-B | `5b0aea8` | +302 / −46 |
| RC-C | `c94541b` | +307 / −4 |
| RC-D | 本报告所在提交 `test(rc-d): validate hypothesis activation and prepare decision experiments` | 以该检查点 Git diff 为准 |
