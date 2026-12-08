# Anthill P2 材料可见性与协作收尾报告

2026-12-08，上海时间。材料可见性整改的基线为 `a977720`，免费回归通过生产 Host、OpenAI SDK 的 MockTransport 和 SQLite 执行。历史核查使用两次 Q1 的结果 JSON、完整 SDK 请求及响应档案和只读 SQLite。本报告也记录了后续三组共六次固定输入 HVA 真实验收，以及 REPORT 准入纠偏的免费回放。 [P2 资源与执行收尾报告](Anthill_P2_Resource_and_Execution_Closure_Report.md)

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
| REPLACE | HVA `agent.py` 的收尾循环及 `verification_runner.py` 的 `prepare_report` | 首组真实验收后，Host 在同批 `look` 触发停滞时跳过未执行的调查动作，资源允许时开放仅含 `report` 的收尾轮。报告独立记录收尾原因和完成度，合法的 `COMPLETED + UNDETERMINED` 可持久化并送达 GDA。 |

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

## 固定输入 HVA 的四次真实验收

两组各运行两次，每次使用独立 Case 和 SQLite。只有 HVA 请求真实 Provider。Scoping 和 GDA 以本地受控响应完成材料入库、Assignment 派发和 REPORT 接收确认。实验范围限于 HVA 的独立调查、收尾与交付。

四次都使用同一个 `PREMISE_ONLY / CONFIRM_MECHANISM` 命题，调查 Vlanif120 上对端 VRRP 通告是否实际到达。起始材料均为 Run03 的 8 份静态回放原文，共 16,102 B。首轮实际 SDK 请求的材料身份、范围、摘要、Goal、授权目标、系统说明、工具及模型参数一致。每次 HVA 均取得该次 Assignment 的 8 份 Receipt，新网络采集额度为 0。模型为 `deepseek-flash`，温度 0，thinking 关闭，每请求最多输出 6,000 token，每轮最多 6 次真实 HTTP 请求。四次的 Provider fingerprint 一致。

| HVA 收尾版本 | 首次外发时间 | HTTP 调用 | 收尾 SDK 工具菜单 | SQLite 最终记录 | GDA 确认收到的内容 | 费用估算（USD） |
| --- | --- | ---: | --- | --- | --- | ---: |
| 修复前第 1 轮 | 16:54:52 | 3 | 停滞后未发出仅含 `report` 的请求 | `BLOCKED / INVESTIGATION_NO_PROGRESS` | 执行状态 | 0.019769172 |
| 修复前第 2 轮 | 16:55:51 | 6 | 预算收尾，仅 `report` | `PARTIAL + UNDETERMINED` | 正式 REPORT | 0.036578196 |
| 修复后第 1 轮 | 17:10:15 | 5 | 停滞收尾，仅 `report` | `FAILED / INVALID_TOOL_ARGUMENTS` | 执行状态 | 0.030020016 |
| 修复后第 2 轮 | 17:11:18 | 6 | 预算收尾，仅 `report` | `PARTIAL / INVALID_TOOL_ARGUMENTS` | 执行状态 | 0.036109068 |

