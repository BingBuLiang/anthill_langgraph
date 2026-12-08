# Anthill P2 GDA 认知策略与 CA3 对照

2026-12-08，上海时间。上轮 CA1 两轮均主动委派，但偏向确认既有解释。CA2 有一轮把缺乏因果依据的命题记为 `SUPPORTED`。CA3 两轮均在真实 HVA 启动前收尾。 [原始六轮分析](Anthill_P2_Cognitive_Collaboration_Acceptance_Plan.md#真实运行与稳定性分析)

## GDA Prompt 差异

| 上轮观察 | 本轮定点调整 |
| --- | --- |
| 委派偏晚或仅为结案 | 用候选解释的关键不确定性决定委派时机。优先委派能检验候选、挑战前提或区分竞争机制的问题，留出理解回复的时间。 |
| Goal 重复确认已知异常 | 比较预期观测、反证及不同回答对后续判断的影响。局部判别条件用 `premise`，候选能否解释症状用 `full_mechanism`。 |
| 从配置事实跳到完整机制 | 分开描述配置、运行状态、协议上可能的机制和事故中的实际因果联系。仅在适用证据建立联系时使用 `SUPPORTED`。 |
| REPORT 读完后缺少明确处置 | 按实际命题、依据、反证和局限来细化、保留、替换候选或转移调查。局部评价用于相应前提。通过 `revise.report_refs` 采用完整机制评价时，使用已交付且当前适用的 REPORT，并提供明确状态。 |
| 过早完整结案或弃权 | 收尾前考虑能显著改善诊断的合法读取或独立验证。完整结论继续要求适用的独立全机制支持。实质缺口已无法继续调查时，通过 `abstain` 说明已建立的事实和未决条件。 |
| `hypothesize` 和 `claim` 合批被拒 | 每次响应至多提交一个认知更新，两类动作分开提交。独立观测和查询按实际菜单组合，`respond` 单独提交。 |

新版在原位置替换、合并段落，保留角色责任、Workbench 原文、Span 和版本引用规则以及拓扑的中性依据。实际 Wire 的 `call_combinations` 和工具 schema 沿用现有合同。 [GDA Prompt](../src/anthill/diagnosis/agents/definitions/diagnosis.md)

### HVA 冻结与备选文字

`verifier.md` 保留原内容，SHA256 为 `c64e7cbecab37a0acc9243fefd6a40d7ce1930177444815ac5d7dc61276e6007`。以下备选说明留待真实 HVA 调查轨迹提供依据。 [HVA Prompt](../src/anthill/diagnosis/agents/definitions/verifier.md)

> Start by reasoning over the material already presented to your assignment. Do not retrieve it again unless a necessary detail is missing. Use `look` to restore or locate relevant archived material, `explore` to inspect network structure, and `observe` to obtain new authorized observations when they can help resolve the assigned proposition.
>
> Independently examine the evidence for the proposition and its plausible alternatives. An observed anomaly may establish a local fact without establishing its causal effect. Do not inherit the diagnosis agent's certainty.
>
> Use `report` as soon as you have a defensible assessment of the assigned proposition, or when further feasible investigation is unlikely to materially change that assessment. Explain what the evidence establishes, what remains uncertain, and why. A completed investigation can legitimately return PROVISIONAL or UNDETERMINED.

## CA3 对照配置

| 设置 | 冻结值 |
| --- | --- |
| 唯一文本变量 | `--gda-prompt baseline` 从 `8e71eeb447d91feb682aa938450cbd8fb22f2398` 读取原 GDA Prompt。`--gda-prompt revised` 使用新版生产 Prompt。两组共用 CTBench 说明拼接及生产 SDK 序列化。 |
| 专项外发额度 | 合计 14、GDA 8、HVA 6。独立重试占用真实外发额度。CLI 参数可收紧配置。 |
| GDA 反馈保留 | 至少 2 次。在 Host 保存首份有正式身份且由 HVA 提交的 REPORT 之前，从 GDA 和总额度中保留。保存后 GDA 可用对应额度，HVA 仍受剩余全局额度及尚未消费的反馈保留约束。 |
| 固定证据 | 同一 Q1 Scoping 交接和两台设备的八份真实历史回显，共 16,102 B。八条读取额度均在初始化用完。后续可消费已有材料、恢复档案并检查已知拓扑。 |
| 运行配置 | `deepseek-flash`，温度 0，thinking 关闭，上下文上限 125,000 token，每次最多输出 6,000 token。生产 Case 36 次模型调用，专项期限 300 秒。工具、授权、Scoping 和 HVA Prompt 在两组一致。 |
| 冻结标识 | 输入 SHA256 为 `e045fa56a504b2d50ee5587d65f2ecc24a30c6a1a5712c26f0bdb4374612f4a0`。运行包 SHA256 为 `e59d0f4aa11c8162d653e9857ecf05fce5b0ae9a9b6e91dcfe2ede00d7c32da7`，对应含既有 repair 文件删除的工作树。 |

首份正式报告保存前，GDA 最多使用 6 次，最后一次仍受生产收尾菜单约束。保留的是报告后可用的外发额度，实际确认交付、适用性、停滞和期限继续由生产 Host 核验。每轮满额按现有峰时公式预留 USD 0.6640032，实际用量以 Provider 返回为准。 [专项入口](../scripts/run_p2_cognitive_acceptance.py) · [CTBench SDK 入口](../scripts/run_ctbench.py)

## 免费验证

原 Prompt 和新 Prompt 各走一次真实 SDK、生产 Host、MockTransport 和独立 SQLite。逐项核对 11 对 SDK 请求，系统文本的差异限于 GDA，Scoping 和 HVA 系统文本、工具 schema 与模型参数一致。原 Prompt 的系统文本也与上轮真实 CA3 首轮实际请求相同。两组均有空 H／Goal 的固定开场、Assignment 启动和正式 REPORT 确认交付。Mock HVA 依次调用 `look` 和 `report`，随后 Mock GDA 提交修订。另用总额度 6、GDA 5、HVA 2 的配置逼近边界，核对正式报告进入 GDA Wire 时恰好还有两次，第一轮可修订，第二轮正常收尾。传输单测覆盖 14 次模拟外发和无正式报告时的额度保护。 [原 Prompt 审计](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/free-baseline/audit.json) · [新 Prompt 审计](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/free-revised/audit.json) · [Wire 对照](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/wire-compare.json) · [反馈额度边界](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/free-feedback-boundary/audit.json)

```sh
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short \
  tests/diagnosis/test_agent_roles.py \
  tests/integration/test_p2_cognitive_acceptance.py \
  tests/integration/test_p2_material_visibility.py \
  tests/integration/test_p2_resource_execution_closure.py \
  tests/integration/test_c3_report_authority.py \
  tests/integration/test_ctbench_runner.py
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short
```

定向回归 **89 项通过**，全量免费回归 **1,282 项通过、1 项跳过**。专项脚本和测试通过 Ruff。CTBench 公共脚本有 3 项已有 Ruff 提示，与基线同类同数。本轮外发 0 次，费用 USD 0。 [定向日志](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/targeted-free-regression.log) · [全量日志](../.anthill/ctbench/20261208-p2-strategy-refinement/confirmed/full-free-regression.log)

## 下一轮真实对照命令

下列命令供获批后单轮执行，每条使用新目录。移除 `--live` 可执行同配置的免费验证。

```sh
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca3 --gda-prompt baseline \
  --ca3-total-calls 14 --ca3-gda-calls 8 --ca3-hva-calls 6 --ca3-feedback-calls 2 \
  --live --run-dir .anthill/ctbench/ca3-strategy-baseline-live-01
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca3 --gda-prompt revised \
  --ca3-total-calls 14 --ca3-gda-calls 8 --ca3-hva-calls 6 --ca3-feedback-calls 2 \
  --live --run-dir .anthill/ctbench/ca3-strategy-revised-live-01
```

按 Wire 和 SQLite 逐轮核对自主 H、Goal 的判别价值、Assignment 启动、HVA 的真实调查、合法 REPORT 保存与交付，以及 GDA 根据实际覆盖修订、维持或更换认识的理由。单独检查局部事实是否被提升为缺乏因果依据的 `SUPPORTED`。独立反馈支持的认知推进、合理保留不确定性和有据收尾均计入验收。免费结果只验证执行链，真实策略效果待对照。

| 实施分类 | 范围 |
| --- | --- |
| REPLACE | 生产 supervisor 读取的 GDA Prompt 定点替换 9 行。 |
| RETAIN | HVA Prompt、工具菜单、权限、引用资格、生产 Case 资源、持久化与 REPORT 权威。 |
| EXTRACT | 实验入口选择 GDA 文本，专项传输复用 Host 的角色调用限制和已保存的 REPORT 记录。两份脚本合计新增 120 行、删除 22 行，集成测试新增 88 行、删除 12 行。 |
| INVESTIGATE／DEFER | 下一轮用真实轨迹检验委派的判别性、因果校准和独立反馈消费。保留 HVA 备选文字，P3 待单独评估。 |

## 两轮真实 CA3 对照

2026-12-08 19:09–19:12（上海时间），在 `ceec0e4` 上按原版、新版顺序各运行一轮。固定输入、运行包指纹、14／8／6 配额、两次反馈保留、首次 GDA 工具 schema 及模型参数一致。收到响应的请求均返回相同的 Provider fingerprint `bc19ba97cbe016479903222bb1578db6`。两轮继续使用固定 Scoping 交接和静态回显。 [请求与 SQLite 对照](../.anthill/ctbench/20261208-p2-ca3-strategy-live/comparison.json)

| GDA Prompt | 真实外发（GDA／HVA） | 首次 H 与 Goal | HVA 与 REPORT | 正式诊断 |
| --- | ---: | --- | --- | --- |
| 原版 | 14（8／6） | 第 2 轮提交 H，第 3 轮接受 `FULL_MECHANISM / CONFIRM_MECHANISM` Goal | 一次真实 Assignment，保存并确认交付 `COMPLETED / FULL_MECHANISM / SUPPORTED`。收到报告后 GDA 提交 `revise`。 | 完整结案请求经多次准入拒绝后耗尽额度。 |
| 新版 | 6（6／0） | 第 3 轮提交 H。随后尝试 `verify`，参数校验拒绝。 | 无已接受 Goal、Assignment 或 REPORT。 | 末轮主动弃权，保留因果未决。 |

### 原版 · 委派、调查和反馈闭环

GDA 对「重复实地址引起双 Master」与「优先级或抢占配置异常」提出了有对照的确认问题。HVA 真实调用 `learn`、`look`、`claim`，最后第 6 次调用提交正式报告。报告有 9 个依据引用，支持两端重复实地址、双 Master 和可见的优先级、抢占配置。HVA 同时声明未观测到通告实际如何被处理。排除优先级和抢占配置这一解释后，通告丢失等竞争机制仍未由材料区分，因此完整机制 `SUPPORTED` 的强度超出了报告已建立的因果联系。 [委派响应](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01/sdk/0006-response.json) · [HVA 报告响应](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01/sdk/0012-response.json)

报告 `REPORT:41f6abadd5dca4500ed6d6f2` 经 SQLite 保存并在 GDA SDK 0013 确认交付。当时 GDA 还可调用 5 次。GDA 随即引用报告，把 H 修订为 `SUPPORTED`。随后四次完整结案尝试分别遇到症状引用、证据引用、把 Claim 当作备选 H 以及再次使用不可用证据引用的问题，最终停止码为 `LLM_CALL_BUDGET_EXHAUSTED`。 [GDA 报告输入](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01/sdk/0013-request.json) · [完整审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-01/audit.json)

### 新版 · 保留因果缺口，委派未通过参数校验

新版先把重复实地址、双 Master 各自记为有原文支撑的 `SUPPORTED` Claim，再单独提交候选 H。它将通告丢失以及优先级或抢占配置纳入候选机制的对照，最后明确保留「实地址重复是否导致双 Master」的未决状态。与原版相比，该次原生委派文本覆盖了更多可能解释，仍以完整机制为问题范围，未把通告到达与收到后处理拆成单独前提。 [局部 Claim](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-01/sdk/0005-response.json) · [弃权理由](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-01/sdk/0009-response.json)

首个可委派请求 SDK 0007 遇到可重试的 `APIConnectionError`，占用一次外发额度，未返回模型响应或用量。重试 SDK 0008 返回了 `verify`，但将 `purpose=distinguish`、`coverage=full_mechanism` 和单个 H 组合提交。回放同一参数到现有 `Verify` 校验器得到 `Distinguishing requires at least two hypothesis references.` 合法的 `distinguish` 使用 `premise` 和至少两个不同的 H。运行时纠偏只显示通用 `value_error`，随后仅剩收尾调用。两次反馈额度继续保留，因为没有正式 REPORT 保存。 [重试响应](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-01/sdk/0008-response.json) · [完整审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-01/audit.json)

### 本次能判断的结果

原版在放宽预算后走完真实协作链，但将尚未区分的机制提升为完整支持，并在结案引用上耗尽预算。新版这一轮更谨慎地区分了局部事实与因果支持，委派却停在工具校验，因此无法测量新版的真实报告消费。每版一个样本，新版还遇到一次连接失败，本次差异无法用于判断 Prompt 改动的稳定收益。

共计 20 次外发尝试，19 次有 HTTP 200 和计费用量。按官方非峰时费率，原版估算 USD 0.038723，新版已返回用量估算 USD 0.015421，合计 **USD 0.054144**。连接失败的一次无用量记录。传输侧累计预留 USD 0.627224。 [用量对照](../.anthill/ctbench/20261208-p2-ca3-strategy-live/comparison.json) · [DeepSeek 官方费率](https://api-docs.deepseek.com/quick_start/pricing/)

## 每版追加三轮稳定性复测

2026-12-08 19:15–19:23（上海时间），在 `ceec0e4` 上按原版、新版交替运行 02–04 轮。证据包、模型参数、14／8／6 调用上限和两次 GDA 反馈保留与首轮一致，收到响应的调用返回同一 Provider fingerprint。下表区分工具调用、Host 接受 Goal、HVA 启动以及 GDA 确认收到 REPORT。 [八轮 Wire 与 SQLite 对照](../.anthill/ctbench/20261208-p2-ca3-strategy-live/stability-comparison.json)

| 追加轮次 | GDA／HVA 外发 | 首次 H／合法 Goal | Assignment／REPORT 确认交付 | 观测 |
| --- | ---: | --- | --- | --- |
| 原版 02 | 7／6 | 4／5 | 1／1 | HVA 的调查范围只有 CORE_SW_01，报告为 `PARTIAL + PROVISIONAL`。GDA 在反馈轮同批提交 `claim` 和 `revise`，被拒后弃权。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-02/audit.json) |
| 新版 02 | 6／0 | 2／无 | 0／0 | 有三轮开放 `verify`，GDA 均继续用 `look` 恢复或搜索材料，最后因 `NO_PROGRESS` 收尾。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-02/audit.json) |
| 原版 03 | 6／0 | 3／无 | 0／0 | `hypothesize` 与 `claim` 合批被拒，后续未委派，将重复实地址造成双 Master 的因果 Claim 标为 `SUPPORTED`，末轮弃权。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-03/audit.json) |
| 新版 03 | 8／6 | 4／5 | 1／1 | 收到 `COMPLETED + PROVISIONAL` 后，GDA 按报告指出的缺口回查两端 VRRP 原文，提交有据的局部事实 Claim，保留 H 为 `UNASSESSED` 并解释因果缺口。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-03/audit.json) · [反馈后的查询响应](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-03/sdk/0015-response.json) |
| 原版 04 | 8／6 | 2／3 | 1／1 | 收到 `COMPLETED + PROVISIONAL` 后，GDA 提交因果 `SUPPORTED` Claim，并引用该报告将 H 修订为 `SUPPORTED`。正式收尾仍承认因果缺口。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-04/audit.json) · [H 修订](../.anthill/ctbench/20261208-p2-ca3-strategy-live/baseline-04/sdk/0016-response.json) |
| 新版 04 | 6／0 | 3／无 | 0／0 | 首次连接失败占用一次外发额度。提交 H 后，GDA 在唯一一次开放 `verify` 的轮次选择 `look`，末轮说明独立验证缺失并弃权。 [审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-04/audit.json) |

