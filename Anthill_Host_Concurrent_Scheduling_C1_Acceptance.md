# Anthill Host C1 串行执行拆分验收

## 1. 范围和版本

本阶段保持串行，Schema 34、Case 独占执行锁和每 Case 唯一的未结束轮约束均保留。仅使用离线模型、SDK 模拟传输、模拟设备和实际 SQLite。未推送，未开始 C2。

- 正式集成分支 `feat/repair` 和开发分支起点均为 `000f248e8f23e383ff1128bd1e3da29c72318149`。设计及 C0 报告引用的 W5 `f5eed148` 是该点的祖先，其后包含 B0 `c9b2b2b4` 和验收记录 `000f248e`。按本次指定起点做前后对照。
- 从本地集成分支新建 `codex/host-concurrent-scheduling`，供 C1–C3 连续使用。C1 代码、测试和本报告同属单次提交 `拆分 Host 串行轮次执行并修复容量重试核账（C1）`。可用下列命令取得该提交完整 SHA，即使后续在同一分支继续开发。
- 启动时已有的 `AGENTS.md`、两份 C0 报告及被忽略的最终设计文档均保留在原处，不纳入 C1。按照最终设计执行，C0 仅用作源码和故障依据。

```sh
git log -1 --format='%H %s' --diff-filter=A -- Anthill_Host_Concurrent_Scheduling_C1_Acceptance.md
```

## 2. 执行流程和变更清单

原先 `_turn` 选工具，`_invoke` 在一个协程内准备、调用模型、重试、核账和保存回复，Provider 自行写请求和返回审计，随后 `_turn` 逐动作执行。原先响应审计可能单独提交，而预算仍未结算。

现在 `run_case` 继续按原顺序选择实例，优先恢复带回复的活动轮。完整轮次依然串行。下列路径相对 `src/anthill/`。

| 文件 | 函数和职责 |
| --- | --- |
| `host/loop.py` | `_turn` 筛选工具，已有轮直接进入 `_commit_actions`。新轮由 `_invoke` 编排一次准备、一次推理、至多一次容量重试及返回提交。保留既有恢复测试的中断入口。 |
| 同上 | `_prepare_turn` 复用权限、状态、上下文、菜单、预算和容量校验，在原事务中预留、登记、写 invoked。返回 `PreparedTurn`，保留实际菜单、上下文、限额和交接依据。 |
| 同上 | `_infer` 在 Case 绝对截止时间内调用原四参数接口，只绑定最终尝试实际确认的材料，返回携带回复或异常的 `Attempt`。`_prepare_retry` 负责拒绝后的重投影及必要的新预留。 |
| 同上 | `_audit`、`_commit_model` 完成返回审计、核账、有效性和交付检查、错误处理或持久化回复。`_commit_actions` 从持久化回复按 ordinal 调用原 dispatch 和 complete_external，再执行原轮末逻辑。`_recover` 逐键核对未完成轮。 |
| `host/inference.py` | 通过 `Attempt.activate()` 在重投影或调用期间限定 ContextVar 的作用域，退出即恢复。用于跨原有 SDK 回调传递本次尝试事实，不改模型输入、共享模型绑定或脚本接口。无任务表、队列或锁。 |
| `host/executor.py` | 在原发前检查中复核当前实例仍持有该轮，活动预留仍存在。 |
| `context/projection.py` | `_share_bodies` 复核额度时只加回当前请求自己的预留，保留 Evidence 的选择、驻留和交付规则。 |
| `infrastructure/agent_backends/structured_openai.py` | 在实际 SDK hook 上防重复放行。调度路径只在启动时写请求审计，传输后将尝试绑定、响应审计数据及可取得的 usage 交还 Host。任务解释和独立模型调用沿用直接审计路径。 |
| `infrastructure/diagnosis_trace.py` | 提取 `trace_event` 以便 Host 在已有事务内写相同格式的审计，保留 `DiagnosisTrace.append` 原接口。 |

跨层适配限于任务 §4.2、§4.4 明确要求的 Provider 边界和活动预留复核。未改预算政策、表、索引、Agent 状态、Prompt、角色配置、工具 Schema、通信协议或领域实现。

