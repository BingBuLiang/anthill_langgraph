# Anthill Diagnostic Ledger W2 独立验收

## 当前结论 · 取消 W09 后的复验

修正提交 `18d2b669` 基于 `e94d4340`。**W09 已取消。** 下方原始验收记录仅供追溯，其中 GDA 创建及修订 Claim、专用 Schema、旧菜单尺寸和旧测试预期已失效。[W3 实施要求](Anthill_Diagnostic_Ledger_W3_Implementation.md) 已同步。

- GDA 记录 Evidence，构建、调查和修订 Hypothesis，引用已交付的 HVA Claim 并维护账本。HVA 验证具体命题并创建、修订自己的 Claim。Scoping 无认知图写工具。
- 三份角色配置显式列出非通信工具，包括 `wait`，仅 GDA 声明 `finish_diagnosis`。通信仍由 Host 按协议提供。菜单和 dispatch 依据配置与当前可用工具核对，移除了 GDA 专用 Claim Schema、操作分支和 Graph 的角色授权表。保留实际生产者、任务、委托、来源、版本及交付核查。三个角色指纹均改变，沿用 RECOVERY_ROLE_CHANGED 保护。SQLite 仍为 34。
- `test_selected_handoff_and_independent_verification_outside_focus` 的离线 SDK 紧凑 tools JSON 中，GDA 从 23,942 降至 22,624 字节。HVA 16,820、Scoping 15,345 字节均不变。仅 HVA 有 `record_claims`。容量测试相应调整离线样本边界，保留完整、分页、退出和恢复检查，未改生产预算。
- `test_independent_discovery_and_result` 中 GDA 从 E1 创建 H1。HVA1 记录 C1/C2，先 INFORM 再 REPORT，重启后无重复提交。GDA 尝试修订 C2 被拒，引用 C2/C1 创建 H2 和登记 PBR 引用成功。没有 H2 独立报告时保存被拒。HVA2 形成自己的 Claim 并正式报告后保存 R1 成功。无关 Claim 不影响结案，修订实际依赖或目标假设时旧结果不能通过复核。
- `test_general_has_no_claim_tool_even_with_delivered_evidence` 验证已交付 E1 也不授权 GDA 写 Claim。`test_claim_grant_follows_configured_tools` 用自定义测试角色验证配置授权。`test_save_grant_does_not_expose_or_authorize_finish` 验证保存不隐含结案。原 Graph 层按角色名拒绝 Scoping 的断言移至真实 Host 调用，Graph 测试保留跨作者拒绝。
- 离线定向复测 106 通过，含 W2 的 7 项、W1 的 10 项及通信、工具、Context、Evidence、Graph 相关测试。全仓由 1437 通过、19 失败、31 跳过变为 **1439 通过、19 失败、31 跳过**。失败与跳过摘要逐行相同。变更 Python 文件的 Ruff 149 项、Pyright 112 项存量诊断与原提交按文件、规则及信息比对无新增。结论为 PASS WITH LIMITATIONS，原有全仓失败仍在。未实施 W3。

---

## 原始 W2 验收记录（修正前）

## 一、基线和 W2-A 核查

开始于干净的 codex/diagnostic-ledger-w0-w1，HEAD 为 60242c73，含 eb4633d5、d635abe3 及已跟踪的 W1 报告。git branch --contains d635abe3 当时仅列出该分支，故从它新建 codex/diagnostic-ledger-w2。核对根 AGENTS.md、Ledger v1.0、Workflow v1.0、Architecture v1.1 和 W1 验收报告。

