# Anthill Host C2 并发调度验收

## 1. 范围与 Git

在同一 Case 上启用不同实例的模型请求并发，Host 串行授权、执行工具和写共享状态。实测离线传输层峰值为 1、2、4，分别达到配置上限。同一实例峰值为 1。未执行付费请求、设备并发或真实模型性能实验。

- 开发分支 `codex/host-concurrent-scheduling`，C1 父提交 `3dd4b9cde5f99fc5ce1cc363ef626a80b5ad2809`。起步时核对六个角色文件的 Git blob，均与 C1 一致。最终设计、C1 报告及 AGENTS.md 可读。
- C2 代码、测试与本报告同一提交，题名为 `实现 Host 有界模型并发、串行提交与多轮恢复（C2）`。用下列命令可定位完整 SHA，后续 C3 提交不会改变查询结果。
- 未切换分支、合并或推送。原工作树的 AGENTS.md、两份 C0 材料和被忽略的设计文档均未纳入提交。

```sh
git log -1 --format='%H %P %s' --diff-filter=A -- Anthill_Host_Concurrent_Scheduling_C2_Acceptance.md
```

## 2. 配置和 SQLite

`VerificationCaseApplication(..., max_concurrent_model_calls=2)` 同时控制 start 和 recover_diagnosis。默认 1，拒绝 0、负数、bool、浮点和字符串。配置经 run_diagnosis 传到 run_case，后者也检查直接调用的值。与现有 inbox_capacity 一样从应用入口传入。并发度只在当前执行期间生效，恢复可选新的上限，不进入 Agent 输入、持久角色或预算。

新库版本 35 只改变一个部分唯一索引。

```sql
CREATE UNIQUE INDEX one_live_turn ON model_turns(case_id, actor) WHERE finished = 0;
```

实例列表原已按 case_id 和 actor 连接活动轮，使用 ready FIFO；回复、结束和具体轮查询按 case_id 和 turn 定位，历史按 actor 读取已结束轮。无需修改 Store 查询。保留原表、外键、verifier_binding、文件独占锁和严格版本检查。测试通过两个不同实例同时登记，并验证同实例重复登记由 SQLite 拒绝。Schema 34 加入 DELETE 与 WAL 模式旧库测试，读写和只读打开都应拒绝，保留文件内容。未实施迁移。

## 3. 调度和 C1 复用

1. `host/loop.py::run_case` 在原独占锁内维护局部字典。键是 actor，值 `InflightTurn` 直接持有 PreparedTurn、该轮工具绑定、Attempt 和 task。轮号、预留键及启动通知来自这两个已有对象。没有第二份上下文、任务表或新 Agent 状态。
2. 每轮重读最新 owner、状态及绝对截止时间。先恢复带合法回复的动作前缀，再按字典插入顺序处理已完成请求。无已完成结果才从 RUNNING、无活动轮、未占槽的实例中按 FIFO 填槽。没有可做的工作时通过 `asyncio.wait(..., FIRST_COMPLETED)` 等待模型或截止时间。只有在途字典为空且没有可运行实例时检查静默。
3. K=1 保留 C1 内联路径和已有中断入口。K>1 由 Host 调用 `_available_tools` 与 `_prepare_turn`，提交登记事务后 `_launch` 只为单次 `_infer` 创建任务。请求返回后仍占槽，直到 `_handle_outcome` 和必要的 `_commit_actions` 完成。容量重试通过 `_prepare_retry` 替换该槽的尝试，保留原轮和顺序。
4. `Attempt.launched` 是一次性 Future。实际 SDK request hook 完成 wire 校验、权限复核和请求审计后设置 authorized 并通知。回调体无 await，调度器只能在回调交回控制权后继续。发前失败或任务提前结束由完成回调解除等待。Host 直接等待 Future，取消时撤销未开放关口。重复 hook 继续拒绝。授权后按可能已发处理。无 hook 的自定义后端若未提供等价启动通知，将安全地等到该调用结束再填槽。
5. Host 复用 `_commit_model` 的审计和结算短事务，沿用独立交付及回复事务，再逐 ordinal 执行动作。外部工具挂起时其他模型可以返回，但 Scheduler 不提交下一批动作。没有 SQLite 事务跨模型或设备等待。

## 4. 边界适配及理由

| 变更路径（相对 src/anthill） | 必要性 |
| --- | --- |
| entrypoints/application.py、host/runtime.py | 将同一 Host 参数送入新建与恢复路径，避免改动角色和预算。 |
| infrastructure/storage/sqlite_schema.py | 原索引在第二个实例登记时即冲突。新版本阻止旧库静默沿用旧约束。 |
| host/inference.py、infrastructure/agent_backends/structured_openai.py | C1 仅有布尔授权事实，无法通知调度器何时能推进下一个启动窗口。增加一次通知及取消检查，沿用 ContextVar、实际 SDK 和非调度调用。 |
| host/loop.py | 共享原工具选择及容量拒绝处理，接入在途调度、额外填槽的事务回滚、终态回收和多轮恢复。 |
| host/dispatch.py | 并发请求可能跨越权限变化或重启。在并发轮 invoked 事件中保存工具名称，与当前工具集合取交集，并继续检查 dispatch 权限、关系和版本。 |

兼容性取舍：既有 K=1 测试允许同一回复先 REQUEST 再取消刚建立的委托，发送时菜单尚无 cancel_request。统一在所有串行轮追加菜单限制会改变这一结果及既有纠错反馈。按 K=1 等价要求，串行轮继续原检查；并发轮严格限定发出时的菜单，重启后即使切回 K=1 也使用该轮已存菜单。HANDOFF 测试验证旧回复不能获得新 owner 权限。未变更消息协议、角色、工具 Schema、Evidence、上下文算法、Topology、认知图或 Diagnostic Ledger。

