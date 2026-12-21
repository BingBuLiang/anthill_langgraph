# Anthill Working Set Management · M2 验收报告

**P4～P6 已接入生产调用链，M2 整体未通过，默认未启用。** 本轮批准的保护重建缺口已经修复。新 Case 在分段和两种背景整理分支上均完成独立进程恢复。仍有重叠保护理由无法历史复原、启用后既有回归失败的问题。WS-18 单独保留为 Host 兼容性风险。

依据 [详细设计 v1.2](docs/Anthill_Working_Set_Management_Detailed_Design.md)、[实施计划 §6～8、§10.3](docs/Anthill_Working_Set_Management_Implementation_Plan.md) 和 [M1 接入前待确认项](Anthill_Working_Set_Management_M1_Acceptance.md)。基线为 `3886f4ef` 加已有 M1 工作区。只使用新建临时 SQLite Case、真实归档、RecordedInventory 和离线 SDK。未重跑 WS-01～13 纯算法，未做旧 Case 迁移、Q37 回放、付费调用或真实设备实验，未进入 P7。

## 1. 接入前验证与实施边界

| 问题 | 实测结论 |
|---|---|
| 一致性快照 | Host 在 Case 事务内选定本实例的消息批次。Context 读取当前权限、采集摘要与 epoch、恢复路径、有效响应、关注、动作对应图前缀、正式委托与披露的报告。发出前重新核对事实、权限、批次和授权投影。文件归档独立于 SQLite，展示时还要核验实际字节 |
| 下一轮与同版本重启 | 成功尝试的展示和实际回执可确定驻留、首次进入及恢复起点。仅凭旧清单无法确定连续在场部分的上轮保护。第 2 节的获批字段解决了该问题 |
| 重试改变实际输入 | 按 Case、实例、turn、attempt 和 wire_sha256 关联请求与响应，再核对真实材料确认和持久化回复。首次 invoked.basis 可以核对同一选择的保护上界，不能代替成功尝试的 resident |
| 一次性事件 | 已执行读取、证据登记、假设创建与修订、新委托按动作身份和实际反馈纳入。正式消息按序号及接收方确认纳入。无有效响应不核销，部分正文仍按精确差集待交付。已确认消息不会自动解除冲突。没有明确处理关联、正式阶段切换或权威停滞事件时不推断，不声明这些分支均已实测 |

每个 `(case_id, agent_instance_id)` 独立执行同一套 WS-D 和 WS-C。Context 的单一默认值 **K=3** 同时控制宽限、关注和背景周期。实例任务变化时重评需求，任务 ID 不参与重置。通信只建立接收方需求。此前其他实例登记过同一 Evidence 也要检查本实例是否见过原文。

[生产装配](src/anthill/host/runtime.py)只给既有 project 绑定同一 authorize。初始构建、SCP 和发送前复核都走 [Context 投影](src/anthill/context/projection.py)。依据实施计划的整体启用条件，`WORKING_SET_ENABLED` 默认关闭。离线验收打开该单一开关，不传入候选或人工选择也会走生产分支。未启用时保留原 SCP。M2 专项测试额外试算的候选不提交、不确认。

## 2. 已批准的持久化及 P6 确认

仅在既有 `source_revision.presentation` 中加入 `ws_protected_before`，每段记为 `[observation_id, blob_digest, stream, start, end]`。按已有 Provider 清单逐次记录，低压力、未发生 Checkpoint 压缩的请求也有该值。没有新表、独立存储、过期计数器或模型可见字段。

[按尝试读取](src/anthill/context/working_set_facts.py)校验规范化、来源、摘要、stream、坐标、上一有效输入的本实例确认范围以及同一 turn 的保护一致性。实测拒绝改写来源、摘要、流、负起点、越界终点和重试时改空保护。空集是有效事实，生产重建缺字段或缺配对时拒绝猜测。旧记录缺失的事实标为不可判定，不支持跨版本接续。

