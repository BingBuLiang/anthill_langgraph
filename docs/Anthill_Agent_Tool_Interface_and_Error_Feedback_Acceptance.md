# Anthill Agent 工具接口与错误反馈整改验收

**结论**　A–H、J、K 已实施，I 保留现有契约待确认。新增 27 项离线测试全部通过。全仓仍有 22 项失败、31 项跳过，与相同归档条件下的基线逐项一致。可审查本轮增量，尚不能宣称全仓通过。

## 范围与提交

依据仓库 AGENTS.md、[多 Agent 架构设计](Anthill_Multi_Agent_Architecture_Design.md) 和工作区根目录的 Anthill_Agent_Tool_Interface_and_Error_Feedback_Audit.md。先在干净工作树核对审计位置与实际注册入口，从 `afc8636143b452030073d6f220625c367e6842f2` 创建 `fix/agent-tool-feedback`。四个实施提交合计 30 文件，新增 893 行、删除 135 行，含生产文件 22 个、测试文件 8 个。本文另行提交。未合并。

|阶段|提交|核验重点|
|---|---|---|
|1 · A|4c25a3a0|下一次 SDK 请求能看见拒绝，修正后只关闭一次|
|2 · B C D K|e84a99fb|角色菜单、条件必填、局部引用和公开路径|
|3 · E F G|73af9031|授权与预算、通信、派发及恢复边界|
|4 · H J|8e5efd3d|全部工具说明、公开成功与失败回执|

角色注册、Factory、Controller、Workspace、Task Graph、Case 池、Context v0.2、通信原语、所有权与版本、两阶段结案及原有预算账本均保留。未修改角色 System Prompt，未新增 Agent 或错误管理框架。SDK 有菜单和描述变化，保留工具的参数结构不变。执行层继续独立检查权限。Host 不推断网络结论、不填 verdict、不替换引用。

## A–K 处理与可观察结果

|项|调整前的风险或表现|整改后及验收依据|
|---|---|---|
|A|错误 REPORT 与 WAIT 同批会挂起，四种角色与顺序组合在修复前均失败|按已提交动作收集可纠正拒绝，轮末重新检查已交付、仍开放、属于自己的请求及 HVA 活动绑定。两种顺序都能在下次 SDK 的 tool 消息读到错误，脚本扮演 Agent 纠正后仅生成一次 REPORTED。已成功 INFORM 保留。同批已关闭、普通 WAIT、预算终止不触发补发。|
|B|Scoping 可见无目标 request，GDA 可见必拒 handoff|按 capability 和当前收发状态过滤。HVA 只能向 Scoping 请求。report、cancel_request 依赖当前入站和出站，保留强制移交专用菜单。禁用原文时移除相关引导。直接构造越权 handoff 仍为 POLICY_DENIED，未知工具为 TOOL_NOT_EXPOSED。|
|C|只暴露首个条件错误，需多次试错|仅传 kind 时 CONCLUDE 一次列 summary、locations、hypothesis、explains，PARTIAL 列 summary、unresolved 及依据入口 sources（保留其他合法依据及报告），ABSTAIN 列 reason。HVA 的 COVERAGE_REQUIRED 同时给出 missing_fields 为 coverage、verdict、reason。Scoping 返回 REPORT_CONTENT_REQUIRED，无 verdict 要求。|
|D|裸名称 port 无法区分批内引用与持久对象|唯一匹配时指明 relations[0].source 和 local:port，committed=false。Agent 显式改写后 RECORDED，失败批次不留 Claim 或 Relation。|
|E|显式来源预算不足容易被当成证据不可用|已交付且有权访问的当前引用可更新，旧版本为 EVIDENCE_VERSION_MISMATCH。未知与无权均为 SOURCE_UNAVAILABLE。显式 E 引用及 O 别名扫描预算不足为 BUDGET_EXHAUSTED，提示勿重录。普通可见拓扑过滤不变。|
|F|目标错误缺少可选角色，入队易被理解为送达，取消或撤回失败难纠正|按角色提示 receiver，空 INFORM 要求 note 或 references，入队返回 PENDING。取消只列自己的开放出站，无可用项时提示勿重复。HANDOFF 区分已移交和被排除的引用。撤回按角色与所有权解释。未改变复用、路由或 HVA 绑定。|
|G|未知 ValueError 被归为 INVALID_ACTION，派发后超时难关联预留，发布异常可能丢失已知用量|未知错误记录日志，公开 FAILED / TOOL_ERROR。外部派发未确认提示勿重复，保留预留。已知用量与结果发布分开处理，详见下节。|
|H|相近工具、输入格式与成功条件不清|附录逐项给出 SDK 差异。区分元数据检索与恢复、O 与 E、拓扑合并与替换、持久与本地引用、请求与通知、回复与通知、保存与正式结束。|
|I|五处契约可能简化，但兼容性依赖尚在|仅分析，见下文。|
|J|执行成功容易被误读为领域成功，部分提交后可能整批重试|拓扑 PARTIAL 逐项给路径、成功标记、引用或错误，仅重试失败项。空范围释放窗口明确没有生成 Evidence。归档提示续读入口。历史证据保留 HISTORICAL_ONLY 与 current_citation=false。CLI 失败、空或不完整均不能证明配置缺失。公开投影隐藏内部摘要及无用版本信息，保留业务版本引用和底层记录。|
|K|联合分支、隐藏 null 校验和模糊位置会干扰改参|mechanism 空串提示非空，null 提示保持原值应省略。fault_targets[1] 保留下标，limit=true 指明整数 1–200，错误 ref 给 E1 示例，非法 kind 给枚举。验证不出现 none_required、占位路径或 traceback。未改变省略、清空和空数组语义。|

