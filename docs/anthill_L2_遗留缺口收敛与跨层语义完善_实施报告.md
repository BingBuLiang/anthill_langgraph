# anthill L2 遗留缺口收敛与跨层语义完善 · 实施报告

> 日期：2026-11-25
> 范围：L2 层遗留缺口聚集收敛 + 跨层语义完善（Phase 0–5）
> 结论：L2 **冻结**（见 §11.7 冻结判断）；五个阶段主体提交已入库，全量回归 1104 通过。
> 提交：`9192460`（P2 基线）、`5b0c29b`（P2 假设级谱系）、`9fa9389`（P3 失败归因）、
>        `82e72f0`（P4 Provenance 粒度）、`440ae79`（P5 显式 DEFERRED）。

---

## 0. 任务范围与验收准则（回顾）

1. **不重做已完成 L2 框架**：只扩展既有契约/组件；不新建顶层模块，不另起
   Evidence Store / Lineage Graph / Finding Registry / Protocol Knowledge Registry；
   少加字段，优先复用既有接口。
2. **证据必须有真实生产调用方 + 消费方**；能力已做的只复验+修陈旧文档；风险不在的，
   用测试/调用链证据证明。
3. **不引入数值置信度模型**；UNKNOWN / Coverage / Applicability / Negative-Proof
   各条底线只升不降；不做 L5（根因裁决/配置修复）；不碰 Network Context View
   （P2-A/B/C）与 P3-F 持久化流程。
4. 每个阶段：跑相关测试 + `ruff check` + `pyright`，提交只含被本阶段触碰的文件。

---

## 11.1 Phase 0：L2 真实基线矩阵

对 L2 证据层组件逐一确认“是否真实（有生产调用方+消费方）+ 遗留缺口”，并落到收敛动作。

| L2 组件 | 生产装配点 | 生产消费方 | 基线状态 | 本任务收敛 |
| --- | --- | --- | --- | --- |
| `network/config_slicer.py`（2-a 语义切片） | `DeviceConfigCapability.interpret_payload` | `PolicySnapshot` 装配（`policy._assemble_snapshot`）+ `check_policy_evaluates_to` | ✅ 真实 | 无需改动（复验 §11.2） |
| `DeviceConfigCapability`（2-c 配置能力） | `containerlab_capabilities()` 注册 → adapter → gateway → host | 同 slicer 消费链；`negative_proof` 恒 `OPEN_WORLD`（ClassVar） | ✅ 真实 | P5 显式 DEFERRED（§11.6） |
| `case/orchestration/verification_admission.py` | `VerificationHost.admit` / `next_authorized_read` | PlanAdmissionResult → agent 循环（`query_options` 授权、budget、scope） | ✅ 真实 | 复验 |
| `evidence/interpreter.py`（观测→证据，多基数+稳定 id） | Agent 验证循环逐观测调用 | Ledger → `source_observation_ids()` → L4 上下文投影 | ✅ 真实 | P2 补全消费方（§11.3） |
| **谱系生产（`_evidence_lineage` / `source_observation_ids`）** | `build_context_pack` 投影 | **基线无 L4 确定性消费者** → 审计缺口 | ⚠️ 生产无消费方 | **P2 收敛**：`NON_INDEPENDENT_SOURCE` 闸门（§11.3） |
| 失败原因上浮（`error_code`/`unresolved_reason`） | Agent 失败注解路径 | 报告/进度/L4 反馈 | ⚠️ **语言相似度猜测**归因 | **P3 收敛**：按查询反查精确归因（§11.4） |
| 观测来源（`initiator`/`executor`） | 可信网关构造点绑定 | 观测/证据记录、审计 | ✅ 真实（P2-2） | **P4 收敛**：区分 proposer/executor/任务；修“拦截也造执行者”假记录（§11.5） |
| `DEFAULT_DERIVED` | 无生产者 | 无 | ⚠️ 结构性前置不成立 | **P5 显式 DEFERRED**（§11.6） |

> **基线判断方法**：每个组件都回到“谁调用它、它调谁”的调用链 + 对应测试文件，不靠
> 文档自述。上表三处 ⚠️ 即为本任务聚合要收敛的遗留缺口（谱系无 L4 消费方 / 失败归因
> 靠猜测 / 拦截产生假执行记录）。P2-A/B/C（Network Context View）与 P3-F 不在范围，
> 冻结不碰。

