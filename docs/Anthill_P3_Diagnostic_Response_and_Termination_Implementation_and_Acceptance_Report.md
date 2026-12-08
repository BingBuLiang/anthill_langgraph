# Anthill P3 诊断响应与终止实施及验收报告

2026-12-08 · 免费工程验收 1305 passed、1 skipped。Q1 三轮真实模型验收中，2 轮收到独立 HVA 报告，1 轮正式结案，0 轮匹配 CTBench 标准答案。真实 Provider 请求共发起 33 次，已记录用量的估算费用为 USD 0.0887。

## 1. 实际基线

| 项目 | 实际值 |
| --- | --- |
| 分支与开工 HEAD | `feat/repair`，`ceec0e4ed7afc1f7727a171d08802f7fd2e600a1` |
| 原诊断协作基线 | `8e71eeb` |
| 开工运行包 SHA256 | `cbb9a46821c9cebdba5fcd364b58c9807b88963899e78aa66973eeabab233d94` |
| 生产 GDA Prompt SHA256 | `48012feeaca10fce31228c591c754d3db916ccf10fd45fec652abad9adf941f6` |
| 生产 HVA Prompt SHA256 | `c64e7cbecab37a0acc9243fefd6a40d7ce1930177444815ac5d7dc61276e6007` |
| 历史 `baseline-01/state.sqlite3` SHA256 | `57a5e2cf32e3c6d8e7cfc18f1d924661eee7272ac0d16e6d5128db640351cab4` |
| 历史 `audit.json` SHA256 | `e47768839ae68d1950d899c8b1ff92386cd8dae4fe7f9c5026b94c75f16a39d9` |
| 历史 `result.json` SHA256 | `60118f0a3d0fdbc9b16c112f7ca87f7fd35d86e8b57ee37e63a85c8074de6f3c` |
| 历史档案指纹 | `527ea1b560ca82bf6e903d33dc6ea704e1ea813cb6900c11e5a14216ef58b494`。覆盖 SDK 0012–0017 的请求和响应及以上三个文件，按相对路径排序，将路径、NUL、各文件 SHA256 二进制值送入 SHA256。 |

开工时工作树有用户的 `.gitignore`、`AGENTS.md`、P2 文档、CA3 脚本与对照测试、生产 GDA Prompt 恢复、旧 Repair 文件删除和 `docs/archive_gda/`。提交以明确文件和独立补丁暂存。两份生产 Prompt 字节与开工一致。历史新版 GDA 对照仍可通过既有 CA3 实验读取。历史 SDK、SQLite、报告 verdict 和结果以只读方式使用。 [P3-0 审查](Anthill_P3_Diagnostic_Response_and_Termination_Reverse_Engineering_Report.md) · [历史 baseline-01](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01)

## 2. 冻结决策与生产消费者

| 决策 | 实施与证据 |
| --- | --- |
| D-P3-1 | SDK 生成唯一的三分支 `respond`。Host 绑定精确 H/Claim 版本、使用实际 GDA 交付核定直接 Span 或实质 Evidence、审计已合法提交的 Claim 依据闭包。落库保留 GDA 原引用、Claim 版本、Observation、Evidence 版本、来源摘要和精确 Span。单一症状绑定 Task 的唯一 ID，多症状显式关联 H。 |
| D-P3-2 | `selected[].anchor` 强制一个主锚点。Host 检查可归因设备及 H 范围，核对同源、内容、原文完整行和对象范围。已配置来源只能作配置锚点。跨对象的联合机制维持首版限制。 |
| D-P3-3 | Case 中的 `DiagnosisResult` 是唯一正式响应权威。完整和局部结果都是 `COMPLETED`，主动弃权是 `ABSTAINED`。无正式结果时输出 `STOPPED` 或 `FAILED`，保存停止记录和调查索引。 |
| D-P3-4 | CTBench 将公开分类及定位字段绑定到 Task 的 `OutputSpec`，通过 Workbench 发送。产品入口在 commit 前调用与 Presenter 共用的评分行校验，通用诊断继续使用通用呈现。研究统计用已提交的 `complete` 计完整 RCA。 |
| D-P3-5 | 前置 Host 校验聚合独立错误及依赖失败的 `unchecked`。沿用 GDA 纠偏额度、寿命与角色上限。SQLite 写入复核 Case、Scope、Topology、Evidence 和报告/认识/交付事件集合。旧权威准入无法越过新反证。 |
| D-P3-6 | 免费案例使用实际 SDK、生产 Host 和 SQLite。历史四轮使用冻结收件记录重建输入，合成正例独立走 Case 生命周期。两类材料分别保留验收口径。 |

