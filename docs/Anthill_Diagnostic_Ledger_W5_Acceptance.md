# Anthill Diagnostic Ledger W5 独立验收

## 1. W0–W4 工程基线

原检出为 `codex/diagnostic-ledger-w4`，HEAD 即 W4 验收报告 `438dc2ea764991dedb3cb1bd8f80914a64d30a68`。工作树干净，无进行中的 merge、rebase、cherry-pick。git worktree list 中其他工作树不占用目标或来源，未清理旧工作树。核查 branch -vv、全引用图、各报告提交与 merge-base。原 `feat/repair` 为 `00919bbdd22594c5a329bf18e60b3013e74b9bbb`，已有 R1–R7 2b2e7d41、Evidence 驻留解耦 83fe1206、R8 b151946c 及其报告。

`git rev-list --left-right --count feat/repair...codex/diagnostic-ledger-w4` 得 0 / 12。逐项核实 W0 eb4633d5、W1 d635abe3 / 60242c73、W2 74106160 / e94d4340、取消 W09 18d2b669 / 修正报告 c67115e3、W3 cc93d23a / 2e90f390、W4 6a243454 / 438dc2ea 均在同一祖先链。切换 feat/repair 后只执行一次 `git merge --ff-only codex/diagnostic-ledger-w4`，无冲突，无新合并提交。合并后目标与来源同为 438dc2ea，diff 为空，报告、配置授权、SQLite 34、_coverage_review 和 terminal_ledger 均在。复核后才从该点建立 `codex/diagnostic-ledger-w5`。基线直接使用该 SHA 和保留的 W4 分支，未加标签。

合并时已包含的本地分支如下，含目标自身。祖先关系不表示另行批准任何实验。

```text
backup/main-2026-11-29
codex/case-base-anthill-case.U3ouhN
codex/diagnosis-refactor
codex/diagnostic-ledger-w0-w1
codex/diagnostic-ledger-w2
codex/diagnostic-ledger-w3
codex/diagnostic-ledger-w4
codex/evidence-observation-residency
codex/f1-l4-admission-route-input
codex/network-base-anthill-net.A3MScA
codex/p1-legacy-discovery-removal
codex/p2-unified-topology-pool
experiment/scp-default-retain
experiment/scp-default-retain-draft
feat/finding
feat/multi-agent-runtime
feat/repair
fix/agent-tool-feedback
integration/communication-runtime-474b9fd
integration/host-a05a6ed3-repair
main
refactor/communication-runtime-v11
refactor/host-persistent-v11
refactor/resource-budget-realignment
refactor/topology-semantic-model
refactor/unified-agent-communication
```

未合入目标且保持原状的本地分支为 codex/infra-base-anthill-infra-1797355898325、context/projection-phase1、context/projection-phase2、fix/q1-022256，另有本轮新建且未合入的 W5。现有远程跟踪引用中 origin/feat/kb-skills-prefetch 不在目标历史中，origin/main、origin/backup/main-2026-11-29、origin/feat/repair、origin/refactor/topology-semantic-model 均已在目标历史中。未推送、未删除引用、未改 main。

## 2. 提示词与真实 SDK

生产路径为 src/anthill/agents/registry.py 的 AgentRoleRegistry.from_package → from_directory → _load_definition，按 definitions 同目录 TOML 的 prompt_file 加载 Markdown，写入 AgentBlueprint.instructions 并参与 configuration_fingerprint。host/executor.runtime_hooks 与 host/tools.register_tool 提供领域工具，host/loop._turn、_invoke 按配置及运行状态过滤并提供通信，host/dispatch.dispatch 重验调用。infrastructure/agent_backends/structured_openai.py 的 invoke、_render 把 instructions 放入首条 system 消息。未修改任务解释阶段、模型、配置或工具实现。角色指纹随正文变化，A/B 应分别新建 Case，不能混用不同版本的恢复状态。

修改前在整合基线、修改后在 W5 四份账本测试中用临时 httpx.MockTransport 捕获最终请求。逐条比对 system 与对应 UTF-8 文件，剔除自定义 fixture.writer 后为 300 / 342 条，包含不同脚本与故障分支，数量不用于判断调用成本。指纹取每个菜单按 JSON 对象键排序、数组保序、紧凑 UTF-8 序列化，去重排序以换行连接后取 SHA-256 前 16 位。逐角色直接比较菜单集合相等，包括各字段、说明与顺序。