---

## 11.2 Phase 1：Step 2-c 确认为生产真实（11 项验收）

Step 2-c（配置证据生产闭环）在代码层已实现；本阶段按“真实生产调用方 + 真实生产
消费方”复核 11 项，每项给出代码落点 + 用例证据。

| # | 验收项 | 代码落点 | 用例证据 |
| --- | --- | --- | --- |
| 1 | 配置读取能力注册在生产装配点 | `containerlab_capabilities()`（`capabilities.py:2045`）含 `DeviceConfigCapability`；`environment.py` 透传网关 | `test_config_evidence_production` / `test_diagnose_entry`（跨层） |
| 2 | 一份配置观测派生**多条**证据（多基数） | `interpret_payload`（`capabilities.py:1972`）逐语义切片签发 | `test_config_evidence_production::test_p1_...`、`test_p2_evidence_id_is_stable_observation_scoped_and_idempotent` |
| 3 | 每片带精确三者映射（subject_key / coverage.domain / source_span） | `ConfigSlice` + `ConfigPath`（§4.7 映射冻结） | `test_p3_per_object_subject_keys_and_coverage_domains`、`test_config_contract::test_config_path_raw_lines_point_into_original_observation` |
| 4 | `source_span` 双行号恒定偏移 | `ConfigPath` banner_offset 模型校验 | `test_config_path_requires_constant_banner_offset`、`test_p4_source_span_preserves_banner_offset_invariant` |
| 5 | `source_config_digest` 固定格式 + 组合边界（仅同观测/同摘要可组合） | `sha256:<64hex>`；`config_facts_can_be_combined` | `test_source_config_digest_has_one_stable_definition`、`test_config_facts_from_{one,different}_observation...`、`test_same_epoch_different_digest_cannot_be_combined` |
| 6 | T05 三方独立（status / truncated / completeness） | `ObservationRecord` 文档不变量 | `test_config_evidence_contract` / `test_truncated_output` |
| 7 | 局部残缺不冒充完整闭包 | `normalization_complete == (completeness==COMPLETE)`（`config_slicer.py` 不变量 3） | `test_config_evidence_boundaries::test_b1_incomplete_snapshot_is_unknown_not_decided` |
| 8 | route-map / prefix-list 事实**提升**为可裁决 `EXPLICIT_CONFIG` 证据 | 2-c 决定（设计 §10.1）；`draft.origin = EXPLICIT_CONFIG` | `test_config_evidence_production::test_p6_...`、`test_p2_default_derived::test_device_config_never_emits_default_derived` |
| 9 | **真实消费方**：显式配置 → 策略闭包 → 确定性裁决（无 LLM） | `policy._assemble_snapshot` + `check_policy_evaluates_to` | `test_config_evidence_production::test_p7_real_chain_assembles_policy_closure_and_evaluates`、`test_verification_policy`（含 `("10.10.10.0/25","DENY",None)` 隐式拒绝路径） |
| 10 | OPEN_WORLD 负向证明贯穿管线；配置恒不声明 CLOSED_WORLD | `DeviceConfigCapability.negative_proof` ClassVar（`capabilities.py:1934`，不可配） | `test_config_evidence_contract:150`、P5 决策用例（§11.6） |
| 11 | 全链集成：admission → query_options → 授权读 → 切片 → 证据 → 裁决 → Finding | `verification_admission.py:361/394`（query_options 推导/授权）→ agent 循环 → runtime | `test_plan_admission` / `test_verification_acceptance` / `tests/integration/test_diagnose_entry.py`（跨层 35 例） / `tests/e2e/test_config_evidence_e2e.py`（live，含三个故障注入场景） |

> **结论**：11 项全部在生产代码路径成立；仅存的“三层故障注入”e2e 依赖 live
> Containerlab（CI 默认 skip），其等价性由
> `test_config_evidence_boundaries.py`（b1 局部残缺 / b2 双快照竞选 / b3 不支持子句 /
> b5 平台版本未批准 / b6 禁用 profile / b7 跨 Case）在单元层钉死。

---

## 11.3 Phase 2：假设级谱系聚合 + L4 确定性消费（10 项验收）

**遗留缺口**：`_evidence_lineage` / `source_observation_ids()` 在生产中被 `build_context_pack`
投影，但 L4（General Diagnosis）侧**没有任何确定性消费方** → “谱系算出来没人用”。

