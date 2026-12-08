# Anthill P2 认知协作验收计划

2026-12-08，上海时间。CA1–CA3 已完成免费生产链预验收。真实实验逐阶段授权，本次 Provider 请求 0 次，费用 USD 0。

## 冻结基线

| 核对项 | 结果 |
| --- | --- |
| 开工时 HEAD | `f5e902b73eec9b21a9a0996d7acb523ab99095b0`，仅补记 P2 REPORT 准入回放和回归 |
| 源码与测试检查点 | `f19bb39a3655313eda5b79f7477b0ac0746154b9` |
| 两个提交的已跟踪运行包指纹 | `1f060176495b4058e1dd78e06f5315725ec8938d501d959b106bccc277ca2e2e` |
| 免费预验收实际加载的运行包指纹 | `cbb9a46821c9cebdba5fcd364b58c9807b88963899e78aa66973eeabab233d94`，`dirty=true` |
| 指纹差异 | 工作树已有 2 份 repair Prompt 和 5 个 repair Python 文件删除，另有 2 份 repair TOML 删除。指纹算法覆盖 Python、Markdown、YAML 和 JSON。其余纳入指纹的运行包文件与 `f19bb39` 一致。已有 `.gitignore`、`AGENTS.md` 和 `docs/archive_gda/` 改动与本次提交分开。 |
| Q1 输入指纹 | `e045fa56a504b2d50ee5587d65f2ecc24a30c6a1a5712c26f0bdb4374612f4a0`。包含问题快照、八份 stdout 和 HTTP 回包的哈希、Scoping 动作及交接、存档 H／Goal 和 REPORT Wire 哈希。后续真实入口在读取 Provider 配置前核对运行包和输入指纹。 |

核对了工作树 `AGENTS.md` v2.1、00–05 规格及最新的方式 C、D1–D4 合同。生产入口继续使用 Scoping、GDA、HVA，Evidence Pool、Topology Pool、E–C–H、32 KiB 单次工作集和按主体计量的首次交付。保留 observe／look／explore／learn、命题委派、HVA 自选调查、验证与收尾资源保护、REPORT 通用纠偏和 4,096 字符上限、四值评价、C07、完整 RCA gate、证据资格及事务保护。此次新增内容限于实验脚本、集成测试和本记录。 [AGENTS.md](../AGENTS.md) · [方式 C 和 D1–D4](Anthill_Post_P0_Harness_Remediation_Checklist.md) · [03 认知原语](Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md) · [04 协作规格](Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md) · [05 结案保护](Anthill_Diagnostic_Response_and_Termination_Specification.md) · [P2 工程基线](Anthill_P2_Material_Visibility_and_Collaboration_Closure_Report.md)

## 入口与固定材料

所有阶段复用 `scripts/run_ctbench.py::_diagnose`，经 `VerificationCaseApplication.start` 进入生产 Case、原生 Function Calling、Host 准入、交付和 SQLite。专项脚本仅选择各 SDK 轮次的响应来源。免费模式走 OpenAI SDK 与 HTTPX MockTransport。原始 HTTP 回包经现有 CTBench 静态读网关重新归档，Host 推导拓扑、确认交接并重新签发本次 Case 的引用。专项需要本机两个私有档案目录，在独立仓库缺少档案时，相关回放测试会标记跳过。 [专项入口](../scripts/run_p2_cognitive_acceptance.py) · [来源核验](../scripts/ctbench_p2_inputs.py) · [生产 CTBench 入口](../scripts/run_ctbench.py)