|角色 / 文件|请求数前后|字符前后|词汇计数前后|UTF-8 字节前后|菜单数 / 指纹前后相同|
|---|---:|---:|---:|---:|---|
|Scoping / scoping.md|104 → 110|1808 → 1365|1328 → 1017|4604 → 3513（−1091）|3 / 9a9f35f11aa825fb|
|GDA / diagnosis.md|164 → 187|6352 → 6358|4874 → 4885|16626 → 16686（+60）|4 / c7fc70004e43152a|
|HVA / verifier.md|32 → 45|5064 → 4870|3618 → 3553|12590 → 12290（−300）|1 / 4f7b894ccba07704|

字符含标点和换行。中英混排词汇计数使用 `[\u3400-\u9fff]|[A-Za-z0-9_]+`，每个汉字或连续英文数字下划线串计一单位，未进行中文分词，也不等于 Token。独立 Prompt 提交 cc38ef75。精确逐行差异可运行下列命令，另交付 W5-prompts.diff、W5-SDK.json（前后完整 system 与去重的公共菜单，无个人轨迹）。

```sh
git diff 438dc2ea cc38ef75 -- src/anthill/agents/definitions
```

### 2.1 分段审阅

- Scoping 保留症状引导、观测来源、最小物理子图、增量修正和交接后补查。合并重复的取证及交接段，删除参数示例，纠正双逗号。明确已知角色、未确认连接和只读对照边界。实际输入包含“结构路径不能证明实际转发”“是否扩大候选调查范围由 GDA 判断”。
- GDA §1–2 用前向和返回路径及实际观测选候选，替换反复逐台穷举和强制委托的要求。区分五类调查认识、重开、多对多和未出现的必要功能。§3–4 保留症状驱动与证据驱动、当前目标与额外发现、最小充分片段，补充局部无匹配不足以证漏配。§5–6 保留精确版本和反证处理，区分请求分享 Evidence 与假设关联已交付 Claim。§7–9 保留单根因先保存、部分诊断、弃权及归属，增加多余配置、输出约束和“一次覆盖提醒，本次尚未结案”。不为结案改写未知。
- HVA §1–2 保留独立演绎与横向调查，明确有权读取的已知设备无需先登记。§3–4 将 revise 字段教程替换为有源命题、只修订本人当前版本和独立复核共享材料。§5–7 增加“记录相关 Evidence 和独立 Claim，无需强行关联受托假设”，明确 INFORM 后原委托开放，报告区分已读、已分析、未核实。保留四类判断及掩蔽风险，取消强制假想修复推演。
- 勘误提交 65884c2c。现行 Anthill_Diagnostic_Workflow_Adaptation_Design.md 原受 docs/.gitignore 排除，本次纳入跟踪，因此 Git 显示整份新增。随附 W5-errata.diff 对照原本地文件。仅修订 W09、W-T07 及相关职责、请求与报告示例。当前三角色中只有 HVA 配有 record_claims。REQUEST.references 分享 E，HVA REPORT 引用当前合规 Claim，coverage 仍为 FULL_MECHANISM / PARTIAL，范围细节放 reason。未修改历史验收报告。W4 实施依据为上轮用户要求和仓内验收报告，未假定存在额外 W4 实施文件。

### 2.2 实际工具边界

常规调查共有 record_evidence、search_evidence、inspect_evidence、read_observation、search_observations、recall_context、query_topology、read_cli、list_commands、load_skill、wait、inform。以下为观察到的状态差异。

- Scoping 初始另有 record_topology、correct_topology、handoff，交接后补查出现 report，强制交接时只剩 handoff。
- GDA 正常负责人另有 request、update_ledger、record_hypotheses、revise_hypothesis、retract_relation、save_diagnosis、finish_diagnosis。另观察到无 CLI、非根无结果工具、非负责人无账本写入的菜单。
- HVA 活动委托另有 request、report、record_claims、retract_relation。未获取账本、假设写入或结案能力。