|消费者|结论|生产路径与适配|
|---|---|---|
|角色与工具|需最小修改|agents/registry.AgentRoleRegistry 加载 definitions/diagnosis.toml，agents/models.AgentBlueprint.configuration_fingerprint 对包含 tag 的有效配置取摘要。host/executor.runtime_hooks 已注册 record_claims，host/tools.register_tool 同源生成参数与解析器。loop._turn 按 tag、policy.authorize 和 select_tools 生成菜单。仅 GDA 加 tag 并裁掉未授权操作。|
|提交与归属|部分需修改|dispatch.dispatch 从持久化 turn 取 actor，检查状态、权限并在 savepoint 调用。reasoning/tools.write_cognition → commit_cognition 按实例构造 Producer，load_task_graph 按 task_id 读图。policy 原先未单独限制这个 tag。增加角色检查，回调另核对操作。|
|Claim 与关系|需最小修改|reasoning/proposals.RecordClaims 允许 claims[].revise、name、sources、supports/refutes 和顶层 relations，来源可空。compile_cognition 将 sources 编译为 GROUNDS。reasoning/cognition.stage_cognition 已允许两个角色，直接开放会额外允许 GDA 写显式与方向关系。GDA 仅走有源 claims，自有修订沿用原机制。保留 record_hypotheses、revise_hypothesis 的来源边及 retract_relation 的实例所有权。HVA 独立 Claim 原本就合法。|
|来源与作者|已满足基础要求|host/history.material_delivered、delivery_receipt 与 evidence/sources.material 检查回执、归档和当前性。bind_delivered_version、stage_cognition 和 EpistemicState.record_cognition 复核精确版本及原作者。tools.recover_cognition 复核 turn、生产者与来源。W09 须额外阻止无来源和仅局部循环的输入。|
|通信|已有机制满足，补描述|communication/messages 和 tools.send、_request、_report，host/policy.message_pins 负责请求、路由与引用。REQUEST.references 限 E，targets 为拓扑，验证委托一个精确 H，Scoping 可按拓扑问题受托。INFORM 允许说明或可披露 E、拓扑、C/H，活动 HVA 发给原请求者。REPORT 按 request_id 回复；Scoping 使用拓扑或说明。入队不产生模型回执。|
|独立验证|已满足|history.formal_request 核对双方角色、任务、稳定绑定和已接受动作。report_authority.validate_report 核对活动请求、实际交付、精确 H、当前 C 和来源闭包，history.formal_reports 核查正式闭合。认证不读取 record_claims tag。允许共享已交付的 Claim，原生产者的来源回执由 case/provenance.response_sources 核查。|
|结果与结案|已满足|case/tools.submit_result → host/results.propose_result、_result_binder → current_reports、require_selected_reports、active_refutations、bind_location。完整 RCA 要求当前精确版本、已交付且有来源的 FULL_MECHANISM / SUPPORTED 正式报告，另查反证、位置及设备。dispatch._finish → admit_finish、_revalidate 再绑定。无账本门槛。|

无需改动通信字段、Graph 存储、独立准入或跨作者权限，无需提交架构冲突决策。

修改前执行 `.venv/bin/python -m pytest -q -rsf`，1425 通过、22 失败、31 跳过，与 W1 失败与跳过清单逐行一致。

**阶段结论为 PASS WITH LIMITATIONS。** W2 离线工程验收通过，仍有历史测试失败、静态检查存量和容量成本。未衡量真实诊断质量。核查提交 `70c827e2`，代码与测试提交 `74106160`。报告提交为紧随其后的独立文档提交，可用 `git log -1 --format=%H -- docs/Anthill_Diagnostic_Ledger_W2_Acceptance.md` 在交付分支定位。本地提交，未合并或推送。

## 二、授权差异和实现

|能力|GDA 由 W1 到 W2|HVA|Scoping|
|---|---|---|---|
|record_claims|无 → 创建有源 Claim、修订本实例 Claim|保留，额外发现可独立保存|仍无|
|显式 relations、内联 supports/refutes|仍无，菜单不展示，执行层拒绝|沿用已有准入，针对 H 的关系受活动委托限制|无|
|来源和撤回|新增 Claim.sources 产生的 GROUNDS，保留 H 的来源边和自有关系撤回|保留原操作与实例撤回权|无|
|修改他人 Claim|禁止|禁止|禁止|
|创建和修订 H|保留|无|无|
|针对 H 的正式 REPORT|不能充当受托验证者|仅实际受托者|仅回答拓扑请求|
|账本、结果|维持 W1 负责人检查和原结果权限|均无|均无|
|拓扑写、Evidence|仅既有 Evidence 权限|仅既有 Evidence 权限|拓扑写和既有 Evidence 权限不变|

