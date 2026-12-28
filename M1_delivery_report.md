# M1 诊断成果交付审计与验收

审计基线为 `338acd39`。改动范围限于本次授权的诊断保存反馈、结案、终止恢复、输出、提示词及针对性测试。未改 .env、超时计时、停滞阈值、角色、调度算法、上下文算法、图结构或评分标准。

## 一、修改前的源码审计

### 保存

调用链为 `SaveDiagnosis → SaveDiagnosisTool.execute → DiagnosisCapability.save → submit_result → propose_result → _result_binder → DomainTransaction.save_result → result_feedback → diagnosis_context`。

| 问题 | 原有行为 |
|---|---|
| 1. 保存数据 | SQLite 的 result_proposed 事件包含 actor、task_id、R 编号、proposal、fingerprint、冻结的 RCAResult 和来源绑定。包括机制版本、位置、输出选择、REPORT、证据和依赖。 |
| 2. 保存粒度 | 一次一个判断。一个 CONCLUDE 可以含多个位置和输出行。没有多个独立 RCA 的批量入参。 |
| 3–4. 多次调用 | 同 Case、任务、作者下相同指纹复用编号，新指纹追加。R2 不覆盖 R1。 |
| 5–8. 全局限制 | 需 RUNNING、当前 owner 和合法工具权限。其他开放假设、在途 HVA、无关 REQUEST、未完成账本均不阻止保存。 |
| 9–10. 持久化与恢复 | 写入工具动作事务，SQLite 提交后才有后续回执。保存失败回滚本次操作。可从库中读取已提交事件，原 STOPPED 仅在调查快照显示 verified_unselected_results。 |
| 11. 去重 | 同一版本相同内容幂等。改写摘要等可形成新 R。同一根因在正式选择时只能取一份，每份允许多个位置和三元组。 |
| 12. 修订与反证 | 原事件保留。原快照复核检查冻结字段、证据身份、指纹、拓扑版本、撤销关系、有效反证和 REFUTED。对当前假设版本及已采用支持报告的当前适用性检查不足。 |
| 13. 后续可见性 | submitted_results 列出已保存项，current_result_ref 指向最近保存或复用的一项。in_current_result 只关联该项。 |
| 14. 保存和交付校验 | 保存执行当前版本、可见性、证据、归属、完整独立支持、反证及输出约束。交付按冻结快照复核，旧无快照记录走重绑定与指纹比较。两者原先存在第 12 项差异。 |

### 结案

调用链为 `Finish → dispatch → _finish → admit_finish → select_results → _revalidate → readiness → complete → drain_cleanup`。

| 问题 | 原有行为 |
|---|---|
| 1–3. 状态和含义 | 只收非空 results。纯 CONCLUDE 为 complete，包含已保存 PARTIAL 为 partial，单独 ABSTAIN 为 abstain。前两种持久化为 COMPLETED，弃权为 ABSTAINED。PARTIAL 判断描述有据发现及缺口。 |
| 4–5. 正式根因 | PARTIAL 可与 CONCLUDE 同选，未清空事件。只选 PARTIAL 时不会带出其他已存根因。 |
| 6–7. 全局准入与输出 | 所有选择均走 readiness。部分结案会关闭三元组格式化，CLI 还会从文字抽取候选，批量 CSV 只收 complete。 |
| 8–10. 协作和假设 | 不要求所有 HVA 均成功 REPORT，也不枚举所有假设要求终判。要求关联根任务的请求全部关闭，待处理消息、发现及有关在途工作均复核。每个 CONCLUDE 须有自己的 HVA 完整支持。 |
| 11. 账本 | 检查任务范围、待审配置、设备及 Feature 同步、孤立或缺失项、引用合法性和 PENDING / INVESTIGATING。UNRESOLVED 属于已经处理但保留不确定性的责任。 |
| 12–14. 失败、清理、来源 | 拒绝不会删已保存事件。成功时原生调用与选定 ID、冻结结果通过摘要关联，owner 转 DONE。调度器回收在途调用，drain_cleanup 结束其余实例并取消未结请求。只需提交 R 编号。 |

### Case 终止边界

- `host/loop.py` 的模型提交、动作提交、协议保护、预算、时限、静止恢复、取消和中断恢复最终调用 `host/dispatch.py::terminate`。原 owner 分支只写 STOPPED 和 stopped，所有经此分支的已保存根因均未进入正式交付。
- 只有当前 owner 终止才是 Case 停止。交接前 Scoping 可能是 owner。非 owner 失败沿用请求失败、取消或验证者替换。可重试 Provider、暂停、单个 HVA 验证失败和首次静止恢复不触发交付。意外退出留下可恢复前缀时不会在 finally 强制结案。
- `CTBENCH_CASE_TIMEOUT_SECONDS` 由 run_ctbench 读取，application.start 在连接和任务解释之前用 execution_limits 生成绝对 deadline，Host 调度、模型和工具执行消耗该期限。初始化之前不能有已保存结果。独立的批处理 QUESTION_TIMEOUT 由 shell 的 timeout 包裹子进程，存活的父脚本负责从库恢复。两个计时点和数值均未改。