调用均收到 HTTP 200。修复前 9 次调用，费用估算 USD 0.056347368。修复后 11 次调用，费用估算 USD 0.066129084，发送前按峰时最坏情况累计预留 USD 0.3142734，满足两次合计 USD 0.60 的授权上限。四次合计 20 次真实调用，费用估算 USD 0.122476452，仅计这组 HVA 验收。费用根据 Provider 返回的 token 用量和所处时段费率估算。 [DeepSeek 官方费率](https://api-docs.deepseek.com/quick_start/pricing/)

### Wire、SQLite 与稳定性

- **修复前第 1 轮**。第二个 `look` 批次中，第 3 次无增量查询触发停滞。同批第 4 次查询继续执行，HVA 在尚余 3 次调用时结束，GDA 只收到执行状态。
- **修复前第 2 轮**。第 6 次 HVA 请求只开放 `report`。模型在 1,165 字符的理由中说明本地双 Master 状态不足以判断通告是否到达，提交 `UNDETERMINED`。报告以 `PARTIAL` 保存，当时 Host 将预算收尾直接用于完成度映射。同一报告 `REPORT:91ef9a76ae412d31c9314761` 出现在 GDA 的 `0012-request.json`，SQLite 的 `verification_report_delivered` 确认了送达。
- **修复后第 1 轮**。第 3 次无增量查询触发停滞后，SQLite 记录后续子项为 `SKIPPED`。紧接的 `0010-request.json` 记录 `closing_reason=INVESTIGATION_NO_PROGRESS` 与仅含 `report` 的工具菜单，当时还有两次调用。模型尝试提交 `PROVISIONAL`，其 `rationale` 为 1,393 字符，超过 1,200 字符上限。Host 拒绝了这次调用，记录 `ATTEMPT_LIMIT`。
- **修复后第 2 轮**。`0011-request.json` 在最后一次调用给出预算收尾菜单。模型尝试提交 `UNDETERMINED`，省略了 `incomplete`，但 `rationale` 为 1,205 字符，同样超过上限。Host 拒绝了这次调用，记录 `NO_REMAINING_CALLS`。两条超长提交均未取得正式 `report_ref`。

在触发停滞的可比轮次中，修复前后各有一次触发，实际获得仅含 `report` 的请求由 **0/1 到 1/1**。计入预算收尾，两组任一原因触发的仅报告请求分别为 **1/2 和 2/2**。正式 REPORT 交付分别为 **1/2 和 0/2**。修复后两次都停在理由长度校验，尚无真实 `COMPLETED + UNDETERMINED` 交付样本。两次被拒的评价只能记录为提交尝试，稳定性仍无两份已交付评价可供比较。 [修复前验收原档](../.anthill/ctbench/20261208-p2-hva-fixed/HVA_Fixed_Input_Acceptance_Report.md) · [修复后复测原档](../.anthill/ctbench/20261208-p2-hva-fixed-postfix/HVA_Post_Fix_Acceptance_Report.md) · [四轮机器可读对照](../.anthill/ctbench/20261208-p2-hva-fixed-postfix/comparison.json)

## 免费回归与 Git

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
- 两处 HVA 收尾修复后的定向回归为 **78 passed**，全量免费回归为 **1,255 passed、1 skipped**，耗时 139.40 秒。真实 Host、MockTransport 和 SQLite 覆盖了同批停滞、最后一次模型调用的预算收尾，以及显式 `incomplete=true` 的分支。两条收尾路径均验证了合法的 `COMPLETED + UNDETERMINED` 实际送达 GDA。显式未完成的报告仍以 `PARTIAL` 送达。 [收尾集成测试](../tests/integration/test_p2_material_visibility.py#L319)
- 源码及测试提交为 `1280838b599a7614d15da2506d1f5a43d58bf01f`，共 18 个文件，新增 520 行，删除 136 行。
- 材料可见性整改及首组真实 HVA 的运行包 SHA256 为 `833ae00fede7eb9d9ddad8a5f76c7ddd704f3b6c1d9aa2c60b02e2ed611fdc64`。HVA 收尾修复后的真实复测运行包 SHA256 为 `651a08e9ce7dfc399679e76aa4446cc6454fd1c1c9d6bb6690dd86348d035b86`。两者均包含工作区里已有的 repair 文件删除状态。
- 已有用户改动，包括 `AGENTS.md`、`.gitignore`、repair 相关删除及 `docs/archive_gda/`，留在原工作区。实验原档按只读方式核查。

## REPORT 提交接口专项收尾

P1 曾出现 1,226 和 1,208 字符的正式报告提交失败。固定输入 HVA 复测中的 1,393 和 1,205 字符提交遇到同一字段约束。两次复测的首轮材料交付和报告工具菜单均正常。 [P1 历史验收记录](Anthill_P1_Cognitive_Primitives_and_Function_Calling_Implementation_Report.md)

| 处置 | 实施结果 |
| --- | --- |
| REPLACE | `contracts/goals.py` 为 REPORT 专用 `ReportRationale` 设暂行上限 4,096 字符。`ReportVerification` 和 `VerificationReport` 共用同一约束。原生 Schema 直接由提交 DTO 生成，SQLite 复原使用保存 DTO。收尾说明和纠正指令读取同一上限。 |
| RETAIN | `ModelVerificationPlanner.propose_next` 继续复用现有预算、期限和纠偏循环。收尾收到已确认响应且唯一错误为理由过长时，有剩余调用额度可获得一次仅含 `report` 的纠正。理由全文进入正式事件和 GDA 反馈。其他字段上限、引用与版本校验、完整 RCA gate 和总体模型资源限制沿用现有配置。 |
| DEFER | 真实复验待授权。下一轮本地预检对照了固定输入签名，八份材料、Goal、授权、系统说明和模型参数一致。首轮工具 Schema 的差异限于理由长度及说明。 |

免费验收以生产 Host、MockTransport 和 SQLite 确认 1,200、1,205、1,226、1,393、4,096 字符的报告均可原样持久化并送达 GDA。`PROVISIONAL` 和 `COMPLETED + UNDETERMINED` 保留原评价。4,097 字符被拒时，分别覆盖纠正后送达、再次超限以及最后一次调用耗尽额度三条路径。真实 Provider 请求 0 次，费用 USD 0。 [REPORT 边界与纠偏集成测试](../tests/integration/test_p2_material_visibility.py#L322)

定向回归 99 项通过。运行 `OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short` 的完整免费回归为 1,261 项通过、1 项跳过，耗时 134.15 秒。 [全量回归日志](../.anthill/ctbench/20261208-p2-hva-report-4096/full-free-regression.log)

代码及测试提交范围为 6 个文件，新增 194 行，删除 10 行，包含本专项依赖的两处 HVA 收尾修复。下一轮真实验收使用当前工作区准备好的本地入口，需另行授权。每轮最多 6 次请求及 USD 0.30 预留，两轮合计 USD 0.60。入口核对冻结 Wire 与运行包 SHA256 `208cdabfd34f22c581fb5d99160f67f61f2f15c71f0210f3ae6516a3b0e67b1d`。

```sh
runner=.anthill/ctbench/20261208-p2-hva-report-4096/run_fixed_hva.py
.venv/bin/python "$runner" live-1 --live &&
  .venv/bin/python "$runner" live-2 --live
```

### 4,096 字符上限的两轮真实复验

2026-12-08 上海时间。提交 `0b9ff46` 上经授权运行两次，固定 Assignment、八份静态原文、模型参数和调用限额沿用前次。首轮 Wire 命中冻结签名，SQLite 各确认 8 个 HVA Receipt。两轮最终 SDK 请求均只开放 `report`，理由均通过 4,096 字符的参数校验。

| 轮次（首次外发） | 调用 | 收尾原因 | 原生提交 | SQLite 与 GDA 交付 |
| --- | ---: | --- | --- | --- |
| 第 1 轮（17:39:21） | 6 | `BUDGET_EXCEEDED` | `PROVISIONAL`，2,279 字符，8 个合法原文引用 | `COMPLETED + PROVISIONAL`。`REPORT:101b1071be6e89a3b56788c7` 持久化，GDA 的 `0012-request.json` 保留原理由、依据和未决项，`diagnosis:2` 确认送达。 |
| 第 2 轮（17:40:17） | 4 | `INVESTIGATION_NO_PROGRESS` | `UNDETERMINED`，1,734 字符，`basis_refs` 使用裸 raw-cli 目录 ID | Host 准入返回 `EVIDENCE_QUOTE_REQUIRED`。报文发出前还有 3 次额度，失败后还有 2 次。现有收尾分支终止，GDA 只收到执行状态。 |

与 1,200 字符上限下的前两轮复测相比，两组分别有 **0/2 和 2/2** 通过理由长度校验，正式 REPORT 实际交付由 **0/2 到 1/2**。第 1 轮从原生响应到 SQLite 和 GDA Wire 的理由全文一致。第 2 轮失败发生在工具参数校验之后的引用准入。当时的收尾只为单一理由超长提供纠偏，Host 返回 `EVIDENCE_QUOTE_REQUIRED` 后直接结束。尚无真实的 `COMPLETED + UNDETERMINED` 送达样本。 [逐轮 SDK、SQLite 与费用对照](../.anthill/ctbench/20261208-p2-hva-report-4096/comparison.json)

共 10 次真实 HVA 调用，全部 HTTP 200。两轮估算分别为 USD 0.035770980 和 USD 0.023492112，合计 **USD 0.059263092**，峰时最坏预留 USD 0.2812443。各轮最多 6 次真实调用，两轮费用低于 USD 0.60 上限。 [DeepSeek 官方费率](https://api-docs.deepseek.com/quick_start/pricing/)

## REPORT 通用准入纠偏

Run 2 的最终 SDK 请求 `0009-request.json` 在 `context.evidence_catalog[].evidence_id` 与 `context.evidence_access_options.delivered_evidence_refs` 同时列出 8 个裸 raw-cli ID。可引用的 8 个 Span 在 `context.evidence_access_options.delivered_windows[].evidence_ref`，该字段的记录当时含设备与范围，但缺少命令。模型提交的 1,734 字符理由通过参数校验，`basis_refs` 中的 8 个目录 ID 触发 `EVIDENCE_QUOTE_REQUIRED`。发送前有 3 次调用额度，拒绝后有 2 次。SQLite 没有正式报告引用，也没有正式报告送达事件。 [真实 Run 2 请求](../.anthill/ctbench/20261208-p2-hva-report-4096/live-2/sdk/0009-request.json) · [真实 Run 2 响应](../.anthill/ctbench/20261208-p2-hva-report-4096/live-2/sdk/0009-response.json)

- **准入与执行**。Runner 继续校验报告身份、目标、版本和依据。Planner 将可修复的 Host 准入拒绝与原生参数校验接入同一纠偏循环。回复定位到具体字段或数组项，说明错误和修正依据。仅在响应已确认且调用额度、纠偏次数、期限和授权允许时安排一次仅开放 `report` 的纠偏。事务仍由 Runner 保存。调用耗尽或执行条件失效时保留真实状态。
- **引用视图**。裸 raw-cli ID 留在材料目录。收尾请求将已交付且当前适用的 Span 和 Receipt 列在 `delivered_windows`，附设备、命令和精确字节范围，沿用该 Assignment 的实际 Receipt。纠偏可选用这些引用或合法的认识版本。Host 保留模型提交的依据，不代替模型选择证据。REPORT 的 4,096 字符上限沿用原合同。

### Run 2 免费回放

使用生产 Host、OpenAI SDK、MockTransport 和新 SQLite，回放同一固定 Assignment、原始 8 份材料及 Run 2 录制的四组原生响应。仅将录制响应中的观测身份按设备和命令映射到本次数据库。第五组由 Mock 模型把原报告的八个裸 ID 改为本次已交付的 Span，理由、认识评价及未解条件保持原样。

| 观测点 | 最终回放结果 |
| --- | --- |
| `0009` 第一次收尾 | SDK 只开放 `report`。目录仍列出 8 个裸 ID，可引用证据清单中为 0 个裸 ID。8 条已交付窗口均给出命令、Span、Receipt 和范围。原始提交在 `basis_refs[0]` 被拒绝。 |
| `0010` 纠偏请求 | SDK 仍只开放 `report`。实际 Wire 的 `recent_interactions` 给出配对的 `EVIDENCE_QUOTE_REQUIRED` 及本 Assignment 的合法 Receipt。HVA `LLM_CALL` 在初次收尾、纠偏请求和纠偏响应之后依次余 **3 → 2 → 1**。Host 审计记录 `CORRECT_ADMISSION`。 |
| SQLite 与 `0011` GDA 请求 | `REPORT:ec3054d14da0ddfb58d114bb` 为 `COMPLETED + UNDETERMINED`。1,734 字符全文、8 个 Span 和未解条件与纠偏响应一致。SQLite 的 `verification_report_delivered` 确认同一报告在 `diagnosis:2` 实际送达。 |
| 资源与派发 | SQLite 仅有 1 个 Assignment 和起始 8 条观测。HVA 纠偏新增物理读取和原文交付字节均为 0。真实 Provider 请求 0 次，费用 USD 0。 |

[Wire、SQLite 与预算逐项对照](../.anthill/ctbench/20261208-p2-hva-report-admission/wire-sqlite-comparison.json) · [免费回放入口](../.anthill/ctbench/20261208-p2-hva-report-admission/replay_run_2.py) · [回放 SQLite](../.anthill/ctbench/20261208-p2-hva-report-admission/final-replay/state.sqlite3)

### 免费回归与提交

定向回归 **104 项通过**。集成测试覆盖裸 ID、有剩余额度时的纠偏、未交付的 Claim 版本、未交付的反证报告、Host 绑定的目标字段、参数边界和最后一次调用耗尽。回归继续覆盖四值认识、C07、完整 RCA gate、证据资格及事务保护。 [定向回归日志](../.anthill/ctbench/20261208-p2-hva-report-admission/targeted-free-regression.log) · [收尾集成测试](../tests/integration/test_p2_material_visibility.py#L322)

全量运行 `OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short`，**1,266 项通过，1 项跳过**，耗时 150.48 秒。源码与测试提交为 `f19bb39a3655313eda5b79f7477b0ac0746154b9`。 [全量回归日志](../.anthill/ctbench/20261208-p2-hva-report-admission/full-free-regression.log)
