# Anthill Diagnostic Ledger W4 独立验收

**PASS WITH LIMITATIONS**。根任务一次提醒和终态审计通过离线验收。全仓保留历史失败和跳过，提醒只证明已送入模型请求，无法证明模型理解了所有缺口。

## 1. 基线与提交

原工作树干净，位于 `codex/diagnostic-ledger-w3` 的 W3 报告提交 `2e90f390b78d60f81716277f3b3dd5166faaa87c`。用 `git merge-base --is-ancestor` 逐个核验 W1 d635abe3、W2 74106160、取消 W09 与配置授权 18d2b669、W3 起点 c67115e3、W3 代码 cc93d23a。核查时只有 W3 本地分支含 cc93d23a。从该 HEAD 新建 `codex/diagnostic-ledger-w4`。代码与测试提交 `6a243454`。报告为紧随其后的独立提交，可由 `git log -1 --format=%h -- docs/Anthill_Diagnostic_Ledger_W4_Acceptance.md` 定位。未合并、未推送、未迁移历史库。

依据 Ledger 设计 §6、§10–13，Workflow §8.3、§10–12，多 Agent 架构、W0–W3 报告及 W3 实施要求。延续 Context v0.2、SCP v2、R1–R8、Evidence 与 Observation 独立驻留合同。

## 2. 消费者与改动范围

生产路径相对 `src/anthill/`。未发现需要改变现有合同的冲突。

|消费者|核查及处理|
|---|---|
|保存|已满足。case/tools.submit_result → host/results.propose_result 绑定合法来源和独立报告，保留候选，未读取提醒状态。|
|正常结案|最小修改 host/dispatch.py。dispatch 从持久化回复取 actor 及参数，_finish 检查执行 owner、授权、保存反馈已交付及同批限制。host/results.admit_finish 核对 actor 和 Task，_revalidate 重绑每个候选并检查选择组合。原准入无副作用和 deadline 校验后调用 _coverage_review，通过才 tx.complete、DONE、drain_cleanup。|
|独立验证|已满足。host/report_authority.current_reports、require_selected_reports 和原 Result binder 仍校验正式报告、版本、来源和交付。每次申请都重走准入。|
|批次与恢复|已满足。host/loop._turn 从 tx.actions 重用已提交前缀，finish_rejected 已防同批 WAIT 挂起。未改调度及 REPORT 纠错。|
|账本与容量|DomainTransaction.ledger_entries 按设备、功能读取 T0 全量。context/projection.py 优先放入本轮收件箱，校验最终提醒与原事件一致。context/checkpoint.py 与 context/ledger.py 在 W3 三级之后仅对含提醒的请求试算第四级。|
|实际交付|已满足。structured_openai._call 的 check_wire 与 executor.validate_runtime_input 复核发送内容，invoke 根据匹配响应返回实际序号，host/history.confirm_delivery 在回复事务中写 inbox.confirmed 和 delivery。|
|终态|infrastructure/diagnosis_trace.py 增加 terminal_ledger，复用 terminal_sequence，按现有只读事务重建。|

无新增工具、参数、Prompt、角色判断、通信原语、Result 字段、预算、容量上限或数据库变动。SQLite 仍为 34。角色配置不变，GDA 没有 record_claims。没有修改原文选择、折叠及释放策略。

## 3. 一次提醒与真实交付

只允许执行 owner 提交正常结案，只有 ROOT_TASK 即 T0 检查提醒。每个 Case 只有一个该根任务，故按 Case 查专属的 coverage_review 事件即可定位，不按 Result、实例或账本版本反复签发。其他任务的行不参与。原检查通过且首次发现 PENDING 或 INVESTIGATING 时，在同一动作事务写一条系统事件、入队并写 REJECTED 工具回执。事件冻结首次申请时的 device、feature、status，避免同批后续更新改写提醒。实时账本仍展示最新状态。

|持久化事实|合法 FINISH 的处理|
|---|---|
|无事件|查权威行，有待查则 COVERAGE_REVIEW，无则原样结案|
|已有事件，当前 owner 未确认该事件|REVIEW_PENDING，无论同批是否已经清零，不再创建事件|
|当前 owner 的 tx.confirmed 含该事件|通过原检查即可结案，即便换 Result、重开或新增候选|

工具回执和系统事件对应同一次提醒。工具历史折叠不删除 inbox。未将生成、排队或预检当送达。确认在新模型响应持久化时写入，动作间不会执行该步骤。失败时原预算、取消、容量和异常路径仍可停止。没有额外三态表、免费重试或新增确认工具。

## 4. 真实交互和恢复

`test_ledger_w2.py::test_independent_discovery_and_result[None]` 使用模拟 CLI、实际 SDK MockTransport、Host 和 SQLite。B、D 各读一次，HVA 正式报告前保存被 RCA_INDEPENDENT_HVA_REPORT_REQUIRED 拒绝，合法报告后获得 R1，之后仍可委托 Q3。GDA 提交 `finish_diagnosis({"results":["R1"]})`、WAIT、同参数 FINISH，回执依次为 COVERAGE_REVIEW、已接受等待动作、REVIEW_PENDING。未进终态。下一请求中序号 161 的系统事件含以下指导及待查行，当前 diagnostic_ledger 同时可见。