## 3. 发送与事务边界

1. 准备事务提交后才进入 SDK。实际 HTTP 请求仍检查内容、大小、凭据、投影、权限及截止时间。`check_wire` 是 SDK 所需的异步回调，体内没有 await。同步校验并完成 provider_request 审计后才标记 authorized 并返回。一个尝试不得二次放行。授权意味着可能发送。
2. 网络等待和响应编解码期间不持有 SQLite 事务。调度路径的 Provider 不自行写返回审计。Host 把 provider_response 或带已知用量的失败审计与结算放在同一短事务中。先写审计，再处理越界用量及核账。即使 choices 无效，也保留 SDK 已给出的可用计量。
3. 交付确认和回复另用短事务。保存失败时，已提交的返回核账仍有效，不能从审计补造回复。每个外部工具的准备和完成分属两个事务，IO 在两者之间。原 Case 文件锁覆盖清理，非终态异常保留恢复入口。
4. 无已知用量的容量拒绝先写失败审计，保持其位于折叠诊断之前。Provider 拒绝后成功规划的重试，在同一事务内预留新键、标记原键不确定、登记 retry。不能重试时沿原拒绝或预算不足分支收尾。

## 4. 预留和恢复

| 情形 | 处理 |
| --- | --- |
| 初始轮 t | Provider payload 绑定 turn=t、attempt=1、reservation=t。沿用预算事件中 turn 表示账本键的既有格式。 |
| 发前容量拒绝 | 第二次尝试编号为 2，复用 t。最终明确未发送才释放。 |
| Provider 容量拒绝 | t 保留，重试使用 t:capacity。重规划尚未预留时不加回 t，发送复核只加回 t:capacity。 |
| 可靠用量 | 按原规则结算实际 token、调用和交付资源。超界仍按原 invalid_usage 处理。 |
| 可能发送，缺失可靠用量 | 保留预留并记录 usage_uncertain。取消完成清理后继续传播。无回复本身不构成退款依据。 |
| 恢复 | 只处理仍在 reservations 的 t 与 t:capacity，跳过已有不确定事件的键，包括实例已 DONE 的残轮。未存回复走 PROVIDER_INTERRUPTED，已启动且未提交的外部工具走 TOOL_INTERRUPTED，合法回复沿原动作前缀恢复。 |

C0 复现的 t、t 重复标记改为 t、t:capacity 各一次。两笔未知预留都保留。恢复依据为持久账本和精确键，未从相邻日志推算费用。公开 checkpoint 字段语义不变。

## 5. 串行对照

前后均运行 `tests/integration/` 下的 `test_runtime_evaluation.py`、`test_provider_capacity.py`、`test_ledger_w4.py`，各 44 例通过。临时 pytest 探针固定哈希种子及测试进程内 Anthill UUID 序列，在 httpx MockTransport 捕获 SDK JSON，逐例读取 SQLite 各表。按首次出现顺序映射随机消息 ID，解析嵌套 JSON，排除时间、绝对截止时间、包指纹、文件戳及由这些差异或随机 ID 派生的摘要。逐例核对新增审计字段后比较原字段。临时探针及原始数据库快照未入库。

| 对象 | 核对结果 |
| --- | --- |
| 调度及实际输入 | 262 次 invoked、266 次 SDK 请求，包含 4 次 Provider 容量重试。实例顺序、消息、历史、投影、完整工具定义和调用参数一致。 |
| Provider | 266 个请求均按 turn、attempt、reservation 和同次 wire_sha256 配对，252 次响应、14 次失败。原取消用例增加 1 条 CANCELLED 失败审计，后续序号顺延，原事件顺序保留。 |
| 预算 | 账本预留、已完成、已释放、使用量和请求所见余额一致。有限 MODEL_RAW_BYTES 另由 `test_context_second_pass.py::test_retry_reserves_only_its_own_delivery` 验证首笔 2000 字节、重试 1000 字节。 |
| 交付与动作 | 81 条 delivery 事件和 188 条 material_delivered 的内容、340 个动作的顺序和结果、11 次 external_started 一致。空确认按原记录比较，不计作实际收件。 |
| 领域与结束 | 消息、角色、任务、证据、拓扑、认知和 Ledger 等持久内容一致。10 个 finished、34 个 stopped 的终态和原因一致。 |

