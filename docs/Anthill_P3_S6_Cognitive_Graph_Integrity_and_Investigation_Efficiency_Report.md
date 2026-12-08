# Anthill P3 S6 · 认识图完整性与调查效率

2026-12-09，Asia/Shanghai。S6-A 至 S6-E 均已建立本地 Git 检查点。联合免费验收验证了旧 GDA Claim 动作退出、HVA 独立评价、认识来源与终态绑定、局部和完整诊断的表达，以及调查反馈复用。

## 开工基线

| 项目 | 实测值 |
| --- | --- |
| 分支和开工 HEAD | `feat/repair` · `46a99d43cd14f975fd0e7b6609826fc04b9b15de` |
| 工作树 | 原有 `.gitignore` 修改、九个 Repair 文件删除及未跟踪的 `docs/archive_gda/`。均未被暂存或修改。 |
| 开工生产包 SHA-256 | `c710ef2fc1e63d02700723d56809d9f0a307b69eb7be04e91564c6de098de69f` |
| S6 生产包 SHA-256 | `d695b42f0d9abd05014e091cfc6753f082670ac44c8a520828f5f7dd80a07bda` |
| 开工 GDA / HVA / Scoping Prompt | `48012feeaca10fce31228c591c754d3db916ccf10fd45fec652abad9adf941f6` / `f6b1c00138a055fcaf7d00a63f5388d7407bcd2953b656c9cd541f4f7fcbc3cc` / `ae378f8a9c57195bc8988d7d1829f91bf14e295ca17b61a47ad460414366674e` |
| S6 GDA / HVA / Scoping Prompt | `80d5599e53f4a6ff36635e1b9f79e3c52859fd51dea1fd64562ac593a30dce33` / `367c208263cb6059970f50ecd7b50d4d69522be99304befedae630dd27697cff` / `9510790be6d0416ca500f70ebd8e66242ab8dc018e262f363feb2f9ff44f59f8` |
| 最新真实 Q1 包指纹 | Trace 记录提交 `dfb2d5df6c5deb58dd6550b6085b401c34951deb` 且工作树有修改。实际加载包指纹与 S6 开工及 S5 报告一致。 |
| 最新真实 Q1 文件 | `.anthill/ctbench/20261208-232458-Q1/`。结果 JSON SHA-256 `43bfb73a352d06a75c07ad365ab6dbf311245385fe4226b705869e7fd1b0aadd`，SQLite `fa315d84e4433a122c5ccccb6968585da964f1a7a49a46da43c192ac31c8fd0b`，公开题面 `e8dc3957e382be23ca28d6db6a14e173f0f3b4b511ccdfa4f2c3e55171c31c7b`。 |
| 最新 Q1 SDK 档案 | 29 请求、27 响应，缺 #16、#23 响应。排序文件名、NUL 分隔符和各文件二进制 SHA-256 合成指纹为 `32f6188aa266cdbff04690dd3872da1cce0b30378e5340c7a9b5fa23e371394a`。 |
| Case 账本 | 36 LLM_CALL、24 NETWORK_READ、64 EVIDENCE_ACCESS、64 MiB ARCHIVE_SCAN_BYTES、128 KiB MODEL_RAW_BYTES、2 SCOPE_PIVOT。Case 时限 600 秒。 |
| 生产角色上限 | 初始 Scoping 本地 18 次调用、12 次读、24 次访问、64 KiB 原文、180 秒，并受 Case 保留量限制。GDA supervisor 20 轮，并保留 1 次正式收尾。HVA 规划上限 20 轮，由 Assignment 实际资源封顶，历史 Q1 委派获得 16 LLM_CALL；Case 保留 2 LLM_CALL 和 24 KiB MODEL_RAW_BYTES 用于验证。 |
| 开工回归 | S5 历史 1319 通过、1 跳过。开工第一次并行试跑在编辑中读到了新旧 Prompt，1 项对照失败；从开工提交重建隔离副本并还原已有删除后复跑为 **1319 通过、1 跳过**，与 S5 一致。基线外部 HTTP 尝试 0。 |

## 工作包和源码责任

