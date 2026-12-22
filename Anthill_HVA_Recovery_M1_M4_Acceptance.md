# Anthill HVA 异常接管验收报告

## 结论与边界

两条确定性主线均已走通。首版只对 HVA 的 `EXECUTION_LOOP_STALLED` 自动接管。保留 15 轮无进展上限、原模型重试、固定版本验证、取消、独立证据准入和 GDA 结案条件。未修改 Prompt、工具契约、SCP、Working Set 核心算法或 Evidence 引用规则。没有发起付费调用。

## 实施记录

| 阶段 | 变更及必要性 |
| --- | --- |
| M1 · cf21088b | SQLite Schema 36 将 verifier_binding 限于非 DONE 实例。通信路由排除历史 Verifier，保留同一 Task 和 Hypothesis ID 的有效实例唯一性。新请求独立编号，旧失败事实不变。v35 归档按旧格式只读，不支持跨版本继续运行。 |
| M2 · 298560f6 | Host 在结束 Turn 的写事务内标记旧实例 DONE。符合条件时创建一个新实例，以 CAS 更新 open_requests.callee，保持 position。每次迁移追加 request_reassigned 并用新序号投递原消息。原始 sent、messages、版本、目标、caller 均不变。 |
| M3 · 3e550f16 | 按原执行者、Q ID、版本、已完成 Turn 和执行环境筛选材料。用原有图、Observation 和 Evidence 索引展示定位信息。首轮仅提供可明确归属的最后一组 Assessment 或 Gap 作为历史线索。无 Plan、前任对话、Working Set 正文收据或无进展计数转移。 |
| M4 · 本提交 | 验证失败重委托和原 Q 接管。补查新实例实际 invoke 和 receive 权限，拒绝时回滚临时创建。失败通知结合调用者当前 request 权限，历史通知不提示重新委托。 |

执行权由原接收者和依序校验的转移记录确定。当前收件、首轮引用、历史回放、REPORT 准入和正式报告识别使用同一条链。只有 active_recovery 为真的事件消耗一次机会。排队迁移不消耗机会。无恢复资格或次数耗尽时，沿用最终失败关闭和通知机制。模型调用和成本结算仍在原事务中进行，替换不创建新预算。

## 确定性验收

- **失败后重委托**。旧 Q1 失败，原实例 DONE。GDA 修订 H1@2 并创建 Q2，新实例收到 H1@2 后报告 UNDETERMINED。GDA 实际收到报告，审计仅有 Q1 FAILED 和 Q2 REPORTED。此测试不把不确定报告计作完整支持。
- **原 Q1 接管**。在 K=1 和 K=2 下，A3 登记证据和 C1 后重复读取。A4 收到同一个 Q1、H1@1、原始指令、O1、C1@1 和 E1 索引。未读正文时提交 SUPPORTED 得到 REPORT_INDEPENDENT_EVIDENCE_REQUIRED。使用 inspect_evidence 后重报成功。GDA 收件后保存 R1 并完成诊断。测试断言 formal_reports 的消息 ID 与最终结果 reports 精确一致，证据集合为 E1，Q1 仅关闭一次，累计 LLM_CALL 等于所有实例的 SDK 调用数。
- **排队和事务**。三条委托先后经历一次、两次、三次执行者变更。中途抛错后检查实例、关系及转移事件一并回滚。再次运行，在接管提交且首轮投递前中断，重启后按 FIFO 完成。过期 CAS 被拒绝。
- **并发和终止**。替代实例推理中取消 Q1，返回的报告遭 REQUEST_CLOSED 拒绝。修订 H1 后返回的报告仍绑定 H1@1。另验证恢复耗尽、预算不足、权限拒绝、兄弟实例继续执行和 GDA 等待。
- **调整旧测试**。test_agent_instances 删除永久阻塞断言。test_host_denial_recovery、test_host_no_progress、test_host_read_loop、test_host_rejected_loop 改为区分原实例失败和最终关闭，按 15 轮保护和实例分别计数。test_hva_runtime 与 test_host_concurrent_scheduling 增加完整采纳、迁移和并发场景。未删除整个测试函数，未放宽无关失败断言。

## 重跑与真实实验准备

在仓库根目录运行下列确定性测试。测试使用离线 SDK 和临时数据库，无需服务凭据。

```bash
.venv/bin/python -m pytest -q \
  tests/integration/test_{hva_runtime,agent_instances,provider_recovery,host_concurrent_scheduling,factual_grounding}.py \
  tests/unit/test_independent_evaluation.py \
  tests/integration/test_host_denial_recovery.py::test_wait_and_report_correction \
  tests/integration/test_host_no_progress.py::test_owner_waits_then_receives_local_verifier_failure \
  tests/integration/test_host_read_loop.py::test_verifier_loop_is_local_and_failure_is_not_a_report \
  tests/integration/test_host_rejected_loop.py::test_hva_failure_is_local_and_peer_can_publish_evidence
.venv/bin/python -m pytest -q \
  tests/integration/test_communication_runtime.py \
  tests/integration/test_communication_v2.py::test_request_revised_before_delivery_keeps_original_material \
  tests/integration/test_communication_v2.py::test_new_version_opens_another_request_and_cancel_is_local \
  tests/integration/test_task_graph_runtime.py
```

