# R2-B · Evidence Retrieval Semantics

## 根因与变更

100302 对三份路由回显反复搜索 `114.114`。各搜索覆盖 0–6428、0–6632 或 0–3647 字节，相关十次搜索均无字面匹配。另有真实 Cisco 回显记录 `0.0.0.0/0`。按字面查找 IP 的子串无法检验默认项或前缀包含关系。

- **DELETE** · 空结果的非空窗口缓存前置，以及在结果已由归档内容和版本确认时不必要的第二次扫描。
- **RETAIN** · EvidenceAccess 作用域、版本、分页、失败反馈、精确范围及 restore、归档校验和模型实际调用计费。缓存沿用现有查询记录。正匹配仍要求适用范围在当前工作集可见。
- **REPLACE** · 三个 Agent 共用的 SDK look 说明明确字面规则。空页报告 `matching=literal`、`matches=[]`、实际扫描范围和语义限制。完整零结果确认交付后可复用，即使后续请求折叠窗口。原文 Receipt 与零结果元数据分别处理。

归档搜索由 EvidenceAccess 执行。原始版本、授权和适用性的核验在工具执行及实际反馈投影前运行。ProgressAndStallTracker 仍将零结果视为未推进，模型调用和 EVIDENCE_ACCESS 仍真实计量。变更范围和增删见本报告所在 Git checkpoint 的 `git show --stat`。

## 免费验收

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python scripts/run_r1_guarded_regression.py \
  .anthill/ctbench/r2-free/r2-b-focus-http.json -q --tb=short \
  tests/integration/test_r2_evidence_retrieval.py tests/unit/test_evidence_access.py \
  --basetemp=.anthill/ctbench/r2-free/r2-b-focus
```

定向验收 42 passed。生产 SDK 用例用包含默认项和覆盖前缀的 67 字节回显，实际搜索执行 1 次、复用 3 次。四次工具访问各计 1，搜索后端扫描字节为 67、0、0、0。确认没有生成新增 Receipt，停滞计数递增直至 NO_PROGRESS。单元证据归档测试覆盖未确认反馈、不同主体、撤权、版本变化、查询参数变化、查询范围扩大、换源、分页、采集截断、失败、以及精确恢复。

| GDA search 回放 | 历史执行 / 复用 | R2 执行 / 复用 | 历史 / R2 查询 ARCHIVE_SCAN_BYTES |
| --- | ---: | ---: | ---: |
| 100302 | 13 / 0 | 6 / 7 | 79,022 / 36,195 |
| 101038 | 11 / 0 | 8 / 3 | 177,685 / 129,196 |

四条历史前缀测试在含 R2-B 的联合执行中均通过。查询字节来自相同前缀的 evidence_access 账本；工作集常规原文校验、恢复和其他扫描另计。审计中真实 Provider 请求和费用为零。检索结果语义已验证，真实 Agent 如何使用这项反馈仍待实验。