| 工作包 | Git 检查点 | 处置、生产者和消费者 | 定向结果 |
| --- | --- | --- | --- |
| A | `4049c72` | DELETE GDA `_ACTIONS` 中的 Claim schema 和常规准入；REPLACE 角色指令及旧回放的受控 Claim；RETAIN `stage_cognition`、HVA Claim、历史版本和跨主体独立评价。SDK 菜单和 Action Space 沿同一生产快照核定。 | 54 + 16 通过 |
| B | `0b3884f` | REPLACE `cognition_view` 的中性来源投影和 `bind_decision_basis` 的来源绑定。HVA/Host 在实际引用处记录 Receipt，REPORT 固定采用的来源，GDA 结案消费其合法闭包。RETAIN 既有事务、关系和报告当前性。 | 63 通过，来源复验 6 通过 |
| C | `cb4e95d` | REPLACE `diagnostic.l2_adjacency`、`diagnostic.vrrp` 的状态和转发知识；原有 `learn` 投影给 HVA。RETAIN 已有命令权限及 Parser。 | 2 通过 |
| D | `9280c1d` | COLLAPSE `EvidenceAccess.prepare_delivery` 中权威未变时的重复拓扑执行；REPLACE 已可见反馈和角色指引；RETAIN stamp、原文恢复、进展、停止条件及预算。 | 103 通过 |
| E | `739b6f9` | REPLACE `respond` 的残余条件传递及重复引用投影。RETAIN 真实备选 H、完整 RCA 准入和三种诊断状态。历史前缀与目标生产链并行提供验证证据。 | 40 通过，联合定向 13 通过 |

各检查点在 `src/`、`scripts/`、`tests/` 的增删行数分别为 A +68/−48、B +205/−35、C +123/−13、D +36/−7、E +256/−19。Git 总计则为 A +2113/−53、B +229/−35、C +141/−13、D +59/−7、E +1443/−21，A 和 E 的总增量包含原有规格首次纳入版本控制。

[工作包 A](Anthill_P3_S6_A_Agent_Claim_Ownership_Report.md) · [工作包 B](Anthill_P3_S6_B_Cognitive_Graph_Integrity_Report.md) · [工作包 C](Anthill_P3_S6_C_L2_Verification_Knowledge_Report.md) · [工作包 D](Anthill_P3_S6_D_Investigation_Efficiency_Report.md) · [工作包 E](Anthill_P3_S6_E_Diagnosis_Projection_and_Integration_Report.md)

## 历史对照与实际生产链证据

- 真实 Q1 保存 8 个 Evidence、5 个 Claim、1 个 Hypothesis。GDA 在 SDK #10 用一批创建两项认识，HVA #22 创建三个 Claim。双 Master 和双侧重复实 IP 的判断分别存在两个生产者创建的命题，历史图只有四条 Span → H 的中性边。HVA REPORT 采用三个 Claim，历史结果同时有空 Span 反向索引和空的 Claim 来源 Receipt。
- 新运行按实际档案重放 #1–10。#10 的 GDA `claim` 保留在被重放的原始动作内，由生产 parser 返回 `TOOL_NOT_EXPOSED`。#11 是明确受控的 abstain。原历史前缀的相邻两次 restore 在新 Trace 仍为 ALREADY_IN_CONTEXT。缺失的响应和退出工具之后的历史动作未续演。#22 Claim、#27 REPORT、#28 revise、#29 respond 来自只读原始 SDK/Trace 审计。
- S5 T2 的共享 Host 测试重放历史式 GDA Claim，再以真实 Assignment 身份评价其 `@1`。同一命题保留两个独立生产者，跨主体改写被拒。真实 SDK 的生产正例另验证 HVA 创建 Claim、取证后更新同一陈述、GDA 实际接收认识并采用报告。等价识别由 Mock 明示选择。
- S6 complete 实测样本保存在 `p3-s6-free/s6-e/test_latest_q1_controlled_grap1/complete/`。SQLite 的 `cognition_committed` 中，`claim:e9e0dcca30c855248ef9414211ae974b@1` 从 UNDETERMINED 变为 SUPPORTED，后续无新 陈述版本。新依据 `span:d6afac4e…` 经 `observe` 实际归档并获得 HVA Receipt `c6f56c0b…`。图将它投影为该 Claim 的 GROUNDS。显式 C → H 的 SUPPORTS 来自下一次 HVA `relate`。另一 Claim `claim:826cdb448f6f597891d9763aba5a7684@1` 指向同个 H 的 GROUNDS。
- 实测 REPORT `REPORT:6c230823d53ce70f30e360ed` 固定采用两条 Claim 的 v1 版本和三个 Span。配置 Span 在直接 GDA 绑定和间接 Claim／REPORT 绑定中各有本角色的 Receipt。同一个直接 Span 的 `claims` 反向索引指向正式采用的地址 Claim；不同范围的 Span 保持独立。SQLite 恢复、Graph 和正式 JSON 引用一致，REPORT 审计显示实际交付、适用且在 revise 与 respond 中采用。仅通过 REPORT 消费新采集的原文不会产生 GDA 原文 Receipt。真实 Mock SDK #12 同时携带两条 Claim 和 REPORT。终态绑定 H 快照 v2、机制 v1，以及 CORE_SW_01 的 Vlanif120 配置条目。该精确配置 Span 的 GDA 直接 Receipt 为 `803773b1…`，HVA 间接 Receipt 为 `8e5a24ec…`。
- complete 的接收处置材料是明确标记的合成补充，partial 则只使用已冻结的历史材料并保存通告到达及处理未决。合成材料用于检验工程闭环。历史真实 Q1 的评分行匹配，仍缺通告接收及处理的直接观测。

