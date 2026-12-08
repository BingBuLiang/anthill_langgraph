# Anthill P3 S6-B · 认识图及来源完整性

前置检查点 `4049c72`。真实 Q1 的 Claim 评价保存了 Evidence 依据，图投影只枚举显式 Relation。正式响应另外把直接 Span 与 Claim 的闭包分别保存，直接 Span 不索引同时采用的 Claim，间接来源不保存评价主体的实际 Receipt。真实 Q1 的 HVA 没有调用 `relate`，因此没有已提交的 C → H 关系可供投影。

| 处置 | 实际变化 |
|---|---|
| REPLACE | `cognition_view` 从当前、适用的 Claim 评价投影 E → C 的 `GROUNDS`。同一来源及目标版本的评价投影合并，边记载评价生产者及 Assignment，保留显式关系。Workbench、Graph 查询和 SQLite 恢复与导出复用该投影。 |
| REPLACE | `commit_cognition` 在既有原子提交中记录评价依据与关系所采用的 Receipt。重复提交同样的认识保留原绑定。REPORT 固化自身对所采用 Claim 的来源关联和自己的实际 Receipt。重读 SQLite 后对新映射排序再计算 fingerprint，保持原有报告兼容。 |
| REPLACE | `bind_decision_basis` 从当前 Claim 评价和正式采用的 REPORT 绑定来源。直接 Span 只用 GDA 自身凭据，间接来源用评价或 REPORT 当时的凭据。反向索引使用精确 Span 或 Evidence 身份。仅同一 Observation 的不同摘录不会互连。 |
| RETAIN | 保留三种关系、显式方向性判断、Claim 历史、REPORT 当前性及恢复。HVA Prompt 增加按需连接实质 Claim 与委派目标的提醒。 |

旧记录中有显式 receipt 引用时沿真实交付记录恢复。只有 Span 身份、没有历史引用 Receipt 的旧评价保留空来源凭据。原始历史档案保持只读。

定向验收 **63 passed**，末次来源审计及负例复验 **6 passed**。S5 T2 验证同版评价覆盖、版本改写、REFUTED 的中性来源及恢复。S5 T1/T3 验证已提交 C → H、无依据 Claim 无来源边、REPORT 明确未决。C3 验证 GDA 与 HVA Receipt 独立、同一 Observation 的不同 Span 无错误反向关联、正式采用与导出。其他用例覆盖伪造或失效来源、旧报告资格及事务恢复。表中实现提交见综合报告。

```sh
ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q --tb=short tests/integration/test_p3_s5_verification.py \
  tests/integration/test_c3_report_authority.py tests/integration/test_p4_a_5_epistemic_recovery.py \
  tests/integration/test_p3_diagnostic_response.py --basetemp=.anthill/ctbench/p3-s6-free/s6-b-final
```

末次复验使用前两项测试文件及 `-k 'claim or closure'`，产物位于 `s6-b-audit/`。静态 Ruff F/B020 与 diff 检查通过。SDK 走免费 MockTransport，真实 Provider 请求 0 次，费用 USD 0。