**收敛**（提交 `5b0c29b`）：

- 契约：`contracts/context_pack.py` 新增 `HypothesisLineage`（E-C-H 引用）、
  `ContextPack.hypothesis_lineage`。
- 生产聚合：`case/context_pack.py::aggregate_hypothesis_lineage` 用 E→C→H 引用
  反查 `source_observation_ids()`，复用既有谱系能力，不新建 Graph 组件。
- 投影：`case/orchestration/diagnosis.py::review_turn` 生产收集、`pack()` 投影。
- **确定性 L4 消费方**：`_review_turn` 的 `NON_INDEPENDENT_SOURCE` 闸门 —— 当一条
  归因引用的 ≥2 条 Finding 全部来自**同一个物理观测**时，拒绝该归因并反馈
  “无需重新采集、应寻找真正独立的源观测”（不变量 4：单一充分源不强迫多采）。

**附带的语义护栏**：共享来源只影响独立计权，不改写任何 `EvidenceRecord`，不删除
同源的语义不同事实；缓存回放（`is_new=False`）不重复计为物理采集。

**验收**：`tests/unit/test_p2_hypothesis_lineage.py` **10 例** + 关联
（`test_p2_lineage`、`test_hypothesis_fault_target_admission`、`test_p2_failure_reason`、
`tests/diagnosis/hypothesis_verification/`）共 33 例全绿；ruff / pyright 干净。
无谱系时闸门静默（不误伤既有路径）。

---

## 11.4 Phase 3：精确失败归因 + Finding 更新边界（16 项验收）

**遗留缺口**：失败归因曾按“语言相似度猜测”把失败串到 Claim；同一条失败事件可能被
重复注解；`FindingStore.replace` 边界松弛，决定性内容可能被事后改动。

**收敛**（提交 `9fa9389`）：

- **精确归因（无语言相似度）**：`agent.py::_claims_served_by(admission, request)`
  按 `(operation, device, scope-json, args-json)` **反查** `evidence_plan.query_options`，
  只注解真正依赖这条查询的被准入 Claim 的 UNKNOWN Finding；Discovery（不服务
  Claim 义务）传空集 → 不注解任何 Claim；同轮依赖其它查询的 Claim 不被串上无关原因。
- **失败事件幂等 + 失败历史**：每条 Finding 按
  `(finding_id, tag, error_code)` 幂等注解；**不同**失败事件（TIMEOUT → PERMISSION_DENIED）
  各落一条（结构性失败历史），不因“已注解过”整段丢弃；后续确定性 TRUE 以**不同
  身份**与旧 UNKNOWN 注解共存（失败历史 vs 已解决）。
- **Finding 更新边界（决定性内容不可变 / 身份哈希一致）**：
  `finding_id = vf-sha256([case_id, decisive])`，`unresolved_reason` 不参与哈希；
  `_decisive_content` 与身份哈希载荷逐字一致；`put_if_absent` 遇决定性内容碰撞抛
  `ContractViolation`；`replace` 只允许更新 `unresolved_reason`，决定性字段变更一律
  拒绝；注解永不触碰真值/证据引用/身份；`replace` 目标缺失报契约错误（不静默新建）。

**验收**：`tests/unit/test_p3_failure_attribution.py` **16 例**（含负例：Discovery 空集、
无关 UNKNOWN 不串、决定性碰撞拒绝、`replace` 决定性变更拒绝、注解后决定性内容
逐字段不变）。全部通过；ruff / pyright 干净。

---

## 11.5 Phase 4：Provenance 粒度（9 项验收）

**遗留缺口 / 需完善**：角色未全区分（请求端只有自述 `initiator`，没有**提议者**与
**任务**维度）；且网关把 `executor` 无条件盖在所有观测上——**被门禁拦截的请求从未
派发到适配器，却也产生“某个执行者跑过”的假记录**。

**收敛**（提交 `82e72f0`）：

- **四角色区分**：
  - `ReadRequest.proposer`（提议者，规划层自述）——**不落档**（“Agent 自述永不落档”，
    记录只保留可信身份）；
  - `initiator`（发起者，Host/Runtime 身份，可信网关注入并覆盖自述值）；
  - `executor`（执行者，适配器身份，可信网关注入）；
  - `task_ref`（任务维度，`VerificationHost.next_authorized_read` 签发授权读取时标注
    = Goal 身份）→ `ObservationRecord.task_ref` / `EvidenceRecord.task_ref` 按
    观测→证据原样继承，按任务粒度溯源。