## 修改文件与调用链

以下路径相对 src/anthill。角色定义先经注册与授权，再由 Host 按轮构造工具，SDK 返回的调用经解析、校验、执行、事务记录，最后进入后续模型请求。

- `host/loop.py`、`host/tools.py`、`host/executor.py` 处理轮次、菜单、受限能力说明和解析。拆分 JSON 解析与参数验证，使失败时仍可按输入模式提示。
- `host/validation.py`、`host/dispatch.py`、`host/report_authority.py` 处理公开路径、准入、事务及异常分类。与 `communication/messages.py`、`communication/tools.py` 共用验证字段，处理收发与拒绝反馈。
- `case/tools.py`、`reasoning/result_proposals.py` 从结果模式约束提取缺项。`reasoning/proposals.py`、`reasoning/tools.py` 处理修订参数、原子写入和关系归属。
- `evidence/sources.py`、`evidence/tools.py` 区分来源授权、预算、历史和窗口释放。`topology/tools.py`、`topology/proposals.py`、`topology/pool.py` 处理显式来源、修正范围和逐项结果。
- `network/gateway.py`、`network/tools.py` 处理适配器失败、派发与观测发布。`context/history.py`、`context/tools.py`、`knowledge/tools.py` 负责公开反馈和检索、续读说明。未删除存储消费者所需的数据。

## G 的故障注入与恢复边界

先注入再修复。初测复现未知 ValueError 被误判、超时缺少预留关联、发布 ValueError 导致结算丢失和 SQLite 异常逸出。以下结果来自临时 SQLite、离线读后端和脚本响应。

|注入点|核验结果|
|---|---|
|发送前异常|后端 0 次，使用量 0，无遗留预留，公开失败不回显私有异常。|
|派发后超时|后端 1 次，read_unconfirmed 关联预留，未确认用量不记作已知消耗，不自动重派。|
|已返回有效读数，登记观测时 ValueError 或 SQLite 异常|同一事务先结算一次，内部保存点回滚发布。前者公开工具失败，后者 STORAGE_ERROR 终止。|
|迟到返回|记录 late_return，已知用量为 1，截止后不再调用模型。|
|读取后、完成事务前中断并重启|原预留仍可查，TOOL_INTERRUPTED，不自动重放。|
|结果已保存、交付前中断|重开数据库后仅有一次 R1 保存，继续正式结案。|
|适配器报告读取失败或超时|工具可为 EXECUTED，领域状态为 FAILED 或 TIMED_OUT，不能据此认定配置缺失。|

沿用全局存储失败、局部实例失败与 Case 终止边界。登记观测故障测试覆盖事务内发布，未模拟磁盘永久不可写或底层物理 COMMIT 丢失。无法确认的外部用量仍待账本核对，不能从超时推算实际计费。

## SDK 请求前后对照

在基线和第四阶段分别运行 test_agent_tool_interface_consolidation 与 test_communication_v2，通过 httpx.MockTransport 截取 SDK 序列化后的请求体。按最后一条上下文的 capability、inbound、outbound 分组，取每组首个带 list_commands 的静态菜单。两次各 13 项通过。以下为采样状态，工具数量会随能力和运行状态变化。

