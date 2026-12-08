# Anthill P3 S6-E · 正式诊断投影和联合生产链

前置检查点 `9280c1d`。最新真实 Q1 只有一个正式 H，`alternatives=[]` 合法。HVA 对二层交付解释的讨论留在 REPORT。原 complete native Schema 缺少可用于保留残余条件的 `limitations` 和 `unresolved`，入库也无条件用空值。abstain 的公开参数之前没有把 Agent 已可表达的 `unresolved` 传至准入。

| 处置 | 实际变化 |
|---|---|
| REPLACE | complete 和 abstain 使用正式结果已有字段保存 GDA 明确提交的未决与限制。GDA Prompt 增补有据 partial 及重要局部反证的表达条件，保持独立 REPORT 资格和锚点准入。 |
| RETAIN | alternatives 只绑定真实、已交付、当前适用且未选的 H。HVA Claim 或 REPORT 自然语言没有生成备选 H 的路径。 |
| RETAIN | SQLite 原子终态、C07/C09/C10、空 alternatives、权威 Graph 和正式结果的恢复。正式采用的 REPORT 保留独立来源，直接 Span 仍核定 GDA 自身 Receipt。 |
| REPLACE | 同一正式响应重复采用同一直接引用时，basis_bindings 只索引一次，对应的 Agent 理由和处置仍保存在原字段。 |

历史对照在生产 SDK 和新 SQLite 中重放最新 Q1 的 1–10 号原始动作，沿实际捕获和版本重绑机械 ID。第 10 次真实 GDA Claim 动作按 S6-A 新合同被拒绝，返回 `TOOL_NOT_EXPOSED`，第 11 次由显式标注的 Mock 结束。历史 #16、#23 没有原始响应，原档案后半段仅做实际 SDK/Trace 审计。

S6 目标链三例使用最新 Q1 的冻结观测、H 和 Goal。partial 只使用已记录观测，提交 PROVISIONAL，正式表达接收及处理缺口。两例 complete 使用明确标记的合成接收记录补足因果条件，并通过 HVA `observe` 更新同一个 Claim 版本后明示支持关系。一个 complete 保持无备选 H，一个先验证将 Claim 当备选会被拒，再通过已提交的 H 表达 UNRESOLVED 处置。三例均验证 GDA 实际采用 REPORT、反向 Span Claim 索引、独立 Receipt、终态和 SQLite 恢复。工程验收不测量真实模型的因果判断质量。

```sh
ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q --tb=short tests/integration/test_p3_s6_cognitive_integrity.py \
  tests/integration/test_p3_diagnostic_response.py tests/diagnosis/general_diagnosis/test_native_tools.py \
  --basetemp=.anthill/ctbench/p3-s6-free/s6-e
```

**40 passed**。S5 与 S6 的联合定向入口 **13 passed**，本阶段真实 Provider 请求 0 次、费用 USD 0。实际 Git 提交与全量结果见综合报告。