test_claim_grant_follows_configured_tools 的自定义角色按显式配置获得能力。test_general_has_no_claim_tool_even_with_delivered_evidence 中 GDA 已见 E1 仍不能写 Claim，原合法关系撤回保持。没有修改 Tool Description、公开 Schema、授权、Host、Graph、账本、Context、驻留、预算、SCP 或输出层。

## 3. 多根因实际交互

测试提交 7691cbd2。复用 tests/integration/test_ledger_w2.py 的 test_independent_discovery_and_result，下文称“综合”。新增 multi 分支使用录制 CLI fixture、生产 Host、SDK MockTransport 和临时 SQLite。H1、H2、H3、C2 是为阅读使用的短称，脚本传入实际返回的精确版本。

1. Scoping 交付 B/C/D，GDA 首次 diagnostic_ledger 中仅这三台设备，均为 PENDING。登记 B 上 Security Policy、NAT、Routing、PBR，并读取 B。未有正式验证时保存被 RCA_INDEPENDENT_HVA_REPORT_REQUIRED 拒绝。
2. HVA1 收到 Q1，读取 D，形成安全策略命题与独立 C2，E2 正文为 “PBR selects B next hop.”。先 INFORM 再 REPORT。在 INFORM 提交后中断，重开确认 Q1 仍开放且没有正式报告。多根因分支报告 REFUTED / PARTIAL，说明策略允许及返回方向 NAT 未核实。另有 PROVISIONAL 分支。GDA 收到两个不同消息，账本仍未自动完成。
3. GDA 使用已交付 C2、C1 构建 H2。故意把 Claim 填入请求引用的尝试失败，合法委托使用 E1。HVA2 收到原任务、准确 H2、C2 陈述、依据关系、E2 的 24 字节正文，首轮无 HVA1 私有 tool 历史。试图跨作者修订收到 COGNITION_EDIT_FORBIDDEN。独立 Claim 和 SUPPORTED / FULL_MECHANISM 正式报告后 R1 保存成功，NAT、Routing 仍待查。Q3 复用 HVA2。
4. 继续核实 C，B 的接口片段不足以判断所需转换是否缺失，NAT 保持 PENDING 并附注。C 的新观测为 “Return port disabled. Peer unreachable.”。据 E3 创建 H3，独立 HVA3 收到相符版本和正文，形成本人 Claim，Q4 给出完整独立支持。R2 定位 C 的 return port。实际外部读取依次 B、D、C 各一次。最终仅选择 B 的 B next hop 与 C 的 return port 两个对象，脚本把 Peer unreachable 作为后果，无第三个结果。
5. 首次选择 R1、R2 并 WAIT，下一真实 SDK 输入收到 COVERAGE_REVIEW，待查列表含 B/NAT。再次确认后 COMPLETED，terminal_ledger 返回 R1、R2 和与库内逐行相同的七行，B 与 C/D 设备级均 PENDING，B 上 NAT、Routing、Security Policy 为 PENDING，PBR 为 INVESTIGATING。其他分支验证同批双 FINISH、过期重验和提醒后继续调查。
6. 新增 test_shared_nat_candidates_keep_independent_claims 以同一 E1 的一次读取分别检验源地址池和反向映射。两位受托者对匹配范围持不同判断，各自有源 Claim 均保留，两份 PARTIAL / UNDETERMINED 经 GDA 审阅后，同一 NAT 行关联两 H、两 C，显式保留 UNRESOLVED。首次草拟的问题缺少可识别故障现象，入口正确拒绝，改为明确目的端不可达的测试问题。未修改解释器。

## 4. 逐项验收矩阵

以下均在最终离线回归通过。函数名省略 test_ 前缀。“综合”含原分支和新增多根因分支。“NAT”指 shared_nat_candidates_keep_independent_claims。设备和功能字母是用例标识，不要求宿主解释网络含义。

