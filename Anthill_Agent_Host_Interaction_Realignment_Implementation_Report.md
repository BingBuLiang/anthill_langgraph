# Anthill Agent–Host 交互契约整改实施报告

整改以《[Anthill Agent–Host 交互契约与遗留工程逻辑专项分析](Anthill_Agent_Host_Interaction_and_Legacy_Contract_Analysis.md)》为实施依据。代码基线为 `123b0bc431ab9ee70ccc00722fc84d1e49811a85`，原始场景文件 SHA-256 为 `defba7dc0c29548eb8ad0171ca97626d0b39059aba9d4bdfce6a6d562b6305c5`。历史日志、SQLite 和用户已有报告保留。下文把确定性测试、受控 HTTP 模型测试与真实 LLM 和网络实验分别记录。

## A　可重放的证据与契约基线

先用实际 Application、Host 准入和独立 SQLite 复现三种历史形态。固定模型首先提交证据不足的方向性评价，再省略未接纳 H1 的机制，随后把 `need:…` 当成普通读取的持久问题外键。三种提议先后被拒，H1 始终没有进入已接纳引用。最后独立提交同一条合法读，产生一次读取交付。沿用非法 Span 提议的事务测试，确认拒绝不会提交候选或材料增量。真实历史日志没有完整原始提议，测试输入为脱敏合成。

| 材料 | 可核验结果 |
| --- | --- |
| 历史 run(2) | 先后发生 5 次方向性证据不足、1 次候选描述不全、1 次无效问题引用。完成 4 次 GDA 读取并结案。 |
| 历史 run(3) | 6 次提议结构校验成功但 Host 拒绝，GDA 物理读取为 0。历史状态为 `DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED`。 |
| 阶段 A 源码基线 | 原有两文件门槛为 24 通过、2 失败。两项失败把已经变化的 Prompt 字句当成固定接口。新增确定性 replay 后，replay 文件 2 通过。 |
| 最终 replay | 保留两种假设拒绝与纯读对照。历史普通读取外键在输出模型入口被拒，持久委派上的 `need:…` 仍被 Host 拒绝。阶段 A 指定门槛最终 26 通过。 |

实际入口为 `VerificationCaseApplication.start → GeneralDiagnosisAgent.run → review_turn → DiagnosisTrace.append`。测试从模型收集有效载荷和已接纳引用，使用独立 Case 验证原子性。现有 HTTP 捕获继续用于 wire 检查。真实 trace 沿用输入摘要、字节数、供应商 usage、动作审计等现有字段。

## B　GDA 候选、读取与证据

- 复用 `NextAction.REASSESS` 作为候选编辑独立提交动作。省略 `hypotheses` 的普通读取走其自身预检。合法读取仍可与有真实推理关联的假设编辑同轮提交。候选绑定、引用校验和读取预检全部成功后，事务推进 Case、记入诊断轮并预留读取量，执行器仅消费已提交的动作。
- `_bind_hypothesis_updates` 区分新建与继承。新 ref 需要机制及理由，现有 ref 可以只提交编辑。省略评价继承适用的旧判断，`null` 清空，显式 `UNDETERMINED` 表示已经评价。三个方向性状态仍需证据。机制或归因目标变更时断开旧判断。拒绝提供具体字段、对象、是否已存在和缺失字段。
- 删除 `Unbound conflict: …` 字符串哨兵。将 `supports` 和 `conflicts` 作为带解释的依据保存到假设修订。普通 Evidence、交付原文的 raw CLI、可引用的 Findings 和有实质交付的 Span 可以各自支持或反对假设。Observation 只有在能唯一定位已交付且适用的 Evidence 时可绑定。证据图增加带说明的 Evidence／Span 到假设的 Agent 关系，并保留既有 Finding 关系和修订历史。
- 新引用检查当前存在和适用性与实际交付的交集。raw CLI 的采集元数据不足以支持内容判断。实时和 SQLite 恢复均降低失效依据对应的当前投影，原有提交与历史评价仍可追溯。结案继续走独立的因果充分性、故障锚点和权限准入。

模型在输出 Schema 收到 `REASSESS`、新建／修订规则、评价可选性、`null` 语义及可引用材料说明。新增 Evidence 正反作用、未交付引用、方向性状态及依据失效测试。删除要求生成字符串哨兵的测试。阶段执行时 32 通过，包含后续 HTTP 协作的最终阶段门槛 36 通过。

## C　调查关联与拒绝边界

