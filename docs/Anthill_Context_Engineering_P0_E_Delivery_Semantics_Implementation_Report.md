# Anthill P0-E Delivery Semantics 实施报告

## 基线与范围

- 分支 `feat/repair`，起点 `9230812685888e834cf99f1aac042a987d155b9c` 已提交 P0-D 代码和测试。起点运行时 SHA-256 为 `006c7e846d0a56bfe4dd6064002b5648d2bd39bf0c27c8b8eaa1a28e6fe21f19`，全量复跑 **1491 passed, 1 skipped**。
- P0-D 报告、规格和 SDK 样本仍可从本地读取。P0-D 提交不含这些忽略的 Markdown 文件。保留用户已有的 `.gitignore`、九个 repair 文件删除、未跟踪历史审查和实验目录。P0-E 指纹基于实际工作树，包括原有删除。 [P0-D 报告](Anthill_Context_Engineering_P0_D_Hybrid_Context_Lifecycle_Implementation_Report.md) [P0-D SDK 对照](../tmp/anthill-p0-d/sdk-comparison.json)
- P0-E 最终运行时 SHA-256 为 `b8b08a79ed65a77764c6959fa4e10df1f9a0193153c453266d6726bfcf5108f1`。本阶段 0 次真实 Provider 请求，费用 0。

## 生产交付链

HTTPX 请求钩子取得实际 SDK 正文，核对消息、工具和当前授权，保存该次尝试的请求正文 SHA-256。受控调用取得可信响应后，先在现有 SQLite Case 日志保存 `model_response_acknowledged`，再运行各角色现有的 Receipt 和 REPORT 确认回调，最后解析和准入动作。响应事件绑定 call ID、invocation、实际主体、SDK transport attempt 和响应 ID 摘要。HVA 的主体为具体 Assignment，Scoping 的主体为具体 delegation，GDA 的主体与 EvidenceAccess 一致。

原文资格继续以现有范围回执为准。响应事件持久化实际出现的归一化事实、拓扑及认识正文的引用、内容摘要和版本。目录项、前一轮摘要，以及缺少正文的认识节点不会为该事件增加正文证明。REPORT 保留既有持久化与交付事件。独立 REPORT 的资格、首交接 Read Gate 和 C07 反证行为维护原合同。

| 处置 | 实际代码与消费者 |
| --- | --- |
| RETAIN | OpenAI SDK、MockTransport、SQLite Case 日志和事务。各角色继续使用 `ModelDelivery` 和 EvidenceAccess 的精确主体、原文范围、来源、摘要和覆盖。 |
| REPLACE | `structured_openai.py::_propose_once` 从真正序列化的 HTTP 请求读取确认材料。持久化成功信封后再确认内容。调用失败或可信响应前取消只留下已有的尝试记录。 |
| REPLACE | `structured.py::delivered_reference_identities` 从实际 Workbench 和 Host 工具结果提取正文索引。记录中保存摘要与版本，不复制正文。 |
| REPLACE | `note_general_delivery`、`note_verifier_delivery` 从实际请求识别收到的 Skill 正文和 Scoping 交接引用。`EvidenceAccess.delivered` 在归一化交付事件写入后公布新覆盖。 |
| DELETE | GDA 和 HVA 准备投影时预存的 Skill 列表，用真实请求正文替代。 |
| DEFER | 完整会话续跑、旧 Schema 续跑和 C07 最终 GDA 反证交付。只读恢复保留已提交结果和未知交付状态，不重跑 HVA。 |

## E01–E07 验收