- `agents/definitions/diagnosis.toml` 仅增加一个已有工具名。有效配置指纹随 tag 变化。旧 W1 运行中的 GDA 若使用不同指纹重开，仍受 Agent.load 的 RECOVERY_ROLE_CHANGED 保护。未绕过检查，未迁移历史 Case。
- `host/executor.py` 的 select_tools 深拷贝 GDA 专用 wire，保留原 bind。唯一必填顶层字段 claims 为 1–8 项。每项必填 statement 和 sources（1–12 项），可提供 name 或 revise，不能同时提供两者。原 local:name 机制不变。剔除无权操作及其无用定义。共用工具名、原参数解析器和原错误回执。
- `host/policy.py` 同时检查 menu 和 dispatch 的实际角色与任务绑定。`reasoning/tools.py` 在编译前限制 GDA 操作，先经既有 stage_cognition 校验并在本次调用的局部图中暂存，再用 claim_ancestry 核实来源链。当前可用的 E 或授权拓扑可以作为依据，纯循环、失效来源、他人修订及非法混合批均不能发布 cognition_committed。来源解析只在单次调用内复用。没有把拓扑依据等同于独立报告所需的实质 Evidence。
- `reasoning/proposals.py` 和 `communication/messages.py` 只补充说明。未改变通信字段、枚举、消息队列、请求闭合、受托绑定、图模型、公开 ID、独立验证及 Result 代码。SQLite 保持 **34**。未修改 Ledger、角色 Markdown、Provider、容量策略、生产预算或原文驻留。
- HVA 原本可以仅用 sources 写出 Claim，无需 H 方向边。保留其既有批次形式和准入，未把 GDA 的必填 sources 规则反向应用于 HVA。保存 Claim 不能取代正式报告。HVA 可以依法引用他人已交付且有可追溯依据的 Claim，既有验证不要求所有引用都由回复者原创。独立性还依赖正式受托、目标版本、依据、判定、实际回复和交付。Host 不判读网络语义。

## 三、SDK 实际菜单与说明

使用 test_selected_handoff_and_independent_verification_outside_focus 的相同离线请求，在 W1 和 W2 分别截取 httpx.MockTransport 收到的各角色首个 SDK 请求。按 UTF-8 紧凑 JSON 序列化 tools 数组，包含分隔符。菜单随委托、根责任和读取条件动态显示，以下为该脚本实测。

|角色|W1 字节|W2 字节|差值|差异|
|---|---:|---:|---:|---|
|GDA|22645|23942|+1297|新增受限 record_claims 含分隔符 +1318，INFORM −21|
|HVA|16738|16820|+82|record_claims +87，REPORT +16，INFORM −21|
|Scoping|15366|15345|−21|仅 INFORM 说明变化|

- **diagnosis.general**  `request`、`inform`、`wait`、`finish_diagnosis`、`record_evidence`、`search_evidence`、`inspect_evidence`、`read_observation`、`search_observations`、`recall_context`、`query_topology`、`update_ledger`、`record_claims`、`record_hypotheses`、`revise_hypothesis`、`retract_relation`、`save_diagnosis`、`read_cli`、`list_commands`、`load_skill`
- **diagnosis.verifier**  `request`、`report`、`inform`、`wait`、`record_evidence`、`search_evidence`、`inspect_evidence`、`read_observation`、`search_observations`、`recall_context`、`query_topology`、`record_claims`、`retract_relation`、`read_cli`、`list_commands`、`load_skill`
- **diagnosis.scoping**  `inform`、`handoff`、`wait`、`record_evidence`、`search_evidence`、`inspect_evidence`、`read_observation`、`search_observations`、`recall_context`、`query_topology`、`read_cli`、`record_topology`、`correct_topology`、`list_commands`、`load_skill`

