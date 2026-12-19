# Anthill Host 并发调度 C3 最终离线验收

## 1. 结论与版本

建议在人工验收通过后合并到 `feat/repair`，保持默认 K=1。实测 K=2、4 能达到相应的模型传输峰值，工具动作批峰值始终为 1。使用 CTBench 美元费用保护器时应保持 K=1，限制见第 3 节。本次未合并、推送或调用付费模型。

开发分支为 `codex/host-concurrent-scheduling`。依据最终设计 v1.0、C1 和 C2 验收记录及仓库 AGENTS.md 完成核查。

| 阶段 | 提交 | 内容 |
| --- | --- | --- |
| 集成起点 | `000f248e8f23e383ff1128bd1e3da29c72318149` | 含 W5 和 B0 |
| C1 | `3dd4b9cde5f99fc5ce1cc363ef626a80b5ad2809` | 拆分 Host 串行轮次执行并修复容量重试核账 |
| C2 | `b16414336997c0554290491fa68a1b4b8bc1beb4` | 实现 Host 有界模型并发、串行提交与多轮恢复 |
| C3 | 本文件的新增提交，父提交为上述 C2 | 统一 Host 轮次授权并完成并发调度最终离线验收（C3） |

报告与代码同一提交。以下命令可得到 C3 的完整 SHA、父提交和标题。

```sh
git log -1 --format='%H %P %s' --diff-filter=A -- Anthill_Host_Concurrent_Scheduling_C3_Final_Acceptance.md
```

## 2. 最终执行边界

- 同一 Case 在原文件独占锁内由一个 Host 写入共享状态。新库沿用 C2 的 Schema 35，部分唯一索引限制每个 `(case_id, actor)` 只有一个未结束轮。拒绝旧库，无自动迁移。
- `run_case` 复查 owner、终态和绝对截止时间。优先续跑已保存的动作前缀。K=1 内联执行。K>1 优先提交已完成轮，按原 ready 顺序填槽，只选 RUNNING、无活动轮且不在 inflight 的实例。无可派发工作时等 FIRST_COMPLETED 或截止时间。有在途请求时不判静默。
- `_prepare_turn` 串行构建上下文和菜单、预留并登记。每个任务只执行一次 `_infer`。实际 SDK hook 同步复核 wire、当前授权和预留，审计后放行。任务提前结束也能解除启动等待。授权表示可能已发。已返回未提交的轮仍占槽，容量重试经 `_prepare_retry` 复用槽位。
- Host 通过 `_commit_model` 在同一短事务写已知响应审计和核账，另行确认实际交付、保存回复。`_commit_actions` 按 ordinal 串行执行。外部设备读取位于准备与完成事务之间。终态先固定结果，再回收任务并逐键核账。非终态存储异常保留持久化恢复入口。

## 3. 配置与运行

应用入口使用 `VerificationCaseApplication(..., max_concurrent_model_calls=4)`。同一参数进入 `start` 和 `recover_diagnosis(case_id, execute=True)`，通过 run_diagnosis 传给 run_case。恢复时可以调整 K。默认 1，要求正整数，拒绝布尔值。现有 `anthill diagnose` 用于预览，`anthill resume` 读取或导出记录，这两个命令不启动在线推理。

CTBench 原先没有将参数传给应用。C3 在 `scripts/run_ctbench.py` 的现有配置解析和应用构造处接线，并更新 `.env.example`。在所用的 dotenv 文件中设置下列一行即可，环境变量同名时优先。可将值改为 4。保留原实验命令及其他限制。

```dotenv
ANTHILL_MAX_CONCURRENT_MODEL_CALLS=2
```

缺省、2、4 通过离线应用构造验证，0 和 1.5 在创建运行目录前被拒绝。此参数不进入 Prompt、工具配置、角色或预算。探针模式不启动模型。

**费用限制**　显式配置 `CTBENCH_MAX_MODEL_COST_USD` 或关闭调用次数上限时，脚本启用现有 `guard_case_model_cost`。它只支持一笔 pending，第二笔重叠请求会触发 `CTBENCH_COST_ACCOUNTING_UNAVAILABLE`。该组合应使用 K=1。费用保护器的多笔核算超出本阶段授权范围，保持原拒绝策略，未绕过保护。

## 4. 工具兼容性与授权