[原生工具](../src/anthill/diagnosis/general_diagnosis/native_tools.py) · [结构准入](../src/anthill/case/orchestration/decision_admission.py) · [提交入口](../src/anthill/case/orchestration/turn_admission.py) · [SQLite](../src/anthill/case/sqlite_store.py) · [呈现](../src/anthill/case/presentation.py)

## 3. 工作包与检查点

| 工作包 | 检查点 | 实际处置与免费核验 |
| --- | --- | --- |
| P3-1 | `bcd5bca` | REPLACE 直接引用只查 Evidence 主键的路径。引入带已解析闭包的响应记录，以及单一配置来源和产品输出 DTO。COLLAPSE CTBench 提交和呈现校验。首轮定向 18 passed。10 个文件，+211/−77。 |
| P3-2 | `c538a92` | RETAIN Case CAS、Scope/Topology、Evidence 版本及 C07。REPLACE 两个不同终端写入点，三种正式响应使用同一事务。原生工具、历史读取及 Presenter 对齐。C3 与相关定向 36 passed，原子提交组 7 passed，两个 C07 注入另为 2 passed。16 个文件，+976/−299。 |
| P3-3 | `bc1b500` | DELETE 运行中伪 partial 字典、自动弃权映射及 certainty disclaimer。REPLACE 精确路径聚合、同错计数、关闭阶段反馈及 Case 停止语义。COLLAPSE Session 重复的正式结果字段。原生/回放定向中发现并修复旧 fixture 消费者，聚合纠偏验收通过。42 个文件，+612/−913。 |
| P3-4 | `P3-4: Verify production diagnosis response and document acceptance` | 补齐历史四轮映射回放、停止和回执注入、多症状、多 H、局部 REPORT 及直接 Claim 闭包验收。同步责任规格。最终 Git 对象见本报告所在提交。 |

RETAIN Scoping/GDA/HVA、方式 C、32 KiB 工作集、首次交付记量、HVA 四值评价及 4,096 字符 REPORT 理由保护。DEFER 多主锚点、自动 REPORT 采用、模型调优、真实网络采样和 Repair。

## 4. 新旧 SDK 工具合同

下表从真实 SDK 请求体的 `tools[].function` 提取。旧样本来自历史 0014，新样本来自免费生产 CA3 0011。哈希为按键排序的紧凑 JSON（包括 function 对象）。

| Wire | SHA256 | 分支必填字段 |
| --- | --- | --- |
| 历史 0014 | `460b052ef6b401b7ee93da4e39c370c45c4a1aceb296cea31224ad2d15ba25f1` | complete 的 `selected_hypotheses`、`anchors`、`causal_adequacy`、`explained_symptoms`。abstain 的 `reason`。 |
| 免费 CA3 0011 | `5da5f4d3a8bbe01a8fe30c521d7587ce1ea463ef13aeaadc55cc6cba3711bd03` | complete 的 `summary`、`selected`、`basis`、`explained_symptoms`。partial 的 `summary`、`unresolved`，实质依据由 Host 按直接引用或实际报告核定。abstain 的 `summary`。所有分支都有 `decision`。 |

新 `SelectedMechanism.required` 为 `hypothesis, reports, anchor`。新 `ResponseAnchor.required` 为 `device, object, entry, evidence`。删除了重复的 `hypothesis_ref`、双来源 `evidence_ref / span_ref` 和独立 `contribution` 的 Agent 填写义务。Host 仍保存锚点来源、Evidence 与 Observation、配置版本和实体范围。完整响应保留所选 REPORT 的指纹与显式采用关系。Case 持久化统一提议、绑定、native invocation/tool_call_id 和 digest。Partial 保存所给出的局部认识、依据、限制和未解条件。Abstain 保存 GDA 原因与可选限制或后续方向。

