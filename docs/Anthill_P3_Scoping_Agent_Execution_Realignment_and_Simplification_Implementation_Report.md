# Anthill P3 Scoping 执行链整改实施报告

2026-12-06 · CTBench 实验调用 0 次 · 真实设备读取 0 次

## 基线与实施范围

以 P2 冻结代码 `9fc746f4d9279f338a0e4d6a11894480e0a5b2f7` 为对照，工作分支以 P2 报告提交 `8299a32` 为起点。按仓库 `AGENTS.md` 和已冻结的 P3 规格 D-P3-1–8、§12.1 A1–A8 完成 P3-B 至 P3-E。沿用 P3-A 对七项历史失败的源码归因。真实模型能力留给单独授权的 P4。

工作树已有 P3 实现。本轮继续修复确认窗口的覆盖合并、末次调用的工具可用性和委派模型上限，补齐受控 SDK 主轨迹与取消、空种子覆盖，并迁移依赖旧默认值的测试。保留用户已有的 `.gitignore` 改动及历史实验。

## 入口、权限与数据交接

模型入口为 `CLI → build_application → VerificationCaseApplication.start → run_diagnosis → ScopingRunner.initialize_scoping`。Application 在文本解释确有缺口时调用独立的 `# Task Interpretation`，核定建议种子后初始化 Task、scope、账本和单一当前图。D1 初始化和显式验证计划沿用原入口。模型 Case 初始化后有且仅有一次初始 Scoping。无可用合法材料和读取能力时持久化阻断原因。独立模式在同一交接完成点结束 Case。

初始 Pass 以 Task 和受信清单确定设备权限，已选择的种子、当前足迹各自投影。成功且适用的初始读取在既有事务内更新观察足迹，故障归因范围和精确目标保持原先授权。委派 Pass 叠加当前 scope、父 Assignment、精确选择器及操作约束。HVA 父级原始材料的 stream、freshness 和来源检查沿用既有授权函数。未知能力可按现有安全准入读取，目录和 daemon 成功回显保留各自适用范围。

`Gateway → DiagnosisReadCoordinator → SQLite → EvidenceAccess → SDK` 先归档后交付。Host 在 SDK 确认后登记角色窗口。单个适用窗口可用 `obs:`，多窗口使用明确的 `receipt:` 或适用已交付 Span。规范化 Evidence 保留适用性和角色交付检查。图提交与查询使用 P2 的节点、边和来源，事务拒绝时之前的合法采集可保留。GDA 通过自己的权限与交付窗口取得原文。

## 三设备 Mock SDK 主轨迹

`tests/integration/test_p3_scoping_execution.py` 在 OpenAI SDK MockTransport 和 CTBench Mock 网关边界注入回放，运行生产 Host、SQLite 和 GDA 交接。命令为 `display lldp neighbor`。回显为合成的双端局部观测。Case 初始种子为 SW1，设备授权是 SW1、SW2、SW3，SW3 排除故障归因。

| 调用 | 模型动作及实际结果 | 请求体 B |
| --- | --- | ---: |
| 初始化 | 解释建议含 SW4，Host 核定后只保留 SW1 | 5,479 |
| Scoping 1 | 读取 SW1，回显归档，下一轮收到 stdout | 23,433 |
| Scoping 2 | 用 SW1 已确认窗口提交接口和邻接 Lead | 26,888 |
| Scoping 3 | 根据 SW1 的报告选择 SW2 | 26,742 |
| Scoping 4 | 根据 SW2 的报告选择 SW3，派发前足迹为 SW1、SW2 | 29,358 |
| Scoping 5 | SW4 请求在 `device` 拒绝。独立图更新同批提交两条 `PHYSICAL_LINK` 和局部 Lead | 31,215 |
| Scoping 6 | 四个查询读取相同节点与边 ID。路径 `COMPLETE / UNVERIFIED` | 34,928 |
| Scoping 7 | Agent 显式 return，Host 保存 `ANSWERED / RETURN_RESULT` | 39,479 |
| GDA 1–2 | 收到两条边和交接引用，独立取得 SW1 原文后主动结束受控诊断 | 58,676 / 59,832 |