- **防伪造执行记录（关键修复）**：网关只在**真正派发到适配器**（`executed=True`，
    含适配器超时/抛错）时绑定 `executor` 与执行窗口；被门禁拦截的请求
    `executor=None`、`collection_started_at/ended_at=None`，但 `initiator` 与
    `task_ref` 仍标注（发起者与任务都发生了，只是没有执行）。
- 契约字段全程保持向后兼容：旧记录反序列化 `task_ref=None`，不重算。

**验收**：`tests/unit/test_p4_provenance_granularity.py` **9 例**：
角色独立可选、可信 initiator 覆盖伪造值、proposer 绝不落档冒充、拦截无执行者无
执行窗口（适配器 `calls==0`）、真超时才有执行者、任务维度观测→证据继承、宿主签发
读取自带 task_ref 且穿过网关、旧记录默认 None。

---

## 11.6 Phase 5：DEFAULT_DERIVED 切片 → 显式 DEFERRED

**判定过程（对真实 FRR 缺省逐一核对六条前置）**

候选缺省：FRR/BGP 的 **route-map 隐式拒绝**（所有 sequence 都不匹配输入时，按受信
语义模型落到 `default_action=DENY`；来源：`config/semantics/frr_bgp_import_prefix_exact_v1.yaml`
的 `route_map.implicit_deny`，已登记且`policy._evaluate` 回归 `("DENY", None)`）。

| # | 前置 | 满足？ | 依据 |
| --- | --- | --- | --- |
| 1 | 设备版本已知且适用 | ✅ | profile `platform_versions=("8.4_git",)`；未批准版本拒判（b5） |
| 2 | 配置模式/视图已知 | ✅ | `PolicyScope`（device/vrf/afi_safi/stage=bgp_import） |
| 3 | 可信默认行为模型已登记 | ✅ | 语义 YAML 声明 `default_action="DENY"`、谓词 `route_map.implicit_deny` |
| 4 | 有确定性推导规则 | ✅ | `policy._evaluate`（`policy.py:568`）无匹配 → `DENY, None` |
| 5 | **负向前提已闭合**（COMPLETE∧CLOSED_WORLD） | ❌ **结构性不可证** | `DeviceConfigCapability.negative_proof` 是 ClassVar 恒 `OPEN_WORLD`（`capabilities.py:1934`，不可配）；即便 `COMPLETE` 全量读，草稿与整体覆盖的负向证明仍是 `OPEN_WORLD`（`capabilities.py:1979/1992`）。设计文档明示“不为配置读取声明 CLOSED_WORLD”（Step2 设计 :547/:941）。 |
| 6 | 显式标注来源 | ✅ | `origin` 恒 `EXPLICIT_CONFIG`；消费方以 `_config_fragment_eligible` 只认 `origin is EXPLICIT_CONFIG` |

**结论：显式 DEFERRED。** 第 5 条前置在当前配置管线里**结构性不成立**（负向证明是
不可配的 ClassVar，且刻意保持 OPEN_WORLD）。签发 `DEFAULT_DERIVED`“该配置的缺省生效”
必须断言“不存在那条语句”，而这需要闭域——把配置读开放给 CLOSED_WORLD 会**降低
Negative-Proof 底线**（任务红线），因此**不实现 DEFAULT_DERIVED 生产者**。

真实缺省当前由**消费侧受信语义模型**兑现（`check_policy_evaluates_to` 对显式快照无
匹配时回退 `DENY`，已有 `test_verification_policy` 覆盖），**不需要、也不允许**把
“配置缺失”误写成缺省证据——这与 P2-4 的“诚实推迟”完全一致。

**决策记录钉在测试上**（提交 `440ae79`）：
`tests/unit/test_p2_default_derived.py` 新增
`test_default_derived_slice_is_explicitly_deferred_closed_world_unmet`：直接钉住
`DeviceConfigCapability.negative_proof is OPEN_WORLD`（ClassVar 不可改）、且 `COMPLETE`
全量读下证据草稿/覆盖的负向证明仍是 OPEN_WORLD、无任何 `DEFAULT_DERIVED` 草稿——
防止未来用“完整性替换闭域”静默降级。该文件 **5 例全绿**。

