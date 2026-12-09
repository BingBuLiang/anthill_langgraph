# R2-A · Graceful Settlement

## 原始故障

两份历史档案的 SDK、SQLite、归档原文、Task 与预算可读。运行 100302 在 SDK 请求 16（GDA revision 8，模型调用余额 19）因 NO_PROGRESS 进入 SETTLEMENT。运行 101038 在请求 21（revision 5，余额 14）进入同一阶段。上一请求分别携带 16、18 个原文窗口。收尾请求均投影 0 个窗口、0 个保留 Span，菜单仅有 respond，GDA 无 H、Claim 或 REPORT。两次分别出现 5、6 次正式响应拒绝，在 PARTIAL_SUBSTANTIVE_BASIS_REQUIRED 和 EVIDENCE_QUOTE_REQUIRED 之间交替，最终为 STOPPED / DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED。

## 合同与生产消费者

- **DELETE** · GDA 结案清空活跃原文以及只许 respond 的一律限制。收尾关闭自动 handoff 预览和扩展调查。
- **RETAIN** · PARTIAL 的实质依据校验、精确引用及自己的 Receipt，COMPLETE 的独立验证与故障锚点校验，C07/C09/C10、ABSTAIN、SQLite 原子响应及真实 STOPPED/FAILED。现有 PARTIAL 接受零个已选 H，故无需修改 Schema 或准入门槛。
- **REPLACE** · GDA Supervisor 的终态 SDK 菜单和纠偏反馈。Turn Admission 从既有 EvidenceAccess 工作集保留适用且已确认的原文。模型可以直接使用窗口的 span: evidence_ref，原文折叠仍可依法引用。若仍有资源和后续响应机会，SDK 可提供现有 look 的精确 restore，Host 独立拒绝搜索、未交付范围、跨主体材料或不适用原文。恢复遵循已有归档校验和预算。结案触发持续生效，最后一次调用只提交正式响应。

原文窗口由 EvidenceAccess 生成，经实际 SDK 响应确认后由 GDA 和 formal decision admission 消费。限定恢复不继承 Scoping 或 HVA 交付。已有 Span、Claim、REPORT 和决定事务沿原链工作。阶段变更范围及增删见本文件所在 Git checkpoint 的 `git show --stat`。

## 免费验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-free/r2-a-http.json -q --tb=short \
  tests/integration/test_r2_graceful_settlement.py tests/integration/test_p3_diagnostic_response.py \
  tests/integration/test_runtime_p05.py tests/unit/test_evidence_access.py \
  --basetemp=.anthill/ctbench/r2-free/r2-a
```

原始 SDK 动作分别经生产 Host、CTBench 归档回显、MockTransport 和新 SQLite 回放到请求 15、20。每个前缀运行两种明确标记的受控续演。PARTIAL 先验证裸 raw-cli ID 被拒，再调用限定 restore，最后引用当时收到的客户端路由窗口。原文支持「采集时客户端路由表列出 eth0 默认下一跳」，因而可以排除当时缺少客户端默认路由这一局部解释。两条续演均将网关实际转发列为未知。ABSTAIN 只说明当前材料不足以建立故障机制。两种决定都从 SQLite 恢复。定向测试另覆盖跨主体权限、未交付范围、折叠、失效、耗尽、原子提交和 COMPLETE 门槛。

| 前缀 | PARTIAL 总调用 / 物理读 | ABSTAIN 总调用 / 物理读 |
| --- | ---: | ---: |
| 100302 | 18 / 14 | 16 / 14 |
| 101038 | 23 / 12 | 21 / 12 |

定向验收 67 passed。实际 SDK 和 SQLite 位于 `.anthill/ctbench/r2-free/r2-a/`。恢复未扩大 Case 总预算，真实 Provider 请求和费用为零。受控响应验证机械死锁已解除，真实 GDA 的响应选择和诊断价值仍待后续实验。