|Ledger|测试|实际核查|
|---|---|---|
|L01|handoff_batch_and_replay|仅交付设备初始化，包含端点解析|
|L02|inform_before_transfer_and_denied_scope、forced_empty_transfer、handoff_batch_and_replay|空任务、拒绝、再次初始化均不伪造或重置|
|L03|handoff_batch_and_replay|一次登记 NAT、PBR、Routing，重复为 UNCHANGED|
|L04|同上、atomic_rejections_and_reopening|直接 SQL 重复 null 和功能键均拒，空串和归一重复整批回滚|
|L05|wire_authority_and_knowledge、综合|省略保留、替换、空值清除|
|L06|综合|R1 后实际输入仍有 NAT、Routing、C|
|L07|综合、indirect_claim_index_then_inspect_and_supplement|读设备、通知、报告不自动更新|
|L08|atomic_rejections_and_reopening、restart_review|调查完成后可重开|
|L09|综合|接口样本没有 NAT 明细，仍可登记待查和说明未知|
|L10|wire_authority_and_knowledge、task_isolation_and_nonowner|绕过菜单、其他 owner、未交付引用被拒|
|L11|same_role_and_foreign_graph、two_tasks_four_verifiers_share_facts_only|同名任务对象隔离、Case 事实可共享|
|L12|transaction_fault_and_committed_prefix、restart_review|恢复已提交前缀，不保留失败写|
|L13|综合|待查时可保存 R1 和 R2|
|L14|综合、review_capacity|真实后续 SDK 载有提醒|
|L15|综合、restart_review、undelivered_terminal|同批重试与等待不能绕过，发送失败不确认|
|L16|综合、restart_review|确认后待查仍在，终态逐行一致|
|L17|empty_task、only_root_open_items_trigger、undelivered_terminal|无待查直接结案，预算、取消、异常不受阻|
|L18|long_ledger_wire_budget、folded_ledger_update_does_not_recreate_closed_state、review_capacity|压缩可见省略，权威行未变，过紧时原容量退出|

|Workflow|测试|实际核查|
|---|---|---|
|W-T01|综合 multi|策略在受检范围被反驳，PBR 线索进入 H2，其他功能保留|
|W-T02|综合|C2/E2 可独立记录，不伪造 H1 边|
|W-T03|综合、indirect_claim_index_then_inspect_and_supplement|HVA2 见正文，间接依据仅有索引时拒引用，inspect 后才可用|
|W-T04|open_verifications_keep_exact_versions_across_revisions、queued_intents_and_sibling_progress、综合 hypothesis|版本、稳定实例及排队保留，旧报告不能证明新版|
|W-T05|NAT|一功能同时引用两机制和两 Claim，独立实例|
|W-T06|综合|INFORM 后请求开放，REPORT 才正式闭合|
|W-T07 修正|general_has_no_claim_tool_even_with_delivered_evidence、综合|GDA 不可写 Claim，能引用 C2，跨作者拒绝，独立报告仍必需|
|W-T08|NAT、wire_authority_and_knowledge|不同作者的判断共存，不替 GDA 写入|
|W-T09|综合|PARTIAL 原因和 NAT 未知如实到达|
|W-T10|scoping_expansion_requires_explicit_ledger_update、indirect_claim_index_then_inspect_and_supplement|不同分支分别验证补图不登记、HVA 无需先登记即可读 F|
|W-T11|综合、adapter_failure_is_not_evidence、diagnosis_prompt_separates_grounded_locations_from_task_output|局部样本保留待查，失败不成证据，漏配判断由 Agent 承担|
|W-T12|综合 multi、saved_faults_on_wire_and_at_exit[multi]|两结果分开保存与验证，保留故障位置，不重复计中间现象|
|W-T13|综合|保存 R1 后继续调查 C|
|W-T14|correct_report_before_suspending、综合、restart_review|拒绝和同批 WAIT 后仍收到纠错或提醒|
|W-T15|same_role_and_foreign_graph、equal_canonical_refs_in_separate_tasks_and_misfiled_event、two_tasks_four_verifiers_share_facts_only|同名图引用、账本、工作区隔离|
|W-T16|ledger_does_not_renew_expired_evidence、restore_checks_authorization_and_scan_budget、undelivered_terminal|过期不续权，恢复检查授权与预算，失败无假回执|
|W-T17|packaged_role_uses_full_prompt、claim_grant_follows_configured_tools、综合|真实 system、配置角色对照、实际菜单和执行拒绝|
|W-T18|restart_review、undelivered_terminal、综合|三个中断点、异常终止、消息闭合与终态审计一致|

