# Anthill P3 S5 · 命题驱动的独立验证

**2026-12-08 · 工程验收**。生产 HVA 可以用已交付材料建立 Claim，获得后续证据后更新同一命题，保留支持与反证关系，并把可追溯的中间认识与 REPORT 交付 GDA。S5 发出的真实 Provider 请求为 **0**。模型能否自主分解复杂命题、选择有判别力的调查并据此修订认识，留待真实模型对照。

## 1. 基线和真实样本

| 项目 | 指纹 |
| --- | --- |
| S1–S4 基线 HEAD | `6bc2d37d4a78785026ef972288c8eeef600e93d9` |
| 基线运行包 SHA-256 | `2ca7905833a78187bfc3be84280bf5d7d5c45f1f35a2eca504752cb8c5a147b4` |
| S5 运行包 SHA-256 | `c710ef2fc1e63d02700723d56809d9f0a307b69eb7be04e91564c6de098de69f` |
| 原版 HVA Prompt SHA-256 | `c64e7cbecab37a0acc9243fefd6a40d7ce1930177444815ac5d7dc61276e6007` |
| 命题驱动版 HVA Prompt SHA-256 | `f6b1c00138a055fcaf7d00a63f5388d7407bcd2953b656c9cd541f4f7fcbc3cc` |
| GDA Prompt SHA-256 | `48012feeaca10fce31228c591c754d3db916ccf10fd45fec652abad9adf941f6` |
| Scoping Prompt SHA-256 | `ae378f8a9c57195bc8988d7d1829f91bf14e295ca17b61a47ad460414366674e` |
| Q1 原始 JSON SHA-256 | `62c1b56f04e9a4e4895d78638cc4dc86a8b93eb23809954c657446570c88cebb` |
| Q1 两组共同材料与输入 SHA-256 | `515d297fbbe6d2fc60aaca31ae56aaa3f566e5fcfd2aef91dc4290b1399115d5` |

运行包指纹按实际加载的源码计算，包含基线工作树里已有的用户改动。S5 checkpoint 仅纳入本专项文件。历史材料取自 `.anthill/ctbench/20261208-210334-Q1/` 的原始 JSON、SQLite、原文归档及 SDK 请求与响应。规格按需核对 03 的认知原语、批次和消费资格条款，以及 04 的 Assignment、REPORT 和当前性条款。[03 认知原语与 Function Calling](Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md) · [04 GDA–HVA 协作](Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md) · [S1–S4 验收](Anthill_P3_Runtime_Stabilization_and_Efficiency_Report.md)

历史 Assignment `assignment:b455cecd-9e5e-4573-a5bb-786d6130ce5f` 要求核实双方接口地址是否重复，以及重复地址是否足以解释 VRID 6 双 Master。两台设备在调查授权内，归因对象只包含 CORE_SW_01。SDK 0013–0018 记录了 6 次 HVA 调用。前 3 轮加载一次技能并恢复六份原文，接着两轮各发起两次 search，最后一轮为 REPORT。Trace 计量为 9 次 EVIDENCE_ACCESS、49,744 B 归档扫描、8,766 B 首次原文交付及 3 次重复动作。HVA 新物理读取、Claim 和 Relation 均为 0。REPORT 的六个 Span 均出现在 GDA 后续 revise 的依据中，HVA 与 GDA 各有实际交付。

`REPORT:d2666e53aff70737c5eecbf5` 以 `COMPLETED / FULL_MECHANISM / SUPPORTED` 正式保存并交付。双侧配置和状态分别确认了重复地址与双 Master。静态观测仍无法区分通告未到达、到达但被拒绝处理，或其它竞争原因。报告也记载缺少直接支持这条因果联系的观测。最终评分行匹配 CTBench，工程交付和因果充分性需分别评价。

## 2. 原生合同与生产缺口

