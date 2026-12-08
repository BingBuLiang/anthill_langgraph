# Anthill P2 材料可见性与协作收尾报告

2026-12-08。基线为 `a977720`。本次验收通过生产 Host、OpenAI SDK 的 MockTransport 和 SQLite。真实 Provider 请求 0，费用 USD 0。历史核查使用两次 Q1 的结果 JSON、完整 SDK 请求及响应档案、只读 SQLite，以及上一份资源与执行报告。[P2 资源与执行收尾报告](Anthill_P2_Resource_and_Execution_Closure_Report.md)

## 两次真实 Q1 的事实

逐案按 SDK 请求的角色及工具调用统计。SQLite 的 `diagnosis_events` 与结果 JSON 事件顺序一致，分别为 691 和 1,038 条。通过 SQLite 中的 cognition 提交、观测生产者和预算账本复核。

| 项目 | 15:47 Q1 | 16:01 Q1 |
| --- | ---: | ---: |
| 正式 Hypothesis | 2 | 2 |
| Scoping / GDA / HVA SDK 请求 | 7 / 14 / 0 | 7 / 24 / 0 |
| `verify` 调用 / Assignment / 正式 REPORT | 0 / 0 / 0 | 0 / 0 / 0 |
| `display ospf peer` 的观测生产者 | `diagnosis.general` | `diagnosis.general` |
| `MODEL_RAW_BYTES` 已用 / 剩余 | 36,357 / 94,715 B | 32,501 / 98,571 B |
| 终态 / 停止原因 | `ABSTAINED / NO_PROGRESS` | `ABSTAINED / DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED` |
| 当时的运行包 SHA256 前缀 | `93eb91913819` | `12e2828e94f0` |

两案的预算账本阶段均为 `VERIFICATION`。判断 HVA 是否启动的依据是 Assignment、`verification_started` 和 `diagnosis.verifier` 的实际 SDK 请求。两案均未出现这些记录。

### 原文及报文核对

- 16:01 的八份 Scoping stdout 分别为 2,832、2,830、217、181、3,668、3,668、4,785 和 4,785 B，合计 22,966 B。`0004` 至 `0006` 的 Scoping 请求均只有 8,192 B，包含两份完整 VLAN 输出和一份接口简表的 `[0,856)`。另一份接口简表未上屏，较早完整收到的 VRRP 输出也已退出工作集。`0007` 收尾请求不含正文。
- 15:47 的 `0012-request.json` 和 16:01 的 `0015-request.json` 都包含 OSPF stdout 的完整 `[0,3427)`。用 SDK body SHA256 连接 SQLite 的 `llm_finished`，分别对应 `diagnosis:4` 和 `diagnosis:5`。逐窗检查了 `text`、范围、正文切片摘要和确认的 Receipt。两案各自的后续重投影沿用同一 Receipt 与 3,427 B 正文，当时的 `_active_window` 丢失了 `command` 字段。
- 后续 GDA 在已经有正文的请求后仍重复对同一捕获执行 `look`。16:01 的 `0023-response.json` 明确分析了 OSPF peer 列表和 Vlanif120，说明至少这一轮使用了原文。存档响应未发现明确声称 OSPF 原文本身从未提供的原句。反复查找与命令标签丢失均可复现。标签缺失是否导致模型的行为，需要新的真实认知验收。
- 首次出现 `verify` 的完整 Wire 分别为 15:47 的 `0010` 和 16:01 的 `0026`。两条请求均携带两个带 `@1` 的正式 H、空独立报告引用和可调用的 `verify` schema。前者返回 Claim 和 look，后者返回两个 look。16:01 的候选首次正式提交发生在 `diagnosis:13`。模型选用归档调查的原因无法由档案确定。
- 16:01 的 `diagnosis:8` 和 `diagnosis:17` 都将交付确认后的停滞写成 `TOOL_PROTOCOL / NO_PROGRESS`，消息为 “Delivery did not restore the investigation.”。第二次命中相同的机械错误签名，排入 `DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED` 收尾。`diagnosis:12` 同批提交 hypothesize 和 claim 被拒绝，是独立且真实的 `SINGLE_ACTION_REQUIRED`。

## 源码变更与生产消费者

