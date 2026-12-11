# Anthill P2.7 Unified Communication 最终验收（D）

## 结论与冻结身份

**T14、T16 关闭；T01–T16 满足本轮离线工程验收与合并条件。** 最终默认全仓 1,882 通过、63 跳过、0 失败；独立的可选历史和通信安全专项 161 通过、1 跳过、0 失败。专项有重叠，不累加。没有执行合并。

- 分支：`refactor/unified-agent-communication`；基础 HEAD：`75edb83d87ae48acf96d68e26598b150192f4866`（feat/repair 的 P2.6 合并提交）。D 最终收尾未改任何生产源码；以下包身份包含工作树中已经实施、尚未提交的 B/C/D 代码，不拿 HEAD 冒充源码快照。
- 生产 package SHA-256：`4810d14b5f02018c990aca3985f061cb0fa6b69bd5613e1a1205c803c0074236`。
- 工作树源/测试/脚本/pytest 配置指纹：`77e48467f806f31fbbe6c05b868096b25d7eb5ea71a35396a5edb03fabf2f455`（按 Git 追踪＋未忽略文件排序，对路径与内容摘要封存）；最终默认清单：`d-accepted-inventory.log`，1,945 项。报告在回归验收后写入，不在上述可执行内容指纹内。
- 回归工作目录为独立 worktree；证据目录为该 worktree 的 `.anthill/p27-implementation/`。测试守卫拒绝非 loopback DNS/连接、Docker socket 与真实设备命令进程；T13 另禁全部 AF_INET/AF_INET6。仅 SDK HTTP Mock、合成后端与既有 StaticReplay。无付费模型、真实设备、配置写入、P3、Git 提交、推送、合并或标签。

## 1. T14：第一次 172 项的复核与处置

首遍 1,951 收集 / 1,704 通过 / 75 跳过 / 172 失败。用原失败所在文件复验，共 360 项：256 通过、13 跳过、91 失败；按**原始节点**而非按整文件数量比对，原失败 **81 已在收尾前修复并复验、91 当时仍失败、无未定位到的原失败节点**，不与最终结果累加。

| 归类及决策 | 首遍数量/实际信号 | D 收尾中的处置与证据 |
| --- | --- | --- |
| 已修复：历史材料和研究测试夹具（RETAIN/REPLACE） | 55：C1-H egress 40、C2 P0 12、C1-H offline 3；主要为独立工作树缺历史只读工件、旧 Mock 输入和冻结 schema 断言 | 复用原字节及只读存储；当前 Host 合成夹具重新生成合法 typed HANDOFF，通过正式 REPORT 消费。历史出站冻结和拒绝规则未降低。 |
| 已修复：旧 Wire 消费及容量断言（REPLACE/RETAIN） | 26：P2 材料可见性 13、P2.2 4、C07 3、CA-A Skill 3、两个受控 Scoping/HVA 2、P2.6 1 | C07 从真实 REPORT 的目标版本读，而非旧 journal target 字段；容量按 2,000,000 B 及可信 Token 计数分别验收，不恢复 200 kB 或 bytes-as-tokens。旧 Handoff 导致的机械拒绝不再误计 Skill 零进展。 |
| Scoping 四套焦点（REPLACE，保留安全断言） | 收尾前 34 仍失败：Initial 14、Topology 17、Dynamic 3；Controlled 1 已转绿 | `test_initial_scoping_handoff.py`、`test_scoping_topology_update.py` 等直接发 v16 提案；检验 SQLite 正式信封、GDA 实际 Wire、送达确认、原文和 Receipt 隔离、有效版本、未授权来源、零预算与批次部分写入/修正。旧字段不再用测试层自动填充；请求有无焦点不等于授权。 |
| RCA/HVA authority（DELETE/REPLACE） | 收尾前 14 仍失败；旧文件 monkeypatch 业务权威，`SimpleNamespace` 无存储或正式交付，未真正运行门禁 | 删除旧 `tests/unit/test_rca_hva_admission.py` 15 个合成节点（首遍另有 1 个通过）；新 `tests/integration/test_rca_hva_admission.py` 5 个通过实际 SDK、真实 SQLite 核验每个目标及 REPORT；已有 C3/C07 套件补足错误对象/版本/材料/执行状态、仅有 ID 未确认送达、当前不可见反证仍约束完整 RCA。 |
| 其余运行时与历史消费者（REPLACE/RETAIN） | 收尾前 43 仍失败：原 schema/payload 与 v16 不一致、单目标假定、旧拓扑表示、旧终态路径 | 清理 `test_verifier_action_backend`、`test_realignment_p4a_assignment`、`test_scp_default_retain` 的 REPORT schema/正文读取；`test_r1_cross_scope_authorization`、`test_r1_multihop_integration`、`test_r2_incremental_hypothesis` 等分开检验焦点与真实读授权。保留真正的范围外负控；允许焦点外但已获授权的查询。Handoff 用已交付 span 或真实版本化拓扑引用；原始定位/Receipt 字符串不会被冒充为 HANDOFF 来源。 |
| 当前生产缺陷与未归因（RETAIN / 不放宽） | 每个原节点均进入本轮复核；不是所有失败都能靠换字段解释 | `test_diagnose_entry` 在传输 ACK 前让来源失效，真实 Host 必须返回 `SCOPING_REQUEST_DISCLOSURE_UNPROVEN`，不得执行子工具或发 REPORT；单独保留合法刷新并二次委派成功的正例。最终回归没有未归因失败，也没有确认需要修改生产语义的新缺陷。原172节点的最终映射无 REVIEW_REQUIRED。 |

