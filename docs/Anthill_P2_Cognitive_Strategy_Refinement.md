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