|工具|原有说明|W2 实际说明重点|
|---|---|---|
|GDA record_claims|无|仅有来源的发现、只修订本人 Claim、不能替代 HVA，拒绝不保存|
|HVA record_claims|可在完整机制明确前记录，介绍内联和显式边|保留原方向语义，增加 “Relevant discoveries outside the hypothesis need no link to it.” 及自有修订和报告边界|
|REPORT.reason|解释依据、支持、反证和局限|增加 “devices, features and conditions actually assessed” 和可能改变判定的未知。原 coverage 已指出仅针对受托机制，仍限 FULL_MECHANISM / PARTIAL。原 verdict 保留 SUPPORTED、REFUTED、PROVISIONAL、UNDETERMINED。HVA 除 UNDETERMINED 外要求至少一个当前已交付的合规 Claim。Scoping 的拓扑说明要求保持。|
|INFORM|可传递主动发现，入队不同于交付|明确活动请求期间可发送重要未知，且 “does not replace a report”。保留入队说明。|
|REQUEST|已区分单个精确 H 与 Scoping 拓扑问题，references 限 E|不改。通信允许的短名经 message_pins 解析，正式消息保存准确版本。|

**容量影响。** 首轮 W2 全仓的三个 W1 固定容量组合不再满足原首窗或驻留预期。test_selection_allows_capacity_exit_and_restore 同时保留原样本和上限组合，另加按实测净增 1297 字节补偿的等负载组合。下表均断言实际请求未超限、首行 E1 可用、网络只读一次。退出组逐行恢复第二行，驻留组逐字核对保留的半窗。

|测试填充字节|原上限与实测|等负载测试上限与实测|
|---|---|---|
|4195|50700，半窗驻留|51997，完整交付后退出、恢复|
|5600|52105，半窗驻留|53402，完整交付后退出、恢复|
|5600|50700，半窗退出、恢复|51997，半窗驻留|

没有提高生产容量或将认知写入作为释放原文的信号。固定窗口可能容纳更少原文，极限情况下需要额外恢复。

## 四、生产链证据

以下引用来自 test_independent_discovery_and_result 的成功分支。按实际原生调用和 SQLite 日志节选，省略内部身份和非必要字段。C1、C2 等叙述名仅作说明，图中还存在 GDA 先创建的 Claim。

1. Scoping 成功 HANDOFF(B)。数据库仅有一行 B/null/PENDING，脚本经独立 SQLite 连接断言，未使用后续账本投影。显式一批登记 Security Policy、NAT、Routing、PBR。模拟 CLI 读取 B，record_evidence 选取 O1 第 1 行。同轮立即引用 E1 返回 COGNITION_MATERIAL_NOT_DELIVERED，错误路径 claims[0].sources[0]。收到正文后创建及修订如下。

```jsonl
{"claims":[{"statement":"Next hop unavailable.","sources":["E1"]}]}
{"status":"RECORDED","claims":["claim:8c218c5c5c5f50cb9b5e68660fac0dab@1"],"relations_added":1}
{"claims":[{"statement":"B next hop down.","sources":["E1"],"revise":"claim:8c218c5c5c5f50cb9b5e68660fac0dab@1"}]}
{"status":"RECORDED","claims":["claim:8c218c5c5c5f50cb9b5e68660fac0dab@2"],"relations_added":1}
```

2. H1 为 `hyp:a84558fce6775fd58235bcb0522aaf15@1`，以 GDA Claim @2 为来源。没有 HVA REPORT 时提交完整 RCA 返回 RCA_INDEPENDENT_HVA_REPORT_REQUIRED。将该 Claim 放入 REQUEST.references 返回 REFERENCE_DENIED。改用 E1 后建立 Q1，分配 HVA1。HVA1 依法读取未登记的 D，并从 O2 获得 E2。
3. HVA1 混合批首项合法，第二项企图改 GDA Claim，返回 COGNITION_EDIT_FORBIDDEN、claims[1].revise、committed=false。GDA 反向改 HVA1 的发现、HVA2 修改 HVA1 的发现也均被拒。独立批次测试另有如下拒绝样例。

```jsonl
{"claims":[{"statement":"Must roll back.","sources":["E1"]}],"relations":[{"source":"E1","target":"hyp:<脱敏>@1","relation":"GROUNDS"}]}
{"status":"REJECTED","committed":false,"errors":[{"field":"relations","code":"RELATION_FORBIDDEN","guidance":"Omit explicit and directional links. Use claims[].sources for grounds."}]}
```