新 Wire 此外带 `OutputSpec.fault_reasons_by_locator`。例如 `interface IP error` 要求端口，`blackhole route` 要求目的 IP。相同类别若允许两个位置，要求恰好提供一个对应位置。 [历史 SDK](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01/sdk/0014-request.json) · [免费 SDK](../.anthill/ctbench/20261208-p3-free-acceptance/ca3-sdk-final/sdk/0011-request.json)

## 5. baseline-01 四轮回放

保留正式 `REPORT:41f6abadd5dca4500ed6d6f2` 及 `hyp:c9cf244a6ab25b92bcae1b483acd56f7`。回放从历史 SQLite 的分轮确认事件恢复认知、报告和 GDA 实际收件，逐轮使用已封存的用户消息、历史工具实参与交付事实。测试夹具将原锚点的同一条目和已交付 Span 映射到单来源。单症状只收到旧 ID 时使用历史动作中 Agent 自己写的因果贡献。保留空的分类字段、错误备选和原 REPORT。目标调用经 OpenAI SDK MockTransport、原生 binder 和生产 Host 响应准入执行。该边界回放复用了已有权威历史，未从 Case 初始化重新演出前十三轮。

| SDK | 原始拒绝 | 目标合同的聚合结果 | unchecked |
| --- | --- | --- | --- |
| 0014 | 症状字段使用叙述代替 ID | 单症状自动绑定成功。分类缺失，备选自指。 | 空 |
| 0015 | 六个 Span 中首项因 Evidence 主键直查失败 | 六个 Span 通过。分类缺失，备选自指。 | 空 |
| 0016 | Claim 冒充 Hypothesis | 备选 H 类型错误与分类缺失同轮反馈，合法依据通过。 | 空 |
| 0017 | 折叠后同一合法 Span 仍被当 Evidence 主键 | 六个 Span 保有实际交付资格。分类缺失，备选自指。 | 空 |

四次映射均为 `RECOVERABLE_ERROR`，均未提交正式响应。历史报告层工程资格可通过，但现有因果材料只建立重复实地址及双 Master，未区分 VRRP 通告未到达与抵达后未接受。任何完整 RCA 的科学验收仍需相应因果依据。旧 Case 的历史 `ABSTAINED` 保留在原 JSON 和 SQLite，恢复视图按无正式响应显示 `STOPPED`。 [回放逐轮错误及 SHA256](../.anthill/ctbench/20261208-p3-free-acceptance/historical-contract-replay.xml) · [回放测试](../tests/integration/test_p3_recorded_response.py)

## 6. 正例、负例与预算

- `test_native_report_controls_complete_rca` 通过生产 Assignment、HVA 独立报告、实际交付和显式采用验证合成配置机制。Claim 闭包用例追溯精确 Claim、原始来源与 Span。聚合用例同轮发现错 H、定位、类型、症状和 CTBench 分类，标记依赖 H 的检查为 `unchecked`。一次纠正提交得到 `CE;10.10.10.1;import-policy`，维持一次委派。不创建新的网络读取。
- `test_two_selected_mechanisms_each_require_an_independent_report` 分别验证合成的路由过滤与邻居关闭。首个响应缺第二份独立报告被拒。两份独立报告到达后，两个症状各有显式解释与所选机制引用，每个 H 保存一个主锚点。
- `test_partial_without_hypothesis_has_authoritative_span` 记录配置事实和因果缺口，成功恢复无 H 的正式 partial。`partial_report` 用例采用真实交付的前提级 PROVISIONAL 报告。无实质依据的空泛 partial 被拒，未决报告不会自动取得完整资格。
- `test_formal_abstain_commit_and_recovery` 支持无 H、Evidence 或 REPORT 的正式主动弃权。Role 上限、Case 额度、期限、停滞、机械重试、取消和 Provider 故障独立核验。终端预算/停滞用例验证最初触发与后续机械退出原因分别保留。资源耗尽用例预先结算 fixture 中的 Scope Pivot，沿用生产预算账本和关闭判据。
- 覆盖现有范围、权限、错类型、撤权、过期、来源不匹配、无合法独立报告、反证、旧机制及错误评分字段。评测区分 `diagnostic_decision` 与 Case 状态。边界场景由合成输入和可审计故障注入提供。