---

## 11.7 跨层 e2e + 全量回归 + L2 冻结判断

### 11.7.1 跨层端到端与故障注入

- `tests/integration/test_diagnose_entry.py`（35 例）走通入口 → 建案 → scoping →
  发现读取 → 验证 → Finding 落证 → supervisor/归因闸门 的完整垂直链，并含故障注入
  （`sigkill` 恢复、陈旧 worker 不得越权提交、被拒设备先于执行被拦等）。
- `tests/verification/test_plan_admission.py`、`test_verification_acceptance.py`：
  admission → `query_options` 授权 → 验证执行的调用链。
- Step 2-c 三层故障注入（改配置换 digest / 同 Peer 双绑定 / 截断在 route-map 中间）
  由 `test_config_evidence_boundaries.py`（b1–b7）+ `test_config_evidence_contract.py`
  在单元层钉死；live 对应场景在 `test_config_evidence_e2e.py`（需运行中的 Containerlab，
  CI 下 skip）。

### 11.7.2 全量回归 / 静态检查

- 全量 `pytest -q`：**1104 passed，10 skipped**（skipped 均为需要 live Containerlab 的
  e2e，属环境依赖，非功能缺项）。
- `ruff check`：本任务触碰的全部文件 **干净**。
- `pyright`：本任务触碰的全部 src 文件 **0 错误**；仅剩 `supervisor.py:203` 为
  **既有**错误（本任务仅为其增加 Literal 与文档，未改该行逻辑）。

### 11.7.3 L2 冻结判断

**L2 冻结（FREEZE）。** 依据：

1. **遗留缺口全部收敛**：
   - 谱系：生产无消费方 → P2 假设级聚合 + `NON_INDEPENDENT_SOURCE` 确定性 L4 闸门；
   - 失败归因：语言相似度猜测 → P3 按查询反查的精确归因 + 决定性内容不可变；
   - 执行记录：拦截也造执行者 → P4 防伪造执行记录 + 任务维度溯源；
   - DEFAULT_DERIVED：无条件成立 → P5 显式 DEFERRED 且决策钉在测试。
2. **新增能力全部有真实生产调用方 + 消费方**（P2 闸门在 `_review_turn`，P3 归因在
   agent 失败路径，P4 在 `next_authorized_read` + 网关，P5 在决策用例）。
3. **底线未降**：UNKNOWN / Coverage / Applicability / Negative-Proof 各条不降；配置负向
   证明保持 OPEN_WORLD（P5 为守住该底线而主动 DEFERRED）。
4. **回归面绿**：1104 例通过 + ruff/pyright 干净（不含既有无关项）。
5. 范围纪律：未动 Network Context View（P2-A/B/C）、P3-F 持久化、L5，未新建并行存储。

**冻结后允许的动作**：仅止损性修复与消费侧接入（如后续新增 L4 场景商希望消费
`hypothesis_lineage` / `task_ref` / 失败历史字段），不得重开 P2–P5 已判定的语义边界
（尤其不得把配置负向证明抬到 CLOSED_WORLD 以“落实” DEFAULT_DERIVED）。

---

## 附：本任务触碰文件与提交

| 提交 | 内容 |
| --- | --- |
| `9192460` | L2 P2：证据来源与跨层语义完善（基线；后续阶段的基础） |
| `5b0c29b` | L2 P2：假设级谱系聚合与 L4 确定性消费（`HypothesisLineage`、`aggregate_hypothesis_lineage`、`NON_INDEPENDENT_SOURCE` 闸门；`tests/unit/test_p2_hypothesis_lineage.py` 10 例） |
| `9fa9389` | L2 P3：精确失败归因与 Finding 更新边界（`_claims_served_by` 反查、`finding_id` 剔除 `unresolved_reason`、`put_if_absent`/`replace` 边界；`tests/unit/test_p3_failure_attribution.py` 16 例） |
| `82e72f0` | L2 P4：Provenance 粒度（`proposer`/`task_ref`、防伪造执行记录修复；`tests/unit/test_p4_provenance_granularity.py` 9 例） |
| `440ae79` | L2 P5：显式 DEFERRED 决策记录（`tests/unit/test_p2_default_derived.py` +1 例） |