> Not finished. Review the open items at the first finish attempt. Continue investigation if relevant or call finish_diagnosis again. Saved results remain unchanged.

|设备|功能|首次申请及正常终态状态|
|---|---|---|
|B|null|PENDING|
|B|NAT|PENDING|
|B|PBR|INVESTIGATING|
|B|Routing|PENDING|
|B|Security Policy|PENDING|
|C|null|PENDING|
|D|null|PENDING|

再次选择 R1 后 COMPLETED。只读快照与完整 SQLite 行逐项相等，包括 PBR 原精确 H、C 引用。另一路在提醒后修订 H2 至 @2，旧 REPORT 保存返回 RCA_REPORT_TARGET_MISMATCH，重新选择旧 R1 也被原准入拒绝。依赖 Claim 先失效的分支直接拒绝首次结案。

`test_restart_review` 先用 R999 得 FINISH_PROPOSAL_REQUIRED，再选择 R1。同批先触发、再把唯一待查 NAT 更新到 INVESTIGATED、再次 FINISH、WAIT。三次独立实验分别在动作提交前、提交后下一动作前、确认后执行新回复前注入中断。重开前 pending/confirmed 提醒计数分别为 0/0、1/0、0/1，均无终态快照。重开复用提交前缀，后续真实请求收到首次 NAT PENDING。重开 NAT、补记 VPN UNRESOLVED、保存并选择 R2，最终 ABSTAINED。每例 8 次 SDK 角色输入、8 个 invoked、预算实际扣 8 次、一次 confirmed 提醒、一次 finished。再次 recover_terminal 快照不变。

## 5. 终态读取

授权离线分析者可用以下入口。未发现 finished 或 stopped 返回 None。正常结果由原终态动作摘要验证。执行终止后 dispatch 不再接受动作，恢复只清理运行状态，因此读取最后提交的任务行即可。该保证依赖原生产写入路径，不防人工修改数据库。

```python
from anthill.infrastructure.diagnosis_trace import terminal_ledger
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
    snapshot = terminal_ledger(tx, case_id)
```

预算限制为五次角色调用的测试，在提醒入队后停止。实际审计值如下。

```json
{"case_id":"case:independent","status":"STOPPED","reason":"BUDGET_EXHAUSTED","results":[],"tasks":{"T0":[{"device":"B","feature":null,"status":"PENDING","refs":[],"note":""}]}}
```

取消和 HTTP 500 分别为 CANCELLED、PROVIDER_ERROR，同样保留 B，未确认提醒。results 只列正式选中 ID，未选择的保存候选仍归原日志。未建任务为 {}，空移交为 {"T0":[]}，两者均不证明覆盖完整。未改 present_case、CTBench 输出或用户结论。

## 6. 容量与成本

60 个待查功能，父设备 INVESTIGATED。捕获 MockTransport 实际请求体，另以临时测量脚本核对按 SDK 内层 JSON 和外层紧凑 JSON 重编码与原字节完全一致，再仅移除系统事件测差。差值不含工具历史、原有账本或多一轮调用的其他开销，也不代表实际 Token。

|上限 B|提醒请求 B|其中系统事件 B|实际结果|
|---:|---:|---:|---|
|100000|60954|4944|全部 60 项|
|58000|57439|4944|W3 仅设备概要，提醒仍列全 60 项|
|53000|52789|294|保留指导、omitted_open_items=60、设备下 PENDING 计数 60|
|52500|未发送|无|前一请求 52186 B，CONTEXT_BLOCKED，待交付 1、确认 0|

完整 RCA 分支提醒轮 70889 B，系统事件占 754 B。计量脚本初次按紧凑内层 JSON 比对失败，按实际 _render 的空格序列化修正后四组共 38 项通过。每个容量用例均断言实际最大请求未超上限。紧容量下仅证明收到摘要，不声称读到了省略的功能名。

## 7. 验收矩阵与差异

测试位于 tests/integration。未标文件的函数来自 test_ledger_w4.py，综合场景指 test_ledger_w2.py 的 test_independent_discovery_and_result。以下所列用例均通过。

