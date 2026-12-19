# Anthill Diagnostic Ledger · W3 独立验收

## 1. 范围与结论

**PASS WITH LIMITATIONS**。本轮验证了实际模型输入中的任务级账本、跨 HVA 共享知识、容量退出及原有独立准入。结果只适用于确定性离线脚本。全仓仍有 19 项基线失败和 31 项跳过，未验证模型自主推理、根因召回率或真实费用。

开始于干净的 `codex/diagnostic-ledger-w2`，HEAD 为 `c67115e30a28e1a085cdc6fb421a5dea594d01b9`。Git 确认包含 W1 的 `d635abe3`、W2 的 `74106160` 及取消 W09 的 `18d2b669`。开始时仅 W2 分支包含修正，直接从该 HEAD 创建 `codex/diagnostic-ledger-w3`。源码与测试提交 `cc93d23a`，报告提交为其紧随的独立文档提交，可用 `git log -1 --format=%h -- docs/Anthill_Diagnostic_Ledger_W3_Acceptance.md` 定位。未合并、未推送。

按 AGENTS.md 与 W3 实施要求执行。核对 Ledger、Workflow、Multi-Agent Architecture，Context v0.2、Projection Strategy、SCP v2 及其验收，W1、修正后 W2、Evidence 驻留解耦和 R8 报告。角色与工具保持取消 W09 后的配置，SQLite 保持 34，无历史迁移。全程使用 SDK MockTransport、模拟 CLI、临时 SQLite 及仓库现有离线样本。

## 2. 修改前核查与适配

|消费者|处理|W2 核查|
|---|---|---|
|case/ledger.update_ledger、DomainTransaction.ledger_entries、host/policy.owns_diagnostic_task|保留|按 Case、Task 和设备、功能排序，根负责人精确匹配，非根排除受托实例。|
|context/projection.load_context、project_context|最小修改|GDA 首轮 44766 字节，无账本。HVA 已有 task、readable_devices、excluded_fault_targets、事件和目标。按当前正式委托过滤账本。|
|host/history.formal_request、assigned_hypotheses、policy.message_pins、communication/tools、context/cognition.project_knowledge|保留|精确目标与当前图并存。REQUEST.references 仅 E，消息、版本与稳定绑定已有检查。|
|projection._message_evidence、_project_evidence、_share_bodies、evidence/sources|保留|HVA2 首轮 40069 字节含 C2@1 和 E2 的 [0,24) 原文。消息选中直接 E 及一跳当前 Claim 来源，更深来源由图和可恢复索引表达。|
|context/checkpoint.prepare、projection.validate_projection|最小修改|在原计量中按需缩减只读视图，重建后校验。|
|host/loop._invoke、structured_openai、host/history.confirm_delivery、material_delivered、delivery_receipt|保留|最终传输复核、按实例确认原文与范围。账本不加入 material_refs。|

没有待决的权限或持久化冲突。以下生产文件承担全部增量。

- `context/ledger.py` 从已排序的行生成分组视图，按精确关联过滤 HVA 范围，计算压缩后的省略数量。没有状态副本、额外查询工具或独立计量器。
- `context/projection.py` 每次投影读取当前任务的 SQLite 账本。模型输出侧给可使用 inspect_evidence 的 HVA 标明索引恢复参数。发送前使用相同压缩方式重新读取、复核。
- `context/checkpoint.py` 允许 update_ledger 的原生调用与回执成对折叠，保留参数和结果。在原有历史处理后、容量淘汰原文前，按同一 measure 判定是否接受更小的账本表示。当前请求的压缩级别仅用于重建，不把压缩状态写入任务账本或沿用为下一轮默认视图。

`host/loop._invoke → prepare → model_input → OpenAIStructuredModel.measure/_render/_call.check_wire → validate_runtime_input → validate_projection` 覆盖规划及实际发送。首轮回归发现原文变为索引时，若预先把恢复提示放入受保护索引，候选会被拒绝。修正为在 `_model_projection` 按最终 consumption 生成提示，参与测量和传输复核。原有保护比较和回执规则未放宽。