在 C2 上通过临时 pytest 配置将应用 K 设为 2，复跑 `test_queued_intents_and_sibling_progress` 的 cancel、cancel_tail，两例均失败。实际菜单在没有 outbound 时不包含 cancel_request。脚本直接构造了同一回复中的 REQUEST 和取消动作。K=1 原本允许取消，K>1 即使前序 REQUEST 成功也拒绝，造成额外委托进入 HVA。

C3 仅在 `host/loop.py` 和 `host/dispatch.py` 调整执行边界。

1. 所有新轮均在 invoked 保存实际菜单。历史无菜单的串行前缀沿用原校验。当前实例状态、dispatch 授权、有效工具集合及业务校验继续生效。
2. 对菜单外取消，仅当同轮已提交前缀中有成功新建且 ID 精确匹配的 REQUEST 时才继续交给原通信逻辑检查。复用的委托、错误 ID、其他实例的状态变化都不能创建该例外。没有向模型添加任何工具。
3. 无可回复委托时，脚本提交的 REPORT 仍返回 REQUEST_CLOSED。无权 FINISH 保持 POLICY_DENIED。HANDOFF 不给旧快照追加 owner 权限。保留原关系、交付及版本判定。
4. 原两例在 K=2 复测通过。仓库新增 K=1、2、4 及 K=4 中断后 K=1 恢复的测试，实际菜单中无取消工具，错误 Q2 被拒，合法 Q1 取消成功，REQUEST 只提交一次。

## 5. 并发与串行对照

使用真实 SQLite、OpenAI SDK、httpx MockTransport 及 asyncio.Event。入口记录活动 actor 集合，退出时移除。另扫描请求至响应或失败的审计区间，并检查工具批开始和结束严格交替。

| K | 传输峰值 | 审计峰值 | 同实例峰值 | 工具批峰值 |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 1 | 1 | 1 |
| 2 | 2 | 2 | 1 | 1 |
| 4 | 4 | 4 | 1 | 1 |

K=2 时 A2 保持在途，A3、A4、A5、A3 先后使用另一槽，A3 第二批动作提交后才释放 A2。K=4 时 A2 至 A5 同时在途，A5、A3、A4 依次返回，A1 和 A3 在 A2 返回前再次获得槽位。四份报告分别对应 Q1 至 Q4。

K=1 以 C1 相同的临时采集方式复跑 test_runtime_evaluation、test_provider_capacity、test_ledger_w4。44 个场景通过，266 次 SDK 请求归一化后与 C1 一致。逐次比对 262 个 invoked 的菜单与 266 次实际发送的工具名称及顺序，含重试，全部一致。剔除这个新增审计字段后，SQLite 对照差异限于时间、运行版本、随机消息 ID、文件戳与派生摘要。原请求内容和工具定义也独立比较。采集探针不入库。

## 6. 故障注入与恢复

容量竞争使用 K=2。owner 第三次调用遇到 Provider 输入容量拒绝，另一实例已占用预算。下表分别控制谁先返回。每例只读一次模拟设备，最终剩余调用额度为 0。

| 调用上限 | 先返回 | 已结算 | 未知预留 | 容量重试 |
| ---: | --- | ---: | ---: | --- |
| 4 | owner | 2 | 2 | 无，另一个已授权请求被取消 |
| 4 | 另一实例 | 3 | 1 | 无 |
| 5 | owner | 4 | 1 | 一次，已结算 |
| 5 | 另一实例 | 4 | 1 | 一次，已结算 |

- Provider 拒绝的原键保留不确定费用。额度不足时按原政策 BUDGET_EXHAUSTED，无多发。额度足够时只新增一次 `turn:capacity`，旧键不释放。另测额外填槽竞争最后名额，试探回滚，owner 的合法 FINISH 完成，候选零出站。
- 登记后在 wire 前取消，即使传输尝试继续也未放行。发送校验拒绝零出站。重复触发已授权 hook 收到 DUPLICATE_MODEL_DISPATCH，请求、响应和核账均只有一份。非 owner 的 503 在 owner 仍推理时提交，失败通知可达，其他实例继续。
- 旧轮不会确认推理中到达的 REPORT，下一轮只确认一次。补充临时脚本以 INFORM 复测同一交错，通过。WAIT 读取最新 pending。修订后的旧报告保持 @1，取消后迟到报告被拒。
- FINISH 与已返回结果重叠时，按已知用量结算，迟到结果没有交付、回复或工具动作。超时、外部取消、正常终态均检查唯一终态、无活动模型任务、无未结束轮和开放委托，未知费用逐键对应 usage_uncertain。重复恢复不改变账本及事件。
- K=1、4 在模拟设备和模型调用处断言事务深度为零。工具读取期间另一个模型可返回，Host 等该工具完成再提交其他动作。读后注入 SQLite 故障，K=4 重开为 K=1，模型不重发、设备只读一次，已提交前缀保留。
- 三个活动轮混合已结算 owner、已释放的未发送轮、原键已标不确定且重试键待核的 worker。恢复只补缺失核账，owner 续跑未提交 ordinal。owner 无回复或外部工具已启动未提交时分别按 PROVIDER_INTERRUPTED 或 TOOL_INTERRUPTED 收尾，其他轮只清理。未做操作系统强杀、长期压力或真实模型性能实验。