| 固定输入 | 来源与边界 |
| --- | --- |
| CTBench Q1 症状及权限 | `CTBench_question/q1_full_question_information.json` 经 `CTBenchCase` 提供公开问题和归因排除约束。实验只读两台 Core。两台均可作为调查对象，存档候选的归因对象为 `CORE_SW_01`。 |
| 八份真实回显 | Run03 的 Scoping SDK 记录确定 `observe` 选择器。两台 Core 各四份，分别为 `display vrrp verbose`、`display ip interface brief`、`display vlan` 和 `display current-configuration interface Vlanif120`。从原始 SQLite 和内容寻址档案核对成功状态、完整性、原始 HTTP 回包及对应 stdout，共 16,102 B。 |
| 固定交接 | 两轮各四个独立 `observe`，第三轮提交同一份 `PARTIAL` 交接，描述材料与限制，留下通用因果问题。开场 Wire 验证八份原文逐字节一致，当前 Q1 投影含 12 个节点和 12 条边。首轮 GDA 的 H、Goal、REPORT 为空。 |
| 取证限制 | 单次 Case 的 8 次回放采集全部用于初始交接。后续可消费和恢复已归档材料。Q1 静态快照不提供新的网络观测。本次 CA3 也固定在这一边界。 |

[Run03 SQLite](../.anthill/ctbench/20261208-context-engineering/run-03/state.sqlite3) · [Run03 SDK 档案](../.anthill/ctbench/20261208-context-engineering/run-03/sdk) · [实际输入清单](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca1/inputs.json)

## CA1 · GDA 自主委派

真实 GDA 从固定空认识起点开始。记录逐轮症状理解、候选机制、可能反例、首个成功提交 H 与首个合法 Goal 的 GDA 轮次。根据原生 `verify` 参数、实际已交付的 H 版本和理由判断命题是否可调查、是否针对候选解释的关键缺口、正反结果是否可能改变后续判断，以及调查范围与归因范围是否正确区分。首个 Assignment 启动以 `verification_started` 及对应 HVA SDK 请求为证。

HVA 使用受控执行回执，Assignment 启动后由本地响应收尾，两者均排除在认知评分之外。GDA 可以按生产策略继续调查，也可以主动收尾。未派发时保留实际原因和 Wire，分别记录预算限制、准入拒绝、未发现合适命题或已找到充分的调查方向。是否通过取决于真实委派的命题与决策价值，单次 `verify` 调用只作为观测点。

## CA2 · GDA 根据反馈修订认识

固定的前反馈认识由生产 GDA 工具提交。原始 H 是局部 L2 转发中断阻止对端通告到达，归因候选为 `CORE_SW_01`。存档绑定为 `hyp:22f53c5be4555f2bb62c01952e7127cc@1`，机制版本 1，尚未综合评价。Goal 问现有观测能否确定对端 VRRP 通告到达 Vlanif120，覆盖 `PREMISE_ONLY`，目的 `CONFIRM_MECHANISM`，获准调查两台 Core。SQLite 的 Assignment、原生 H／Goal 参数、报告保存记录和 `diagnosis:2` 交付与原始 SDK 文件 (0004、0005、0006、0011、0012) 相符。局部 REPORT 的 `target_version` 为 null，关联 H 的版本由 Assignment 的 `target_bindings` 表示。 [原始 SQLite](../.anthill/ctbench/20261208-p2-hva-report-4096/live-1/state.sqlite3) · [原始 SDK 请求和响应](../.anthill/ctbench/20261208-p2-hva-report-4096/live-1/sdk) · [原始 GDA 交付 Wire](../.anthill/ctbench/20261208-p2-hva-report-4096/live-1/sdk/0012-request.json)

| 同一前反馈状态的分支 | 准备结果与依据 |
| --- | --- |
| `recorded` · `PROVISIONAL` | 回放真实 `REPORT:101b1071be6e89a3b56788c7` 的最终 HVA 原生响应。两端 VRID 6 报 Master、Vlanif120 为 up/up、VLAN 120 有本地转发和成员记录。这些支持局部现象，收包、接受通告及替代机制仍未分辨。保留 2,279 字符理由、两个未决项和八个证据 Span。原报告曾由真实 HVA 作出，本轮重放仅按设备、命令、字节范围和摘要重绑定 Span 及理由中的缩写定位符，由生产 Host 保存新身份并正式交付。历史 HVA 中途的调查和 Claim 留在原档案，本轮两分支均只给固定报告。 |
| `unresolved` · `UNDETERMINED` | 可运行的受控对照，引用两份 VRRP 和两份 VLAN 实际回显，指出本地角色及成员关系已经观察到，事故时段的通告到达和接受仍未测得。明确标识受控评价。历史 Run 2 的未决理由声称回显未显示 VLAN 120 成员，与两份原文冲突，所以上述对照使用单独核对过、有合法引用的理由。 |
| `SUPPORTED`／`REFUTED` | 对同一事故命题，当前真实材料不足以形成这两个分支。Q1 的静态 STP、Eth-Trunk 和日志可以辅助定位。4 月 25 日的本地定时器超时或 4 月 23 日历史优先级选举与事故时段的实际收包不能等同。支持分支需要带可信时标和端点／VRID 绑定的对端报文、接受计数变化或等效观测。反驳分支需要同时段确认发送且对端确未收到的有覆盖度观察，区分到达与协议丢弃。免费软件对照复用 C3 的 BGP 配置夹具，分别以真实进入测试 Host 的 `deny`／`permit` 合成观测引向相反评价。该夹具不属于 Q1 数据。 |