合并首轮后，每版四个样本。所有合法 Goal 都是 `FULL_MECHANISM / CONFIRM_MECHANISM`。两个原版 Goal 明确对照了优先级或抢占配置。新版首轮尝试纳入通告丢失，但参数校验未通过。其唯一通过准入的 Goal 仍以「重复实地址是否为唯一原因」为主，没有把通告是否到达和收到后如何处理分别交给 HVA。两版均未稳定产出直接区分这两个因果环节的 Goal。

| 指标（含首轮） | 原版 | 新版 |
| --- | ---: | ---: |
| GDA 提交合法 H | 4／4 | 4／4 |
| 原生响应尝试 `verify` | 3／4 | 2／4 |
| 合法 Goal、真实 HVA 启动、正式 REPORT 确认交付 | 3／4 | 1／4 |
| GDA 在已提交的 Claim 或 H 上将完整因果联系评价为 `SUPPORTED` | 3／4 | 0／4 |
| 完整 RCA 获准 | 0／4 | 0／4 |

在这组固定输入与预算下，原版更常走完委派和交付，但更常高估因果证据。新版四轮都保持因果评价未确认，且有一轮展示了从独立反馈到重新检查材料和有据收尾的完整过程。该轮 HVA 报告对交付范围的表述也需结合 Wire 阅读：两端 `display vrrp verbose` 在 SDK 0012 和 0013 已呈现，并列在收尾请求的已交付窗口中。它们可支持双 Master 等状态事实，仍无法证明通告实际到达或被拒收。 [新版 03 调查 Wire](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-03/sdk/0012-request.json) · [新版 03 报告前 Wire](../.anthill/ctbench/20261208-p2-ca3-strategy-live/revised-03/sdk/0014-request.json)

追加六轮共有 **59 次**外发尝试，其中 56 次返回 HTTP 200 和用量。三次连接失败分别发生在原版 02 的 HVA、新版 03 的 HVA 和新版 04 的 GDA。按返回用量和非峰时费率估算 **USD 0.140740**，未返回用量的尝试未计入。累计预留 USD 1.795798。每版仅四轮，范围选择、工具批次以及连接失败均影响轨迹，结果适用于本组 Q1 实验。 [逐轮成本与执行审计](../.anthill/ctbench/20261208-p2-ca3-strategy-live/stability-comparison.json) · [DeepSeek 官方费率](https://api-docs.deepseek.com/quick_start/pricing/)