从 `READ_NETWORK`、`READ_CLI` 和 `INSPECT_EVIDENCE` 移除 `investigate_question`。删除普通读结果自动生成持久问题回执、查阅来源反向推断问题以及查阅歧义准入。保留读反馈、归档、可复用读、显式问题处置和委派结果。委派使用一个 `question_ref`。删除 `unknown_text` 文本匹配。验证动作支持有界的 `hypothesis_refs`，开放委派默认 `DISCOVER_DEPENDENCY`，确认、证伪、区分仍由相应底层契约检查。已删除或被替换的持久问题引用不能继续绑定。

`review_turn` 在同一投影副本中接纳候选、处置和真实委派依赖。普通读可独立执行，随后也可用交付的依据显式回答已经登记的问题。移除结案前逐个确认 pending 回执的通用门槛，保留对所选解释的实质未知和证据的结案审查。模型收到未提交标记、已接纳的假设 ref 和可重新提交的独立动作。重复签名以错误类型、字段及对象／动作目标为主，排除任意措辞。

验证拒绝后重提、非法显式委派引用、状态事务失败、读取预算及历史恢复。删除旧读动作问题外键和纯行政确认的专属测试分支。调整 CLI 纵切为独立读取、查阅与显式的有依据问题处置。最终阶段门槛 145 通过。

## D　Scoping 环境发现与结构解释

- 删除 `scoping_seed.py` 当中的症状驱动固定问题和协议固定设备问题；同时删除知识注册表中失去调用者的固定模板。保留从用户报告和已经确立协议得到的候选领域，保留显式确定性 Context Need、环境发现、能力、授权和独立的开放调查。
- `discovery_planning` 匹配多个已知设备时表明还需明确选择目标，保留匹配范围。仅无匹配的身份缺口可进入原有身份发现。无确定性回答条件的开放 Need 保持开放，初始结构目标不再逐条复制 Need。对于显式提出且可以确定性处理的结构问题，保留原有预算和读准入。
- `relation_projection.evidence_status` 给 raw CLI 使用原始观测生命周期，校验 Case、请求、设备、源操作、归档引用、捕获版本、采集时点和 epoch。归档材料有效但缺失规范化能力时，材料仍可支撑带条件的结构解释。权威关系继续要求合格的规范化来源。Scoping 的模型输入明确指出应分别使用已检查的关系引用和有来源的结构候选。保留主动路径重建和跨 Agent 材料交接。
- 删除依赖自动播种固定问题的测试。把确定性发现到 Scoping 的预算和材料交接用例改为显式提交可裁决的需求。新增多目标已知、raw CLI 当前／过期／不可用／越权及权威边界回归。最终阶段门槛 163 通过。

## E　HVA 开放式调查、授权和显式停止

`VERIFY_OPEN` 签发 Assignment 后，Host 使用与请求准入相同的设备、操作、参数和精确选择器检查，向模型投影 `executable_read_targets`。规范化配置切片按真实授权枚举。设备级原文权限、当前 Assignment、Gateway 复核和预算仍独立生效。模型可以看到当前获准操作与目标、已接纳的整体评价、依据、局限及拒绝详情。普通读取删除 `investigation_refs` 及相应的前提引用拒绝和审计分支，保留真正的前提依赖和有意义的重复采样条件。

开放模式的 `EVALUATE` 接纳整体或局部评价，可以对当前材料运行可选 Checker。它不会因未完成的辅助义务自动运行下一次网络读取。辅助分析失败与已接纳评价分别反馈。方向性评价本身不会停止调查。Agent 可以继续读，或通过 `STOP` 保留当前评价，也可以用同一动作提交整体评价并停止。最后一次评价被拒时，STOP 不提交完成意图。正式委派仍可通过自己的形式化通路执行必要义务；提前停止时仍记录未履行义务，并由 Host 独立复核形式完成。结束原因与四态分开保存。

缩减 Verifier Prompt 重复段落并修复空格，保留原有主动调查、反证、四态和授权原则。动态 Schema 描述 `STOP.assessment`、当前有效依据以及既定命题约束的省略方式。增加四种 STOP 最终评价、已接纳辅助义务待完成时零自动读取、仍能显式停止的受控 HTTP 回归。移除依赖普通读取前提注释的用例。最终阶段门槛 80 通过。

## F　实际 wire、错误恢复与 Repair