| ID | 实际反例、检查和结果 |
| --- | --- |
| E01 | `test_gda_completion_acknowledges_exact_material_before_tool_parsing` 由真实 SDK 收到非法动作，也确认该次正文和主体。SQLite 样本在 Case seq 30 确认成功信封，seq 31 保存 Receipt，后续拒绝动作。下一轮合法引用可提交 H。裁剪正文的对照拒绝未交付依据。 |
| E02 | `test_gda_unconfirmed_request_retries_under_budget_and_keeps_prior_delivery` 覆盖连接、超时、空信封、撤权、预算失败及成功重试缩小范围。失败尝试不增加覆盖。缩小用例只确认成功重试的 `[24,48)`。发送前取消和发送后无响应均无新 Receipt。 |
| E03 | `test_vrrp_checklist_is_loaded_on_request[cropped]` 已加载的 Skill 正文从 wire 裁剪后，审计不报告它已交付。GDA 认识版本绑定、Topology 和 REPORT 的实际内容另由 P0-C/D 和完整 RCA 集成测试覆盖。 |
| E04 | `test_working_set_exact_duplicates_and_union_coverage` 与 `test_cross_agent_span_identity_and_overlap_preserve_receipt_scope` 检查重叠区间只计算并集，稳定 span 不授予其他主体的 Receipt。原文范围拒绝错配继续由归档和工作集回归覆盖。 |
| E05 | `test_gda_sdk_working_set_charges_each_dispatch_and_only_confirms_envelope[sqlite]` 在写回执时注入 SQLite 失败。实际响应确认事件仍可读，原文回执和依赖认识都未提交。现有事件序列重复写入测试拒绝不同负载，重复 pool action 测试保留唯一派发与提交约束。 |
| E06 | 实际 HVA 批次测试 `test_runner_projects_joint_evidence_on_the_native_wire[long_verification]` 在一轮返回两条独立查询的原文及一条拒绝，并在下一轮使用两条材料。HVA 和 GDA 对共同原文持有不同 Receipt。 |
| E07 | `test_native_report_controls_complete_rca[delivery_retry]` 在 seq 75 保存 REPORT，首次 GDA 发送失败，seq 86 用同一报告交付。一次签发、一次实际 HVA 启动。`[delivery_interrupted]` 全部送达尝试失败，重新加载同一 REPORT 时 `delivered=false`，不具备结案资格，恢复模型调用数为 0。 |

### SQLite 跨进程核验

分别通过 `.venv/bin/anthill resume --diagnosis --case-id case:p01 --state-db <生成的测试数据库>` 启动独立 CLI 进程。非法动作样本恢复一份原文回执及两处诊断纠偏。送达中断样本恢复一份真实 REPORT，送达事件数为 0。CLI 使用只读 SQLite。 [Receipt 恢复结果](../tmp/anthill-p0-e/recovered-receipt.json) [REPORT 恢复结果](../tmp/anthill-p0-e/recovered-report.json)

## 测试及阶段退出

```sh
.venv/bin/python -m pytest -q -p no:cacheprovider
.venv/bin/python -m pytest -q -p no:cacheprovider tests/diagnosis/scoping/test_native_controlled.py tests/integration/test_runtime_p01.py tests/integration/test_c3_report_authority.py tests/integration/test_p0_d_hybrid_context.py tests/integration/test_hva_verification_update.py --basetemp tmp/anthill-p0-e/targeted
.venv/bin/python -m pytest -q -p no:cacheprovider tests/integration/test_runtime_p01.py -k shrunk --tb=short
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider
git diff --check
git diff --cached --check
```

首轮实施回归定位到 Scoping 测试替身没有私有访问器的 actor 字段。改为从真实 delegation 构造与 EvidenceAccess 一致的主体。阶段专项 155 项通过，缩小范围用例独立通过。事务、覆盖和 HVA 多反馈补充回归 49 项通过。已检查本阶段生产代码和测试的 Ruff E9、F401、F821、F822、F823。 [专项日志](../tmp/anthill-p0-e/targeted.log) [最终全量日志](../tmp/anthill-p0-e/verified.log)

最终全量 **1497 passed, 1 skipped（228.83 秒）**。唯一跳过项需要另外启用已部署 Containerlab 的真实测试。E01–E07 软件合同通过，进入 P0-F 联合验收。