两条边保存为 `topology:edge:c9c9eeea478df200ab15ff5dded3a8ac`、`topology:edge:af586b33e15e7ccb27482309fcaccd05`。SQLite 只读重开核对授权、三条 Observation 和同一图。SW4 零派发、零读取计费。三条 stdout 的确认覆盖分别为 `[0, 72)`、`[0, 105)`、`[0, 107)`，从归档重读的 SHA-256 与 Observation 和 receipt 一致。 [主轨迹](../.anthill/p3-scoping-offline/focused/test_scoping_follows_material_0/scoping-sdk-exchange.json) · [归档校验](../.anthill/p3-scoping-offline/verified-archives.json)

主轨迹账本为 Scoping 7 次模型派发、3 次物理读取、7 次 Evidence Access、1,457 B Archive Scan 和 1,173 B Model Raw。另有 1 次初始化解释和 2 次 GDA Mock。合法引用和图提交与实际窗口获取各按现有职责结算，重复投影按 SDK 实际发送字节计费。

## 相同输入下的 SDK 对照

同一个 CE 单设备、read_cli-only fixture。原始问题、79 B 回显、模型及 SDK、脚本动作与预算一致。旧代码来自 P2 冻结提交的本地只读快照。使用 SDK 请求体实际字节，Schema 使用紧凑 JSON，文本使用 UTF-8。动态 ID 和时间导致少量差异，未测量真实 token。

| 指标 | P2 | P3 | 变化 |
| --- | ---: | ---: | ---: |
| 解释完整 HTTP body | 7,671 | 5,446 | −2,225 B |
| Scoping System Prompt | 1,820 | 2,023 | +203 B |
| 首轮 native tools | 17,457 | 17,497 | +40 B |
| 首轮 native user | 3,663 | 2,845 | −818 B |
| 首轮 native HTTP body | 23,466 | 22,817 | −649 B |
| 第二轮 user（含 79 B 回显） | 7,168 | 4,848 | −2,320 B |
| 第二轮完整 HTTP body | 28,692 | 26,461 | −2,231 B |
| Scoping 模型派发 | 2 | 2 | 0 |
| 物理读取 / Evidence Access / Archive Scan / Model Raw | 1 / 1 / 158 B / 79 B | 1 / 1 / 158 B / 79 B | 0 |

`read_cli` 必填从 `device, command` 增为 `device, command, purpose`，目的是保留实际读取意图。读取型工具的判别字段按实际校验公开。该 fixture 暴露六个可用工具，另一个 `read_network` 随已授权、适用的结构化能力暴露。两个版本都接收 Agent 的 `return_result`。仅有 CLI 材料且未提交环境结构时，P2 结果为 PARTIAL，P3 为 BLOCKED。 [P2 SDK 请求](../.anthill/p3-scoping-offline/wire-p2.json) · [P3 SDK 请求](../.anthill/p3-scoping-offline/wire-p3.json)

## 资源、充分性与消费者处置

普通初始 Pass 局部限制为 12 次读取、18 次模型派发、24 次 Evidence Access、64 KiB raw 和 180 s。Case 对下游预留 3 次模型派发、2 次读取、16 次 Access、16 MiB scan、32 KiB raw。独立模式使用相同局部上限。GDA/HVA 委派采用显式子额度，HVA 从父 lease 计算。有效额度取 Case 可用、适用父剩余、局部剩余与后端模型上限中的约束值。局部用量只从局部扣减。末次已计量调用仅暴露提交与返回。

窗口覆盖合并先将前轮区间规范为同一类型，连续交付首窗和尾窗可正常确认。进展依据本轮实际确认的新材料和结构、Need、Lead 的实质变化。保留一次有资源且有已获材料的结束机会。具备目标相关可交付结构并满足其他条件后，明确的 `SUFFICIENT` 才可记录 `ANSWERED`。结构路径是否存在与实际转发分开评估。