## 5. 离线回归和历史断言裁决

|范围|通过|失败|跳过|
|---|---:|---:|---:|
|目标 00919bbd 的 W0 记录，仅历史参考|1412|22|31|
|合并前 W4 已验收全仓|1461|19|31|
|合并后 feat/repair 实跑|1461|19|31|
|只换 Prompt、原测试预检|1464|16|31|
|最终 W5 全仓|1471|11|31|
|账本基线 / W5|38 / 40|0 / 0|0 / 0|
|关联基线 / W5|458 / 461|2 / 1|0 / 0|

全仓命令 `.venv/bin/python -m pytest -q -rsf`。包含原 W4 单文件 14 项。关联组和全仓有重叠，不相加。相同 zsh 关联命令如下。

```zsh
.venv/bin/python -m pytest -q -rsf tests/integration/test_{diagnostic_ledger,ledger_w2,ledger_w3,ledger_w4,context_*,q1_context_retention,evidence_*,communication_v2,communication_runtime,task_graph_runtime,agent_instances,hva_runtime,agent_tool_interface_consolidation,tool_corrections,actionable_feedback,diagnosis_closure,runtime_evaluation,p30_nested_resource_budget,p27_d_nested_archive,report_admission_replay,c3_report_authority,provider_capacity,interaction_correction,result_feedback,q1_interaction_contract}.py tests/unit/test_{independent_evaluation,sqlite_domain_store}.py
```

合并后与 W4 日志逐行核对 FAILED、SKIPPED 和去内存地址的 E 行，差异为空。目标原点使用仓内 W0 的历史记录，不另切旧库重跑。W5 最终只移除下列八个失败，另增两个参数或场景。其余失败 ID 未变，最终 86 行 E 错误正文按多重集均见于基线。SKIPPED 含次数和原因逐行相同。关联组仍失败的是历史 60000 B 窗口。

|原失败用例|裁决与保留检查|
|---|---|
|test_agent_roles::test_role_prompt_is_methodology_not_host_contract[diagnosis.scoping]|补观测增量与更正原则。旧版禁提任何配置工具过宽，改验英文下划线名称均在角色声明中，保留内部字段禁令。|
|同上 [diagnosis.general]|允许点明 update_ledger，明确禁止 record_claims，检查重开及不能为结案改状态。|
|同上 [diagnosis.verifier]|保留 Claim、独立判断、覆盖范围和 INFORM 不闭合检查。等待限报告获接受且无工作，避免错误后等待。|
|test_agent_roles::test_diagnosis_prompt_separates_grounded_locations_from_task_output|补每位置依据和按任务分类。用覆盖相关范围或直接缺失依据替代旧单次采集措辞，拒绝局部无匹配及读取失败推断。用精确版本独立支持与可交错调查替代强制 WAIT，保留 FaultLocation 字段检查。|
|test_agent_roles::test_scoping_prompt_requires_direct_evidence_without_q1_specific_example|原测试未改。补职责、最小交接、追加探索和直接来源。|
|test_saved_faults_on_wire_and_at_exit[multi]|补预期差异和上游后果。旧强制联合反事实与设计冲突，改验独立或共同作用、避免重复计因、提交仍有效的全部结论，保留两个机制、位置数、保存与最终选择。|
|test_exact_scope_prompt_and_independent_action_order|原测试未改。补物理结构不能证明转发与来源原则，保留 SDK 原文、原生动作顺序和无题目泄漏检查。|
|test_topology_advice_on_actual_sdk_once_per_new_batch[diagnosis.scoping-True]|原测试未改。恢复逻辑邻接和物理事实的区别，保留建议频次、工具描述、读取次数和强制交接检查。|

只换提示词时其中三项已直接恢复，其余五项在更新过时断言后通过。未改变生产容量或固定窗口测试。W3/W4 各档容量、预算和故障注入用例原样通过。empty_ranges_never_read_archive_or_grant_receipts 与 selection_allows_capacity_exit_and_restore 继续验证空选择、驻留、恢复合同。

### 最终完整失败与跳过清单

SVG 一项来自导出 HTML 含内联图标。frozen_dispatch 三个 False 及 trace_replay 三项使用 SQLite 25 与现行 34 不兼容，三个 True 使用旧 span 格式不满足 SaveDiagnosis。历史窗口要求 7800 字节，实际为 3900，与基线一致。未迁移、跳过或改写这些用例。