|角色和状态|基线|整改后|差异|
|---|---:|---:|---|
|Scoping 默认|16|15|去掉 request|
|Scoping 有入站|16|15|去掉 request，保留 report|
|GDA 默认|19|18|去掉 handoff|
|GDA 有出站|20|19|去掉 handoff，保留 cancel_request|
|HVA 默认|15|15|request 指明仅 Scoping|
|HVA 有入站|16|16|同上，保留 report|

两侧并集各 24 个。逐组对共有 function 做递归比较，除 description 外没有键、类型、枚举、默认值、必填性、数组结构或约束差异。附录含字段级差异。菜单之外另测禁用原文和直接提交未授权调用。使用真实 SDK 序列化和离线响应，未调用付费模型或真实设备。

## 测试与未解决项

|范围|基线通过 / 失败 / 跳过|整改后通过 / 失败 / 跳过|
|---|---|---|
|指定七模块|97 / 0 / 2|97 / 0 / 2|
|新增两模块|无|27 / 0 / 0|
|全仓 pytest，含上述模块|1333 / 22 / 31|1360 / 22 / 31|

七模块为 tests/integration 下 test_actionable_feedback、test_agent_tool_interface_consolidation、test_communication_runtime、test_topology_proposal_tools、test_q37_cli_feedback、test_repetition_feedback、test_runtime_domain_tools。两项跳过需要 ANTHILL_Q37_CACHE_TRACE、ANTHILL_TRACE_ROOT。全仓基线使用分离工作树、相同虚拟环境及相同 .anthill/ctbench 归档副本。首次未复制归档的试跑为 1329 / 11 / 46，因收集条件不同排除。复跑命令如下。

```sh
env -u OPENAI_API_KEY -u DEEPSEEK_API_KEY .venv/bin/python -m pytest -q -rsf --basetemp="$(mktemp -d)/t"
```

- 新增 test_tool_corrections.py 覆盖 SDK 拒绝与修正、双 HVA 消息隔离、预算和同批关闭、非法参数、菜单及 Claim 原子性。24 工具均测试额外非法字段，另对重点字段做类型与模式测试，未穷举所有字段组合。
- 新增 test_tool_failure_boundaries.py 覆盖外部读、内部异常、证据访问、通信和重启。修改 test_agent_tool_interface_consolidation.py 与 test_p4_e5_scoping_harness.py，将旧的固定菜单预期改为按角色检查合法动作与禁用动作。test_context_second_pass.py、test_evidence_lifecycle.py、test_q1_handoff.py、test_topology_proposal_tools.py 增补投影、历史、移交和部分提交断言。未删除测试或增加豁免。
- 全仓跳过中 28 项缺少指定的归档、私有样本或对应环境变量，3 项缺少 Playwright。未将跳过计为通过。
- 对照 pytest 的 FAILED 与 SKIPPED 行，标识与跳过原因无增减。既有失败见下表及[合并前审计](Anthill_Multi_Agent_Pre_Merge_Audit.md)。本轮未改写 Prompt、放宽 GDA 写权限、迁移历史样本、改变压缩策略或调整 HTML 导出。

|失败数|位置|基线和当前均受影响的检查|
|---:|---|---|
|8|test_agent_roles 5 项，test_diagnosis_closure、test_k5_b_prompt_wire、test_scoping_topology_discovery_feedback 各 1 项|角色文案、工具名或提示文本断言|
|3|test_context_baseline、test_q1_context_retention 的 SDK replay、test_q1_interaction_contract|历史流程假设 GDA 可直接写 Claim|
|6|test_function_calling_convergence 的 migrate=False 及 test_trace_replay 各 3 项|归档数据库版本 25 与当前 33 不兼容|
|3|test_function_calling_convergence 的 migrate=True|旧 span 引用与当前 Evidence / Claim 引用准入不同|
|1|test_ctbench_runner|HTML 中 SVG 图标转义断言|
|1|test_q1_context_retention 的 test_sdk_body_limit_folds_only_before_transport|60000 字节限制下窗口终点实际 3900，预期 7800|

## I 待确认的兼容性选择