逐节点复核与最终结果见 `d-final-first-failures.tsv`（对照 d-whole 与复验，不把改名/拆合的节点伪装成原节点通过）。C07 的 `test_current_refutation_requires_review_on_real_sdk_wire` 和 `test_c07_refutation_authority_is_not_the_recipient_view` 继续走真实完成准入；Scope 修订、旧目标版本、无授权材料、未送达和仅有 ID 分别检验，未修改 C07/C09/R5a/R5b。RCA 正负控复用 `report_admission.committed_report`、`report_delivery_record_matches`。测试只读取 Host 保存的来源证明与确认，不注入这两者，不恢复旧 journal 全正文。

代表性输入、输出及代码位置：

- Initial 旧提案含 `summary/unresolved/sufficiency`，实际 SDK 返回 `INVALID_TOOL_ARGUMENTS`。改为 v16 `handoff_readiness=PARTIAL`、`unresolved_premises[].premise/impact_on_diagnosis`；有据陈述用实际交付的 `span:` 或可核定版本化拓扑引用。生产 `scoping_runner.py:805–870` 设置来源门；`sqlite_store.py:598–610` 按真实收件人读唯一信封；GDA 实际收到 `initial_handoff` 并确认其消息 ID，而不是读取旧 `ScopingResult.summary`。
- HVA 旧夹具用 `verification_report.payload.target_version` 或 `agent_reported` 作为正文与交付的代用品。改为 `verification_report.payload.report_ref` 指到正式提交，`report_admission.committed_report` 解引用并自真实 `verification_report_delivered` 校验 digest。仅保存、外部 ACK 失败或只知道正式 ID 时均不能作为 RCA 支持。该 gate 与来源闭包保留。
- 旧测试把 `focus_devices=[目标]` 当成 `exact_targets` 的唯一成员。新测试从合法 Goal 取目标版本，从实际 wire `exact_targets` 核对父可委托范围；另用真实未授权设备验证请求在读及计量前被拒绝。未拿掉负控。`diagnosis/hypothesis_verification/planner.py:728–790` 分别投影目标认识和真实授权。

**保留与退役边界。** 正常 Initial 仅有正式 HANDOFF 正文；Scoping-only 正文只在互斥的 `local_payload` 里。正式 HVA REPORT 所在事务的 journal 和恢复索引只引用 canonical envelope；投影先按收件人、版本、来源重核，确认后才有引用资格。测试侧移除旧 `return_result` 调用翻译，并迁移独立研究 Mock 的提案。源码检查：`case/orchestration/scoping_runner.py` 是 `investigate_structure` 唯一 Host 调用点，固定传入 `validate_handoff`，Directed 另有真实 request；`ScopingReturnResult` / `use_committed_only` 的旧低层分支仍有直接夹具测试，实际生产不会到达，不创建或读取 v16 正式信封，未在 D 扩大改造。GDA 投影 include 内三个老字段选择器已不匹配现有结果类型，序列化不会发送镜像；列为无运行态影响的清理债，不把它写成已删除。历史 P0 研究脚本不当作当前生产消费链。

## 2. T16：嵌套低归档正负控

`tests/integration/test_p27_d_nested_archive.py` 走生产 Case、HVA→Directed Scoping、SQLite、真实 SDK 消息和物理读取模拟。只对**第一个子执行**注入归档字节门，真实归档 append 仍核损耗、逐帧及落盘；父级与第二个子执行使用真实配置，无新生产资源对象。检查同父独立 REQUEST、错误收件人无法按 ID 查阅、兄弟不可打开私有帧、正式 REPORT 的关联、来源证明及交付，且两个子报告的合成标记不直投 GDA。