- 只有配对有效回复才替换 PreviousActualResident。令 N 为本次实际范围减上次成功驻留，PreviousProtected 为 N 与本次实际范围中命中 ws_protected_before 部分的并集。连续覆盖不刷新起点，后补片段单独起算。
- [普通和容量重试](tests/integration/test_working_set_m2.py)实测 503 后保留 5,000 字节，明确 HTTP 400 容量拒绝后由 5,000 改为 2,500 字节。有效响应关联第二次尝试，回执仅有实际前缀，后段仍待交付。观察 select 调用次数和选择对象身份，确认压缩、重试和复核没有重选。
- 截断留下已确认输入，轮号、基线和事件消费不提前推进。正式 REQUEST 首次 503 后同批次重试。委托、REFUTED 两处在回复保存后中断，同进程重开数据库恢复，核对双方独立活动、事件、驻留和 Checkpoint。
- 独立 Python 进程测试在已保存回复、尚未执行首个工具时复制 SQLite 与归档，经应用 recover_diagnosis 实际运行后续调度。对比恢复后的首份完整 SDK 请求、后续请求数、每次实际交付、保护、完成标志、最终轮号、宽限、待交付、剩余事件和 Checkpoint。三个分支均一致。未把同进程的委托和反证测试计为独立进程验证。

| 中断点 | 连续和独立进程恢复的共同结果 |
|---|---|
| T2 分段交付后 | T3 仍有正文，补交此前未见范围，实际范围随交付更新 |
| T6 精确恢复正常 | 已有历史折叠 Checkpoint。T6 正文在场，整理前保护为空，T7 背景整理退出 |
| T6 仅 archive_stamp 暂时不可用，原文仍可独立核验 | 同样有折叠 Checkpoint。T6 在场部分受保护，T7 恢复入口已正常，仍保留正文 |

## 3. P4 入口和 P5 容量

[历史投影](src/anthill/context/history.py)、[选择及候选校验](src/anthill/context/working_set_projection.py)和 [SCP](src/anthill/context/checkpoint.py)共享请求内冻结选择，每次候选重新计算覆盖。Ledger 展示压缩只复制清单并保留请求内引用。冻结选择和试算计量不进入序列化结果。对原文按同源、同版本、同 stream 的字节范围求交和去重，不能从全文引用推导完整交付。

| 范围 | 生产链路实测 | 隔离验证及限制 |
|---|---|---|
| CLI、read_observation、inspect_evidence、feedback | 实际 wire 中同一重叠正文只出现一次。不同工具调用及 Assistant 的 NAT 限定语保留 | 原生和折叠候选分别检查空集、中段、完整、重复以及中间空洞。以归档读取哨兵核验空交集 |
| 搜索、history_index、resident_material、recall_context | 搜索命中、历史展开和正文复用走同一上界。摘要按实际区间给出 visible_ranges | 搜索和折叠重建做组合验证。没有穷举每个多来源搜索与嵌套分页组合 |
| 历史页 | 切换 epoch 后 旧页保持 HISTORICAL_ONLY，不产生当前 E1 回执 | 空集不读归档，局部只显示选中片段。旧页坐标与当前 resident 分列 |
| 自动共享、历史消息和当前 HANDOFF、REQUEST、REPORT | 接收方按授权引用独立加载。正式反证核对保留直接依据。HANDOFF 接收方预算不足时不发正文、不生成材料回执，仍有待交付需求 | 局部共享不确认完整 E1，空集不读正文。伪造预算不足说明无法通过校验 |
| SCP 1～5 | 真实 70% 和 85% 软压力均保留近期保护，85% 触发结构化折叠。第 5 步只处理可恢复的无保护正文 | 固定选择试算第 5 步。没有实际阻塞不得为达到 55% 进入第 6、7 步 |
| SCP 6～7 | 第 6 步仅让出允许降级的保护范围。第 7 步分段或延期可恢复的必交付部分，X、P 不按普通需求降级。真实字节硬限制且 Token 充足时，UTF-8 前缀发出后余量不足一个汉字，下一轮补齐。超限无法构造合法请求则阻塞 | 固定输入下分别验证 ASCII、中文最小裁剪，额外保留一个字符即超限。校验拒绝无压力裁剪、必需范围降级、无依据遗漏、撤权、越界、同长篡改和错误调用 ID。没有把单段验证外推成所有多来源共同核对场景均通过 |

## 4. 新发现的历史复核限制

**最小反例已在 T3 同一事务复现。** T2 首次交付 A。T3 宽限 G 生效，在精确恢复可用和暂时不可用两种条件下分别投影。原文核验均成功，两份序列化投影连同 ws_protected_before 完全相同。第一份只有 G，第 6 步可让出 A。第二份同时有 G 和不可恢复保护 P，第 6 步不得让出 A。无压力时两者实际交付也相同。该对照只提交正常分支，未伪造另一次回执。