**历史 60,000 字节窗口裁决**。原样复跑 `test_sdk_body_limit_folds_only_before_transport`。W2 的 O1 完整候选为 64,994 字节，W3 为 65,021。首轮空账本的外层字段占用增加 27 字节。两者实际发送分别为 55,454 和 55,481，均只含 `window:O1:0:3900`。样本为 7,800 字节且包含大量需 JSON 转义的反斜线。原断言要求首个窗口为 7,800，与现有上限不相容，未发现超限发送。保留原失败和原上限，未跳过或修改断言。这个失败用例本身没有运行到第二个完整窗口断言，分页、恢复和读取次数另由驻留及 Context 专项验证。

## 3. 投影契约与容量

`projection.diagnostic_ledger` 以设备 ID 为键，设备对象自身的 status 对应 feature=null。功能使用 features 数组。设备及同优先级功能沿用 SQL 顺序，PENDING、INVESTIGATING、UNRESOLVED 排在 INVESTIGATED、IRRELEVANT 之前。功能名原样保留。设备调查结束后仍显示未完成功能。已负责但无候选时发送 `"diagnostic_ledger":{}`，无完成标志。未交接的非负责人、同任务其他 GDA、Scoping 均不获该视图。

GDA 视图中的 refs 必须同时满足本实例既有交付和当前版本或有效 Evidence 索引。已交付但失效的原引用列入 unavailable_refs，未交付的仅计 withheld_refs。没有自动升级、写回、创建图边或新增回执。可选空字段不显示。账本区域没有内部实例、表键、Task ID 或复制的证据正文。沿用 R8 的公开冲突投影，本轮未改宿主原有信封或图生产者结构。

HVA 必须有当前活动且正式绑定的精确目标。只沿已显示的来源边、请求引用和 targets、故障目标、Evidence 设备及精确账本引用建立联系。展示相关设备状态和有确定引用交集的功能状态，无备注或账本 refs。没有关联时不发账本。不按名称猜测相关性，不把未入账设备当成禁读设备。

长账本包含 B、C 及 B 的 43 个功能，B 已 INVESTIGATED。每档 SQLite 均保留 45 行及原备注。第二次 GDA 请求的实际测量如下。

|上限（字节）|传输结果|可见范围|
|---:|---:|---|
|100,000|58,175|全部功能、40 条备注|
|54,000|52,539|两台设备、三项未完成名称和状态，明确省略 40 个已调查功能及 40 条备注|
|52,500|52,420|两台设备，按状态列出 43 个省略功能及备注数。后续预算不足时正常阻断|
|47,000|未发送第二轮|首轮 45,064，第二轮连最小请求也无法容纳，context_blocked，原行未变|

按实际压力依次尝试去掉说明与引用、再压缩已完成和无关功能、最后仅显示设备状态和各类省略数。只接受现有 Measurement 判定有收益的候选。以下为 54,000 档实际视图。

```json
{"B":{"status":"INVESTIGATED","features":[{"feature":"NAT","status":"PENDING"},{"feature":"Routing","status":"UNRESOLVED"},{"feature":"VPN","status":"INVESTIGATING"}],"omitted_features":{"INVESTIGATED":40},"omitted_details":{"notes":40}},"C":{"status":"PENDING"}}
```

## 4. 实际 SDK、SQLite 与通信证据

扩展原 W2 的 `test_independent_discovery_and_result[None]`，从最终传输请求末条用户消息解析。下列编号为一次运行的公开引用。故障为 `A cannot reach E. Check the outbound path via B.`。拓扑含额外设备，交接后的首次账本为

```json
{"B":{"status":"PENDING"},"C":{"status":"PENDING"},"D":{"status":"PENDING"}}
```