- `_compact_schema` 保留字段语义，压缩模型、枚举和标题的重复说明。删除重复的上一轮已接纳提议，结案视图中只保留候选引用，候选完整状态在对应上下文交付。HVA 的证据只在有权限的 Context Pack 中交付，去除了 progress 中重复的采样对象列表。当前同一 JSON Schema 以旧剥离算法和新算法序列化时，GDA 为 24,311／27,014 字节，HVA 为 17,190／17,736 字节，动态 Scoping 为 11,486／11,486 字节。这组数字只测字段语义的字节开销。
- 严格接受一个 JSON 对象。一个完整 Markdown fence 允许拆包，保留不改变值的有限标点恢复。拒绝相同或不同值的重复键、嵌套重复键、非有限常量、非对象顶层、额外文本和多对象。删去提取第一个 JSON 对象的旧逻辑和静默裁剪／去重故障归因目标的逻辑。错误回执保持可恢复；相同错误持续发生仍消耗原有上限。
- Repair 为合成和分析交付 `citable_evidence_refs`，指出未交付的引用。保留候选修订、证据充分性、切片准入和 advisory 权限。删除旧的多 JSON 截取与超量归因目标裁剪测试，补明确的解析负例。将脆弱的 Prompt 原句断言改为实际 Schema 与模型请求断言。
- 指定门槛 95 通过。最后一次 compaction 收敛后，解析、wire 与协作交叉测试 43 通过。包括严格拒绝后收到纠错且只执行一次合规读取的生产调度回归。

### 受控 HTTP 协作

`test_http_model_collaboration_reads_and_explicitly_stops` 通过真实 OpenAI SDK 请求组装和 `httpx.MockTransport`，使用固定模型响应和假 Docker。覆盖 Scoping 交接、GDA 同轮创建候选与委派、HVA 严格拒绝重复键并纠正、接纳 `UNDETERMINED`、接纳辅助 Claim 但不自动读取、显式提交唯一合法读取、用新原文证据显式 STOP、GDA 接收结果并自行写入 `PROVISIONAL`。四个参数化用例分别指定最终 `PROVISIONAL`、`SUPPORTED`、`REFUTED`、`UNDETERMINED`。已有确定性协作测试另外验证四态修订链、失效后的历史及 SQLite 恢复。这些固定响应验证工程闭环与交付契约。

## 真实 LLM 与 Containerlab

Docker Engine 29.5.2 可用，`ebgp-evidence-p0` 下五个节点运行中。宿主没有 `containerlab` CLI，已有部署由 Docker 只读发现，`ANTHILL_LIVE_LAB=1 .venv/bin/pytest -q tests/e2e/test_live_containerlab.py` 为 1 通过。真实实验使用配置的 `deepseek-flash`、temperature 0 和独立 SQLite。过程中沿用已有故障注入和设备授权，未变更网络。不同轮次的 dirty 包摘要记录在各库的 `diagnosis_started`，因此保留快照差异。