```text
SKIPPED [1] tests/integration/test_configuration_fault_anchor.py:415: Private Q37 SDK evidence is not present
SKIPPED [3] tests/integration/test_interaction_history_completion.py:171: Set ANTHILL_TRACE_ROOT to the CTBench archive directory.
SKIPPED [9] tests/integration/test_phase1_archive_corpus.py:34: Set ANTHILL_TRACE_ROOT to the local CTBench archive root.
SKIPPED [1] tests/integration/test_phase1_archive_corpus.py:53: Set ANTHILL_TRACE_ROOT to the local CTBench archive root.
SKIPPED [1] tests/integration/test_q1_result_contract.py:212: Set ANTHILL_Q1_RESULT_TRACE to replay the archived Q1 case.
SKIPPED [1] tests/integration/test_q1_result_contract.py:340: Set ANTHILL_TRACE_ROOT to replay the archived Q1 citation mismatch.
SKIPPED [1] tests/integration/test_q1_result_contract.py:427: Set ANTHILL_TRACE_ROOT to replay the archived Q37 Result.
SKIPPED [1] tests/integration/test_q37_missing_anchor_feedback.py:20: Set ANTHILL_Q37_ANCHOR_TRACE to replay the archived Q37 proposal.
SKIPPED [1] tests/integration/test_repetition_feedback.py:267: Set ANTHILL_Q37_CACHE_TRACE to replay the cached-read Q37 trace.
SKIPPED [1] tests/integration/test_repetition_feedback.py:395: Set ANTHILL_TRACE_ROOT for the Q37 interrupted cycles.
SKIPPED [1] tests/integration/test_request_idempotency.py:161: Set ANTHILL_TRACE_ROOT for the Q37 SDK archive.
SKIPPED [1] tests/integration/test_trace_replay.py:61: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay.py:83: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay.py:94: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay.py:51: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay.py:34: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay.py:24: Q1 archive unavailable
SKIPPED [1] tests/integration/test_trace_replay_evidence.py:86: could not import 'playwright.sync_api': No module named 'playwright'
SKIPPED [1] tests/integration/test_trace_replay_evidence.py:174: could not import 'playwright.sync_api': No module named 'playwright'
SKIPPED [1] tests/integration/test_trace_replay_topology.py:15: could not import 'playwright.sync_api': No module named 'playwright'
SKIPPED [1] tests/unit/test_supplemental_topology_witness.py:33: The optional local supplemental Q37 and frozen capture artifacts are unavailable
FAILED tests/integration/test_ctbench_runner.py::test_ctbench_production_runtime_exports_sqlite_events
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-77-3524]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-79-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-80-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-77-3524]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-79-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-80-3494]
FAILED tests/integration/test_q1_context_retention.py::test_sdk_body_limit_folds_only_before_transport
FAILED tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_complete
FAILED tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_stopped_with_saved_candidate
FAILED tests/integration/test_trace_replay.py::RequestArchiveTest::test_sdk_request_and_provider_usage_match_original_records
```

以 438dc2ea 的 git archive 对比变更的三个 Python 测试文件。Ruff check 6 → 5，Pyright 14 → 14，按文件、规则及消息未增加诊断。Ruff format --check 两侧均只有 test_agent_roles.py 有既有格式差异，未整文件重排。git diff --check 通过。

## 6. 交付结论

**PASS WITH LIMITATIONS**。W0–W4 已整合到本地 feat/repair，W5 单独保留。工程基线 438dc2ea，纯提示词 cc38ef75，测试 7691cbd2，现行设计勘误 65884c2c。报告为独立后续提交，使用 `git log -1 --format=%h -- docs/Anthill_Diagnostic_Ledger_W5_Acceptance.md` 定位。

验证覆盖离线工程链路。多根因选择、局部反驳和中间异常区分由脚本给定，未证明模型自主覆盖率、真实命中率、误报或成本改善，账本也不能证明诊断完备。未运行付费模型、真实设备或 P4，未合并 W5。后续真实对照需独立授权。停止等待审查。