| 组 | 第一个子执行 | 第二个子执行 / 父 HVA |
| --- | --- | --- |
| 正常控制 | 1 次读取；独立 REQUEST、正式 REPORT 和交付 | 独立读取、正式报告和交付，父仍可形成自己的正式 REPORT |
| 64 B | 首个 Assistant 原生帧 `RUN_LIMIT`；无 Gateway 读、无该子读扣减、无证据引用 | HVA 的实际 Native Tool Result 含 `SCOPING_INTERACTION_RECORD_FAILED`，没有正文或 communication_ref；兄弟正常交付 |
| 800 B | 首个 669 B Assistant 帧可回读；已执行的 1 次读取真实保留并计量，Tool Outcome 归档 `RUN_LIMIT`；失败子执行没有 formal REPORT 或自己的 Evidence Receipt | 当前认证的父投影分别获得自己的合法 Receipt，不继承或伪造失败子 Receipt；兄弟正式 REPORT 和引用、父续接仍成功 |

同时保留父预算仅剩一次/零次决策、等待中父期限到期的正反控。无接续机会不启动子执行；父已到期不伪造提交或确认。原始生产 Mock Wire 与对应数据库保存在 `d-accepted-special-temp/`；定向首验单组与 C1/C3 边界的 11 项记录另见 `d-t16-nested-archive.log`，不与最终合计。

## 3. 最终同版默认与专项

| 回归 | 通过 | 跳过 | 失败/错误 | 耗时 | 日志 |
| --- | ---: | ---: | ---: | ---: | --- |
| 默认全仓 | 1,882 | 63 | 0 / 0 | 789.64 s | `d-accepted-default.log` / `.xml` |
| 可选历史及关键通信安全 | 161 | 1 | 0 / 0 | 388.71 s | `d-accepted-special.log` / `.xml` |

清单日志 SHA-256 `0f19f89898bbcf227a858cfeefa9a7af33b92b003b9bd23adb0a870bf8cce5a5`。相对首遍，20 个旧节点 ID 退出，14 个新 ID 加入，净减 6；包括 15 个旧 RCA 假夹具节点由 5 个新 SQLite 生产测试和既有 C3/C07 正负控接替，1 个旧刷新用例拆成 2 个，新增 3 个 T16 节点，其余为名称或参数 ID 更替。选择器与安全断言的映射见逐节点清单。

收尾中间候选 `d-final-default.log` 挂回档案时出现 5 个首次可执行的旧 Closing/VRP 断言；定向确认后迁移 `test_ca_a_return_only_projection.py` 及 `test_ca_a_vrp_extraction_integration.py`，中断已失效的候选并**从头**运行最终默认版本；中间数字不入合计。

- 默认命令：`python -B -m pytest -q -ra --tb=short --basetemp=<独立目录> --junitxml=<报告>`，没有目录/用例筛选；`ANTHILL_READONLY_CT_ARCHIVES` 指向原只读档案，未开启 Q1 可选节点。
- 可选与关键通信安全单独执行：打开 `ANTHILL_STABILIZATION_Q1_REPLAY=1`，覆盖 Q1、R1 精确历史轨迹以及来源 Proof/撤权/事务/版本/预算/RCA；重复用例不与默认计数相加。Q1 默认 4 节点，启用可选后 6 节点。切点 21–545 / 22–577 的旧 v13 REPORT 保留历史语义，但没有 v16 信封、来源证明和当前交付身份，不能取得今天的 RCA 引用资格；这个安全拒绝才是正确回放，不伪造历史成功或失败。
- 全部跳过节点与原因为 `d-final-skips.tsv`；详见下方汇总。未新增 skip/xfail，也不把未实际执行的历史/设备覆盖当成通过。
- 原始归档：对本轮显式核查的原始归档记录完整前后 SHA（Q1 baseline/手工 Q1、CA-A 两套回放、Q37 长回放、C0 P7、E0、R1 精确 Q1/Q37），历史 SDK 和 SQLite 以只读方式读取。原 `feat/repair` 跟踪差异 SHA 保持 `d8e6fecb1567310a4b549f130f984b27a14429b7fed82fd416f73ce0c2962949`；未清理或覆盖用户改动。

**逐项 skip 核对结论：** 默认 63 项 = 50 项因可选历史输入未在该工作树按默认配置启用（K5、P2、Q1/Q37 原 SDK/SQLite/捕获等）＋12 项 R5a 读引用参数矩阵的既有不适用组合（并非本协议的 T14）＋1 项明确需真实 Containerlab 的测试。本轮 default 比首遍少 12 个 skip：7 个既有 CA-A 历史测试与 1 个 VRP 历史用例（其中 5 个需补 v16 测试消费者），以及 4 个 Q1 基线节点。专项另执行两组 R1 精确原始档案节点，本组唯一跳过为缺 Q37 私有 Anchor SDK。保留六条 pytest/JUnit 警告（包括 record_property 与 xunit2 报告格式），不影响业务断言。没有发现断网守卫拦截出站的日志。