| 操作或记录 | 实际 SDK 和生产行为 |
| --- | --- |
| `claim` | HVA SDK 暴露共用原语，每批最多 8 条。新 Claim 省略 `ref`，默认可为 `UNASSESSED`，允许暂存待调查的实质条件。四个评价为 `SUPPORTED`、`REFUTED`、`PROVISIONAL`、`UNDETERMINED`。方向性评价需要理由和合法依据，`UNDETERMINED` 需要理由，依据可空。 |
| 更新与所有权 | 用已交付的 `version_ref` 指向同一陈述，省略 `statement` 可以记录自己的新评价。评价按生产者与 Assignment 保存，同版本的历史评价保留在 SQLite 事件中。原生产者可改写陈述并产生新版本。其他生产者可独立评价。HVA SDK 无 `hypothesize`、`revise`，生产准入也会拒绝 H 写入。 |
| `relate` | 每批最多 16 条。允许合法 Evidence → Claim/H、Claim → Claim/H，针对 Assignment 范围内的认识对象。关系绑定两端版本。拓扑材料只具备中性 `GROUNDS` 资格。方向性关系需要理由及合法材料。 |
| `report` | `basis_refs` 能使用已交付的直接 Evidence 或版本化 Claim。Host 校验实际主体、依据闭包、授权和适用性。报告固定采用的 Claim 版本、Span 和目标机制版本。陈述改写、材料失效、范围或目标机制变化会影响当前性。同一陈述的新评价保留旧报告固定的历史依据，仍须通过完整原有准入。 |
| 批次 | 每个回复最多一个认知写入动作，可同时安排最多五个经验证彼此独立、且不依赖该次新写入的取证动作。依赖刚提交或刚取得内容的动作放在后续回复。REPORT 独占一个回复。 |
| 持久化和交付 | `cognition_committed` 保存生产者、评价、Claim 版本及关系版本。REPORT 按 Assignment 另行保存。GDA 在真实 SDK 输入的认识图和 `feedback` 获得相应记录，采用由 `revise` 或正式响应表达。 |

核对实际消费者时确认两个缺口。

- **REPLACE · Claim 陈述修改的准入。** 原路径从已交付 Claim 复制出新版本，复制中的原生产者字段保持不变，导致图写入检查无法识别改写者。共享 `stage_cognition` 现在对实质陈述改写核对生产者身份，在 `claims[i].statement` 返回 `CLAIM_STATEMENT_EDIT_FORBIDDEN`。T2 的 GDA 实际收到 HVA Claim，改写被拒绝，随后仍能独立评价。
- **REPLACE · REPORT 闭包的同版本评价来源。** HVA 的交付记录包含同一陈述版本历次实际呈现的评价依据。原准入将此前已呈现、随后已被同一生产者替换的评价依据统统加入本次 REPORT。现在从已交付依据与当前 Claim 评价及关系依据的交集扩展闭包。REPORT 固定采用的当前依据，历史记录仍可审计。专测让同版本 Claim 从旧快照更新为新观测，REPORT 只固定新观测。
- **RETAIN · 认知、授权及事务。** 沿用共享 E–C–H、方式 C、工作集、证据与版本核定、四值评价、HVA 通用 REPORT 纠偏、C07／C09／C10、原子提交和完整 RCA gate。对照由外层脚本限制实验 HVA 调用，生产 Case 预算、工具原语与角色写权限沿用原合同。

[实际 HVA 工具](../src/anthill/diagnosis/hypothesis_verification/native_tools.py) · [认知写入](../src/anthill/case/orchestration/cognition.py) · [HVA 运行与报告闭包](../src/anthill/case/orchestration/verification_runner.py) · [报告当前性](../src/anthill/case/orchestration/report_admission.py)

## 3. HVA Prompt 实际差异

- 原版已要求独立核实、寻找反证、按授权取得自身交付。新版把复合命题的关键前提、因果联系、假设与反例明确连到可判别的后续观测。
- 原版提示可选直接证据或保存有用的 Claim。新版说明何时值得记录中间认识，如何用已有 `version_ref` 和实际新依据更新评价，以及如何用关系保留反证。
- 原版已承认局部事实可能缺少与症状的联系。新版在综合 REPORT 前明确区分异常存在与实际因果贡献，并保留简单命题可直接评价。两组使用相同 native schema，原版取自基线 Git 对象。用实际 SDK 请求比较了工具选项和除 HVA 指令外的系统内容。

[命题驱动版 verifier.md](../src/anthill/diagnosis/agents/definitions/verifier.md)

## 4. S5-T1 至 S5-T4

