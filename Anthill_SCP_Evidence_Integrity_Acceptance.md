# SCP 证据完整性与上下文投影验收报告

**本轮目标通过离线验收。** 证据和上下文专项 272 项通过，Ledger、设备特征与恢复专项 170 项通过。扩展检查另有 4 项失败，使用本轮修改前的代码也能复现。未调用真实设备或模型服务，未暂存或提交。

## 1. 生产变更与边界

| 源码 | 行为 |
|---|---|
| [checkpoint.py · prepare](src/anthill/context/checkpoint.py#L1167) | 单独退出可恢复旧材料后，先尝试联合退出同一 stdout 范围的旧窗口及 Evidence。仍受已交付、非最新、同范围、当前可见和原始身份校验约束。仅 Observation 窗口进入折半循环。 |
| [projection.py · _project_evidence](src/anthill/context/projection.py#L275) | 新选证据无法完整容纳时，保留索引，用已有 undelivered 表明缺口和 inspect_evidence 入口。已有窗口完整覆盖原范围时沿用原覆盖校验。 |
| [history.py · historical_views](src/anthill/context/history.py#L158) | 历史证据超限时保留原范围，允许从起点显式 recall_context 分页，不授予当前引用资格。 |

原有消息依赖延迟交付、预算计量和最小输入超限阻塞继续生效。SCP 不再为当前或历史 Evidence 生成新的字节折半候选。旧检查点中已有分段的读取逻辑保留，未迁移旧数据。没有修改 EvidenceSpan、原始归档、授权与引用校验、工具、通信、Ledger、拓扑或 Prompt。逐函数比较确认本轮前后的 _model_projection 和 visible_observations 源码完全一致。

## 2. 端到端压力复现

[test_fold_repeat_restore_and_finish_multiple_results](tests/integration/test_context_baseline.py#L82) 第 7 轮使用离线 SDK 和测试计数器。输入硬限 2,192 tokens，工作容量 1,918 tokens，字节上限 2,000,000。计数器在两个样本文本同时存在时返回 8,192，否则返回 100。字节数取完整序列化请求。

| 候选 | Bytes | 模拟 tokens | 结果 |
|---|---:|---:|---|
| 初始完整材料 | 67,084 | 8,192 | 超限 |
| 单独退出 O1 窗口 | 67,022 | 8,192 | 未解除超限 |
| 单独退出 E1 | 66,923 | 8,192 | 未解除超限 |
| 联合退出 O1 窗口和 E1 | 66,830 | 100 | 接受并停止 |

整改前选中了 66,656 B 的 6 字节 E2 前缀。本轮追踪没有任何分段试算。E1 为 PREVIOUSLY_DELIVERED，E2 为 RESIDENT。原测试保留 R1、R2 及物理读取次数断言，并新增 E2 全文、范围和引用集合断言。

实际 E2 正文对象如下。

```json
{"material_ref":"E2","device":"OTHER","command":"ip addr","observation_id":"O2","byte_range":[0,13],"text":"sample-OTHER\n"}
```

## 3. Q37 离线复核

样本为 `.anthill/ctbench/20261221-002117-Q37-提示词4_run1/sdk/0049-request.json`。从归档恢复各条消费状态及空驻留范围，分别经原版和当前生产 model_input 投影。用 SDK 的用户消息编码方式和 measure_request 复算完整请求。原版请求 SHA-256 与归档一致。目录单独按 UTF-8 紧凑 JSON 计量，SDK 请求还包含字符串转义与协议开销。

| 对象 | 条目 | 精简前 Bytes | 当前 Bytes | 降幅 |
|---|---:|---:|---:|---:|
| Evidence Index | 35 | 27,056 | 5,342 | 80.26% |
| Observation Summary | 41 | 10,498 | 3,935 | 62.52% |
| 两目录合计 | 76 | 37,554 | 9,277 | 75.30% |
| 完整 SDK 请求 | 1 | 129,092 | 96,263 | 25.43% |

逐项验证引用、Observation ID、顺序、设备和命令。35 条 INDEX_ONLY 均只有 version_ref、observation_id、device、command、consumption、referenceable，全部不可引用。35 条正常观测只保留目录字段，2 条 FAILED 和 4 条 COMMAND_ERROR 明示。样本无截断，另以测试验证截断、超时、归档不可用及状态缺失。将两目录替换回原值后，剩余请求完全一致，包括原生历史、其他投影及 Ledger 的 9 个设备和 41 个功能条目。

## 4. 测试调整与结果

- test_context_v02、second_pass、third_pass、fourth_pass 废弃强制前缀预期，覆盖整条延迟交付、多条证据共同超限、完整恢复、按范围读取、历史分页、UTF-8 边界、撤权、回执、预算和篡改检查。24,000 字节样本经主动读取多段 Observation 验证，未覆盖完整范围前没有 E1 引用资格。
- test_evidence_residency 和 test_q1_context_retention 的旧固定上限低于当前首轮请求的 61,499 B。保留原 6 个不同上限的发送前阻塞检查。分页与退出场景按实际转义后的系统指令字节加固定其余请求预算计量，继续检查实际请求不超限、原文字节、读取次数和恢复结果。
- 两个 Q1 回放按拓扑间接来源仅提供索引的契约，验证显式 inspect_evidence 前后的资格。test_evidence_access_security 通过 model_input 传入真实模型投影，再校验撤权后的请求被拒。
- 专项测试与扩展检查有重叠，计数不能相加为独立测试总数。以下命令使用 zsh，在仓库根目录执行。

```sh
.venv/bin/python -m pytest -q tests/integration/test_{context*,evidence*,provider_capacity,scp*,q1_context_retention,q1_interaction_contract}.py tests/unit/test_{context*,evidence*}.py
.venv/bin/python -m pytest -q tests/integration/test_{ledger*,diagnostic_ledger,device_features,feature_recovery}.py
```

两组分别为 **272 passed** 和 **170 passed**。git diff --check 通过。

## 5. 未处理的基线问题

启用本地归档的扩展套件 307 项通过、3 项失败。独立通信套件 7 项通过、1 项失败。使用本轮修改前的生产代码复跑两个相关文件，得到相同 4 项失败。

- [test_q1_result_contract.py](tests/integration/test_q1_result_contract.py#L115) 的 test_recorded_q1_proposal_and_finish、test_q1_finish_resolves_only_bound_evaluations、test_q37_undelivered_basis_rejected_before_result_save 在旧归档转换阶段失败。转换器要求每条报告只有一个评价，且所有来源都是 claim 引用。三个样本分别违反其中一项，尚未进入 SCP。
- [test_communication_v2.py](tests/integration/test_communication_v2.py#L249) 的 test_separate_requests_invalid_reports_and_inform 要求 HVA 提示词包含指定中文措辞，当前工作区提示词不符合该断言。

以上测试和对应生产模块保持原样。等待确认。