**受控接管组**。以 20261222-211052-Q37-A+B-1 的 sdk/0001–0085 和归档 stdout 为固定输入。按 actor 分队列，保持 A2 的 0041 先于 A3 的 0040 完成，K=2。让 Host 自行触发保护，不直接写入 DONE 或接管事件。真实模型组须另获费用授权，届时只在接管完成后切换到真实 SDK，记录首个新实例请求、后续实际证据交付和 REPORT。将回放消耗与真实供应商用量分开统计，不将模拟 Token 计入真实费用。若原轨迹未触发保护，记录差异并停止受控组。

**完整真实组**。获授权后核对本机 CTBench 回放服务、Q37 数据、模型部署、调用上限、并发数及截止时间。固定模型和配置，不改变保护阈值。原轨迹到第 85 个请求才发生停滞，脚本默认 70 次调用不足以覆盖同样长度。按批准的费用上限配置 CTBENCH_CASE_CALL_LIMIT，保留 deadline，不使用无限调用。若自然运行没有发生接管，仅评估正常路径。以下命令尚未执行，第一条诊断命令可能产生费用。

```bash
run_dir=".anthill/ctbench/$(date +%Y%m%d-%H%M%S)-Q37-hva"
PYTHONPATH=src .venv/bin/python scripts/run_ctbench.py --question 37 --archive-sdk --run-dir "$run_dir"
PYTHONPATH=src .venv/bin/python scripts/audit_ctbench_context.py "$run_dir"
```

将 SDK 的 body_sha256 与 provider_response 的 wire_sha256 对齐，再按 actor、turn 和序号复核。检查 Q1 的消息版本、转移次数、唯一终态、GDA 的 delivery、formal_reports 及最终结果 reports。分别统计新旧实例重复读取的 Observation 与字节范围、工具拒绝、网络读取、Evidence 访问、归档扫描、LLM_CALL 和 Token。区分索引、完整正文和实际确认。接管后仍可能再次停滞，允许有证据的部分结论或弃权。未结构化缺口、已失效材料和无法证明归属的历史不保证恢复。

## 回归结果

- 最终工作区定向测试分两组，198 项与 50 项全部通过。另跑 SQLite 存储测试和三个 Working Set 恢复用例，74 项通过。去除用户已有暂存修改后，在独立副本再次运行第一组，198 项全部通过。
- 完整测试在隔离副本中对照，均使用仓库源码、脚本、测试与 CTBench_question 数据，不复制私有运行目录。基线为 8743f01f 加原有暂存改动，2147 通过、187 失败、52 跳过。实施后快照为 2156 通过、181 失败、52 跳过。按 pytest 节点名比较，无新增失败。仍有无进展轮数、历史折叠、正文投影、证据访问等既有失败，未为了全绿更改其契约。失败减少的六项中，只有两项是本轮直接调整的 HVA 测试。
- 全量快照早于 M4 最后的权限补查和新增并发、预算用例。这些修改以最终定向测试验证。全量结果不代表最终版本整库通过。

## Q37 归档回放实测

在临时独立数据库中，用原始 SDK 0001–0085 的模型响应和 Observation 归档 stdout 进行 K=2 离线回放。模型传输使用 MockTransport，设备读取使用 RecordedInventory。原 v35 数据库只读。事件 974 再次产生四个 Claim，A3 累计收到 32 次 REPEATED_READ_NO_NEW_MATERIAL。事件 1250 与原轨迹一致。后续序号仅指本次回放。

| 序号 | 实测事实 |
| --- | --- |
| 1250–1252 | A3 因 EXECUTION_LOOP_STALLED 终止，创建 A4，Q1 从 A3 转至 A4。原轨迹的 1251 是 FAILED，本次没有提前关闭。 |
| 1253、1256 | A4 首轮输入为 Q1 和 H1@1，含 C1–C4、34 个 Observation（含 O43–O61）、34 个 Evidence 定位。E22 与 E23 本轮实际投影，余下 32 个为 INDEX_ONLY。前任历史仅有可归属的 Assessment 和 Gap，原生交互历史为空。A4 确认新交付。 |
| 1259、1265 | A4 的脚本报告关闭 Q1，唯一结果为 REPORTED。A2 确认收件，formal_reports 返回 A4 的报告。 |
| 1277 | 后续脚本仅返回 WAIT，Case 因 GLOBAL_QUIESCENCE 停止。该回放没有形成最终 RCA。 |

回放共 88 次模拟调用、61 次设备数据读取、232 次 Evidence 访问，归档扫描 2,725,161 字节，模型正文 436,892 字节。A4 首轮前 94 次额度剩余 9 次，符合已执行的 85 次调用。回放模拟 Token 不代表实际费用。事件 1250 后采用脚本生成的 PARTIAL / UNDETERMINED 报告，未验证真实模型能否避免再度循环。支持性报告被最终诊断实际引用的证据来自上面的独立确定性用例。真实模型两组实验仍待费用授权。