|契约|建议与收益|受影响路径与风险|
|---|---|---|
|handoff.receiver|未来可仅在合法唯一方向缺省时由 Host 补 GDA，减少固定输入。显式错误仍拒绝。|自愿及强制移交、动作解析、通信路由与旧调用回放须一致。|
|report.request_id|建议保留。若要减少抄写，仅在唯一已交付且执行时重新核对绑定后允许省略。|并发入站、队列切换、版本与重放可能误关请求。不得覆盖显式 ID。|
|finish_diagnosis.note|建议先保留并注明仅记录，删除收益小。|Finish.internal 和持久动作仍承载内容，_finish 与 admit_finish 按结果引用准入。删除会影响旧调用解析与回放。|
|observation 与 observation_id|保留旧名，先用示例降低误填。|read_observation、续读建议、record_evidence、search_evidence、历史回执均有消费者。统一改名需同步迁移。|
|record_claims 两种关系|保留行内简写和显式跨项关系。前者减少单条输入，后者表达批内链接。|compile_cognition、inline_sources、错误路径和版本授权都依赖对应结构。合并可能丢失表达能力或破坏原子校验。|

## 附录　实际 SDK description 差异

按工具、路径、前后文本去重，共 35 行。仅折叠空白并转义表格分隔符。request 通用说明对应 GDA，限定 Scoping 的版本对应 HVA。finish_diagnosis 改动在字段说明。