| 运行（上海时间） | 类型 | 实际结果 |
| --- | --- | --- |
| [01:25:55](.anthill/f1-live-codex/20261201-012555/run.log) | 原始症状，全真实模型 | Scoping 自主加载 `diagnostic.routing`，读 2 次。GDA 首轮获得合法读取，共读 3 次，无 Host 准入拒绝。结案 `CE;10.10.10.10;import-policy`，配置锚定 `FROM-ISP` 入向拒绝。Repair 为 `ADVISORY / ANALYSIS_ACCEPTABLE`。 |
| [01:28:42](.anthill/f1-live-codex/hva-20261201-012842/run.log) | 脚本 GDA 发邻居验证委派，真实 HVA | 1 次采样字段格式纠正后，实际读取 CE `READ_BGP_PEER_STATUS` 一次。HVA 接纳 `SUPPORTED` 后仍获模型轮次，并发出显式 STOP。动作记录 `STOPPED`，该快照的退出代码为 `PLANNER_STOP_SUGGESTED`。 |
| [01:28:50](.anthill/f1-live-codex/competition-20261201-012850/run.log) | 竞争机制变体，全真实模型 | 原问题加上区分起点未通告与下游拒绝的请求。Scoping 读 3 次，GDA 读 4 次并自行定位同一入向策略。1 次缺 action 的格式纠正成功，无 Host 准入拒绝。Repair 返回 advisory。GDA 选择自行调查。 |
| [01:34:47 原始症状](.anthill/f1-live-codex/final-20261201-013447/run.log) | 全真实模型 | Scoping 读 2 次、GDA 读 1 次。随后模型连续返回 JSON 对象后的额外内容，结构化纠错在原止损上限停止，最终 `ABSTAINED`。没有回退到旧的截取第一个对象。 |
| [01:34:47 受限路由](.anthill/f1-live-codex/hva-limited-20261201-013447/run.log) | 脚本 GDA 发精确路由委派，真实 HVA | 1 次授权 `READ_BGP_ROUTE`，返回 raw CLI 捕获。委派只具有精确路由授权，无设备级原文权限。随后查阅仍被拒，最终为 `OBSERVATION_OUTSIDE_ASSIGNMENT`。该次没有已接纳四态评价，也没有显式 STOP。 |
| [01:36:33 原始症状](.anthill/f1-live-codex/verified-20261201-013633/run.log) | 全真实模型，最后一轮 GDA 实验快照 | Scoping 返回初始范围，0 次 Scoping 物理读取。GDA 共读 10 次，纠正缺 action、H2 方向性依据不足和未声明字段，结案同一 CE 入向策略，Repair 为 advisory。H2 拒绝明确标识 `hypotheses[0].evidence_assessment`、既有 ref 和未提交，随后 GDA 恢复。未委派 HVA。 |
| [01:36:33 邻居验证](.anthill/f1-live-codex/hva-verified-20261201-013633/run.log) | 脚本 GDA 委派，真实 HVA，最后一轮实验快照 | HVA 真实读 CE 邻居 1 次，纠正采样字段和局部作用域错误。随后接纳局部评价，最后用 `STOP.assessment` 提交整体 `SUPPORTED` 并返回 `AGENT_STOPPED`。原文按交付计入预算。 |
| [01:39:17 独立基线](.anthill/f1-live-codex/baseline-123b0bc-20261201-013917/run.log) | `git archive 123b0bc`，原始症状，全真实模型 | Scoping 无物理读取。GDA 完成 12 次物理读取，8 次 Host 拒绝分别为方向性证据不足 4 次、结案 Finding 引用无效 3 次、行政式结果处置门槛 1 次。最终 `SUPERVISOR_TURN_LIMIT`，无 Repair 或 HVA。包摘要 `974718156ef6e451249d12cfe001a7f184e42e2c40276e6d7dd8b8332909d260`。 |
| [01:42:32 原文授权路由](.anthill/f1-live-codex/hva-raw-20261201-014232/run.log) | 脚本 GDA，真实 HVA，精确路由与设备级原文授权 | 模型连续输出重复键，第二次相同格式错误达到现有止损。没有物理读或执行 STOP。 |
| [01:43:05 原文授权路由复测](.anthill/f1-live-codex/hva-raw-repeat-20261201-014305/run.log) | 相同委派条件，独立 Case，真实 HVA | 实际读路由 1 次，后续接纳局部评价。模型未提交整体评价或显式 STOP，最终达到 `INVESTIGATION_NO_PROGRESS`。开放调查期间没有被辅助义务触发额外网络读。复测使用的脚本随运行保留。 |

真实 wire 对照中，历史两次首个 GDA 请求分别为 system/user 35,365／28,032 和 35,613／39,192 字节，供应商记录 17,238 和 21,254 输入 token。01:25:55 首个 GDA 请求为 41,680／30,153 字节、20,749 输入 token，属于字段 compaction 最后收敛前的实现快照。01:25:55 Scoping 首个请求为 18,898／5,460 字节、8,379 输入 token。后续去除模型和枚举文档，Scoping 的同阶段 system/user 回到 11,424／5,460 字节、4,102 输入 token。01:39:17 独立基线首个 GDA 请求为 35,870／36,737 字节、20,565 输入 token。01:36:33 实现快照首个 GDA 请求为 38,090／24,679 字节、16,542 输入 token，首个 HVA 请求为 27,327／42,298 字节、19,059 输入 token。不同 Case 的消息标识、实时材料及决策上下文不同，历史 live token 数不视为完全相同输入的 A/B。

## 全量回归与结项边界

最终源码的 `.venv/bin/pytest -q` 为 **1,817 通过、1 跳过**，跳过项为默认关闭的真实部署发现测试。以 `ANTHILL_LIVE_LAB=1` 单独运行时该项通过。改动文件的 Ruff import／未使用名称检查和 `git diff --check` 通过。


受控 HTTP 已完成 GDA–HVA 回传、读取、证据消费与候选修订。真实模型已验证直接结案和独立 HVA 显式结束。真实 GDA 是否自主启动 HVA 由模型决定；在已经完成的自主样本中，没有观察到自主委派、HVA 返回、GDA 消费后形成 RCA 并交接 Repair 的完整闭环。尚未完成报告建议的每种条件至少三次、同快照配对对照。历史 dirty 包和不完整的历史 wire 也限制了因果对照。受限委派仍可能遇到因原文权限不足且无可用规范化材料而无法回答的情况。真实模型也可能持续评价局部前提，直到无进展止损。受控回归已经验证同样的 Host 接口能够接纳显式整体评价并结束。