GDA 一批登记 NAT、PBR、Routing、Security Policy。下一请求四项均为 PENDING。HVA1 在 B 策略调查中从 D 的模拟观测记录独立发现。INFORM 后注入中断，重开 SQLite 时仍有开放 Q1、两个 Claim、零正式报告，消息未冒充已送达。恢复后 GDA 按顺序收到 INFORM 和 PARTIAL / PROVISIONAL REPORT。理由保留回程 NAT 未验证且可影响结论的缺口。此时所有条目仍为 PENDING。

GDA 使用 C2、C1 创建 H2，并显式更新 PBR 和 Security Policy。仅凭已有认识提交 RCA 收到 `RCA_INDEPENDENT_HVA_REPORT_REQUIRED`，把 C2 填入 REQUEST.references 同样被拒。合法请求只显式附 E1。HVA2 首轮为 40,358 字节，包含原问题、授权设备 A–E、excluded_fault_targets 和归属约束说明。公开内容摘录如下。

```text
Q2  Check PBR next hop. Return NAT remains unverified.
hyp:a25724c07ba258b09ff1b80a318ab3f6@1  PBR directs the flow to the down hop.
claim:1ba0a954d887589e9f38ccdaf4e925b0@1  PBR redirects.
E2 → C2@1 → H2@1
E1  B  O1 [0,38)  RESIDENT
E2  D  O2 [0,24)  RESIDENT  "PBR selects B next hop.\n"
```

HVA2 的账本只含 B/PBR 与 D 设备。C 没有本次关联，其他功能和 owner-only 备注未到达该实例，首轮无他人原生工具历史。

```json
{"B":{"status":"PENDING","features":[{"status":"INVESTIGATING","feature":"PBR"}]},"D":{"status":"PENDING"}}
```

两个 HVA 对 E2 的 delivery_receipt 非空且来自不同轮次，GDA 没有 E2 原文回执。HVA2 自有 Claim 和 FULL_MECHANISM / SUPPORTED 正式报告通过原准入。GDA 保存 R1 后 66,771 字节的实际请求中仍有如下视图。

```json
{"B":{"status":"PENDING","features":[{"status":"PENDING","feature":"NAT"},{"status":"INVESTIGATING","feature":"PBR","refs":["hyp:a25724c07ba258b09ff1b80a318ab3f6@1","claim:1ba0a954d887589e9f38ccdaf4e925b0@1"]},{"status":"PENDING","feature":"Routing"},{"status":"INVESTIGATED","feature":"Security Policy","note":"owner-only","refs":["hyp:6651a3b503805a6d9f0cc13784235896@1"]}]},"C":{"status":"PENDING"},"D":{"status":"PENDING"}}
```

GDA 显式重开并清空 refs/note，下一请求中的对应对象为 `{"status":"PENDING","feature":"Security Policy"}`，SQLite 保留空列表和空字符串。后续 Q3 复用 HVA2。独立分支分别验证无关 Claim 不影响结案，实际依赖 Claim 被修订时重验失败，旧报告不能用于新版 H2。没有增加结案覆盖门槛。

## 5. 索引、交付与拒绝

第二条脚本 `test_indirect_claim_index_then_inspect_and_supplement` 中，HVA1 从 B 选第一行，C1 引用 E1、C2 引用 C1、H2 引用 C2。HVA2 首轮 38,231 字节只有深层来源的定位信息。以下保留实际字段子集。

```json
{"version_ref":"E1","byte_range":[0,16],"consumption":"INDEX_ONLY","referenceable":false,"inspect_evidence":{"ref":"E1"}}
```

HVA1 已有 E1 回执，HVA2 尚无。HVA2 直接引用 E1 触发 `COGNITION_MATERIAL_NOT_DELIVERED`，合法引用 C2 创建认识成功。执行一次 inspect_evidence 后，下一请求看到第一行 upstream marker，未泄露第二行 private remainder，E1 可引用且有真实回执。需要更多材料时合法读取未登记 F，最终账本仍仅 B。该分支总计读 B、F 各一次。

