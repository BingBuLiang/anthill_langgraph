# CA-A Fix-B · 只交接轮知识投影

## 生产链核查

`investigate_structure` 在连续无进展达到阈值或仅剩最后一次模型调用时，向 SDK 提供只含 `handoff` 的工具集。原 `prepare` 统一屏蔽非拓扑工具的暂存反馈，原 `select_working_set(terminal=True)` 又清空活跃窗口。停止触发器只写入审计，模型收到的最终指令和资源字段缺少触发原因及计量时点。

## 变更与边界

- **REPLACE**　`investigate_structure.prepare` 在 SDK 最终请求中呈现 `RETURN_ONLY`、触发器、原因和本次请求扣费前的账本余额。余额在原文准备扫描后取值。`MODEL_BUDGET` 表示最后的模型调用已留给交接；物理读取余额为零时，原生产逻辑仍允许其他合法调查。截止时间耗尽走现有强制停止。
- **DELETE**　移除终止轮清空活跃窗口和统一返回 `NOT_DELIVERED_AT_HANDOFF` 的分支。`EvidenceAccess` 复核暂存反馈和已有原文的权限、版本及适用性，沿现有容量与预算选择窗口。关闭轮每个归档流至多选入一个现有窗口上限（4 KiB）的原文。
- **RETAIN**　保留 `stop_reason` 的退出结果语义及 Host 交接审计。新增可选 `ScopingResult.return_trigger` 记录进入只交接的实际触发器，交接摘要独立保存，既有结果仍可载入。Receipt 沿现有 SDK 确认和 SQLite 保存链写入。
- **INVESTIGATE**　执行了历史终止前缀与原文复现、最后调用重试、授权和时效重查、交接保存及恢复等定向验收。使用当前 Case 配置，较早 Q37 回放的 Case 归档扫描保护余额与历史配置不同。

相对 Fix-A，生产代码增加 84 行、删除 53 行，测试增加 203 行、删除 24 行。`AGENTS.md` 与终止规格同步了只交接约定。

## SDK 与持久化验收

| 归档 | 停止触发器 | SDK 调用余额 | 读取余额 | 原文字节余额 | 最终可见原文 |
| --- | --- | ---: | ---: | ---: | ---: |
| CA-A Run 01 | NO_PROGRESS | 3 | 3 | 22,763 | 1,813 B |
| CA-A Run 02 | NO_PROGRESS | 2 | 3 | 22,763 | 1,813 B |
| CA-A Run 03 | NO_PROGRESS | 3 | 3 | 22,763 | 1,813 B |
| 20261209-121138-Q37 | MODEL_BUDGET | 1 | 0 | 1,450 | 6,633 B，其中 20,589 B 接口表仅携带 4,096 B |

`test_archived_scoping_closing_request` 核验实际 SDK 请求、Host 审计、最终账本和恢复后的 `ScopingResult`。历史大接口表的空字面检索及空邻接反馈均进入 SDK。Run 02 的已交付原文恢复反馈保留 `ALREADY_IN_CONTEXT` 及实际 Receipt。四个关闭轮均未对重复正文计入首次交付字节或新增 Receipt。该用例故意让 Mock 摘要声称预算耗尽，验证 Host 触发器仍准确保存。

`test_closing_workbench_rechecks_current_authority_and_applicability` 核验撤权和版本失效。原有 Handoff 安全用例继续覆盖归档变化、权限边界、模型失败及确认写入。`test_scoping_retry_consumes_the_last_model_call` 核验重试使用最后一次模型调用时进入 MODEL_BUDGET 只交接。

```bash
OPENAI_API_KEY=anthill-free-regression .venv/bin/python \
  .anthill/ctbench/ca-a/free-preflight/guard-sdk-transport.py \
  .anthill/ctbench/ca-a-fix/free/fix-b-http.json -q --tb=short \
  tests/integration/test_ca_a_return_only_projection.py \
  tests/diagnosis/scoping/test_native_controlled.py \
  tests/unit/test_evidence_access.py tests/unit/test_evidence_access_security.py \
  tests/integration/test_scoping_topology_update.py \
  tests/integration/test_initial_scoping_handoff.py \
  tests/integration/test_p4_e4_knowledge_handoff.py \
  tests/integration/test_p3_scoping_execution.py \
  --basetemp=.anthill/ctbench/ca-a-fix/free/fix-b
```

148 项通过，HTTPX 与 HTTPX2 外部尝试各 0 次，真实 Provider 请求 0 次，费用 USD 0。真实模型是否据此生成更准确的交接摘要留待下一轮认知验收。