## 效率和认识质量

| 样本 | Scoping / GDA / HVA SDK | 查询 / 执行 / 复用 | ALREADY_IN_CONTEXT | EVIDENCE_ACCESS | ARCHIVE_SCAN_BYTES | MODEL_RAW_BYTES | Native 批次 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 最新真实 Q1 | 6 / 7 / 16 | 7 / 7 / 0 | 4 | 30 | 458727 | 40970 | 14 |
| 真实动作前缀 + 受控 abstain | 6 / 5 / 0 | 4 / 4 / 0 | 2 | 12 | 187452 | 21200 | 1 |
| S6 受控 partial | 3 / 4 / 4 | 0 / 0 / 0 | 0 | 8 | 120814 | 17930 | 4 |
| S6 受控 complete | 3 / 4 / 6 | 0 / 0 / 0 | 0 | 8 | 122474 | 18594 | 6 |
| S6 受控 complete 含备选验证 | 3 / 6 / 6 | 0 / 0 / 0 | 0 | 8 | 175734 | 18594 | 6 |

查询列来自有实际执行状态的 `evidence_access` search 和 query_topology，restore 按 ALREADY_IN_CONTEXT 单列。按同角色和原始 JSON 参数统计，真实 Scoping 四个 explore 选择器各异。HVA 有 8 次重复 restore 和 1 次重复 search 请求。真实 Scoping 前三轮各有新的已提交结构或交付，第 4、5 轮 INCREMENT，随后进入 return-only。S6 Mock Scoping 两个读批次获得新的提交结构，第三轮交接。历史 SDK 的认知动作是 1 hypothesize、2 verify、2 claim 批次、0 relate、1 report、1 revise。S6 complete 是 1 hypothesize、1 verify、2 HVA claim 批次（新建、更新）、1 relate、1 report、1 revise。固定动作的调用数不能外推为真实模型效率变化。

控制相同 Scoping 动作的 D 组，开启复用时后端执行从 5 次降至 2 次，复用 3 次。两组资源和进展相同，各有 7 LLM_CALL、6 EVIDENCE_ACCESS、868 B ARCHIVE_SCAN_BYTES 和 217 B MODEL_RAW_BYTES。更早的 S1–S4 原档案也使用更新后的脚本完整重放，22 次请求、正式 complete、1 次查询复用、无回放错误。

真实 Q1 的 `display vlan` 支持本地成员与 tagged 状态。根据接口角色、链路与聚合成员选择、STP 实例、路径两端对应及协议回显，才能进一步判别单个成员受阻、整条路径不可用、通告未达与通告到达后拒收。Skill 和报告合同允许在局部事实已成立时同时保留完整机制未决。真实 Agent 是否按这些区分选择取证、复用既有 Claim 或在同一 Claim 上自主修订评价，仍需获授权实验。

## 实际验收映射

下表使用各工作包报告的命令和最终全量命令。测试函数名均对应免费执行的用例，测试产物保存在 `.anthill/ctbench/p3-s6-free/`。