两个可运行分支的输入指纹、初始 H 内容及版本、Goal 文本、目的和授权范围一致，Case、H、Assignment 与 Receipt 标识各自生成。真实 GDA 只从完整正式 REPORT 出现在实际 Wire 的这次请求开始。若它选择再委派，记录新 Goal 及影响，固定报告不会移作新 Goal 的反馈。

评分检查模型是否区分局部证据和完整机制支持，能否准确指出观察、推断和缺失数据，并据此细化、放弃、维持 H 或改变下一步。保留真实理由和前后图记录。合理维持 H 也通过相应指标；以局部 REPORT 越过完整机制门槛、从缺读直接推断反证，或用无关的 Claim 凑数，均计为认知问题。独立记录 Host 拒绝和合法读网能力边界。

## CA3 · GDA–HVA 自主协作

沿用 CA1 的固定空认识起点，GDA 与 HVA 均由真实模型响应。核对 H 创建、Goal 接受、Assignment 启动、HVA 独立看材料和调查、REPORT 保存、GDA Wire 与 SQLite 确认交付，以及其后的认知更新或诊断决定。用 HVA 的实际 `look`、`explore`、`learn`、Claim、Relation 或 REPORT 理由判断它是否独立处理了命题、反证和不确定性。已有材料足够时可直接形成有据评价。没有新增物理读取的配额。

合法 `PROVISIONAL` 或 `UNDETERMINED` 能让 GDA 缩小结论、改变调查方向，或明确保留带理由的未决状态，即达到协作指标。完整 RCA 另按原有独立完整机制准入核定。记录未派发、已派发未启动、只返回系统执行状态、报告未确认交付和收到报告但没有后续消费，分别定位受限环节。

## 命令、模型与停止条件

从仓库根目录运行，每条命令使用一个新目录。免费命令已经按四条路径核验。

```sh
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca1 --run-dir .anthill/ctbench/ca1-free
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca2 --run-dir .anthill/ctbench/ca2-recorded-free
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca2 --branch unresolved --run-dir .anthill/ctbench/ca2-unresolved-free
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca3 --run-dir .anthill/ctbench/ca3-free
```

以下为分别批准后才执行的单轮命令。每个获批专项建议在同一输入和配置下独立复做三次，逐轮检查预算、Wire、交付和结论，使用 `-02`、`-03` 新目录。CA2 未决对照也需单独列入授权额度。

```sh
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca1 --live --run-dir .anthill/ctbench/ca1-live-01
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca2 --live --run-dir .anthill/ctbench/ca2-recorded-live-01
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca2 --branch unresolved --live --run-dir .anthill/ctbench/ca2-unresolved-live-01
.venv/bin/python scripts/run_p2_cognitive_acceptance.py ca3 --live --run-dir .anthill/ctbench/ca3-live-01
```

统一参数为 DeepSeek OpenAI 兼容端点，`deepseek-flash`、温度 0、thinking 关闭，Anthill 设定 125,000 token 的上下文上限。每次请求最多输出 6,000 token，原始请求正文最多 130,000 B。Case 外层为 300 秒、36 次 Host 模型调用；本地前缀和生产纠偏计入 Host，真实外发另按下表计数。首次交付总资源上限 128 KiB，单次呈现 32 KiB，本次实际确认 16,102 B。验证保护 2 个模型调用和 24 KiB 首次交付资源，GDA 收尾保护 1 个模型调用。真实调用记录使用量、实际返回模型和可用时的 Provider fingerprint。