4. HVA1 正式提交两条 Claim。第二条只有 E2 依据，没有与 H1 的 SUPPORTS 或 REFUTES。以下依次为请求、回执和两条实际持久化消息的内容。INFORM 和 REPORT 分别返回 m:j8mPYOqYufLb、m:OEfDN7nF48TB。

```jsonl
{"claims":[{"statement":"B permits the flow.","sources":["E1"]},{"statement":"PBR redirects.","sources":["E2"]}]}
{"status":"RECORDED","claims":["claim:b0e3ebab352d5cf0935f00828760e6e4@1","claim:7f3a6725d2075f00b4f748148c76b659@1"],"relations_added":2}
{"references":["claim:7f3a6725d2075f00b4f748148c76b659@1","E2"],"note":"PBR may redirect this flow. Check the next hop."}
{"hypothesis":"hyp:a84558fce6775fd58235bcb0522aaf15@1","references":["claim:b0e3ebab352d5cf0935f00828760e6e4@1"],"coverage":"PARTIAL","verdict":"PROVISIONAL","reason":"B policy permits this flow. Return NAT remains unverified and could change the result."}
```

5. 在 INFORM 已提交、REPORT 尚未执行时中断。重开时 Q1 仍活动，三个 Claim 已持久化，正式报告为空，GDA 未确认收到该 INFORM。恢复按已提交前缀继续，只有一条 INFORM，Q1 由原 HVA 的 REPORT 闭合。GDA SDK 收到两条不同消息，保留 PARTIAL 和原始缺口文字。测试判定仅验证工程合同。
6. GDA 显式用额外发现和 GDA Claim @2 建立 H2 `hyp:dc082cbad27554769992b439f2b3b741@1`，提交 Q2。不同 HVA2 的 SDK cognition.nodes 包含 GDA Claim @2，HVA2 据此形成自己的 `claim:e7d4dc2d3e0c5119878a7c6020d2d48e@1` 并正式回复 FULL_MECHANISM / SUPPORTED，报告 m:sqbVx2-qKVIa。仅实测 B、D 各一次 CLI 读取，不据此声称 HVA2 看过所有上游 Evidence 正文。
7. 在新增无关 Claim 后，第二份报告仍然适用。save_diagnosis 返回 R1，finish_diagnosis 成功。另一分支将实际依赖的 GDA Claim 修订为 @3，结案返回 RCA_REPORT_NOT_CITED_OR_DELIVERED。第三分支将 H2 改为 @2，旧报告提交新版返回 RCA_REPORT_TARGET_MISMATCH，按旧 R1 结案返回 HYPOTHESIS_VERSION_NOT_CURRENT_OR_DELIVERED。
8. 两次报告后数据库中 B、Security Policy、NAT、Routing 均为 PENDING，只有显式更新的 PBR 为 INVESTIGATING，D 从未自动登记。保存 R1 时仍有未完成项。独立扩图脚本先拒绝未知 F，Scoping 补充 F 并回复后账本仍只有 B，随后 GDA 才显式添加 F/Routing。

## 五、W2-T01–T26 验收矩阵

以下每项列出的验收断言均通过。新增脚本位于 tests/integration/test_ledger_w2.py。为节省表宽，表中“综合”指 test_independent_discovery_and_result（三个分支），“批次”指 test_general_batch_permissions_and_sources，“隔离”指 test_same_role_and_foreign_graph。其余列出实际回归函数。