| ID | 实际通过的测试或审计 |
| --- | --- |
| S6-T01 | `test_latest_historical_gda_claim_is_rejected_on_the_real_wire`，真实旧动作及下一 SDK 拒绝反馈。 |
| S6-T02 | `test_latest_q1_controlled_graph_report_and_formal_projection`，无 GDA Claim 开 H 并委派。 |
| S6-T03 | `test_s5_t2_claim_update_uses_the_new_observation`，共享 Host 的历史 Claim 夹具独立评价并拒绝跨主体陈述修改。 |
| S6-T04 | `test_s5_t2_claim_update_uses_the_new_observation` 与 S6 complete 两支，先取新 Evidence 再更新原 Claim。 |
| S6-T05 | S5 T2 与 `test_latest_q1_controlled_graph_report_and_formal_projection`，Workbench 和恢复 E → C。 |
| S6-T06 | `test_s5_t1_t3_q1_investigation_and_missing_causal_link` 与 S6 complete，HVA 显式 C → H。 |
| S6-T07 | S5 T2 的 refute 分支与 `test_report_preserves_explicit_relation_without_inferred_edges`。 |
| S6-T08 | S5 T2，SQLite 记录作者的陈述改写和评价历史。共享 Host 夹具另外验证同版独立评价。 |
| S6-T09 | `test_native_report_controls_complete_rca[claim_basis]` 与 S6 目标链，精确 Span、反向索引及主体 Receipt。 |
| S6-T10 | `test_s5_gda_window_requires_independent_hva_delivery`，另有 GDA 伪造 Span 的 `test_rejected_span_does_not_commit_domain_delta`。 |
| S6-T11 | `test_s5_report_closure_uses_latest_evaluation_for_same_statement`、`test_complete_cannot_bypass_authoritative_refutation` 及 C3 报告当前性负例。 |
| S6-T12 | `test_l2_skill_preserves_local_facts_and_delivery_uncertainty` 的两组合成材料、Skill SDK 及授权负例。 |
| S6-T13 | 同 L2 测试及 S6 Q1 partial，局部 SUPPORTED 与完整 PROVISIONAL/UNDETERMINED 独立。 |
| S6-T14 | `test_scoping_repeated_query_tracks_material_and_stops` 同一动作的双臂计量。 |
| S6-T15 | `test_full_restore_distinguishes_folded_and_visible_on_wire`，实际 SDK 反馈及合法引用。 |
| S6-T16 | `test_topology_reuse_requires_same_authority_and_visible_result` 与 `test_visible_search_reuses_only_confirmed_current_archive_windows`。 |
| S6-T17 | `test_full_restore_distinguishes_folded_and_visible_on_wire` 与 archive search 当前性测试。 |
| S6-T18 | S6 Q1 complete，单 H 且空 alternatives。 |
| S6-T19 | S6 Q1 complete_with_alternative，Claim 冒充被拒、真实 H 留下处置。 |
| S6-T20 | S6 Q1 complete/partial，历史前缀的新 abstain 及 `test_formal_abstain_commit_and_recovery`。 |
| S6-T21 | `test_complete_cannot_bypass_authoritative_refutation`、`test_native_report_controls_complete_rca`、`test_execution_end_without_formal_response`，以及 `test_native_batch_keeps_candidate_when_a_sibling_call_is_invalid`。 |
| S6-T22 | S6 目标链恢复和正式 Result 严格相等，`test_native_report_controls_complete_rca[commit_failed]`、C3 导出及伪造 Span 原子负例。 |
| S6-T23 | S6 目标链 LLM_CALL 36，`test_hva_closing_delivers_formal_report` 与 `test_precise_correction_reaches_provider_as_paired_result`。 |
| S6-T24 | 全量套件拦截同步及异步外部 HTTP transport，SDK 回放 MockTransport，未产生受控脚本付费记录。 |

## 下一轮真实 Agent 实验准备

只准备命令。使用同一冻结本地 CTBench Q1 服务、模型、非思考参数、预算、公开题面与权限。题面文件保持与现有可执行入口一致，`CTBench_question/q1_full_question_information.json` 的 SHA-256 为 `931278911bd0be8264505850a3efd5290eeaa74158b38b2d1796c3da8b124417`。生产入口按公开任务和授予的范围创建 Case。三次使用同一已核对的环境配置及新目录，保持 `ANTHILL_MODEL_CONTEXT_TOKENS`、`TRACE_ACTION_TAGS` 和其余运行配置固定。