补充离线探针还将每个推理任务的 completed 回调注册两次。每轮仍只有一笔请求、响应、动作及结算。此探针与 INFORM 探针未入库。重复授权、REPORT、恢复、预算及峰值验证均保留为仓库测试。

## 7. 回归结果与历史问题

```sh
.venv/bin/python -m pytest -q tests/integration/test_host_concurrent_scheduling.py tests/integration/test_host_serial_turn.py tests/integration/test_ctbench_case_limits.py
.venv/bin/python -m pytest -q -rsf
```

专项 84 项全部通过。C3 新增 20 项参数化用例，其中并发调度与恢复 12 项、事务与重试 3 项、CTBench 配置 5 项。

| 阶段 | 通过 | 失败 | 跳过 |
| --- | ---: | ---: | ---: |
| C0 | 1471 | 11 | 31 |
| C1 | 1487 | 11 | 31 |
| C2 | 1515 | 11 | 31 |
| C3 | 1535 | 11 | 31 |

逐行比较 C2 与最终离线运行的 FAILED、SKIPPED 排序清单和错误正文，均无差异。全仓用时 167.69 秒，退出码为 1。没有删除测试、放宽关键断言或新增跳过条件。

- Schema 25 历史数据库被严格版本检查拒绝，涉及 test_q1_frozen_dispatch 的 False 三例及 test_trace_replay 三例。C2 已要求版本 35，C3 沿用。
- test_q1_frozen_dispatch 的 True 三例使用旧 span 引用，与 SaveDiagnosis 契约不符。
- test_ctbench_production_runtime_exports_sqlite_events 的导出页面包含内联 SVG。test_sdk_body_limit_folds_only_before_transport 的窗口仍为 3900 与 7800 字节差异。
- 31 个既有跳过包括私有归档、补充材料或 Playwright 不可用。上述独立问题本阶段均未改动。

## 8. C1–C3 范围复核

以集成起点为基准检查累计 diff 和空白错误。累计 19 个文件，含三份验收报告、四个测试文件和以下十二个执行及配置文件。

| 文件 | 变更边界 |
| --- | --- |
| host/loop.py、host/dispatch.py | 拆分执行、调度、终态与恢复、轮次菜单和当前授权 |
| host/inference.py、host/executor.py | 请求私有 Attempt 和实际轮次、预留复核 |
| infrastructure/agent_backends/structured_openai.py、infrastructure/diagnosis_trace.py | 受控发送通知与返回审计交还 Host，保留任务解释路径 |
| context/projection.py | 只调整可用预算加回的活动预留键，折叠算法不变 |
| infrastructure/storage/sqlite_schema.py | Schema 35 和跨实例活动轮索引 |
| entrypoints/application.py、host/runtime.py | 新建与恢复共用 Host 参数 |
| scripts/run_ctbench.py、.env.example | 接入现有实验配置 |

C3 的生产变更仅涉及首行的两个 Host 文件和末行的配置接线。六份角色及 Prompt 文件、工具 Schema、通信协议、Evidence 生命周期、Topology Pool、E–C–H Graph、Diagnostic Ledger、预算政策和设备查询策略均无变更。未引入设备并发、全局锁或任务表。用户原有 AGENTS.md、C0 材料与最终设计文档保持原状，未纳入阶段提交。

默认 K=1 可保留串行工作流。合并后如需验证真实耗时、费用和诊断质量，应在另行授权并确认费用保护能力后开展。离线峰值不能推算真实加速比。