| 处置 | 文件与符号 | 生产行为 |
| --- | --- | --- |
| REPLACE | `case/evidence_access.py` 的 `ROLE_RAW_TURN_BYTES`、`execute`、`select_working_set` 和 `_active_window` | 三角色工作集上限分别从 8 / 16 / 12 KiB 调为各 32 KiB。省略范围时，Host 验证存档并自动生成至多 4,096 B 的精确窗口，处理跨窗 UTF-8，选材时报告实际范围和遗漏范围。有精确 byte 或 line 选择器时沿用原来的有界访问。重投影保留设备、命令与捕获元数据。 |
| COLLAPSE | `case/orchestration/dynamic_scoping.py`、`turn_admission.py` 和 `verification_runner.py` | Scoping 自动交付、GDA 现有交接及新观测、HVA 授权线索和 CLI 新观测都调用现有 `EvidenceAccess` 和工作集链。HVA 新 CLI 正文在 Assignment 权限复核后以工具结果优先级入选。解除折叠与部分恢复按请求范围检查。 |
| REPLACE | `case/evidence_access.py` 的 `_annotate_window_delivery`，及 `verification_runner.py` / HVA `agent.py` 的恢复结果消费 | 当前可见的正文返回 `ALREADY_IN_CONTEXT` 与实际 Wire 中已有 Receipt。精确子范围可借用覆盖它的现有窗口。发生真实折叠时重新呈现合法原文，沿用已确认的覆盖，HVA 将恢复与可见内容重用区分。 |
| REPLACE | `diagnosis/general_diagnosis/supervisor.py` 的 `run`、`reject`，及 `case/orchestration/turn_admission.py` 的准入及批次回执 | 确认后才发现真实停滞时，对已经收到调查菜单的模型动作记录 `SKIPPED / NO_PROGRESS`，转入已有重规划或终端机会。普通查找仍由既有进度器核算。参数与引用错误保留真实纠偏，资源阻塞和执行失败保留各自的原因，终端准入另记阶段。删去暗示首交接 Read Gate 仍存在的错误说明。 |
| REPLACE | `context_projector.py`、GDA 与 HVA 的 `native_tools.py`、HVA `planner.py` 及角色说明 | 显示具体、可用的 H 版本引用，标识尚未交付可用完整机制独立评价，说明可作为起点的设备及潜在读取操作。Verify schema 说明局部命题与完整机制、独立读权限和可选材料线索。HVA Wire 标明 CLI 列表是示例，每条命令仍交由 Host 核定。收尾说明明确允许基于实际材料提交 `COMPLETED + UNDETERMINED`。 |
| RETAIN | 首次交付覆盖、SQLite 事务、权限与报告准入 | Case `MODEL_RAW_BYTES` 仍为 131,072 B，`LLM_CALL` 与网络读配置保持既有值。24,576 B HVA 原文保护独立于 32 KiB 工作集上限。首次交付仍由可信响应后确认的精确范围扣费。保留独立 REPORT、完整 RCA gate、报告依据闭包、反证交付、角色隔离与撤权保护。 |
| DEFER | 固定输入 HVA 的真实认知验收 | 本次完成软件执行合同验证。真实模型能否自主选择高判别力的 Goal、正确利用完整原文并在限制内形成评价，仍待单独授权。 |

上述变更复用现有工作集、进度器与 Assignment Runner。正式候选、委派选择与最终诊断继续由相应 Agent 决定。覆盖不足的命令回显只能支持其实际范围内的判断。

## SDK Wire 对比与验收

修复前取自已归档的真实 Q1。修复后取自测试捕获的最终 SDK HTTP 请求及相应 SQLite 记录，使用合成材料复现字节形态和控制路径。

| 检查 | 修复前的可观察行为 | 修复后的免费验收 |
| --- | --- | --- |
| Scoping 的八份原文 | 16:01 最多 8,192 B，只有 3 份捕获的窗口同时在场 | 相同八份长度的合成回显在一个 Scoping 请求中送达 22,966 B，10 个合法窗口。正文与归档输入逐字节一致，SQLite 确认了同一组 Receipt。 |
| 4,785 B 完整恢复 | 默认恢复首 4,096 B，历史调用曾手写后续范围 | 一次无范围 `look.restore` 交付 `[0,4785)`。测试让 UTF-8 字符跨内部切点，Host 选择合法边界。重新选择已可见的子范围得到 `ALREADY_IN_CONTEXT` 和原 Receipt。两次新观测扣费各 4,785 B，之后两次投影均为 0。 |
| 最终请求与交付 | OSPF 首次收齐，重投影保留正文但丢命令标签 | 在 Scoping、GDA 和 HVA 直接抓取 SDK 请求，比较 SQLite 的 invocation、Receipt、源摘要、精确范围及 `text` SHA256。CLI 命令沿正文明示；折叠场景保留 `seen=FULL` 与 `visibility=FOLDED` 的区别。 |
| 停滞与纠偏 | 交付失败后对调查动作产生 `TOOL_PROTOCOL / NO_PROGRESS` | 强制工作集压力，合法查询确实尝试交付但未上屏。下一动作按停滞停止，没有机械纠偏记录，终态原因是 `NO_PROGRESS`。 |
| GDA 与 HVA | 两个候选可见，实际未委派 | 同一组候选可由 GDA 主动退出，或仅委派其中一个。正常分支均通过生产 Host 持久化 Assignment。HVA 自选合法但未列为样例的 CLI，获取自身 Receipt；`PROVISIONAL` 与 `UNDETERMINED` 都能以 `COMPLETED` 发表正式 REPORT 并由 GDA 确认收到。拒绝响应的分支保存 `FAILED`，无正式报告。 |

## 回归与 Git

定向执行使用 `OPENAI_API_KEY=anthill-free-regression .venv/bin/pytest -q --tb=short`，覆盖以下文件。

- `tests/integration/test_p2_material_visibility.py`
- `tests/unit/test_evidence_access.py`、`tests/unit/test_evidence_access_security.py`
- `tests/integration/test_p2_resource_execution_closure.py`、`tests/integration/test_runtime_p05.py`
- `tests/diagnosis/scoping/test_native_controlled.py`
- `tests/integration/test_c3_report_authority.py`、`tests/integration/test_p0_c_knowledge_access.py`

联合定向结果为 129 passed。调整 HVA 新观测的选材优先级后，专项文件再次通过 7 项。第一次全量在该调整后中断，最终结果以最后一次完整执行为准。

```sh
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short
```

- 最终全量结果为 **1,252 passed、1 skipped**，耗时 143.11 秒。全量包含 C07 当前完整反证及双端实际交付、完整 RCA gate、版本与角色隔离、权限和预算保护的既有用例。
- 源码及测试提交为 `1280838b599a7614d15da2506d1f5a43d58bf01f`，共 18 个文件，新增 520 行，删除 136 行。
- 本次验证工作树运行包 SHA256 为 `833ae00fede7eb9d9ddad8a5f76c7ddd704f3b6c1d9aa2c60b02e2ed611fdc64`。指纹包含工作区里已有的 repair 文件删除状态。
- 已有用户改动，包括 `AGENTS.md`、`.gitignore`、repair 相关删除及 `docs/archive_gda/`，留在原工作区。实验原档按只读方式核查。
