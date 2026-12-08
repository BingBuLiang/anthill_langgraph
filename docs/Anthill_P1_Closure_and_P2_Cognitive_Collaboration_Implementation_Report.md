# Anthill P1 收尾与 P2 认知协作实施报告

2026-12-08 · 免费工程验收

## 基线与结论

本轮从 `91db50b` 开始，沿用 P1 运行时指纹 `2042fb5bd90544becb1e6522abb17272e68a5cef74e7f9eca28f9a7fff7b860f` 和 **1495 passed、1 skipped** 的交接结果。两轮历史专项已记录 39 次真实 Provider 请求。第二轮联合实验已经产生候选验证意见，但 REPORT 的四项归一化依据均未向 HVA 交付正文。Host 拒绝报告是正确行为。此前发现的 Skills 修复保留。

本轮免费测量覆盖真实生产 Host、OpenAI SDK、MockTransport、SQLite 和本地 CTBench 回放。实际新增 Provider 请求 **0 次，USD 0**。真实模型的自主诊断闭环仍需独立复验。[历史 P1 实施报告](Anthill_P1_Cognitive_Primitives_and_Function_Calling_Implementation_Report.md)

## P1 收尾

| 复现问题 | 变更及验证 |
|---|---|
| 第二轮 verify 仅能外发 4 次，GDA 输入却呈现 32、31、30、29，四次 `final_turn` 均为 false | `scripts/ctbench_p1.py` 把传输额度交给现有角色执行上下限。GDA 与 HVA 同时受 Case 或 Assignment 账本约束。Mock SDK 的 GDA 请求依次呈现 4、3、2、1，最后一次为 `respond` 菜单。 |
| 第二轮 joint SDK 0009 的 HVA `evidence_lineage` 重编码为 30,155 字节，包含 256 个 Evidence ID | `native_tools.project_workbench` 和 HVA `planner._payload` 从模型视图移除全量展开。内部 ContextPack、Evidence Pool、来源闭包与审计记录仍持有真实材料。 |
| 目录、拓扑和观测重复呈现底层 ID，容易被当作已交付 Evidence | 目录的 `capture_ref` 及无正文索引用于 Locate。交付的窗口、Span 和带正文的归一化事实可用于 Cite。Workbench 的拓扑提供精确 `version_ref`、采集入口和必要出处类型，作为中性认识。SDK 确认与主体账本决定引用资格。用仅有索引的事实提交 Claim 或 REPORT 仍会被拒绝。 |
| Workbench 和纠偏反馈残留 `verify_open`、`INSPECT_EVIDENCE` 等名称 | 清理工具指导、Affordance 和纠偏文案。保留内部动作类型以执行准入和审计。P2 随后移除了 Read Gate 及其全部公开提示。 |
| 首轮 hypothesize 的一次 `learn` 与四次 `look` 在同一响应中，四次查询被跳过 | `supervisor` 与 `turn_admission` 通过已有有序批次执行一项 `learn` 和最多四项独立 `look`/`explore`。通过 MockTransport 和 SQLite 验证五项均执行、四次范围交付。非法 Skill 或归档请求各自回执，保留独立合法提交。前置版本、游标、并发变更和事务仍经 Host 核定。 |

## P2 协作合同

- GDA 的 `verify` 必须绑定至少一个正式且已交付的 H。Host 在接受时保存快照版本、机制版本、机制、归因对象、原问题及理由。局部验证可绑定多个候选，判别目的要求不同候选。可选起点按当前父级范围核定，合法采集线索可在 GDA 未打开正文时传递。
- Assignment 交由现有 Host 签发。候选归因设备和合法的 `focus_devices` 用于选择初始范围。Agent 自行选择归档查询、结构查询和只读命令。完整设备观察权限和父级精确选择器均经实际核定，权限、只读命令、能力、预算、版本和 Gateway 检查逐次执行。
- HVA 的 `request_scope` 接收设备及理由，供当前 Assignment 扩到父级已批准设备。没有额外合法设备时菜单隐藏这项工具。成功扩域写可恢复审计并计入 `SCOPE_PIVOT`，越权和并发变更会被拒绝。定向 Scoping 继续受父 Assignment 限制。
- Case 初始化在原 BudgetLedger 建立验证与收尾保护，默认保护 2 次 HVA 模型机会及 1 次 GDA 收尾模型机会，Case 总额维持原配置。支持按已有资源维度传入保护配置。低额不满足策略时以 `LIMITED` 留痕。租约转移及余量归还在既有串行执行与 SQLite 记账路径完成。GDA 可以在首份 REPORT 到达前自主读取。
- REPORT 在 HVA 的真实材料交付边界内提交，保留认知状态、执行结果、重要局限及复核引用。HVA 和 GDA 各自接收其需要消费的材料。GDA 自行通过 Claim、Relation 或 Hypothesis 修订接纳意见，Host 核定资质与版本。
- C07 采用单一 `proven_support` 条件供准入、Workbench 和恢复共用。在存在有效完整反证时，即使后来真实 HVA 已收到并复核不同意见，GDA 仍需收到反证正文及重要限制才能完整结案。回归先向 GDA 仅投递报告索引，验证拒绝完整 RCA，再用 `look(get_cognition_graph)` 实际交付反证并通过准入。局部评价和旧机制反证仍按原有适用性规则核定。