|项目|测试与实测断言|
|---|---|
|T01|综合、test_selected_handoff_and_independent_verification_outside_focus 和 sdk_menu 捕获三角色真实工具，GDA 无方向字段、HVA 保留关系、Scoping 无 Claim。|
|T02|综合从 CLI 生成 E1 并写 C，Q1 前已返回精确版本，重开图中的作者等于实际 GDA。|
|T03|综合同一 ID 的 @1、@2 历史和生产者一致，批次拒绝旧版修改。|
|T04|隔离中同任务另一 GDA 被拒，综合覆盖 HVA1 改 GDA、GDA 改 HVA1、HVA2 改 HVA1 及 Scoping 绕过菜单。|
|T05|批次拒绝显式 GROUNDS 和内联正反向操作，原合法 H.sources、retract_relation 成功。test_same_role_does_not_grant_relation_ownership 保留同角色撤回边界。|
|T06|批次十次失败检查精确字段和 committed=false，最终仅两个合法 Claim。综合验证混入他人修订不提交合法前缀。伪造 producer 走额外字段拒绝。|
|T07|综合同轮未交付 E1，批次过期 E、未知 E、旧 C、空来源、自循环，隔离跨任务 C 和 H 均拒绝。|
|T08|综合 GDA 和 HVA1 各自基于 E1 写不同事实，图内同时保留。test_two_tasks_four_verifiers_share_facts_only 补充共享池及隔离。|
|T09|综合 HVA1 另取 E2，额外 Claim 独立保存，图中没有该 Claim 到 H1 的边。|
|T10|综合在 INFORM 和 REPORT 之间硬中断，Q1 仍开放，重启只闭合一次，GDA 收到两条消息。|
|T11|综合的 PROVISIONAL / PARTIAL 及 reason 原文送达，五个初始对象仍为 PENDING。|
|T12|test_open_verifications_keep_exact_versions_across_revisions、test_queued_intents_and_sibling_progress 和 test_handoff_three_verifiers_revision_and_finish 验证精确版本、同实例、队列及重复请求。|
|T13|综合 H2 引用额外发现，两个正式回复者不同，HVA2 获得 GDA Claim 精确版本。|
|T14|test_unknown_and_foreign_ids_only_offer_replyable_requests、test_t06_other_open_request_cannot_be_reported_by_wrong_role、test_t05_t06_t16_unconfirmed_then_duplicate_and_late_report、test_open_request_accepts_only_its_original_version_after_revision 覆盖错误回复者、未交付、迟到和版本。|
|T15|test_correct_report_before_suspending、test_unavailable_report_id_after_committed_prefix 检查 REPORT 与 WAIT 顺序及恢复后的纠错。|
|T16|test_queued_intents_and_sibling_progress 的 failure 分支模拟 HVA 失败，保留稳定绑定及失败闭合，未创建替代者。|
|T17|综合在 D 无账本条目时读取 D，test_scoping_expansion_requires_explicit_ledger_update 验证新增 F 仍需 GDA 显式登记。|
|T18|综合的中断、recover_cognition、已提交前缀和正式消息检查，加 W1 test_transaction_fault_and_committed_prefix。|
|T19|综合自有 Claim 和 H 来源边均已存在，仍不能在独立报告前保存完整 RCA。test_faked_report_without_native_execution_cannot_be_adopted 排除伪造回复。|
|T20|综合 HVA2 使用共享 Claim 后生成自有 Claim、正式报告，保存和结案成功。test_two_verified_results_with_shared_claim 保留共享已有 Claim 的路径。|
|T21|综合 hypothesis 分支拒绝旧报告支持新版及旧 R1 结案。test_t15_old_report_never_upgrades_after_mechanism_change 补验。|
|T22|综合无关新增后 R1 可保存，claim 分支修订真实上游依赖后报告失效。|
|T23|综合读取、Claim、委托、通知和回复均未推进账本，仅 GDA 显式更新 PBR。W1 test_wire_authority_and_knowledge 验证越权调工具拒绝。|
|T24|隔离中两任务都有 C1、H1 和 B/NAT，E1 经另一实例实际 inspect 后复用，图和 note 不串写。test_two_tasks_four_verifiers_share_facts_only、test_equal_canonical_refs_in_separate_tasks_and_misfiled_event 补充 Workspace 和同 ID 解析。|
|T25|综合保留 PENDING 时完成 RCA 保存和结案，另两个分支保存后继续调查。test_device_progress_and_open_request_do_not_gate_completion 保留旧准入。|
|T26|test_selection_allows_capacity_exit_and_restore、test_empty_ranges_never_read_archive_or_grant_receipts、test_report_correction_respects_budget_and_same_batch_closure、test_conflict_projection_uses_exact_actor_and_preserves_legacy_visibility 核实容量、空选择、预算和公开身份。|