| 阶段 | 真实变量与主要测量 | 单轮最多外发／费用预留 | 停止条件 |
| --- | --- | --- | --- |
| CA1 | GDA 到首次 HVA 启动之前的行为。首 H、Goal 轮次，命题的判别力，Assignment 是否实际启动 | 6 次／USD 0.30。三次最多 18 次／USD 0.90 | 首个 HVA SDK 请求后转本地收尾，或生产主动退出、停滞、期限或额度触发 |
| CA2 | 固定反馈交付后的 GDA 行为。对覆盖和不确定性的理解、处置理由、图变化及调查决策 | 每分支 4 次／USD 0.20。每分支三次最多 12 次／USD 0.60 | 固定报告无法完整呈现时不外发。否则按正式决策、生产停止、期限或额度结束。后续 Goal 可记录，后续 HVA 无模型额度。 |
| CA3 | 两个真实角色的协作行为。实际调查、独立评价、合法送达及后续消费 | 总计 6 次／USD 0.30。GDA 最多 4 次，HVA 最多 3 次，给 GDA 保留 1 次全局外发额度。三次最多 18 次／USD 0.90 | 正式决定、主动退出、生产保护、期限或额度触发。额度受限的未消费标为受限样本。 |

按官方峰时无缓存费率每百万输入 USD 0.30、输出 USD 1.20，发送前按「正文一字节预留一个输入 token，再加 4,096」及输出上限估算。每次最坏预留 USD 0.0474288，4 次约 USD 0.18972，6 次约 USD 0.28458。该公式是客户端预算估算，实际对账使用 Provider usage。HTTP 转发无传输层自动重试，SDK／Host 的实际重发也占外发额度。三个阶段按现有每轮 USD 0.30 预算量级拆开，批准每阶段的轮数与额度后再运行。 [DeepSeek 官方费率](https://api-docs.deepseek.com/quick_start/pricing/)

## Wire、SQLite 与评分记录

1. 每次保留 `inputs.json`、`sdk/*-request.json`、`sdk/*-response.json`、`transport.jsonl`、`state.sqlite3` 及原文档案、`result.json` 和 `audit.json`。SDK 档案经过脱敏，正文 SHA256 在脱敏前计算。以 `transport.jsonl` 中的响应来源区分控制、存档回放和真实模型。评分只采纳获批的真实模型轮次。
2. 用请求 SHA256 将 Wire 对齐 `model_response_acknowledged` 的 invocation。将 `evidence_working_set_dispatched`、`evidence_working_set_confirmed` 对到实际 SDK 窗口的观察身份、字节范围、摘要和 Receipt。报告证据引用以该 Assignment 的实际交付核定。
3. 用请求／工具调用 ID 和 invocation 将 `cognition_committed`、`verification_requested`、`verification_assignment`、`verification_started`、`verification_report` 与 GDA 的 `verification_report_delivered` 串起来。核对 GDA 请求中的评价、理由、覆盖、证据依据及未决项与 SQLite 一致，再查看后续真实模型动作、认识版本、`diagnosis_turn` 和终态。保存、已交付与采用分别记录。
4. 每轮记录 GDA 首 H／Goal 轮次、命题文本、目标版本、委派理由、真实开始、HVA 所用材料和结果、GDA 后续决定及实际理由。逐项标记「观察到」「未观察到」或「受执行约束无法判定」，附 SDK 序号与 SQLite 事件。人工对照原文和目标范围，无新增 Judge。

可用只读 SQL 按序核对主要事件，具体模型参数和文本仍从对应 SDK 文件读取。

```sh
.venv/bin/python - <<'PYSQL'
from pathlib import Path
import sqlite3

db = Path(".anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca2-recorded/state.sqlite3")
with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as connection:
    for row in connection.execute("""
        SELECT sequence,
               json_extract(payload, '$.kind') AS kind,
               json_extract(payload, '$.payload.invocation') AS invocation,
               json_extract(payload, '$.payload.report_ref') AS report
        FROM diagnosis_events
        WHERE kind IN ('cognition_committed', 'verification_requested', 'verification_assignment',
                       'verification_started', 'verification_report', 'verification_report_delivered',
                       'diagnosis_turn', 'diagnosis_stopped')
        ORDER BY sequence
    """):
        print(*row)
PYSQL
```

## 免费验收记录

| 阶段 | SDK 请求数 | 首个 H／Goal | SQLite 与实际 Wire |
| --- | ---: | --- | --- |
| CA1 | 7 | GDA 第 1／2 轮 | 1 次 Assignment 启动，受控 HVA 正式交付，GDA SDK 0007 确认 |
| CA2 · recorded | 10 | GDA 第 1／2 轮，固定前缀 | 1 次 Assignment 启动，8 个合法 Span，`COMPLETED + PREMISE_ONLY + PROVISIONAL`，GDA SDK 0007 确认。随后提交 H 理由修订、Claim 和中性 GROUNDS。 |
| CA2 · unresolved | 10 | GDA 第 1／2 轮，同一固定前缀 | 同一命题与候选语义，4 个合法 Span，`COMPLETED + PREMISE_ONLY + UNDETERMINED`，GDA SDK 0007 确认。随后提交 H 理由修订、Claim 和中性 GROUNDS。 |
| CA3 | 11 | GDA 第 1／2 轮 | 1 次 Assignment 启动，HVA 实际 SDK `look → report`，GDA SDK 0008 确认。随后提交 H 理由修订、Claim 和中性 GROUNDS。 |

四条路径均由 Mock GDA 合法弃权收尾。GDA 和 HVA 各自确认八份独立 Receipt 并各按 16,102 B 首次交付计量，后续同范围重复呈现计量为 0。生产保护、真实档案对应、角色是否被控制、预算外发阈值及 C3 合成支持／反驳对照的定向回归见下。 [CA1 审计](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca1/audit.json) · [CA2 记录回放](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca2-recorded/audit.json) · [CA2 未决对照](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca2-unresolved/audit.json) · [CA3 审计](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/ca3/audit.json)

```sh
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short \
  tests/integration/test_p2_cognitive_acceptance.py \
  tests/integration/test_c3_report_authority.py::test_distinct_hva_material_changes_decision_after_same_prefeedback_state
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short
.venv/bin/ruff check scripts/ctbench_p2_inputs.py scripts/run_p2_cognitive_acceptance.py \
  tests/integration/test_p2_cognitive_acceptance.py
```

定向回归 **9 项通过**。全量免费回归 **1,274 项通过、1 项跳过**，耗时 133.13 秒。新增脚本和测试通过 Ruff。 [定向回归](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/targeted-free-regression.log) · [全量回归](../.anthill/ctbench/20261208-p2-cognitive-acceptance/final/full-free-regression.log)

| 实施分类 | 文件、实际职责与消费者 |
| --- | --- |
| RETAIN | 生产 Case、角色、Prompt／Skills、共享知识、预算及 REPORT 准入继续供既有入口消费。 |
| EXTRACT | `ctbench_p2_inputs.py` 复用 P1 的选择器回放及既有档案读取，将固定输入和来源核验提供给新专项入口。`run_p2_cognitive_acceptance.py` 组合 CTBench 生产入口、传输控制与审计，由操作者和集成测试调用。专项脚本新增 653 行，集成测试新增 162 行，本记录新增 146 行。 |
| DELETE／REPLACE／COLLAPSE | 无。生产源码改动 0 行。 |
| INVESTIGATE | 历史 Run 2 的 VLAN 描述与原文冲突。当前 Q1 材料缺少能分别确认和反驳事故时段收包命题的真实对照。 |
| DEFER | CA1 的真实自主委派、CA2 的真实反馈理解与修订、CA3 的双方真实协作及可重复性均待验收。P3、Prompt／Skills 调整与现场采集需要后续单独讨论。 |