| 处置 | 实际消费者 |
|---|---|
| RETAIN | 既有 Scoping、GDA、HVA、Gateway、Evidence/Topology/E–C–H、SQLite、预算、Receipt、原子记录、终态与完整 RCA gate。 |
| REPLACE | GDA 逐命令委派形状改为命题和可选起点。HVA 的 `request_scope(read, reason)` 改为有界设备扩域。GDA 首交接门改为 Case 资源保护。全量来源索引改为有意义的已交付角色视图。 |
| DELETE | 生产命令 grant 注册、申请与授权处理链、首交接门及其提示、模型视图的全量 Evidence Lineage、替代字段及测试夹具的 `cli_reads`。历史 Assignment 的命令字段保留用于旧 SQLite 记录反序列化，未被现行授权路径消费。 |

## 实际 SDK 对比

历史列采用第二轮 joint 的相同开场角色请求。整改列为同一冻结 Scoping 输入的本地零付费专项。字节数采用 UTF-8，Workbench 和工具列表用同一 JSON 重编码方式。两组的真实模型与控制回包不同，长程上下文不可直接比较。

| 开场角色 | 请求 | 工具数 | 工具列表字节 | Workbench 字节 |
|---|---|---:|---:|---:|
| Scoping | 0001 | 6 → 6 | 17,098 → 17,098 | 3,307 → 3,307 |
| GDA | 0004 | 12 → 12 | 30,399 → 29,995 | 54,863 → 40,276 |
| HVA | 0006 | 9 → 8 | 18,454 → 17,759 | 82,880 → 30,190 |

HVA 开场拓扑 33,276 → 12,259 字节，Evidence Lineage 30,155 → 0 字节，Observation Summary 6,469 → 5,197 字节，Evidence Catalog 9,231 → 9,007 字节。历史 0009 是单工具收尾请求，Workbench 85,594 字节，其中仍包含同一份完整 Lineage。整改后的 HVA 开场有一次直接 `observe` 入口。两台设备都已在本专项的核定范围内，故开场没有扩域工具。

- Scoping 开场菜单为 `observe`、`learn`、`structure_update`、`handoff`、`look`、`explore`。
- GDA 开场菜单为 `observe`、`explore`、`hypothesize`、`revise`、`claim`、`relate`、`look`、`learn`、`request_discovery`、`request_scope`、`verify`、`respond`。
- HVA 开场菜单为 `observe`、`claim`、`relate`、`look`、`learn`、`request_discovery`、`report`、`explore`。具备可批准设备和资源时，另有 `request_scope`。

`verify` 的必填数仍为 3。必填机械设备清单由已提交候选版本替代，Schema 属性从 8 项减为 7 项、参数 Schema 从 3,077 → 2,627 字节。普通 CLI 从“提议命令、Host 记录 grant、再读取”的两次模型操作变为一次 `observe`。批次复现由 1 项执行变为 5 项执行。

```json
{"target_hypotheses":["hyp:…@1"],"question":"Does the policy action match the observed route state?","rationale":"The answer would distinguish the candidate from a downstream filtering mechanism.","coverage":"premise"}
```

```json
{"device":"CE","command":"show interface brief","purpose":"Check the assigned interface condition."}
```

## 免费回归与固定输入

联合回归命令为 `OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short`。测试采用本地占位键和 MockTransport。最终结果为 **1497 passed、1 skipped，224.63 秒**。定向覆盖包括五项批次、GDA 有效预算、HVA 初始及扩展权限、D4 的 217 字节独立接收、事实及版本拒绝、C07 的反证恢复、多个独立报告的完整结案、报告事务和 SQLite 恢复。C07、单 REPORT 关闭、回执与终态重试均经过生产入口。相关断言位于 `test_c3_report_authority.py`、`test_runtime_p03.py`、`test_runtime_p3a.py` 和 `test_runtime_p01.py`。