## 二、文件与改动

下表中 Python 包路径相对 src/anthill。

| 文件 | 关键入口 | 修改及原因 |
|---|---|---|
| case/tools.py | DiagnosisCapability.save、SaveDiagnosisTool | 成功显示累计保存数和继续调查提示，重复显示已保存。复用原 SQLite 追加、指纹及事务。 |
| reasoning/result_proposals.py、host/finish.py | Finish、FinishDiagnosisTool | 增加部分结案理由和缺口，允许有依据的空选择。 |
| agents/definitions/diagnosis.md | 3.6 | 要求及时保存、继续查证、合理等待及明确停止依据。 |
| case/records.py、case/result.py | CaseStatus、DiagnosisResult | 明确 STOPPED 可有部分成果，允许用 partial_reason 独立表达完成度，保留 unresolved。 |
| case/finish.py、case/results.py | select_results、_snapshot_check、admit_finish、recover_saved_results | 统一逐项复核和冻结来源合并。主动结案拒绝漏选，Host 隔离失效项并记原因。 |
| host/dispatch.py、host/runtime.py | _finish、terminate、run_diagnosis | 仅部分结案跳过全局 readiness。owner 停止时按既有可见性复核，记录在途请求和未解决账本。 |
| host/loop.py | recover_terminal | 已确认外部终止时，在执行锁内走原终止和清理路径。 |
| infrastructure/storage/sqlite_store.py、infrastructure/diagnosis_trace.py | stop、complete、finish_digest、terminal_sequence | 原子提交停止状态、结果及独立审计摘要，兼容旧主动结案摘要，避免伪造 finished。 |
| entrypoints/presentation.py | render_diagnosis_result、present_case | CTBench 只渲染正式 CONCLUDE 的原有 scoring_line，按整行稳定去重。 |
| scripts/run_ctbench.py、scripts/run_public_revision.sh | run、recover_interrupted_run、record_result | 统一写 JSON 和控制台答案，移除正文猜测。父脚本在超时或信号退出后恢复并允许 partial 写 CSV。 |
| tests/integration/test_incremental_delivery.py、test_ctbench_runner.py | test_delivery、test_empty_delivery、控制台测试 | 使用真实 SDK 传输接口和受控回复，覆盖生产链路。替换旧的正文候选提取预期。 |

## 三、最终工具契约

- `save_diagnosis` 输入不变。CONCLUDE 传 hypothesis、summary、locations，每个位置有 device、object、fault_kind、sources，按任务传 outputs。唯一合法支持可省略 reports。PARTIAL 传 summary、unresolved 及 sources 或 reports。ABSTAIN 传 reason。返回 SAVED 或 UNCHANGED、result_ref、message。FAILED 提供字段错误，历史提交保留。累计数包含所有已保存判断，当前有效性在交付时重检。
- `finish_diagnosis` 完整结案示例为 `{"results":["R1","R2"]}`。部分结案示例为 `{"results":["R1","R2"],"reason":"缺少必要采集且无替代来源","unresolved":["Gi3 工作状态未知"]}`。选择已列出缺口的 PARTIAL 可省略 unresolved，仍须 reason。零成果可传空 results 和两项说明。只有 ABSTAIN 可单独弃权。成功回执 ACCEPTED，失败返回 FAILED 及纠正建议，允许修正后重试。
- 传入 reason 表示主动部分结案。沿用原先的结果选择协议，不新增 completion 参数。主动结案遗漏有效根因会收到缺少的 R 编号。选择过期项需移除或重新验证，不能靠换成部分结案绕过校验。

| 准入 | COMPLETE | 主动 PARTIAL | Host 恢复 |
|---|---|---|---|
| 权限及一致性 | owner、根任务、运行态、单独一轮、有效引用、期限及原生调用审计 | 同左 | 真正停止的 owner，SQLite 事务、修订号、独立 stopped 审计。外层恢复另取执行锁。 |
| 根因资格 | 当前版本、适用且已交付的 FULL_MECHANISM + SUPPORTED、合法来源、无有效反证、冻结输出 | 同左 | 同左，仅已保存 CONCLUDE |
| 全局完整性 | 保留全部原检查 | 可有未完成账本、假设、请求或在途任务。需理由和缺口。 | 不强求完整。保留终止码、请求和账本引用。 |
| 同一 RCA 多份结果 | 显式选一份 | 显式选一份 | 取最近仍有效的一份，保留它的所有输出行。不同根因可在同一设备。 |
| 零成果 | 不可空选 | 可明确部分结案 | STOPPED，diagnosis_result 为空，CTBench 答案为空。 |

## 四、验证结果

以下为受控生产 Runtime 集成验证。H1、H2 分别对应同一设备的 Gi1、Gi2。仅控制模型回复、样例观测和指定终止信号，实际执行工具、请求、验证、数据库事务、复核和渲染。

