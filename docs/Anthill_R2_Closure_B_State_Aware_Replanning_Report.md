# R2-Closure B · State-aware Replanning

## 已确认的生产问题

| 档案 | 旧 Replanning | 首次 Settlement | 开放请求的剩余 LLM_CALL | 原文窗口 |
| --- | --- | --- | ---: | ---: |
| 20261209-111337-Q1 | SDK 0014 / diagnosis:6 | SDK 0015 / diagnosis:7 | 21 | 13 |
| 20261209-111656-Q37 | SDK 0013 / diagnosis:5 | SDK 0014 / diagnosis:6 | 22 | 10 |

两次的停滞计数均为 3，H、Goal 和 REPORT 均为零。旧 Trace 两条路径是 “Revise reasoning using applicable delivered evidence or reports.” 和 “Collect a different authorized observation.” 旧 SDK 实际只有 `replanning: true` 和 “The previous rounds made no observable progress. Choose another available action or finish with respond and choose abstain.” 两次该轮均可调用 `hypothesize`，随后一轮的菜单均为 `look`、`respond`。也就是说实际存在一次开放机会，但条件路径只进了 Trace。

## 变更与实际消费者

- REPLACE `DiagnosisContextProjector.replanning_paths` 的通用说法。已交付观测且零 H 时给出有条件的候选外化提示。不以保留 Span 判断是否有材料。已有 H 时按当前读取/材料和委派资源提示判别性验证。已有实际交付、当前适用的认识 REPORT 时提示重新衡量候选。保留有区别的观察和可访问归档路径。
- REPLACE 反馈的消费者。Supervisor 在现有 NO_PROGRESS 机会使用路径，按当次 SDK 工具菜单过滤，并将同一个列表投影到 `investigation_progress.conditional_paths`。Turn Admission 记录实际分发列表。无可执行调查建议时保留 `respond`。现有一次 Replanning、停滞阈值、资源账本、预留结案额度及终态禁令继续生效。
- REPLACE `review_reasoning` 对提出 H 的进展键。旧键是原始提交 JSON，改写理由即可将同一机制和目标当新进展。提交现在按现有机制版本规则折叠空白和目标顺序，以机制和归因对象识别候选增量。成功获准且真正新增的候选重置计数。原有保存和引用合同继续适用。重复候选递增，无效提交依原准入冻结，单纯改理由依原规则不重置。
- RETAIN 开放调查、HVA 独立执行、实际交付与修订，保留合法无 H 收尾。DEFER 自主行动及假设质量的真实验证。

## 定向验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-closure-free/rc-b-http.json -q --tb=short \
  tests/integration/test_r2_closure_replanning.py tests/integration/test_runtime_p05.py \
  tests/integration/test_r2_q37_robustness.py tests/integration/test_r2_evidence_retrieval.py \
  --basetemp=.anthill/ctbench/r2-closure-free/rc-b
```

13 passed。实际请求与 Trace 的路径一致。零 Span 请求可合法登记 H，下一轮记录 `NEW_COMMITTED_KNOWLEDGE`、停滞清零并开放 `verify`。另外两条受控支路分别在有 H、已有 REPORT 时触发对应提示。HVA 独立读取、引用独立 Receipt、写 Claim 与 Relation 并提交 PROVISIONAL。GDA 收到报告、修订并提交 PARTIAL，SQLite 持久化核对通过。无候选支路由同一开放机会进入 SETTLEMENT 并合法 ABSTAIN。重复候选、无效提交和仅改理由的停滞序列为 0、1、2、3，其中无效提交单独记录。既有用例验证资源不足、有限恢复与父级结案保护。外部 HTTP 尝试 0，真实 Provider 请求 0，费用 USD 0。