## 6. 故障注入与回归

新增 `tests/integration/test_host_serial_turn.py` 共 13 例，通过真实 SQLite、OpenAI SDK 和离线传输验证。

- 发前拒绝零出站并释放；传输读超时、503、取消和缺失 usage 保留未知费用；拿到 usage 后超时及 choices 无效仍按 25 token 结算。
- 在 settle、record_reply、第二个 ordinal 注入 SQLite 异常，分别验证审计与核账共同回滚、已结算无回复不重发、已保存回复只追加未提交动作。重复终态恢复不改变日志和账本。
- 发前同键重试、Provider 双键重试以及已终止残轮均在第二次返回提交前中断。重开后实际读仅一次，无模型重发，无重复不确定标记。模型和模拟设备入口均断言 SQLite 事务深度为零。

现有 `test_context_second_pass`、`test_tool_failure_boundaries`、`test_communication_runtime`、`test_runtime_provider`、`test_runtime_case_entry`、`test_runtime_domain_tools` 六个文件专项共 132 例通过，覆盖真实 wire 篡改、任务解释、通信、外部读取中断、FINISH 后清理中断和重启。故障切点采用异常注入及重开数据库，未杀进程。

全仓命令为 `.venv/bin/python -m pytest -q -rsf`。C0 报告、实际开发起点和 C1 分列，避免把 B0 的三个额外通过项算入本阶段。

| 版本 | passed | failed | skipped |
| --- | ---: | ---: | ---: |
| C0 记录（W5） | 1471 | 11 | 31 |
| 开发起点 000f248e | 1474 | 11 | 31 |
| C1 最终复跑 | 1487 | 11 | 31 |

开发起点耗时 156.34 秒，C1 最终复跑耗时 164.66 秒。两次全仓均因历史失败返回非零。逐行比较排序后的 FAILED 和 SKIPPED 清单，差异为空。新增 13 例全部通过，新增失败 0。与 W5 验收清单相比，B0 后仅一条跳过记录的源码行号移动一行。

首次 C1 全仓运行期间角色定义文件短暂缺失，143 例报告读取失败，该次合计 153 失败、1345 通过、31 跳过。文件恢复后核实内容与基线一致，完整重跑得到上表结果。C1 没有修改角色文件。

历史失败分为以下四组，未修改既有用例或跳过条件。

| 数量 | 用例 | 失败原因 |
| ---: | --- | --- |
| 1 | `test_ctbench_production_runtime_exports_sqlite_events` | 导出页面含内联 SVG，旧断言禁止 SVG。 |
| 6 | `test_q1_frozen_dispatch` 的 False 三例及 `test_trace_replay.py` 三例 | 历史库版本 25 与当前 34 不兼容。 |
| 3 | `test_q1_frozen_dispatch` 的 True 三例 | 历史 span 引用不满足 SaveDiagnosis 约束。 |
| 1 | `test_sdk_body_limit_folds_only_before_transport` | 原断言期望 7800 字节，实际 3900 字节。 |

## 7. C2 交接

可复用 `_prepare_turn`、单次 `_infer`、`_prepare_retry`、`_commit_model`、`_commit_actions` 与逐键核对逻辑。C2 应由 Host 持有每一轮的上下文和工具集合，只将单次请求交给任务。当前 `Attempt.authorized` 是请求局部事实，尚无调度通知。下一阶段需要在 hook 返回、发前失败、取消和任务提前结束时可靠解除启动等待，保留同步授权窗口。

Schema 35 和按实例唯一索引、并发上限、在途映射、FIRST_COMPLETED、最后槽位竞争、提交时最新授权和关系复核、终态迟到结果清理及多轮恢复均留给 C2。C1 无跨实例交错或性能结论，未执行真实模型实验。