[SDK 与恢复测试](../tests/integration/test_p3_diagnostic_response.py) · [完整准入矩阵](../tests/integration/test_c3_report_authority.py) · [CTBench 产品入口](../scripts/run_ctbench.py)

- `test_joint_attribution_can_remain_partial` 保存一个联合机制及明确的定位限制，保留真实 Span 与 H 版本，未人为拆分候选。

## 7. C07 临界区与原子恢复

| 场景 | 注入位置及结果 |
| --- | --- |
| T-X10 | 两个真实 SDK HVA Assignment。完整反证保存后只在 GDA Wire 留 ref，支持 HVA 实际取得并复核反证。GDA 缺反证正文时 `RCA_CONTESTED_MECHANISM`，完整响应未写入。 |
| T-X11 | 延迟第二个合法 Assignment 的真实反证保存，在 `admit_response` 已通过之后调用其原有提交处理。最终事务看到权威 REPORT 事件已变，返回 `DECISION_REPORT_OR_COGNITION_AUTHORITY_CHANGED`，没有完整结果写入。 |
| 版本变化与回滚 | 测试在模型响应前改变 Case/Evidence 权威，旧响应被拒。故障注入在 SQLite 写正式 Case 和审计后、事务结束前抛出异常，确认回滚两者。 |
| 丢回执、未知提交、同一动作重放 | 在 SQLite 提交后丢确认，按 Case 内动作身份重新读出同一结果。核验读也失败时返回 `DIAGNOSIS_COMMIT_UNCONFIRMED`，不再发起写入。后续只读恢复发现唯一提交。同一动作重复进入 Host 不增加正式结果。 |
| 取消、Presenter、停止审计 | 提交前取消保留 STOPPED 和空正式结果。Presenter 或后置停止事件故障不覆盖已确认的响应。CLI 图导出可从正式动作恢复结案检查点。 |

## 8. 消费者、回归与复验

CLI 输出 `diagnostic_decision` 和 `termination`，恢复及图导出继续读 SQLite 和有明确身份的正式动作。正式结果与 `investigation_snapshot` 分离。CTBench 只发送完整诊断评分行，局部诊断仍留在结果 JSON。API `CaseRunResult` 与历史只读恢复分别表达当前 Case 状态和正式决定。免费 CA3 走生产 CTBench 入口，实际 SDK 请求 11 次，1 次 Assignment 启动、1 次报告交付和 1 次正式主动弃权。CLI `resume --diagnosis` 和 `resume --export-graphs` 均成功回读该响应。 [免费 CA3 审计](../.anthill/ctbench/20261208-p3-free-acceptance/ca3-sdk-final/audit.json) · [CLI 回读](../.anthill/ctbench/20261208-p3-free-acceptance/cli-resume.json)

历史双来源/重复 H ID 接口断言已迁移到新 SDK 参数和真实规范化锚点测试。旧 certainty disclaimer 测试删除，原先保护的预算、权限与错误事实由正式动作和停止记录矩阵承接。历史脚本只迁移响应参数和统计字段。用户对 P2 实验、GDA 原版恢复、旧 Repair 文件删除、`.gitignore` 和 `docs/archive_gda/` 的修改留在工作树。日志、证据与历史归档均保留在本地。04、05 和跨规格一致性文档原先由仓库忽略。本次在工作区定点同步，保留既有跟踪策略。03、AGENTS 的 P3 变更和本报告纳入检查点。 [03 原语](Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md) · [04 协作](Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md) · [05 终止](Anthill_Diagnostic_Response_and_Termination_Specification.md) · [跨规格审计](Anthill_Harness_Cross_Specification_Consistency_Audit_Report.md)

发布回归使用 `OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short`（临时 `--basetemp`），1305 passed、1 skipped，用时 260.43 秒。唯一跳过项是已有的真实 Containerlab 发现测试。最后一次定向回归 31 passed，四轮历史回放全部执行。前一次全量出现两条停止契约失败，分别修复关闭触发保持和资源耗尽夹具后，重新运行发布全量。相关文件的 Ruff `F,B020`、Python 编译和 Git whitespace 检查通过。完整项目 Ruff 规则仍报告行宽、导入排序等问题，本轮没有做全仓格式化。 [发布全量日志](../.anthill/ctbench/20261208-p3-free-acceptance/release-free-regression.log) · [最后定向日志](../.anthill/ctbench/20261208-p3-free-acceptance/final-directed.log)