## 5. 并发实测

`tests/integration/test_host_concurrent_scheduling.py` 使用实际 SQLite、OpenAI SDK、本地 MockTransport、脚本回复及 asyncio.Event。传输入口按 actor 加入活动集合，在 finally 移除，重复进入同一 actor 会失败。独立扫描 provider_request 至 provider_response 或 provider_failure 的区间。屏障控制先后关系，测试超时仅用于发现卡死。

| K | 传输活动峰值 | 审计区间峰值 | 同一 actor 峰值 | 动作批峰值 |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 1 | 1 |
| 2 | 2 | 2 | 1 | 1 |
| 4 | 4 | 4 | 1 | 1 |

四个不同 Hypothesis 由 A2 至 A5 独立验证，A1 为 owner。以下摘录同一脚本实测的传输顺序，括号内是事件发生后的活动数。

- K=1 依次为 A2 进入(1)、退出(0)、A3 进入(1)、退出(0)。
- K=2 依次为 A2 进入(1)、A3 进入(2)、退出(1)、A4 进入(2)、退出(1)、A5 进入(2)、退出(1)、A3 再进入(2)、退出(1)、A2 退出(0)。A2 的屏障仅在 A3 已提交第二个动作批后解除。
- K=4 依次为 A2 进入(1)、A3 进入(2)、A4 进入(3)、A5 进入(4)、A5 退出(3)、A3 退出(2)、A4 退出(1)。后续 A1、A3 均在 A2 仍未返回时获得槽位。四个 REPORT 均与原 REQUEST 对应。

K=1 另以 C1 相同的临时探针对照 test_runtime_evaluation、test_provider_capacity、test_ledger_w4。44 个场景全部通过，266 个实际 SDK 请求的内容和工具定义归一化后一致。SQLite 各表的差异限于运行版本、时间、随机消息标识、文件戳和派生摘要。另用临时 pytest 配置将应用入口设为 K=2，复跑 test_provider_capacity、test_host_serial_turn、test_context_second_pass，41 例通过。未改这些原用例。

## 6. 预算、交付及退出验证

- 最后一个名额由 owner 预留，额外候选预算不足时让准备事务回滚并等待，不留下 invoked、预算阻断或活动轮。实测两次调用完成保存和合法 FINISH，候选零出站。没有在途轮时仍沿用原预算失败分支。已派发轮的容量重试不享受额外额度。
- 推理期间收到 REPORT 的旧轮未确认它，下一轮确认且仅一次。修订到 @2 后返回的旧报告仍绑定 @1，取消后的报告按 REQUEST_CLOSED 拒绝。发前授权失败零出站且释放预留，非 owner 503 只引发该实例失败和原关系通知。
- FINISH、deadline 和外部取消均先固定唯一终态。回收任务时撤销未授权通知，等待任务退出，再由 Host 核账并关闭残轮及关系。双结果已知时三笔调用全部结算；有一笔已授权且未知时结算两笔、保留一笔。无迟到工具或交付。发前取消测试使传输主动尝试继续，实际仍零出站。
- 模拟设备读期间另一个模型已完成，检查数据库仍无该轮回复。设备调用与 external_started、action 各一次。注入读后存储故障，已提交前缀及另一无回复轮保留，重开后未重发请求或重读设备。
- `_recover` 先识别活动轮，优先核对 owner，此后按最新状态逐轮处理。owner 无回复或外部操作中断均阻止其他前缀复活。只有 worker 中断时，owner 已提交 ordinal 0 保持，继续 ordinal 1。重复终态恢复不改变事件与账本。finally 只回收内存任务，不无条件关闭持久化轮。

## 7. 全仓离线回归

```sh
.venv/bin/python -m pytest -q tests/integration/test_host_concurrent_scheduling.py
.venv/bin/python -m pytest -q -rsf
```

| 版本 | passed | failed | skipped |
| --- | ---: | ---: | ---: |
| C1 | 1487 | 11 | 31 |
| C2 | 1515 | 11 | 31 |

新增 26 项调度及恢复测试、2 项 Schema 34 旧库测试均通过。全仓用时 151.73 秒，因历史失败退出码为 1。对 C1 和 C2 的 FAILED、SKIPPED 清单排序并逐行比较，差异为空。对错误正文逐行比较，仅 6 项旧库错误中的预期版本从 34 变为 35。未增加跳过条件，未放宽既有断言。

- 历史 Schema 25 读取被拒绝，涉及 test_q1_frozen_dispatch 的 False 三例和 test_trace_replay 的三例。没有新增因 Schema 34 被拒绝而失败的用例。
- test_q1_frozen_dispatch 的 True 三例仍使用不符合当前 SaveDiagnosis 契约的旧 span 引用。
- test_ctbench_production_runtime_exports_sqlite_events 仍遇到导出页面内联 SVG，test_sdk_body_limit_folds_only_before_transport 仍为 3900 与 7800 字节的窗口差异。这些独立问题未在 C2 修改。

## 8. C3 待验收

后续可扩大多实例容量重试竞争的返回次序组合，覆盖授权与终态的更多取消切点、重复通知、多轮同时存储中断及不同 K 之间的恢复。C2 使用事件屏障、已提交数据库状态和异常注入，未进行操作系统强杀、长期压力或真实网络性能实验。临时对照探针未入库。C3 仍需完成独立故障注入与最终验收。