| 处置 | 文件、符号和现有消费者 |
| --- | --- |
| EXTRACT / DELETE | `diagnosis/scoping/agent.py` 的解释职责移至现有 `merge.py::propose_task_interpretation`。退出 `ScopingAgent` 解释协议、公开解释注入、CLI `--scoping-agent`。Application 调用解释，Scoping 模型保留 native 调查。 |
| DELETE | Application `_probe_live_capabilities`、Containerlab `probe_device_capabilities`、布尔开关与 `capability_probe_issues` 投影退出。保留网关、清单、静态能力、精确 view 和审计历史。 |
| REPLACE | `bootstrap.py`、`cli.py`、`run_scoping_experiment.py` 改用显式 Scoping-only 与 limits 参数。移除产品跳过开关、provider 时限特判、实验截断 GDA monkeypatch。 |
| REPLACE | `scoping_runner.py::_ScopingPass` 和 `read_coordinator.py` 管理实际授权交集、读提交后的足迹、取消时计量，以及原调用方交接。旧 seed 固定 initial read boundary 退出。 |
| REPLACE / DELETE | `dynamic_scoping.py::investigate_structure`、`context_projector.py::scoping_model_input` 保留单一停滞计数和 Scoping 投影。移除旧重复 closing／资源字段与共享诊断状态镜像。逐项错误保留 call ID。 |
| RETAIN / ADAPT | `topology_update.py` 使用 P2 单图、事务和来源表达，调整已确认窗口的选取。保留 SQLite v10、D2、GDA/HVA gate、独立 Assessment 和精确引文消费者。 |
| INVESTIGATE | 真实环境中 LLDP alias 的可信 inventory 来源仍需核定。Mock 主轨迹使用分别确认的规范接口和双端回显，未核定的远端标签保留 Lead。历史 FRR profile 验证夹具仍缺显式配置段授权。 |

生产 Python **+896 / −1,117 / 净 −221**，运行时 Prompt **+2 / −2 / 净 0**，测试 **+693 / −659 / 净 +34**，执行与实验脚本 **+40 / −87 / 净 −47**，README **+7 / −16**。统计排除报告和用户原有 `.gitignore`。替换后的旧生产符号扫描为空。对改动文件执行 Ruff 导入和未定义变量检查，新主轨迹通过完整 Ruff，`compileall`、`git diff --check`、三处 CLI `--help` 均通过。宽口径 Ruff 仍有历史及预存的样式告警，本轮未做全库格式化。

## T01–T24 免费验收

| 场景 | 结果与实证 |
| --- | --- |
| T01 | 通过。主轨迹一轮任务解释、一次 initial Pass，首轮前物理读取为零。 |
| T02 | 通过。解释缺口、未授权种子、用户归因限制及 D1 初始化的现有回归。 |
| T03 | Scoping 路径通过。无自动物理 probe。Containerlab Gateway 区分未授权、未支持及参数错误，按需 BGP 读取按实际工作计费。FRR 验证夹具的历史 AWAITING_ATTESTATION 正例仍失败，见全量对照。 |
| T04 | 通过。空 seeds 且有合法清单可读取，零读与无可用材料显式 BLOCKED。D1 和显式计划回归通过。 |
| T05 | 通过。SW1 归档交付后提交认识，逐轮选择 SW2、SW3。 |
| T06 | 通过。未授权 SW4 零派发并保留 SW3 的来源线索，越权的同批动作未阻塞合法提交。 |
| T07 | 通过。别名测试保留来源、版本和同名隔离，SW3 的观察与归因权限分开。 |
| T08 | 通过。HVA 父范围外拒绝，范围内子图与原文重新交付，GDA 委派服从当前活动范围。 |
| T09 | 通过。读额度归零时仍可用已交付材料、查图和合法提交，拒绝凭空来源。 |
| T10 | 通过。SDK 首窗直接交付，随后提交及 SQLite 重开可追溯。 |
| T11 | 通过。4,096 B 首窗与 741 B 尾窗分别确认，完整原文覆盖按实际区间累计。 |
| T12 | 通过。测试覆盖无权限、归档失效、时间和角色隔离、SDK 未确认及裁剪后的来源拒绝。 |
| T13 | 通过。native 工具正负例、错误字段反馈及单错隔离。 |
| T14 | 通过。主轨迹同一 ID 查询与路径，P2 回归覆盖缺边、未知和冲突状态。 |
| T15 | 通过。拓扑事务拒绝和 Journal 失败回滚，保留已付读取计量。 |
| T16 | 通过。Case 与局部/父资源、独立及普通预留、重试、截止与实际派发核对。 |
| T17 | 通过。末次有账本额度的提交与返回、资源耗尽保存已有输出、裸材料阻断。 |
| T18 | 通过。重复同窗、无新材料和重复无效请求有界结束。确认新窗口或结构提交可继续。 |
| T19 | 通过。同批无权限动作隔离，归档材料在后续 SDK 响应前确认，提交按响应前快照校验。 |
| T20 | 通过。目标与已有图不匹配时无充分结论。结构路径完整和运行状态未验证可并存。 |
| T21 | 通过。GDA SDK 按自己的 receipt 重读，委派交回原 HVA，v10 重开及 checkpoint 验证。 |
| T22 | 通过。超时、归档失败、事务回滚，以及实际派发前后两个取消边界。 |
| T23 | 通过。SDK 工作集与图交接审查，Scoping 未写入 E–C–H，无重复旧调查入口。 |
| T24 | 通过。当前收集 2,189 项均有执行记录，新增失败 0。回归、D2、CLI、统计与证据记录均可复核。 |

