# Anthill P0-F 三角色生产集成验收

## 基线和测试入口

P0-E 起点为 `1fae7caaa1dd5b2ba49a45508bdd3cb97b71290d`，包 SHA-256 为 `b8b08a79ed65a77764c6959fa4e10df1f9a0193153c453266d6726bfcf5108f1`。本阶段增加 CTBench 私有 SDK 审计开关及离线统计脚本，最终包 SHA-256 为 `69e3f610aac5471f3bdc6be61be51e0028fd0b7df426e211252adc0b91488d2d`。正常生产链与测试所用诊断配置一致，原有用户工作继续在工作树保留。 [P0-E 实施报告](Anthill_Context_Engineering_P0_E_Delivery_Semantics_Implementation_Report.md)

`test_runner_native_scoping_verification_and_close[full]` 调用现有 CTBench CLI、Bootstrap 和 Application。真实工具调用依次触发 Scoping、GDA、HVA、REPORT 保存、GDA 接收及合法诊断结束。受控环境替换公开网络捕获和模型响应。持久化日志有 3 次 Scoping、5 次 GDA 和 1 次 HVA 请求，seq 83 保存真实 HVA REPORT，seq 90 送达 GDA。9 个 SDK 样本逐个与 MockTransport 实际 HTTP 正文以及 SQLite 开始事件的 SHA-256 相符。完整机制、局部前提和回读终止分支分别验证。测试未手工写入报告。 [生产 CLI 样本索引](../tmp/anthill-p0-f/mock-summary.json) [生产 CLI 实际 SDK 样本](../tmp/anthill-p0-f/qualified/test_runner_native_scoping_ver0/run/sdk)

Run03 的 217 字节真实历史回显在已读及未读两个变体中回放。其归档授权、折叠引用、HVA 自己的交付和独立未决报告均经生产 Host 和 SQLite 核验。双侧授权与完整 CLI 链路由其他 fixture 共同验证。未将固定历史材料当作现场观测。 [历史材料回放](../tests/integration/test_p0_c_knowledge_access.py) [C6-A 审计](archive_gda/Anthill_GDA_C6_A_Real_Agent_Stability_and_Engineering_Audit_Report.md)

## T-P0-01 至 T-P0-24

| 编号 | 软件验收及证据 |
| --- | --- |
| 01 | 旧 Need、Lead、PathGoal、Prior 和 CaseContext 名称在生产 src/scripts 定向搜索无命中。P0-A SQLite、入口及 Scoping 回归复用。 |
| 02 | `test_cli_exclusion_reaches_the_contract_without_blocking_reads`、Scope 修订及可读而不可归因的 Host 正反例。 |
| 03 | 初始 Scoping 实际命令、结构及材料交接，生产 CLI 全链路及 `test_scoping_follows_material_beyond_initial_seed`。 |
| 04 | `test_configuration_path_query_keeps_policy_and_source_on_wire` 检查带来源的标准化配置路径和缺少配置事实时的 UNKNOWN。现有 Containerlab 对 `READ_DEVICE_CONFIG` 的配置关系标准化缺口仍在。 |
| 05 | Scope、E–C–H 和原文的陈旧绑定拒绝，`test_dispatched_mechanism_revision_must_still_be_current` 与 SQLite 原子写入。 |
| 06 | SQLite 恢复、图导出和旧格式拒绝应用于各自历史测试。当前程序只读拒绝 C6-A schema 12，历史审计使用 immutable SQLite。 |
| 07 | `test_selected_semantics_stable_across_case_ids_and_storage_order` 核对跨 Case 和存储顺序的实际 SDK 成员。 |
| 08 | Run03 回放目录可发现，未交付归一化事实被拒绝。实际归一化事实正文在相应具备资格的引用正例中通过。 |
| 09 | 精确 217 字节原文、折叠后 Claim、locator cue、合法 Assignment 和独立 HVA 实际启动。 |
| 10 | 未交付同源 normalized 不能 Cite，非法 cue 不扩大 scope，权限与命令核定保留。 |
| 11 | `test_run03_capture_cue_dispatches_independent_hva[unread]` 的未读已授权 locator 允许 HVA 取得自己的材料。 |
| 12 | EvidenceAccess 的重叠、间隙、UTF-8、不同流、截断及不同来源测试。 |
| 13 | 同一来源稳定 span 跨折叠，精确恢复使用归档，受控窗口恢复无新增网络读取。 |
| 14 | SDK 可信但非法动作保留持久化回执，拒绝范围未交付的对照。 |
| 15 | 超时、连接失败及成功重试缩小范围后，实际尝试记账，确认只取成功请求。 |
| 16 | SQLite Receipt 写入异常阻止依赖动作，跨进程只读日志恢复。旧事件重复冲突拒绝和 pool 重复保护沿用现有事务。 |
| 17 | Scoping、GDA 和 HVA 主体隔离，独立 Assignment 回执，HVA 同批两条成功反馈及一条拒绝。 |
| 18 | `test_sdk_binds_only_delivered_hypothesis_versions` 覆盖折叠旧版本、当前版本未送达和歧义。机制修订使旧报告失去资格。 |
| 19 | `test_revocation_before_transport_blocks_final_wire` 针对静态、近期、动态和重试中的授权变化检查实际 HTTP 发送。 |
| 20 | 连续交互保留已确认动作及真实错误，有界折叠和主动重水合。受控场景保留必要材料，单请求无重复原文窗口。 |
| 21 | 原生批次和工具 Schema 检查，拒绝同批读取结果被提前用作未交付引用。 |
| 22 | 真实 REPORT 的保存、失败送达后同报告重试、全部失败后的只读恢复。FAILED 状态不伪造报告。 |
| 23 | 完整 Gate 拒绝报告缺失、错目标、错版本、未送达、局部、未决及当前完整反证场景。C07 最终 GDA 反证交付缺口留在 P2，资格规则未修改。 |
| 24 | 实际请求 SHA、attempt、作用域、独立轮次、预算、覆盖与请求组件计量。无 Provider 用量的免费请求将 Token 及缓存标为 unavailable。 |