| 场景 | 实际状态 | 已保存根因 | 正式交付 | 验收 |
|---|---|---|---|---|
| 1 增量、重复、失败隔离 | RUNNING 后 COMPLETED | H1 后增加 H2 | H1、H2 | 通过 |
| 2 H2 在途时保存 | RUNNING | H1 | 当时未结案 | 通过 |
| 3 主动部分，有开放请求 | COMPLETED / partial | H1、H2 | H1、H2 | 通过，完整结案及漏选先被拒绝 |
| 4 完整结案 | COMPLETED / complete | H1、H2 | H1、H2 | 通过 |
| 5 重复保存停滞 | STOPPED / EXECUTION_LOOP_STALLED | H1 | H1 | 通过 |
| 6 单 HVA 失败 | GDA 继续后主动 partial | H1 | H1 | 通过 |
| 7 Provider 重试耗尽 | STOPPED / PROVIDER_ERROR | H1、H2 | H1、H2 | 通过 |
| 8 现有截止时间 | STOPPED / CASE_DEADLINE_REACHED | H1 | H1 | 通过，控制 Host 时钟至截止 |
| 9 H2 修订 | STOPPED / GLOBAL_QUIESCENCE | H1、旧 H2 | H1 | 通过，记录版本原因 |
| 10 H2 支持但未保存 | STOPPED / PROVIDER_ERROR | H1 | H1 | 通过 |
| 11 无成果 | STOPPED / GLOBAL_QUIESCENCE 或主动 partial | 无 | 空 | 通过 |
| 12 重复及互斥 | 原终态不变 | 按各分支 | 与首份一致 | 通过，执行中抢锁被拒 |
| 13 重开数据库及外层超时 | STOPPED / QUESTION_TIMEOUT | H1、H2 | H1、H2 | 通过，模拟退出码 124，独立进程运行实际 record_result，核对 JSON 和 CSV |

另测 BUDGET_EXHAUSTED 交付 H1、带已存 PARTIAL 的组合选择、回滚未提交写入、旧终态重复导出及空结果理由校验。当前机器没有 GNU timeout，未实际等待或杀死一小时运行的进程。

### 历史 SQLite 离线回放

只读盘点后复制数据库及原始输出目录，在副本调用 recover_saved_results 和正式渲染。以下为模拟恢复与历史结果对照，未修改原库、原答案或注入标准答案。

| 历史目录 | 历史状态 | 新逻辑离线复核 |
|---|---|---|
| 20261227-215213-Q37 | 停滞，已保存 R1，未结案 | 恢复同一网关的 NAT 外、内接口两条正式三元组 |
| 20261226-183742-Q37 | 完整，R1、R2 | 两条，与原结果一致 |
| 20261226-193853-Q37 | 仅有 PARTIAL 发现 | 零正式根因 |
| host-progress/q73 | 停滞，未保存 | 零正式根因 |
| 20261228-045928-Q98 | 完整，R1、R2 | 三条，与原结果一致 |

### 真实 Agent、回归和边界

使用现有 public_run/q73.json、8031 回放服务和本机配置启动真实 CTBench。Scoping 模型调用三次 NETWORK_ERROR，最终 STOPPED / PROVIDER_ERROR，无已存结果。独立 HTTPS 连接也在 TLS 阶段失败。未实测真实 GDA 的及时保存、持续调查和提前收敛表现。

Host 不判断自然语言理由是否真实充分。提示词约束和必填理由降低提前结束风险，无法消除该风险。复核只使用持久化的合法状态，未记录的外部变化无法识别。运行中可恢复前缀不自动结案。主机、父进程及数据库同时不可用时无法即时交付。需保留数据库及相关归档，原始记录不自动改写。

M2 可直接复用 save_diagnosis、finish_diagnosis、事务内的 terminate、外层 recover_terminal 和 finalize_diagnosis。未新增预算配置、收尾阶段或时间提示。

## 五、回归复现

```bash
.venv/bin/python -m pytest -q tests/integration/test_incremental_delivery.py tests/integration/test_ctbench_case_limits.py tests/integration/test_ctbench_runner.py tests/unit/test_host_progress.py tests/integration/test_provider_recovery.py tests/integration/test_host_concurrent_scheduling.py --tb=short
```

本组 170 项，161 通过、9 失败。25 项 Host 进展单元测试和新增 13 项 Runtime 测试全部通过。其余为 CTBench 时限和输出、Provider 恢复及并发调度集成测试。8 项并发调度失败与提取的基线源码复跑完全一致，涉及 actual_overlap_and_refill、exit_with_live_slots、storage_failure_and_serial_external_read。另 1 项为修改前已存在的 CTBench 回放页面禁止 SVG 断言。保留原断言。

本组不等同于全仓测试。审计时另行运行的基线中，test_diagnosis_closure.py 有 12 项失败，test_hva_runtime.py 有 9 项失败，test_independent_evaluation.py 的版本回归样例因旧 ObservationRecord 字段在 setup 报错。未改动这些历史夹具。Ruff F 检查还发现既有未使用导入 outstanding_work 和 ProposalText，按范围保留。git diff --check 与 bash -n scripts/run_public_revision.sh 通过。