## 9. Q1 三轮真实模型验收

### 9.1 实际运行配置

2026-12-08 依次运行三个独立 Case。每轮使用相同的固定 Q1 归档，初始 Scoping 沿用冻结动作及 PARTIAL 交接，网络读取来自八份只读归档材料。GDA 与实际派发的 HVA 调用真实 DeepSeek API，按生产 Host、SDK 和 SQLite 路径运行。每轮使用 `deepseek-flash`、温度 0、thinking 关闭、300 秒期限。请求组合上限 14 次，GDA 上限 8 次、HVA 上限 6 次，并保护 2 次 GDA 报告反馈机会。

| 冻结项 | 三轮共同值 |
| --- | --- |
| Q1 固定输入 SHA256 | `e045fa56a504b2d50ee5587d65f2ecc24a30c6a1a5712c26f0bdb4374612f4a0` |
| 运行包 SHA256 | `279a3b4b45180356fc05161672e69f596f9bdb3c6d02884262e0d8ecbbd4028c` |
| Git HEAD | `d3ddbd69027dd76242a3050429938261be3830e1`。三轮均记录 `dirty=true`、`environment_reproducible=false`，复核时以实际包与 Wire 指纹为准。 |
| GDA SDK System SHA256 | `81994cd8bd1b76ff6c3dfef2f835eee5b7562563f470b156d1b8d4c87973df5c` |
| Provider 返回的模型指纹 | `bc19ba97cbe016479903222bb1578db6` |

三轮均使用以下命令，仅将 `--run-dir` 依次换成同一实验目录的 `run-01`、`run-02`、`run-03`。

```sh
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca3 \
  --gda-prompt baseline \
  --expected-runtime-sha256 279a3b4b45180356fc05161672e69f596f9bdb3c6d02884262e0d8ecbbd4028c \
  --run-dir .anthill/ctbench/20261208-p3-ca3-live.m55RcP/run-01 \
  --ca3-total-calls 14 --ca3-gda-calls 8 --ca3-hva-calls 6 --ca3-feedback-calls 2 --live
```

### 9.2 Agent 行为、结案与停止

三轮 GDA 均在第 3 轮提交假设。第 1、3 轮均在 GDA 第 4 轮发起 `verify`，各实际启动一次 HVA Assignment。HVA 各提交一份覆盖完整机制的独立报告，执行结果为 `COMPLETED`，评价为 `SUPPORTED`。两份报告分别保存并实际交付各自 GDA。GDA 各在 `revise` 中采用已收到的 REPORT，将假设综合评价修订为 `SUPPORTED`。

| 运行 | 真实请求（GDA / HVA） | GDA 正式响应尝试及结果 | Case 终态 |
| --- | ---: | --- | --- |
| [run-01](../.anthill/ctbench/20261208-p3-ca3-live.m55RcP/run-01/audit.json) | 13（7 / 6） | SDK 0015 将 REPORT 放入 `basis`，并用症状叙述填写症状 ID，Host 聚合返回三项错误。SDK 0016 修正引用和 `symptom-1` 绑定后获准提交 `complete`。 | `COMPLETED`，持久化正式完整响应 |
| [run-02](../.anthill/ctbench/20261208-p3-ca3-live.m55RcP/run-02/audit.json) | 6（6 / 0） | GDA 通过自身调查将假设修订为 `SUPPORTED`。SDK 提供过 `verify`，GDA 未派发 HVA。SDK 0009 的 `complete` 因配置锚点来源错误、缺少独立 HVA 报告和症状绑定错误被拒。 | `STOPPED`，`GDA_ROLE_CALL_LIMIT`，无正式响应 |
| [run-03](../.anthill/ctbench/20261208-p3-ca3-live.m55RcP/run-03/audit.json) | 14（8 / 6） | SDK 0015 同时提交了错误的直接依据类型与症状 ID。0016 改用 `interface IP error`，但缺 `fault_port`。0017 补齐 `Vlanif120`，同时再次将 REPORT 填进 `basis` 并用症状叙述填写 ID。三次 `complete` 均被拒。 | `STOPPED`，`GDA_ROLE_CALL_LIMIT`，无正式响应 |