联合证据由 schema/Host/SQLite 的实际生产测试提供。现有 P1 认知原语、P2 自主授权及 Read Gate、P3 正式部分诊断和终态映射保持原范围。P0 的当前保护与真实模型自主能力是两个独立的验收面。

## 请求体与连续性

同一固定 fixture 对照旧基线和本阶段真实捕获。System、Tools、静态、近期交互与动态视图以 UTF-8 字节计，原文是这些组件内的子集。 [逐请求配对](../tmp/anthill-p0-f/sdk-comparison.json)

| 角色 | 请求数 | HTTP bytes | System | Tools | 静态 | 近期 | 动态 | 原文 / 请求内重复 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GDA | 11 | 511061 → 515816 | 37576 | 348341 | 8173 | 5151 → 4877 | 98958 → 102637 | 470 / 0 |
| HVA | 1 | 33535 → 33904 | 2302 | 18869 | 905 | 0 | 10113 → 10444 | 205 / 0 |
| Scoping | 7 | 198593 → 196593 | 19467 | 111097 | 4179 | 16189 → 12644 | 39226 → 41617 | 568 / 0 |

GDA 的相邻 HTTP 正文共同前缀中位数从 3629 增至 8139 字节，Scoping 从 2937 增至 3359。GDA 总 HTTP 字节增加 4755，工具 Schema 占本组 GDA 体积约 67.5%。GDA 11 轮中，历史确认范围与该轮正文范围各提供 22 组。顶层 stdout 的 seen/visibility 镜像和逐流状态存在重复呈现。范围、原文在场状态和可复制引用仍参与现有工具回退，P0-F 保留接口，真实运行中核查它们是否产生机械摩擦。固定场景保留 GDA 折叠与恢复各一次，Scoping 有三次折叠，受控恢复不触发新物理读。公共前缀长度只能说明文本可复用，缓存命中率、Token 与成本改善需要真实 Provider 计量。

## 真实实验前置条件

已用只读历史 SQLite 核对模型 `deepseek-flash`、温度 0、thinking disabled、输出上限 6000 和全案 36 次调用。当前配置仍使用 `api.deepseek.com`，凭据存在且未输出。沿用 24 次 NETWORK_READ、64 次 EVIDENCE_ACCESS、131072 MODEL_RAW_BYTES、67108864 ARCHIVE_SCAN_BYTES、2 次 SCOPE_PIVOT、480 秒 Case 模型期限及 GDA 20 轮。Scoping 用既有 12 次读、18 次调用、180 秒执行限制和现有保留额度。模型角色时限来自原角色配置。CTBench 健康及 Q1 设备清单接口均返回 HTTP 200，授权设备均在清单。Q1 本地 910 份文本捕获的路径和文件内容清单 SHA-256 为 `d3b4bbf12da227d1bd79c56f6c40c62405449aeb7b706bd78b19d75c73fb1fd1`。新增 `--archive-sdk` 只在独立运行目录保存脱敏的 SDK 请求、响应和原始字节摘要，不改变模型请求。真实费用按响应提供的 Token 和对应时段公开价估算。 [DeepSeek 计费口径](https://api-docs.deepseek.com/quick_start/pricing/)

| 处置 | 范围 |
| --- | --- |
| RETAIN | 唯一 Workbench、三角色边界、SQLite、read-only Gateway、原生 FC 和独立 REPORT Gate。 |
| ADD | CTBench 可选 SDK 审计与只读统计脚本。摘要与 SQLite 实际尝试对账，失败、无响应或未发送的准备事件各自可区分。 |
| DEFER | 当前 Containerlab 配置路径 Parser 缺口，既有 C07、P1、P2 和 P3 能力，以及真实 Provider 连续性及成本价值。 |

## 测试复现

```sh
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider --basetemp tmp/anthill-p0-f/qualified \
  tests/integration/test_ctbench_runner.py tests/integration/test_workbench_consolidation.py \
  tests/integration/test_p0_c_knowledge_access.py tests/integration/test_p0_d_hybrid_context.py \
  tests/integration/test_c1_evidence_admission.py tests/integration/test_c2_unified_cognition.py \
  tests/integration/test_c3_report_authority.py tests/integration/test_hva_verification_update.py \
  tests/integration/test_p4_a_5_epistemic_recovery.py tests/integration/test_p3_scoping_execution.py \
  tests/integration/test_unified_topology_acceptance.py tests/integration/test_runtime_p01.py \
  tests/unit/test_evidence_access.py tests/unit/test_sqlite_domain_store.py \
  tests/unit/test_topology_query.py tests/unit/test_scope_revision.py
.venv/bin/python -m pytest -q -rs --tb=short -p no:cacheprovider
.venv/bin/python tmp/anthill-p0-f/compare_sdk.py
.venv/bin/python scripts/audit_ctbench_context.py tmp/anthill-p0-f/qualified/test_runner_native_scoping_ver0/run
```

[联合验收日志](../tmp/anthill-p0-f/qualified.log) [全量回归日志](../tmp/anthill-p0-f/final.log)

定向联合验收 **277 passed（122.58 秒）**。最终全量 **1497 passed, 1 skipped**，唯一跳过项是需部署独立 Containerlab 的真实测试。免费阶段实际模型请求和费用均为 0。现有合同的 S/T 边界通过，允许在此提交和实际包指纹上开始已授权的 Group 1 两次运行。