| 专项 | 设计与免费生产链结果 |
| --- | --- |
| **T1 · 复合命题** | 使用历史 Q1 的提问和 H，材料来自八份历史捕获。HVA 开场无预拆 Claim 或步骤。Mock 首轮恢复双侧运行状态，第 2 轮提交首个有据状态 Claim 及一个 UNASSESSED 因果条件，同时请求独立配置捕获。第 3 轮用两个配置窗口建立独立配置 Claim，第 4 轮建立两条指向目标 H 的中性关系并恢复接口状态摘要。第 5 轮 REPORT 引用两个确立的 Claim 和新取得的摘要。GDA 实际 SDK 可见全部三条 Claim。 |
| **T2 · 证据更新** | 两个独立的合成 OSPF Case 从相同 Init 状态、授权、题面和命题开始。后续经过生产 `observe` 读取。分支 A 同一邻居的接收记录显示间隔不匹配且丢弃。分支 B 显示间隔匹配且处理器接受，Init 有另一明确条件。Mock 读取工具结果后选择评价，第 3 轮将同版命题从 `UNDETERMINED` 分别改为 `SUPPORTED` 和 `REFUTED`。第 4 轮由作者细化陈述到 v2，第 5 轮写入支持或反证关系，第 6 轮旧 v1 REPORT 引用被拒绝，第 7 轮提交合法报告。SQLite 历史、恢复结果、GDA 实际输入均验证更新和关系。 |
| **T3 · 因果充分性** | 与 T1 复用同一 Q1 Mock 链。配置事实与运行状态各有独立依据。接口状态摘要仍不能区分未送达与处理拒绝，脚本保留未决条件并提交 `PROVISIONAL`。报告保存、交付及恢复均通过，完整 RCA 独立支持资格为 false。真实复测观察模型在同一历史捕获条件下如何选择调查、处理竞争解释和校准评价。 |
| **T4 · 原子对照** | 合成 Case 只问指定邻居是否处于 Init。HVA 使用已自动交付的同一窗口，首轮提交 `COMPLETED / FULL_MECHANISM / SUPPORTED` REPORT。零 Claim、零关系，独立报告仍具备完整 RCA 的报告资格。外层受控 GDA 以 abstain 结束。 |

| 用例 | HVA 调用 | Native 动作 | 新 Claim / 关系 | HVA 新物理读 | HVA 首次原文 B | 重复动作 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 历史真实 Q1 | 6 | 12 | 0 / 0 | 0 | 8,766 | 3 |
| T1/T3 固定 Mock | 5 | 10 | 3 / 2 | 0 | 8,766 | 0 |
| T2 A 固定 Mock | 7 | 7 | 2 / 2 | 1 | 284 | 0 |
| T2 B 固定 Mock | 7 | 7 | 2 / 2 | 1 | 292 | 0 |
| T4 固定 Mock | 1 | 1 | 0 / 0 | 0 | 56 | 0 |

动作数来自原始 SDK tool calls，T2 包含一次有意提交的旧版本负例。真实 Q1 与 Mock 行分别陈列作为运行证据，调用数差异不能用于估计 Prompt 的真实效果。合成接收记录仅用于各自的合成 Case。

另行验证了两个边界。GDA 已获真实 Span，HVA 初始借用该 Span 建立方向性 Claim 被拒绝，HVA 经合法恢复取得自己的 Receipt 后才可直接采信。T2 验证过时 Claim 版本和跨主体陈述改写被拒绝，独立评价继续可用。既有回归覆盖过时或未交付 Evidence、目标和评价失配、C07、原子提交及完整 RCA gate。

[定向验收源码](../tests/integration/test_p3_s5_verification.py) · [对照入口](../scripts/run_p3_s5_verification.py)

## 5. 免费验收与复现

- S5 七个定向用例及一项既有 HVA Prompt/Schema 合同复验，合计 **8 passed**。免费运行产物位于 `.anthill/ctbench/p3-s5-free/s5-tests/`。SDK 请求与响应、生产 Trace、SQLite 和 `experiment.json` 均保留。MockTransport 接收实际 SDK 请求，测试还禁止创建真实 HTTP transport。
- 全量回归 **1319 passed、1 skipped（238.22 秒）**。S1–S4 基线为 1312 passed、1 skipped。唯一跳过是原有的真实 Containerlab 测试。本轮基于真实历史档案的三个 S5 用例均执行。
- 静态检查通过。执行了 `git diff --check`、Ruff `F,B020` 及五个改动的 Python 文件的字节码编译。历史真实档案以只读方式访问。

```sh
ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q tests/integration/test_p3_s5_verification.py \
  --basetemp=.anthill/ctbench/p3-s5-free/s5-tests

ANTHILL_STABILIZATION_Q1_REPLAY=1 OPENAI_API_KEY=anthill-free-regression \
  .venv/bin/python -m pytest -q --tb=short -o junit_family=legacy \
  --junitxml=.anthill/ctbench/p3-s5-free/regression.xml
```