- **归属及限制**　Context 的保护并集不含当时哪一段恢复路径不可用。后来的文件状态无法反推当时的状态。现有记录足以延续保护并重新选择，但不足以历史审计所有重叠理由。该差异不影响第 2 节已验证的下一轮基线。
- **最小建议，尚未实施**　若要求完整重放该理由，仅在既有 Context 尝试清单中记录当时授权驻留中不可可靠恢复的规范化差集。继续复用尝试关联。只暂停依赖这项事实的历史理由复核，未扩展 Host、通信、图或 Diagnostic Ledger。
- **容量差集**　在线以 Selected 减 Actual，逐段核对计量、可降级范围、预算和恢复入口。已有 resident、historical、outstanding 可核对最终范围与标注的缺口。被舍弃的中间试算没有 Provider 请求，不能把最终计量当成每一步的历史计量。例如两个不同超限值经同一分段得到相同的合规请求，在无压缩 Checkpoint 时最终清单无法区分两次试算。若要求持久化逐步审计，最小范围为 Context 按尝试记录已采纳步骤、受影响区间与前后计量。本轮不追加字段。
- **兼容性**　上述建议都不要求迁移旧 Case 或改变工具、消息、权限和确认接口。缺证据保持不可判定。未添加消费回执或自行构造活动解除事实。

## 5. 回归、未解决风险与复现

**WS-18 未通过。** 单源周期恢复和双源交替恢复均可达到第 14 次请求，设备实际读取只有一、两次。恢复字节重新获得宽限，但既有 Host 将恢复当作进展，no_progress_rounds 再次归零。实验通过 WAIT 收尾，不能证明有限停滞退出，也没有证明无限循环。未修改停滞控制、R02、S01～S03 或增加计数器。

[专项投影](tests/integration/test_working_set_projection.py)、[尝试与恢复](tests/integration/test_working_set_m2.py)及 [重建](tests/integration/test_working_set_reconstruction.py)共 **27 项通过**，含风险复现和受控候选，不能据此判定 M2 通过。下表使用相同的 20 个集成测试文件，专项用例自行开启 M2。保留所有既有断言。

| 运行方式 | 结果 |
|---|---|
| 默认装配，只有 M2 专项显式启用 | 329 通过 |
| 全组使用已接入的 Working Set 分支 | 302 通过，27 失败 |

| 启用后失败分布 | 首个不符行为 |
|---|---|
| host_no_progress 7、host_read_loop 2 | 退出轮次、恢复后守卫或历史窗口在场时点不符。与 WS-18 一并保留，未改 Host |
| context_baseline 4 | 2 项预期整窗退出，实际仍留前缀。2 项预期重复正文或原生结果仍携带整窗字段 |
| evidence_lifecycle 2、scp_default_retain 1 | 原断言依赖重复展示或历史整窗持续出现 |
| evidence_residency 7 | 预期固定半窗或仅保留 E1，实际按计量保留不同长度的合法前缀 |
| q1_context_retention 4 | 2 项预期历史结果仍有 text，2 项预期固定窗口退出或二分长度 |

这些是实际未通过的断言，不能归为全部由 WS-18 引起。按实施计划 §10.3 保持整体开关关闭。没有更改旧断言、角色 Prompt、工具权限或其他工作区改动。Working Set 模块与两份 M2 测试的 Ruff、Pyright 通过，git diff --check 通过。history、projection、checkpoint 合计有 36 条 Pyright 诊断，与 HEAD 的错误消息对照无新增。

在仓库根目录执行以下 Bash 命令。第二次运行故意让同一批旧断言检查新路径，应保留失败输出。

```bash
export PYTHONPATH=.
suite=(tests/integration/test_{context_baseline,context_second_pass,context_third_pass,context_fourth_pass,context_v02,provider_capacity,provider_recovery,evidence_lifecycle,evidence_residency,host_concurrent_scheduling,host_no_progress,hva_runtime,working_set_m2,working_set_projection,working_set_reconstruction,runtime_evaluation,host_read_loop,recall_context,scp_default_retain,q1_context_retention}.py)
uv run pytest -q "${suite[@]}" --tb=short
uv run python -c '
import pytest, sys
from anthill.context import projection
projection.WORKING_SET_ENABLED = True
raise SystemExit(pytest.main(sys.argv[1:]))
' -q "${suite[@]}" --tb=short
uv run pytest -q tests/integration/test_working_set*.py
uv run ruff check src/anthill/context/working_set*.py tests/integration/test_working_set_{m2,projection}.py
uv run pyright src/anthill/context/working_set*.py tests/integration/test_working_set_{m2,projection}.py
git diff --check
```