## 六、回归与静态检查

全部使用本地离线 SDK、模拟 CLI、只读归档或临时 SQLite。未调用付费模型、真实设备或修改实验资料。组间有重叠。

|范围|通过|失败|跳过|
|---|---:|---:|---:|
|W1 起点 60242c73 全仓|1425|22|31|
|W2 新增专项|6|0|0|
|W1 全部账本专项|10|0|0|
|W2、W1 及三角色 SDK 捕获复测|17|0|0|
|关联专项|408|2|0|
|W2 全仓|1437|19|31|

全仓命令为 `.venv/bin/python -m pytest -q -rsf`。关联专项可在 zsh 中执行下列命令，其中两项基线失败为 test_saved_faults_on_wire_and_at_exit[multi] 的旧提示词断言以及 test_sdk_body_limit_folds_only_before_transport 的历史窗口预期。

```zsh
.venv/bin/python -m pytest -q -rsf tests/integration/test_{diagnostic_ledger,ledger_w2,agent_instances,agent_tool_interface_consolidation,task_graph_runtime,hva_runtime,communication_v2,communication_runtime,interaction_correction,report_admission_replay,runtime_evaluation,result_feedback,diagnosis_closure,tool_corrections,actionable_feedback,context_v02,context_second_pass,context_third_pass,context_fourth_pass,context_baseline,evidence_residency,evidence_lifecycle,q1_interaction_contract,q1_context_retention}.py tests/unit/test_{independent_evaluation,sqlite_domain_store}.py
```

**有意变化。** test_agent_tool_interface_consolidation.sdk_menu、test_diagnostic_ledger.test_wire_authority_and_knowledge 和 test_communication_v2 原先仅 HVA 可见 record_claims。现要求 GDA 和 HVA 可用、Scoping 不可用，并核查 GDA 字段、HVA 原关系字段及执行层拒绝。下表中前两项历史失败在工具开放后直接转绿，第三项经脚本适配转绿。

|不再失败的基线用例|原因与保留的断言|
|---|---|
|test_context_baseline.test_shared_graph_beyond_assignment_without_raw_delivery|未改测试。GDA 写出有源事实及 GROUNDS，保留 HVA 可见图和原文交付分离的断言。|
|test_q1_context_retention.test_q1_sdk_replay_retains_observations_and_allows_correction|未改测试。GDA 的 E2、E3 生成比较 Claim，原图节点数量和观测驻留断言通过。|
|test_q1_interaction_contract.test_q1_handoff_select_by_command_and_diagnose|脚本原用显式 relations 写 E1 → local:role，不属于 W09 授权。改由同一 Claim 的 sources=[E1] 表达，新增 relations_added == 1 断言。保留原 EXECUTED、HVA 正文、PARTIAL 保存、轮数和读取次数检查。非法显式关系在批次专项中反向验证。|

其余 19 项失败仍是原用例。按 FAILED 和 SKIPPED 行比对，无新增失败或跳过变化。忽略地址和随机 C/H ID 后没有新增 pytest 错误正文。剩余失败包括 8 个提示词断言、3 个冻结输入的历史 span 格式、6 个 Schema 25 归档、1 个 SVG 断言和 1 个窗口长度断言。31 项跳过含 28 项私有轨迹或材料缺失、3 项缺 Playwright。保留完整清单如下。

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

**静态检查。** 对修改的 10 个既有 Python 文件和新增测试运行 Ruff check、Ruff format --check 和 Pyright，与 60242c73 导出副本中的同名文件比较。Ruff 49 → 47，Pyright 37 → 24，按文件名、规则及诊断首行比较无新增。原 10 个文件仍有格式差异，未整体重排。新增 test_ledger_w2.py 单独通过三项检查。git diff --check 通过。

## 七、停止范围

W2 验证的是正式权限、消息、版本与持久化行为。未实施 W3 账本视图、跨 HVA 材料选择或全量正文交付验证，未实施 W4 一次提醒和终态快照，未执行 W5 角色提示词与真实全链路质量评估，也未进入 P4。额外菜单开销、历史失败和未验证的实际模型行为是本次结论的限制。等待审查。