对 3,937 个显式核查的原始归档文件，SHA 前后清单完全相同；清单 SHA-256 `1c3c84e9d89496a4639c08548b081eec9ea2d7c39bb8220cb412ee6503dc7097`。前后源码、测试、Git 状态及原 feat/repair 指纹比对无差异；`d-accepted-identity.diff` 与 `d-accepted-archive.diff` 均为空。

## 4. T01–T16 同版矩阵

| ID | 实际检查 | 结果 |
| --- | --- | --- |
| T01 | Initial PARTIAL 正式 HANDOFF，无需 Agent 填 structure_update；GDA 独立 Receipt | 通过 |
| T02 | Scoping-only 有据 SUFFICIENT、PARTIAL、空充分拒绝与 Closing，readiness 与 Host outcome 分离 | 通过 |
| T03 | GDA→Directed、HVA→Directed、GDA→HVA 三个生产入口正式 REQUEST–REPORT | 通过 |
| T04 | 无已知 H 或拓扑锚可提开放问题，焦点不扩大/缩小授权，不自动挂到 H | 通过 |
| T05 | 两个同父子执行的 ID/回返隔离，先返回正确父 HVA，再由 HVA 自主完成 | 通过 |
| T06 | 动作幂等、错误内容/动作/角色不能复用，不造新独立 REPORT | 通过 |
| T07 | 当前版本与历史版本分离，旧报告留档不替当前证据 | 通过 |
| T08 | 错类型、伪造、未确认、过期或旧版本负控；locator 不变 citation | 通过 |
| T09 | 合法等权限披露；受限未列入 basis、折叠历史、递归缺证明和撤权均 fail closed，独立 Receipt | 通过 |
| T10 | 提交/归档/期限失败无伪造正式 Agent 通信；真实 Host STATUS | 通过 |
| T11 | 保存后未送达只重投同一信封；真实确认及 digest，无重复记账 | 通过 |
| T12 | C07/C09/R5a/R5b 与独立完整机制、双假设、配置锚及反证；limitations 实际可见 | 通过 |
| T13 | Q37 11/22/24 三档，每档 3 次 GDA Mock HTTP，见下表；可信 Provider 与应用容量分测 | 通过 |
| T14 | v16 单一生产通信权威；同版默认全仓、原归档和旧节点逐项复核 | 通过，关闭 |
| T15 | 同版有限 Case 32 次模型额，HVA 23 次调用/22 次合成读取，越旧人工门且真实计量及 GDA 接续 | 通过 |
| T16 | 父一次/零次、子执行中到期、低归档读前/后边界、独立兄弟无串扰 | 通过 |

最终生产包的 Q37 StaticReplay 复跑（同一代码，没有真实设备或模型；每个 Case 的 UUID、计时值及 HTTP SHA 自然不同）：

| Case 实读 | GDA HTTP body，B | Scoping / GDA Receipt | 正式 HANDOFF / 可信确认 |
| ---: | --- | ---: | ---: |
| 11 | 128,346 / 130,974 / 133,111 | 12 / 13，零交集 | 1 / 1 |
| 22 | 197,377 / 207,922 / 211,475 | 26 / 33，零交集 | 1 / 1 |
| 24 | 205,523 / 215,842 / 218,966 | 29 / 35，零交集 | 1 / 1 |

三个 Case 分别含 17、28、30 条 `llm_finished`（含 Scoping 与 GDA）；GDA 都走完入口、合法后继查询与 Mock 终止。实际 HTTP body SHA、SQLite、原始捕获和 `receipt-check.json` 在 `d-final-t13-{11,22,24}/`。最大包 218,966 B，成功跨过旧 200 kB 应用门。局部路径候选未被宣称为实际转发。

## 5. 剩余项与合并边界

满足**离线工程合并条件**，仍保留真实环境和可选私有历史覆盖缺口；未承诺恢复 v13 的运行权威。等待独立的 Git 提交/合并授权；后续应纳入本次未跟踪的新用例并重新核对指纹。 D 没有报告需变更既有设计才能解决的生产缺陷。

仅保留现有各阶段冻结设计。无兼容权威、无生产 Prompt / E–C–H / SCP / 角色职责变更。研究 Mock 不作为真实模型认知证据。旧私有归档不是 v16 可恢复执行状态；未提供的历史工件和真实运行环境不由断网验收替代。即便达到工程合并条件，本轮也不执行合并、提交、推送或打标签。