现有 `test_selective_evidence_delivery[True]` 强制正文候选超限，最终索引不可直接引用，E4 无 HVA 回执。非压力分支有该回执。整段交付、部分窗口、已交付后不再驻留、预算拒绝、失效与不可访问继续由原机制区分。单独过期测试中 E1 从 refs 转入 unavailable_refs，再提交旧引用被拒，SQLite 历史关联不变。交付仅证明进入实际输入，不能证明模型已理解。

## 6. 固定脚本成本

为避免把测试脚本扩写计入功能成本，单独取 `git show c67115e3:tests/integration/test_ledger_w2.py` 的原始脚本，在 W2 和 W3 源码上运行同一 `test_independent_discovery_and_result[None]`。沿用 B/D 两台模拟设备、相同请求与中断点，只向测试模型传入不同的 max_input_bytes。在 MockTransport 记录 request.aread() 的实际字节，工具和账本值按无空格 UTF-8 JSON 计，不含外层键。累计请求含一次任务解释。SQLite 读取最终 budget.used 及 context_checkpoint、context_blocked 事件。此固定脚本与第 4 节扩展场景的设备和请求长度不同。

|上限|版本|实际请求数|总字节|峰值|账本累计 / 单次峰值|checkpoint / 容量退出|
|---:|---|---:|---:|---:|---:|---:|
|2,000,000|W2|20|867,092|66,750|0 / 0|0 / 0|
|2,000,000|W3|20|870,397|67,145|2,297 / 302|0 / 0|
|66,700|W2|20|866,980|66,638|0 / 0|1 / 0|
|66,700|W3|20|869,913|66,661|2,297 / 302|1 / 0|
|64,000|W2|17|691,353|62,913|0 / 0|0 / 1|
|64,000|W3|17|693,738|63,308|1,611 / 302|0 / 1|

64,000 档是额外边界探测。两版在相同阶段正常阻断后，原脚本的成功结案预期失败，未将其算成通过的端到端用例。两档成功对照的请求增量分别为 3,305、2,933 字节。工具菜单未改变，首轮 GDA 22,624、HVA 16,820、Scoping 15,345 字节。两档成功对照的 GDA 账本累计 1,947、HVA 350、Scoping 0 字节。

六次对照均为 ARCHIVE_SCAN_BYTES 224、MODEL_RAW_BYTES 162、EVIDENCE_ACCESS 3、外部 CLI 2 次、inspect_evidence 0 次、read_observation 0 次。HVA2 的 E1 [0,38)、E2 [0,24) 均实交付。真实 provider token 和费用未测量。模型调用使用 Mock，输入字节增加，不据此判断真实模型费用或诊断质量。

## 7. 测试矩阵

下表各行均通过。长场景名 `test_independent_discovery_and_result` 对应 `tests/integration/test_ledger_w2.py` 的三个分支。新增长账本、间接来源、过期和折叠场景位于 `tests/integration/test_ledger_w3.py`。其余按函数名可在 tests 中定位。