| 固定输入专项 | 本地 SDK 次数 | 受控执行结果 | 下一轮真实模型证据 |
|---|---:|---|---|
| hypothesize | 5 | 合法 Scoping 交接、H 保存、主动弃权。 | GDA 自选候选，提供可检验机制、理由与合法归因。核对所有实际调用和纠偏。 |
| verify | 7 | 固定 H、Goal、Assignment、HVA REPORT、GDA 可见交付。 | GDA 自选判别问题并在额度内真正派发。分别记录接收、签发及启动。 |
| hva | 7 | 固定 Goal 启动 HVA，保存并交付受控 `UNDETERMINED` REPORT。 | HVA 独立选择材料或命令，凭自身真实交付形成评价及正式 REPORT。 |
| joint | 7 | 前缀交接到 GDA，受控 REPORT 保存并实际交付。 | GDA 消费独立报告的结果和限制，按实际依据修订、反驳或维持候选。记录是否卡在接收、解释或提交。 |

本地成功意味着执行入口、权威记录和交付闭环可用。受控 `UNDETERMINED` 和最终 `ABSTAINED` 的结果仅用于核对工程链路。原始 SDK 与 SQLite 保存在 `/private/tmp/anthill-p2-final-wire.9okN0X`。Git 交付包含源码、测试、规格修订和本报告。

下一轮如获独立授权，建议优先以 **4 / 4 / 4 / 7** 次 Provider 请求上限复验，联合阶段为 GDA 留两次请求。总金额建议上限 **USD 1**，发起前按所选模型实际费率核算请求包络，逐项记录尝试、实际计费用量和截止点。下列命令 `PAID=0` 为本地执行。授权后再按测量计划填写各项上限。现有传输上限为每次 130,000 字节请求正文、6,000 输出 Token，并按实际外发尝试计数。

```sh
SDK=.anthill/ctbench/20261208-context-engineering/run-03/sdk
RUN_ROOT=$(mktemp -d /private/tmp/anthill-p2-repeat.XXXXXX)
for STAGE in hypothesize verify hva joint; do
  PAID=0
  .venv/bin/python -u scripts/run_ctbench.py --question 1 --model deepseek-flash \
    --p1-stage "$STAGE" --p1-run03-sdk "$SDK" --p1-max-paid-requests "$PAID" \
    --run-dir "$RUN_ROOT/$STAGE" || break
done
```

## 剩余合同及提交

- C02 的机器可识别必需范围字段仍待确认。本轮仅公开现有可选起点和父级权限内扩域，也保留现有精确选择器。Host 不根据命题文本推断扩权。
- C03/C04 的一个 Assignment 内多 H 完整覆盖、条目级复核与独立报告子引用仍待定。当前完整机制一份 REPORT 绑定一个 H。多个完整候选可通过独立 Goal 验证。局部判别仍可关联多个 H。
- 03 的 GDA 批次已覆盖独立归档、结构查询、Skill 和单个认识写入。会改变现场快照的 GDA 物理采集及协作写入仍走已有单动作路径。没有将其放入读取快照批次。
- 多资源保护使用现有预算维度及可传入的配置。本轮生产默认保护模型调用机会。物理和归档计量保持原额度，生产最低保留量等待工作负载验证。P3 的正式 partial 响应、Case 终态迁移和验收计量合同保持原行为。
- 当前改动没有增加第二套运行时、Manager、知识池或诊断裁判。现有安全边界由免费工程测试覆盖。真实模型能否自主形成独立诊断闭环仍未验收。

P1 收尾提交为 `492cff8`。P2 联合验收提交主题为 `Implement bounded GDA-HVA collaboration and counterevidence delivery`。在仓库用 `git log -2 --oneline` 查看检查点。P2 运行时源码按相对 `src/anthill` 的路径排序，逐项合并路径、NUL 和文件 SHA256，排除 `__pycache__` 与 `.DS_Store`。149 个文件的指纹为 `a413afa8936bb669789a6ceebc7ea62c751aa6b2c491aa95ae93c074926d644f`。指纹取实际工作树，包含既有用户删除的影响。相对 `91db50b`，运行时 31 个文件增加 544 行、删除 473 行，CTBench 入口增加 31 行、删除 10 行，测试增加 317 行、删除 210 行。统计排除之前的用户修改和本报告。