|W4|用例及断言|
|---|---|
|T01 / L13 / W-T13|综合场景保存 R1 后仍能更新、委托，无提前提醒|
|T02|test_restart_review 的 R999 先报原错，综合场景 claim 分支失效不触发|
|T03 / L14|综合场景实际回执与下一请求列出设备、功能，R1 可复用|
|T04|test_review_capacity[58000] 父已查，设备摘要不列功能，提醒仍有全部 60 行|
|T05 / L17|test_only_root_open_items_trigger 和 test_empty_task 首次直接结案|
|T06 / L15|综合场景双 FINISH，test_restart_review 中间更新清零仍拒绝|
|T07 / W-T14|综合场景 WAIT 后仍有下一轮，test_restart_review 尾随 WAIT 不挂起|
|T08|test_undelivered_terminal 三分支及 test_review_capacity[52500] 均无确认|
|T09 / L16|综合场景再次确认后原始 PENDING、INVESTIGATING 保留|
|T10|test_restart_review 重开、增补、换 R2 不再签发|
|T11|综合场景 hypothesis 分支重验失效|
|T12|test_only_root_open_items_trigger 中 T1 同名 NAT 待查，非 owner 被拒，T0 无提醒|
|T13 / W-T18|test_restart_review 三处中断，核对预算、确认次数与终态|
|T14|综合场景对比全量行含 refs，test_restart_review 核对 note、null 和 R2|
|T15 / L17|test_undelivered_terminal、test_review_capacity 核对各真实停止原因和行|
|T16|test_before_handoff、test_empty_task 及 test_diagnostic_ledger.py 的 test_transaction_fault_and_committed_prefix 核验回滚后只余已提交行|
|T17|test_review_capacity 四档 wire 与省略数见 §6|
|T18|W1–W3 原 24 项，包括 test_wire_authority_and_knowledge、test_general_has_no_claim_tool_even_with_delivered_evidence、test_indirect_claim_index_then_inspect_and_supplement。驻留另见 test_batch_selection_keeps_prior_windows|
|T19|test_restart_review 只出现一次 finished，重放前后审计相等。test_q1_interaction_contract.py 的 test_q1_handoff_select_by_command_and_diagnose 保留原 R1 和读取次数。未改渲染接口，历史 HTML 断言仍失败|
|T20|test_suspension_is_not_terminal 在真实 SUSPENDED 返回 None，综合场景 HANDOFF、REPORT 均未发提醒|

全仓前后都运行 `.venv/bin/python -m pytest -q -rsf`。基线 **1447 通过、19 失败、31 跳过**，最终 **1461 通过、19 失败、31 跳过**。W4 单文件 14 通过，四份账本文件共 38 通过。以下关联组 458 通过、2 个历史失败，无跳过。各组重叠，不相加。

```zsh
.venv/bin/python -m pytest -q -rsf tests/integration/test_{diagnostic_ledger,ledger_w2,ledger_w3,ledger_w4,context_*,q1_context_retention,evidence_*,communication_v2,communication_runtime,task_graph_runtime,agent_instances,hva_runtime,agent_tool_interface_consolidation,tool_corrections,actionable_feedback,diagnosis_closure,runtime_evaluation,p30_nested_resource_budget,p27_d_nested_archive,report_admission_replay,c3_report_authority,provider_capacity,interaction_correction,result_feedback,q1_interaction_contract}.py tests/unit/test_{independent_evaluation,sqlite_domain_store}.py
```

先加综合场景断言，未实现时 None、hypothesis 两支失败。初轮全仓另发现三个旧脚本只容许首次就结束，已在 test_diagnosis_closure.py 的 test_device_progress_and_open_request_do_not_gate_completion 两个参数中验证提醒后 Q1 仍开放、最终照旧取消，在 Q1 交互脚本增加一轮确认，28 次变 29 次，保留 30 次预算、读取次数和原结果断言。没有跳过或删减历史断言。

逐行比较两次 FAILED、SKIPPED 输出完全相同。所有 pytest 的 E 行仅规范化内存地址后也完全相同。19 项如下。

- test_agent_roles 5 项、test_saved_faults_on_wire_and_at_exit[multi]、test_exact_scope_prompt_and_independent_action_order、test_topology_advice_on_actual_sdk_once_per_new_batch 各 1 项，共 8 项历史角色提示词预期。
- test_q1_frozen_dispatch 的 77、79、80 三组，False 分支使用 SQLite 25，True 分支旧 span 来源不符现行 SaveDiagnosis，共 6 项。
- test_trace_replay 的 test_current_complete、test_current_stopped_with_saved_candidate、test_sdk_request_and_provider_usage_match_original_records 共 3 项旧 SQLite 25。
- test_ctbench_production_runtime_exports_sqlite_events 的 HTML SVG 断言 1 项。test_sdk_body_limit_folds_only_before_transport 的 60000 B 历史窗口断言 1 项，预期 7800，实际 3900。关联组两个失败即此窗口和上述 multi。

31 个跳过中，ANTHILL_TRACE_ROOT 未配置 17 项，Q1_RESULT、Q37_ANCHOR、Q37_CACHE 指定归档未配置各 1 项，Q1 归档不可用 6 项，Q37 私有 SDK 与补充材料各 1 项，Playwright 缺失 3 项。未改实验资料。

对原提交归档中的 9 个相应文件及最终 10 文件执行 Ruff check、Pyright、Ruff format --check。按文件、规则和消息比较，Ruff 21 → 21，Pyright 55 → 55，无新增。格式检查前后均为同 6 个既有文件需格式化，新文件通过。git diff --check 通过。未批量格式化无关代码。

## 8. 停止范围

确认后仍可带着未调查对象结束。审计读取反映最后提交的认识，不据此评分或推断调查完整性。仅验证离线协议与持久化行为，未使用付费模型或真实设备，未实施 W5、P4 或实际多根因质量实验。等待审查。