|编号|实际测试|观察到的行为|
|---|---|---|
|T01|`test_independent_discovery_and_result`、`test_forced_empty_transfer`|B/C/D 交接无多余拓扑节点，未知为空对象|
|T02|`test_independent_discovery_and_result`|显式重开、清空后实际输入与 SQLite 一致|
|T03|`test_long_ledger_wire_budget`|已调查设备下仍显示 NAT、Routing、VPN|
|T04|`test_independent_discovery_and_result`|R1 后其他候选仍可见，覆盖 L06、W-T01、W-T13|
|T05|`test_independent_discovery_and_result`|HVA1 只看 B，HVA2 看 B/PBR、D，无备注及账本写工具|
|T06|`test_task_isolation_and_nonowner`、`test_independent_discovery_and_result`|两个任务各有自己的 B/NAT 备注，非负责人和 Scoping 无投影|
|T07|`test_wire_authority_and_knowledge`、`test_ledger_does_not_renew_expired_evidence`|旧 H@1 和过期 E1 原样列为不可用，未升级|
|T08|`test_long_ledger_wire_budget`|四档逐次传输检查，省略有数量，无法容纳在发送前退出，覆盖 L18|
|T09|`test_folded_ledger_update_does_not_recreate_closed_state`、`test_transaction_fault_and_committed_prefix`|旧更新折入索引，当前状态不倒退，重启只读已提交前缀|
|T10|`test_indirect_claim_index_then_inspect_and_supplement`、`test_scoping_expansion_requires_explicit_ledger_update`|F 可直接读，拓扑补图后须显式登记才出现在视图|
|T11|`test_independent_discovery_and_result`|原问题、可读设备及归属限制、准确目标和委托问题|
|T12|`test_independent_discovery_and_result`|C2 statement、版本、来源边和 E2 正文，对应 W-T03|
|T13|`test_independent_discovery_and_result`、`test_indirect_claim_index_then_inspect_and_supplement`|已驻留无需恢复，深层索引按需恢复一次|
|T14|`test_selective_evidence_delivery`、`test_indirect_claim_index_then_inspect_and_supplement`|计划正文裁掉不授予回执，另一实例的回执不可沿用|
|T15|`test_shared_overlapping_metered_window`、`test_retry_reserves_only_its_own_delivery`、`test_rejected_attempt_keeps_block_diagnostic`|预算不足、容量推迟和拒绝重试的缺口及计费分离|
|T16|`test_partial_evidence_is_only_a_window_until_completed`、`test_material_validation_binds_source_and_range`|局部窗口不授予整段，校验来源及范围|
|T17|`test_open_verifications_keep_exact_versions_across_revisions`、`test_queued_intents_and_sibling_progress`|新旧目标并存，原绑定和队列顺序保持|
|T18|`test_two_tasks_four_verifiers_share_facts_only`、`test_equal_canonical_refs_in_separate_tasks_and_misfiled_event`|共享 Case E，隔离同名图对象，拒绝错放事件|
|T19|`test_two_tasks_four_verifiers_share_facts_only`、`test_reinspect_after_folding_uses_new_acquisition`|重开时仅首个实例退出 E1，恢复保留独立获取记录|
|T20|`test_indirect_claim_index_then_inspect_and_supplement`|可用共享 Claim，未实际收到的上游 E 不能直接引用|
|T21|`test_independent_discovery_and_result`、`test_indirect_claim_index_then_inspect_and_supplement`|材料充分无重复网络读取，缺口分支补读 F|
|T22|`test_independent_discovery_and_result`|部分报告的 NAT 缺口原样送达，后续问题保留不确定性|
|T23|`test_long_ledger_wire_budget`、`test_complete_request_limits_and_estimate`|所有实际请求均在上限内，计量覆盖新增内容|
|T24|`test_independent_discovery_and_result`、`test_batch_selection_keeps_prior_windows`、`test_empty_ranges_never_read_archive_or_grant_receipts`|保留独立驻留和空选段无操作语义，未新增认知淘汰信号|
|T25|`test_restore_checks_authorization_and_scan_budget`、`test_budget_counts_selected_prefix_before_admission`|授权和扫描预算生效，部分交付量有界|
|T26|`test_independent_discovery_and_result`|独立报告前拒绝，报告后保存，过期依赖重验，账本不阻塞结案|
|T27|`test_selected_handoff_and_independent_verification_outside_focus`、`test_general_has_no_claim_tool_even_with_delivered_evidence`|原 SDK 菜单，GDA 无 Claim 写入，配置及 Prompt 无差异|
|T28|`test_independent_discovery_and_result`、`test_two_tasks_four_verifiers_share_facts_only`|中断后无重复 INFORM、请求闭合或模型扣次，原生产者和回执可核验|

## 8. 回归、局限和停止范围

|离线检查|通过|失败|跳过|
|---|---:|---:|---:|
|W2 实际起点全仓|1439|19|31|
|W1 / W2 / W3 三份账本测试合计|24|0|0|
|关联专项，包含上述场景|444|2|0|
|W3 最终全仓|1447|19|31|