第 1、3 轮反复出现的结案错误为 `DIAGNOSIS_BASIS_WRONG_TYPE`、`RCA_INVALID_SYMPTOM`、`RCA_UNEXPLAINED_SYMPTOMS`。第 2 轮同时触发 `CONFIGURATION_ANCHOR_WRONG_SOURCE` 和 `RCA_INDEPENDENT_HVA_REPORT_REQUIRED`。第 3 轮的缺端口错误为 `CTBENCH_ANSWER_FIELDS`，路径是 `selected[0].anchor.fault_port`。两轮停止均保留 `LLM_LAST_CALL` 触发与实际停止原因。三轮均未提交正式 `partial` 或 `abstain`。逐轮 `result.json` 的 Case 状态及正式响应与 SQLite 回读一致。

### 9.3 诊断质量与费用

- **完整响应链路 1/3。** 第 1 轮实际走通自主假设、委派、独立报告交付、GDA 修订、结案纠偏与正式结果持久化。第 3 轮复现到报告采用和认识修订，正式响应仍受字段错误阻塞。
- **CTBench 答案匹配 0/3。** 第 1 轮的配置锚点指向 `CORE_SW_01` 的 `interface Vlanif120 / ip address 10.1.120.253 255.255.255.0`，正式输出为 `CORE_SW_01;10.1.120.253;loopback IP configuration conflict`。预期是 `Core_SW_01;Vlanif120;interface IP error`。按本地标准答案对评分字段去首尾空白、忽略大小写后逐项比对，设备匹配，定位字段与故障类别均不匹配。第 2、3 轮无评分行。 [第 1 轮正式结果](../.anthill/ctbench/20261208-p3-ca3-live.m55RcP/run-01/result.json) · [Q1 标准答案](../CTBench_question/q1_full_question_information.json)
- **因果覆盖。** 归档配置与状态支持两台设备的 Vlanif120 实地址均为 `10.1.120.253/24`，且 VRID 6 均为 Master。第 1、3 轮 HVA 都记录了缺少报文级证据，无法直接确认 VRRP 通告是未到达还是到达后未被接受。第 3 轮 HVA 另将其他 VLAN 实地址的完整对照列为未决。第 1 轮获准的 GDA 响应未在 `unresolved` 或 `limitations` 保留报文级缺口。正式准入、CTBench 匹配和因果证据覆盖应分别核验。
- **实际用量。** 三轮共发起 33 次 Provider 请求，32 次返回 HTTP 200。第 3 轮有一次发起后未记到 HTTP 状态和用量。按已记用量及 DeepSeek Flash 闲时单价估算，三轮分别为 USD 0.036520、0.017563、0.034571，合计 USD 0.088654。 [三轮汇总及用量](../.anthill/ctbench/20261208-p3-ca3-live.m55RcP/stability-summary.json) · [DeepSeek 定价](https://api-docs.deepseek.com/quick_start/pricing/)

## 10. 最终登记与仍待验证

- **最终工作树运行包 SHA256** `279a3b4b45180356fc05161672e69f596f9bdb3c6d02884262e0d8ecbbd4028c`。包含开工已有工作区恢复与删除。Git HEAD 与工作区包分别记录。
- **免费工程回归** 1305 passed、1 skipped。该批回归真实 Provider 请求 0 次。
- **真实模型验收** Q1 三轮已执行，实测正式 `complete` 1/3、CTBench 答案匹配 0/3。稳定的正确完整 RCA，以及真实模型在因果依据不足时提交合法 `partial` 的行为，仍待验证。
- **独立真实正例。** 仍缺具备完整可核查因果链、已核准的固定真实材料。取得已授权输入后使用现有 `scripts/run_ctbench.py <已核准题目 JSON> --archive-sdk --model <已核准模型>` 入口。实验须事先冻结只读材料、有效反证、地面真值、模型与预算，逐项核对结案及恢复。
- **其他未闭合项。** 尚未从 Case 初始化完整重演 baseline-01 的全部历史动作。故障注入覆盖一次核验读取失败，永久数据库失联时须在底层恢复后才能确认正式结果。