## 历史失败与退出记录

**P3 软件验收 PASSED，按冻结 P2 失败基线核对。** 全量运行 2,178 通过、7 历史失败、1 跳过。随后加入的空种子与两种取消用例通过。独立补充运行共 5 通过，其中 2 项与全量运行覆盖同一契约。因此当前收集的 2,189 项合计 **2,181 通过 / 7 历史失败 / 1 跳过**。跳过的是 `tests/e2e/test_live_containerlab.py::test_live_lab_discovery`。专项运行另有 314 项通过。 [全量日志](../.anthill/p3-scoping-offline/full-verified.log) · [补充日志](../.anthill/p3-scoping-offline/supplemental.log) · [专项日志](../.anthill/p3-scoping-offline/focused.log)

P2 收集 2,195 项，P3 退出或迁移了 18 个 node ID，新增或替代 12 个。迁移涵盖旧自动探测、生产 skip、旧限额名与多轮 closing 的断言。现有的授权、归档、父级限制、回滚和预算断言覆盖继续执行。 [收集对照](../.anthill/p3-scoping-offline/collection-diff.txt)

| 历史失败 node ID | 已复现原因与去向 |
| --- | --- |
| `tests/diagnosis/test_agent_roles.py::test_packaged_role_uses_full_prompt[diagnosis.verifier]` | Verifier 实际角色 version 27，fixture 期望 25。留 P5 核定角色版本。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[False]` | HVA 的 BGP 配置段缺少 fixture 授权，后续脚本取缺失的 read_feedback。留 P5 核定。 |
| `tests/integration/test_p4_a_5_epistemic_recovery.py::test_shared_claims_drive_next_goal_and_configuration_rca[True]` | 相同授权前置失败，该参数的 RCA 路径仍待 P5。 |
| `tests/unit/test_device_config_capability.py::test_permission_policy_allows_bgp_by_default` | Policy 默认配置段白名单为空，保留显式授权语义，后续迁移测试正例。 |
| `tests/unit/test_p4_a_1_open_goal_and_assessments.py::test_collaborative_acquisition_before_premises_is_bounded_and_preserves_scope[True]` | 协作 fixture 没有将 Task 的 BGP 配置段传给 Policy，原有权限检查返回拒绝。留 P5。 |
| `tests/unit/test_raw_outputs.py::test_committed_case_authority_and_legacy_observations` | SQLite 重开时用当前 Task 复核，正例 Task 缺显式 BGP 配置段。后续迁移 fixture 并保持当前授权和跨 Case 校验。 |
| `tests/verification/test_plan_admission.py::test_model_planner_proposes_policy_while_frr_profile_awaits_attestation` | AWAITING_ATTESTATION 投影已通过。计划的配置 option 缺 Task/Policy 的配置段授权，Adapter 派发为 0。留验证计划专项。 |

真实 Scoping 验收状态为 **DEFERRED TO P4**。本轮软件轨迹可用于复核 Host 执行、授权、证据交付、预算和 GDA 交接。真实 Q1 认识质量、环境缺口和主动交接需在 P4 的一次独立实际实验中评估。

## Finalization

用户已接受 P3-B 至 P3-E 的阶段性实施和验收。D-P3-1–8 与 §12.1 A1–A8 均为 **ACCEPTED / FROZEN**，P3-A 至 P3-E 均为 **COMPLETED**。Software Acceptance 为 **PASSED**，Live Agent Acceptance 为 **DEFERRED TO P4**。

正式记录为 **2,181 passed / 7 failed / 1 skipped，新增失败 0**。其中全量执行 2,178 通过，补充运行覆盖另外三项唯一用例。T03 保留历史 FRR AWAITING_ATTESTATION 正例失败，实际阻断仍为配置段缺少显式授权。收尾仅改文档和归档，生产源码、测试、运行时 Prompt、权限和 Schema 均沿用已验收提交 `adb9d2959f83c0a24c8c4397c5b9ab2028518ade`。

### 七类工具的实际 SDK Schema

每行以 SDK 已发送的完整 Tool 定义计算紧凑 JSON UTF-8 字节数，包含 `type`、函数名、描述及 parameters。原 CE 抓包只有 READ_CLI。为覆盖第七项，用同一离线 fixture 在两版加入已授权的 READ_BGP_ROUTE，只补抓 SDK 定义，脚本仍只执行原 CLI 读取。下表取两版均暴露七个工具的首个 native 请求。

| 工具 | P2 → P3 字节 | 顶层必填 P2 → P3 | 条件约束及实际校验 |
| --- | ---: | --- | --- |
| `read_network` | 2,328 → 2,328 | `device, operation, purpose` → 同 | 两版按设备和操作组合复核；具体能力约束 `scope` 和 `args`，例如路由前缀或配置段。 |
| `read_cli` | 552 → 519 | `device, command` → `device, command, purpose` | 两版按设备白名单和命令准入复核；`refresh_reason` 用于有明确目的的再采集。P3 需要真实读取意图。 |
| `load_skill` | 494 → 494 | 无 → 无 | 两版在调用校验要求 `skill_id` 或 `query`，`section` 可选。 |
| `submit_topology_update` | 6,091 → 6,091 | 无 → 无 | 两版新增对象须用 `object_type, identity`，已有对象可用 `node_ref`，互斥。关系必填 `source, target, relation_type`，对象端点按目录核验。Lead 需要 `statement`，删除需要 `ref, reason, basis_refs`，Need 提议需要 `kind, question`，回答需要 `need_ref, answer, topology_refs`。来源适用性和批次原子性由 Host 校验。 |
| `return_result` | 693 → 693 | 无 → 无 | 两版均允许摘要、充分性、未解项和限制。默认 `PARTIAL`，交接 outcome 由 Host 根据实际提交与必要覆盖确定。 |
| `inspect_evidence` | 5,144 → 5,217 | `request` → 同 | 两版实际调用均需 `request.operation`；P3 在各子 Schema 显式列为必填。inspect 需 `ref`，read 需 `observation_ids`，search 加 `query`，结构选择加 `kind, anchor_byte`，list 无其他必填。 |
| `query_topology` | 4,476 → 4,476 | `mode` → 同 | 两版 GET_NODE、GET_RELATION_DETAIL、FIND_PATH 分别要求 `node_ref`、`relation_ref`、`path_goal`，GET_NEIGHBORS 要求 `device`。精确查询排除多余过滤条件，FIND_PATH 省略 cursor。 |

七工具数组 **19,786 → 19,826 B（+40 B）**，六工具数组同样增加 **40 B**。工具 Schema 总体持平。七工具受控请求首轮 user 投影 **5,391 → 4,572 B（−819 B）**，整请求 **27,777 → 27,127 B（−650 B）**。原六工具配对首轮和第二轮 user 文本分别净减 **818 B**、**2,320 B**。实际体积收益来自解释分离和上下文投影，统计未以字节数估算 token。 [逐工具 JSON](../.anthill/p3-finalization/frozen/sdk/schema-comparison.json)

### 消费者闭包

| 处置 | 核查结果 |
| --- | --- |
| DELETE | 生产、CLI/Bootstrap、配置和实验脚本中旧 Scoping 解释协议、注入参数、自动 Capability Probe、生产 skip 及 provider 局部时限特判均无引用。 |
| EXTRACT | `merge.py::propose_task_interpretation` 是初始化解释调用，`ModelScopingAgent` 执行 native 调查。独立入口复用 `initialize_scoping`，保存交接后退出。 |
| REPLACE | `investigate_structure` 使用一个 `no_progress` 计数与已计量的末次机会，旧 closing 字段和重复配额镜像退出。Scoping 专用投影收敛于 `DiagnosisContextProjector.scoping_model_input`，SDK 层再做通用脱敏、裁剪和交付确认。 |
| RETAIN | `probe_gw` 仍为网关实例，消费许可命令目录、平台和精确目标信息。GDA/HVA 各自的终止、精确证据和判断契约继续由原角色消费。SQLite v10 与历史事件可追溯。 |

本规格与报告通过精确路径纳入独立 P3 收尾提交，现有忽略规则继续使用。P4 唯一基线是该收尾提交。完整 Commit Hash 记录于 P4-A 报告和本地冻结清单。独立归档包含文档、JUnit/回归日志、节点收集差异、两组 SDK 对照、三设备请求与响应、SQLite 快照、原始回包及完整性记录。 [冻结清单](../.anthill/p3-finalization/frozen/manifest.json) · [消费者扫描](../.anthill/p3-finalization/frozen/checks/consumer-scan.txt)

本轮收尾及 P4-A 的 Provider 真实请求数为 **0**。