全仓命令为 `.venv/bin/python -m pytest -q -rsf`。净增 8 项来自 W3 文件 7 项及 foldable 工具的既有参数化测试新增 update_ledger。关联专项使用 zsh 执行下列命令，失败为旧提示词断言 `test_saved_faults_on_wire_and_at_exit[multi]` 与上文历史窗口断言。

```zsh
.venv/bin/python -m pytest -q -rsf tests/integration/test_{diagnostic_ledger,ledger_w2,ledger_w3,context_*,q1_context_retention,evidence_*,communication_v2,communication_runtime,task_graph_runtime,agent_instances,hva_runtime,agent_tool_interface_consolidation,tool_corrections,actionable_feedback,diagnosis_closure,runtime_evaluation,p30_nested_resource_budget,p27_d_nested_archive,report_admission_replay,c3_report_authority,provider_capacity,interaction_correction,result_feedback,q1_interaction_contract}.py tests/unit/test_{independent_evaluation,sqlite_domain_store}.py
```

对 W2 和 W3 日志提取全部 FAILED、SKIPPED 行逐行 diff，差异为空。19 项失败按原原因归类为 8 项提示词断言、3 项旧 span 格式、6 项 Schema 25 归档、1 项 SVG、1 项窗口长度。31 项跳过包含 28 项本地私有轨迹或材料缺失、3 项无 Playwright。完整共同清单附后。未放宽断言、添加 skip 或调整生产上限。

以 c67115e3 的 5 个已有变更文件和本轮包含 2 个新增文件的 7 个文件分别检查。按文件、规则和消息计数，Ruff 均为 16 项，Pyright 均为 31 项，无新增诊断。Ruff format 检出相同的 4 个已有文件需格式化，保留无关格式。两份新增文件通过格式检查。git diff --check 通过。

本轮未改原始证据驻留策略、消息协议、授权、预算、数据库或独立验证。没有做 W4 结案提醒或快照、W5 Prompt 或真实模型对照、P4 多 GDA 调度。保留已有能力边界，跨多跳的依据可能需要 inspect，正式报告缺口需通过有权接收的消息或明确委托传递。容量极紧时仅有按设备状态计数或合法退出，不保证交付全部注释或所有功能名。不推断实际模型能自主发现所有故障。

### 附录 · 修改前后相同的 pytest 摘要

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
FAILED tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.scoping]
FAILED tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.general]
FAILED tests/diagnosis/test_agent_roles.py::test_role_prompt_is_methodology_not_host_contract[diagnosis.verifier]
FAILED tests/diagnosis/test_agent_roles.py::test_diagnosis_prompt_separates_grounded_locations_from_task_output
FAILED tests/diagnosis/test_agent_roles.py::test_scoping_prompt_requires_direct_evidence_without_q1_specific_example
FAILED tests/integration/test_ctbench_runner.py::test_ctbench_production_runtime_exports_sqlite_events
FAILED tests/integration/test_diagnosis_closure.py::test_saved_faults_on_wire_and_at_exit[multi]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-77-3524]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-79-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[False-80-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-77-3524]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-79-3494]
FAILED tests/integration/test_function_calling_convergence.py::test_q1_frozen_dispatch[True-80-3494]
FAILED tests/integration/test_k5_b_prompt_wire.py::test_exact_scope_prompt_and_independent_action_order
FAILED tests/integration/test_q1_context_retention.py::test_sdk_body_limit_folds_only_before_transport
FAILED tests/integration/test_scoping_topology_discovery_feedback.py::test_topology_advice_on_actual_sdk_once_per_new_batch[diagnosis.scoping-True]
FAILED tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_complete
FAILED tests/integration/test_trace_replay.py::RuntimeReplayTest::test_current_stopped_with_saved_candidate
FAILED tests/integration/test_trace_replay.py::RequestArchiveTest::test_sdk_request_and_provider_usage_match_original_records
```