```sh
export ANTHILL_DIAGNOSE=true
export ANTHILL_DEEPSEEK_THINKING=false
export OPENAI_BASE_URL=https://api.deepseek.com
anthill_s6_expected=d695b42f0d9abd05014e091cfc6753f082670ac44c8a520828f5f7dd80a07bda
anthill_s6_series=.anthill/ctbench/p3-s6-live/authorized-series-01
for anthill_s6_run in 01 02 03; do
  anthill_s6_package=$(.venv/bin/python -c 'from anthill.case.diagnosis_trace import runtime_source_identity; print(runtime_source_identity()["package_sha256"])')
  test "$anthill_s6_package" = "$anthill_s6_expected" || break
  .venv/bin/python scripts/run_ctbench.py --question 1 \
    --server http://127.0.0.1:8030 --model deepseek-flash --archive-sdk \
    --run-dir "$anthill_s6_series/run-$anthill_s6_run" || break
done
```

最新 Q1 已保存的 27 份响应计 640566 输入 token，其中 184832 缓存命中，及 10791 输出 token。已记录用量按 DeepSeek Flash 同一峰时/非峰时费率估算约 USD 0.075–0.151 一轮、USD 0.226–0.452 三轮，未含两份缺失响应的计量。同量全部走峰时未缓存约 USD 0.615 三轮。按每轮 36 次、每请求历史最大 36579 输入及 6000 输出，峰时无缓存压力估算三轮约 USD 1.96。若以官方 1M 上下文为输入保守包络，36 个请求槽 × 3 的估算上界约 USD 33.18，底层重试和 Provider 账单以实际计量核算。这一入口没有美元硬停止。 [DeepSeek 官方价目](https://api-docs.deepseek.com/quick_start/pricing/)

每轮记录 Scoping 交接轮次、GDA 首个 H 和 Goal、HVA 自主分解及独立取证、同一 Claim 是否基于后续观测更新、关系与 Receipt、REPORT 覆盖和局限、GDA 采用及修订、终态及错误、设备与配置锚点、各角色调用、缓存与时间和费用。三轮 Q1 用于检验同一生产路径，不作跨协议泛化。

## 复现和交付核对

- S5 专项 `tests/integration/test_p3_s5_verification.py` **7 passed**，S6 专项 `tests/integration/test_p3_s6_cognitive_integrity.py` **6 passed**。两者用 `ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q` 分别运行，`--basetemp` 为 `s5-regression` 和 `s6-tests`。
- 首次 S6 全量回归发现早期 P0 测试仍以已退役的 GDA `claim` 检查批次子动作错误。该测试迁移到生产 `relate` 的非法本地引用，仍断言精确的 `FORMAL_REF_REQUIRED` 与同批合法 Hypothesis 持久化。其定向复验 **1 passed**。全量首次结果保留为 `regression-before-legacy-test-migration.xml`。
- 旧 S3 回放入口以 `scripts/run_p3_stabilization_replay.py .anthill/ctbench/20261208-210334-Q1 --run-dir .anthill/ctbench/p3-s6-free/s3-older-fixture` 验证了完整旧档案在新合同下仍可重放。最新 Q1 回放用相同入口加 `--stop-after 10`，切换点以后使用明确命名的受控响应文件。
- 全量命令使用 `ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression`，参数为 `pytest -q --tb=short -o junit_family=legacy --junitxml=.anthill/ctbench/p3-s6-free/regression.xml --basetemp=.anthill/ctbench/p3-s6-free/regression`。通过在同一个 Python 进程为 httpx 同步及异步真实 transport 加 guard 后调用 `pytest.main` 执行。guard 拒绝并计数外部 HTTP，回环测试的本地路径和 MockTransport 保留。
- 静态检查包含工作树、暂存区及从开工提交到 S6 检查点的 `git diff --check`，并对修改的 Python 文件执行 Ruff `F,B020` 和 `py_compile`。保留历史真实 SQLite、SDK 和原文。00、04、05 原来被 Git 忽略，为交付定点同步而显式纳入检查点。工作区已有用户文件修改未进入 S6 提交。
- 最终全量免费回归 **1326 passed、1 skipped（177.17 秒）**，无失败或错误。唯一跳过的是原有 `test_live_lab_discovery`，它依赖已部署的真实 Containerlab。隔离开工基线与最终套件均记录外部 HTTP 尝试 **0**。本轮实际真实 Provider 请求 **0 次**、费用 **USD 0**。
- 最终 Ruff F/B020 和 25 个修改的 Python 文件的字节码检查通过。归档 SQLite 与原始 Q1 结果复核 SHA-256，均与开工记录一致。