|工具|function 内路径|基线|整改后|
|---|---|---|---|
| `cancel_request` | `description` | Withdraw one open outbound request. | Withdraw one open outbound request. Success closes it and returns its ID. |
| `correct_topology` | `description` | Replace or retract recorded topology. PARTIAL keeps valid edits. Retry only failed items. FAILED accepts none. | Correct existing topology instead of merging discoveries. Replace named node properties or the full edge property map, or retract items. Check changes by path. PARTIAL keeps valid edits. Retry only failed items. FAILED accepts none. |
| `correct_topology` | `parameters.properties.sources.description` | Required for replacements. Cite delivered evidence or spans. An observation ID is valid only when it resolves to one current delivered source. For task:question use basis unresolved and explain the gap in note. | Required for replacements. Cite delivered Evidence IDs (E1). An observation ID is valid only when it resolves to one current delivered source. For task:question use basis unresolved and explain the gap in note. |
| `finish_diagnosis` | `parameters.properties.note.description` | Optional closing statement. | Optional call note. Does not change the selected Results. |
| `finish_diagnosis` | `parameters.properties.results.description` | Saved Result IDs to include. | Your saved Result IDs, e.g. R1. Each is revalidated. |
| `handoff` | `description` | Transfer ownership with the minimum references needed for the receiving agent to continue its work. | Transfer ownership from Scoping to GDA when physical context suffices. Check excluded references even on success. A required handoff may proceed with an empty selection. |
| `handoff` | `parameters.properties.receiver.description` | Recipient role ID. | Use diagnosis.general (GDA). |
| `handoff` | `parameters.properties.references.description` | Transfer responsibility for the next stage of work to another agent.For Scoping, hand off to GDA when the known physical structureis sufficient to begin diagnosis. The fault cause, configurationcorrectness, protocol behavior, and traffic reachability mayremain unresolved.Select the smallest relevant physical subgraph needed tounderstand the devices and their physical interconnections.Other recorded topology remains available for later queries. | Select the smallest relevant physical subgraph using current node or edge IDs. Include at least one valid reference unless handoff is required. Other recorded topology remains available for later queries. |
| `inform` | `description` | Share at least one reference or a note without opening or closing a request. | Queue a notification with note or references. A message ID confirms enqueueing, not delivery. This neither opens nor closes a request. Use report to reply. |
| `inform` | `parameters.properties.receiver.description` | Recipient role ID. | Another role (GDA, Scoping or an unambiguous assigned HVA). |
| `inspect_evidence` | `description` | Read the original text of an authorized E ID. Index entries alone do not grant citation. Retrieve needed evidence when referenceable is false. | Restore authorized E text when the index shows referenceable=false. Index entries alone do not grant citation. HISTORICAL_ONLY cannot be cited as current. |
| `list_commands` | `description` | List authorized commands for one device in the available catalog. This does not execute a command. | Discover exact authorized static replay commands for one readable device. No command is run. A catalog entry does not guarantee usable output. |
| `load_skill` | `description` | Discover skills by query or load guidance by ID. Check applicability and truncation before relying on the content. | Search for guidance with query alone or load text by skill_id and optional section. Check applicability and truncation. Guidance is not network evidence. |
| `query_topology` | `description` | Query recorded nodes and relationships. Check truncated before interpreting results. No match does not establish absence. | Find visible nodes and edges by exact ID, relation or IP property. Check truncated. Extra endpoints may have only ID and type. No match does not establish absence. |
| `read_cli` | `description` | Read the first window of an exact command in the authorized static replay catalog. Repeating a command on that device returns the same captured state and never advances the window, even if purpose changes. next_byte means the capture extends beyond it even when truncated is false. For unseen text, call read_observation with only the observation ID. Failed or incomplete output cannot establish absence. Use record_evidence to save relevant lines by observation ID. | Read the first window of an exact command in the authorized static replay catalog. Repeating a command on that device returns the same captured state and never advances the window, even if purpose changes. next_byte means the capture extends beyond it even when truncated is false. For unseen text, call read_observation with only the observation ID. Failed, empty or incomplete output cannot establish absence. Use record_evidence to save relevant lines by observation ID. |
| `read_observation` | `description` | Read archived stdout. To continue after read_cli or read_observation, pass only observation (e.g. {"observation": "O1"}). Omitting lines and byte_range retrieves unseen text first, then folded text. Use a range for a specific excerpt. ALREADY_VISIBLE returns no new text. Use record_evidence with global line numbers to cite a selection. | Read archived stdout. Pass only observation (e.g. {"observation":"O1"}) for unseen then folded text. Use one range for a specific excerpt. Follow continuation for partial windows. ALREADY_VISIBLE adds no text. Cite via record_evidence using global lines. |
| `recall_context` | `description` | Recall an authorized message, interaction, symptom, observation metadata, topology or judgment. Follow next_cursor for more. Unavailable references grant no access. | Recover your history, a message, symptom, topology item, judgment or observation metadata by reference. Follow next_cursor. Observation metadata contains no stdout. Historical results grant no new citation rights. |
| `record_claims` | `description` | Record evidence-grounded claims independently before the complete fault mechanism is known. SUPPORTS gives grounds for the specified proposition. REFUTES gives grounds against it. Ruling out a competing explanation does not refute the hypothesis under investigation. Links are optional. Correct rejected items before resubmitting the batch. | Record or revise grounded claims before the complete fault mechanism is known. Use inline supports/refutes or explicit relations. SUPPORTS backs the target. REFUTES contradicts it. Ruling out a competitor does not refute the target. Success returns claim versions and link count. A rejected batch saves nothing. |
| `record_claims` | `parameters.$defs.ClaimProposal.properties.revise.description` | Claim to edit. | Your current delivered claim version to edit. |
| `record_claims` | `parameters.$defs.RelationProposal.properties.source.description` | Delivered evidence, spans or grounded claims. Topology is neutral only. | Delivered evidence, spans or grounded claims. Topology is neutral only. For a claim named x in this batch use local:x. |
| `record_evidence` | `description` | Select evidence from an observation for the shared Evidence Pool. Select the minimal sufficient excerpts that preserve the relevant facts and their necessary context. Use multiple ranges to exclude unrelated content. Retain the full observation only when its entirety is necessary. Recording releases this agent's prior visible windows of this observation. The original observation remains accessible via read_observation. [] releases without selecting or proving absence. Use returned E IDs for citations after delivery. | Select minimal sufficient excerpts from an O observation as shared E evidence. Keep necessary context. Use separate ranges for disjoint excerpts. Invalid ranges reject the whole batch. Success releases prior visible windows for this observation. [] releases without creating evidence or proving absence. Restore with read_observation. Cite returned E IDs only after delivery. |
| `record_hypotheses` | `description` | Record plausible, testable fault mechanisms for further investigation. A hypothesis is a working explanation, not a final diagnosis, and may contain unresolved conditions. Use the returned references for subsequent investigation, revision, and independent verification. A rejected batch saves nothing. | Record plausible, testable fault mechanisms for further investigation. A hypothesis is a working explanation, not a final diagnosis, and may contain unresolved conditions. Use the returned references for subsequent investigation, revision, and independent verification. Sources may be incomplete. A rejected batch saves nothing. |
| `record_topology` | `description` | Record discovered network objects and structural relationships using supporting observations. Record useful structural discoveries incrementally without waiting for a complete topology. Distinguish observed facts from inferred relationships. Existing objects and matching relationships are merged automatically. UPDATED or UNCHANGED accepts the batch. PARTIAL keeps valid items, so retry only failed items. FAILED accepts none. | Record discovered network objects and structural relationships using supporting observations. Record useful structural discoveries incrementally without waiting for a complete topology. Distinguish observed facts from inferred relationships. Existing objects and matching relationships are merged automatically. UPDATED or UNCHANGED accepts the batch. PARTIAL keeps valid items, so retry only failed items. FAILED accepts none. Check changes by path for IDs and outcomes. |
| `report` | `description` | Report the outcome of an assigned investigation or independent verification. For HVA, evaluate the requested hypothesis independently, distinguish the extent of the evaluated mechanism from the verdict, and provide supporting references and reasoning as required. Preserve unresolved conditions rather than forcing a definitive judgment. | Reply to a delivered open request. Acceptance closes that request and returns a message ID. Rejection leaves an open request unresolved. For HVA, assess the requested version independently. Use inform for separate findings. |
| `request` | `description` | Ask Scoping about physical connectivity or HVA to test a causal hypothesis even with incomplete evidence or competing explanations. HVA investigates support and counterevidence. For reassessment, name the disputed relation in instruction and leave independent judgment open. | Open a request for a reply from Scoping or independent verification by HVA. Returns an open ID and delivery status. Equivalent open requests are reused. For reassessment, identify the disputed relation and leave independent judgment open. |
| `request` | `description` | Ask Scoping about physical connectivity or HVA to test a causal hypothesis even with incomplete evidence or competing explanations. HVA investigates support and counterevidence. For reassessment, name the disputed relation in instruction and leave independent judgment open. | Request physical topology exploration from Scoping. Provide targets or instruction. The reply closes the request. |
| `request` | `parameters.properties.hypothesis.description` | For HVA, provide exactly one current, delivered hypothesis reference authorized for sharing. Use the versioned reference returned by record_hypotheses or revise_hypothesis. The hypothesis may still be uncertain or partially supported. Do not construct a reference from a mechanism description. Omit for Scoping. | Omit for Scoping. |
| `request` | `parameters.properties.instruction.description` | Describe the investigation question, purpose, or unresolved conditions. For HVA, leave the investigation method and verdict open. Do not prescribe a desired conclusion. For Scoping, provide targets or an instruction. | Describe the physical topology question. |
| `request` | `parameters.properties.receiver.description` | Recipient role ID. Use diagnosis.verifier for independent hypothesis verification by HVA, or diagnosis.scoping for additional physical topology exploration with targets or instruction. | Only diagnosis.scoping is available. |
| `retract_relation` | `description` | Retract your own incorrect relation. Preserve valid counterevidence even if it blocks diagnosis. Both endpoints, evidence and the historical record remain. | Retract your own incorrect relation. Preserve valid counterevidence even if it blocks diagnosis. Returns inactive status. Both endpoints and evidence remain. |
| `revise_hypothesis` | `description` | Revise when new findings change the mechanism, scope or grounds. Omit unchanged fields. Use the returned version. Reports apply only to their exact version. Do not revise merely to bypass an objection. | Revise when new findings change the mechanism, scope or grounds. Omit unchanged fields. Use the returned version. Reports apply only to their exact version. Success identifies the current version and applicable reports. |
| `save_diagnosis` | `description` | Save an established diagnosis or a partial diagnostic result without ending the investigation. A concluded fault mechanism must reference an existing hypothesis and the required independent verification. Saved results may be retained while investigating other possible faults. Use finish_diagnosis to finalize the diagnosis. CONCLUDE requires independent full support. Use PARTIAL for unresolved findings or ABSTAIN when no diagnosis is justified. Success returns a Result ID and diagnostic progress. Rejection saves no result. | Save a Result without ending investigation of other possible faults. CONCLUDE requires hypothesis, summary, locations, explains and independent full support. PARTIAL requires summary, unresolved and substantive sources or reports. ABSTAIN requires reason. Success returns a Result ID and progress. Rejection saves nothing. Use finish_diagnosis in a later turn. |
| `search_evidence` | `description` | Find authorized shared E IDs in this case. Filters are exact and optional. Use next_after as after with identical filters. Read a result with inspect_evidence. | Find shared E IDs and metadata in this case using optional exact filters. Use next_after as after with identical filters. Omit after when changing filters. Use inspect_evidence for text. An empty page cannot prove absence. |
| `search_observations` | `description` | Locate literal text in archived stdout. Each page covers at most one observation. Follow next_cursor for more. Empty matches apply only to this page. Use read_observation for context and record_evidence to select citable lines. | Locate literal text in archived stdout, one observation per page. Use matches[].read with read_observation for context. Empty matches apply only to this page. Follow next_cursor. Locations are not citations. |
| `wait` | `description` | Suspend this session until new input arrives. Open requests remain active. | Request suspension after this batch until new input arrives. Open requests stay active. Pending input or a correctable report rejection can keep you runnable. |