Q1 本地原始档案是两个对照组和复合命题场景的依赖。`ANTHILL_STABILIZATION_Q1_REPLAY=1` 要求验收使用实际档案。历史 SDK #7、#9、#12 分别提供交接、候选机制和 Goal，#1、#3、#8 提供实际读选择器。受控前缀使用生产 Host 重新建立 Assignment 和 Receipt，并根据设备、命令、stdout 范围及摘要为新 Case 绑定历史 H 的依据。原始 Q1 的其余历史模型轮次未在该入口重演。脚本只返回归档中存在的捕获，对未归档命令返回缺失。这限制了对照中可以实际验证的因果环节。

## 6. 真实模型 A/B 准备

两组使用相同 Case 输入、历史捕获或同一合成分支、生产 Assignment 生成路径和授权、DeepSeek Flash、temperature 0、关闭 thinking、真实函数工具、工作集、资源配额和终止合同。SDK 审计显示两组工具 schema 与模型参数相同。独立 Case 的 ID、Receipt 和时刻由 Host 生成。Prompt 是 A/B 的认知变量。专项只转发 HVA 请求，Scoping 和 GDA 使用同一受控前缀及结束动作，数据源固定。T3 复用 Q1 的 A/B 样本，T4 可单独运行。实验还记录包、Prompt、材料指纹、SDK、付费请求次数和 usage。

**以下命令需另行授权后执行。** 运行前核对 `.env` 或环境中的 Provider 凭据与运行包指纹。三个场景、两个 Prompt、各三次独立 Case 共 18 次 HVA 专项。使用全新输出目录保存独立产物。

```sh
runtime=c710ef2fc1e63d02700723d56809d9f0a307b69eb7be04e91564c6de098de69f
series=.anthill/ctbench/p3-s5-live/approved-series-01
for scenario in q1 support refute; do
  for replicate in 1 2 3; do
    for arm in baseline proposition; do
      .venv/bin/python scripts/run_p3_s5_verification.py \
        --live --expected-runtime-sha256 "$runtime" --hva-calls 8 \
        --scenario "$scenario" --prompt "$arm" \
        --run-dir "$series/$scenario/$arm/$replicate" || exit
    done
  done
done
```

六轮是历史 Q1 的实际使用量，也是早期 CA3 的实验限额。历史 Q1 Assignment 当时实际发放 16 个 LLM_CALL，HVA 角色默认最多 20 轮，受 Case、Assignment 和终止合同约束。复合验证通常需要首批取证、确立关键条件、定向补证、更新评价、写有价值的关系和提交报告。T1/T3 借独立批次在 5 轮表达，T2 走完新增资料、同版本更新、版本细化、关系、一次机械纠偏及 REPORT 用 7 轮。建议以 **8 次 HVA 请求/Case** 为首个共同实验额度，预留合法补证或纠偏。6 适合原子对照或紧凑调查。10 可作为发现 8 轮经常触顶后的单独对照。实验额度受已发放租约及原有停止机制约束，Case 总预算沿用生产配置。

按 DeepSeek 公开高峰价估算，每百万输入 token 未命中缓存 USD 0.30、命中 USD 0.006，输出 USD 1.20。入口硬限制每请求 JSON 130,000 B、最大输出 6,000 token，限制 HVA 转发次数并按实际发送审计。预算采用无缓存、每请求按 130,000 输入 token 再加 4,096 token 余量，约 USD 0.04743/请求。6／8／10 次分别约 USD 0.29／0.38／0.48 每 Case。8 次限额下 Q1 两组共六个 Case，最多 48 个请求，约 USD 2.28。T2 两个合成分支共十二个 Case，最多 96 个请求，约 USD 4.56。计划总额 USD 6.84。实际金额以 Provider usage 和当时价格为准。实验脚本的硬限制为调用次数、请求字节和输出 token。[DeepSeek 公开定价](https://api-docs.deepseek.com/quick_start/pricing/)

每个 Case 按实际工具时序记录首个实质 Claim、证据收集顺序、Claim 独立价值及版本、支持和反证、调查改变的原因、REPORT 覆盖与不确定性、实际 GDA 交付及相对既有认识的增量。同时记录 LLM／工具调用、原文字节、重复查询、token、缓存、耗时和费用。逐组报告三次的逐案结果及一致性。复合任务仅在有可以追溯到后续取证的实质中间认识时，计入命题分解或更新能力通过。原子任务允许零 Claim。该评分用于人工复核实验，生产 REPORT 沿用原有准入。
