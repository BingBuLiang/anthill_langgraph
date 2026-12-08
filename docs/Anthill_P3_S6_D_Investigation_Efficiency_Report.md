# Anthill P3 S6-D · 调查查询和原文恢复

前置检查点 `cb4e95d`。最新真实 Q1 中，Scoping 第 3、4 轮使用四个不同的 explore 选择器。查询没有引入新结构，不能凭这些调用判定参数级缓存失效。第 5 轮为两个已可见的 restore，之后进入 return-only。HVA 若干次 restore 使用同一捕获。历史模型的查询选择仍需真实实验才能评估。

| 处置 | 实际变化 |
|---|---|
| REPLACE | `EvidenceAccess.prepare_delivery` 对已经完整取得、权限和知识 stamp 仍相同的 topology 结果复用该投影，避免交付阶段再次执行拓扑查询。权限或来源变化时继续核验或重建。 |
| REPLACE | 重复查询反馈带 `new_knowledge=false` 和已知结构。ALREADY_IN_CONTEXT 在实际 Wire 引用现有工作台正文，保留 Receipt 和范围；正文折叠仍可依法恢复。 |
| REPLACE | Scoping Prompt 在已有材料足够、有条件重复查询时提醒交接。HVA Prompt 提醒在当前可见证据上更新认识，使用已有 Claim 和 Relation 批次。 |
| RETAIN | 版本感知查询复用、工作集可见范围、归档完整性、恢复、进度 RESET/FREEZE/INCREMENT、终止阈值和收尾保护。已发起的 EVIDENCE_ACCESS 和 SDK 调用继续计量。 |

同一受控 Scoping SDK 动作组分别开启与禁用查询复用。五次显式查询在两组均计量。实际 topology 后端执行 **2 对 5**，复用 **3 对 0**，剩余预算和进展轨迹相同。两组各使用 7 LLM_CALL、6 EVIDENCE_ACCESS、1 NETWORK_READ、868 B ARCHIVE_SCAN_BYTES、217 B MODEL_RAW_BYTES。此对照验证生产复用减少确定性后端执行，固定 Mock 动作和真实 Agent 历史不能用于估计模型轮次下降。

**103 passed**。覆盖同 stamp 重投影、知识及授权变化、角色独立、折叠后恢复、ALREADY_IN_CONTEXT 的下一轮真实 SDK 反馈、Scoping 交接、真实 Claim 进展和 REPORT 收尾纠偏。原始定向 JUnit 包含 Scoping 计量。`MockTransport` 验收真实 Provider 请求 0 次、费用 USD 0。

```sh
ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q --tb=short -o junit_family=legacy \
  --junitxml=.anthill/ctbench/p3-s6-free/s6-d.xml tests/unit/test_evidence_access.py \
  tests/unit/test_evidence_access_security.py tests/integration/test_p3_scoping_execution.py \
  tests/integration/test_p2_material_visibility.py tests/integration/test_runtime_p06.py \
  tests/integration/test_p3_s5_verification.py --basetemp=.anthill/ctbench/p3-s6-free/s6-d
```
