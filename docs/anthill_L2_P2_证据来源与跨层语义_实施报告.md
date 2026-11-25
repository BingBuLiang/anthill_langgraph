# anthill L2 P2：证据来源与跨层语义 —— 实施报告

> 范围：P2（“证据来源与跨层语义完善”）——
> (1) P2-1 证据谱系去重（`source_observation_ids()` → L4 上下文视图）；
> (2) P2-2 观测来源归属（`initiator` / `executor` 由可信网关/Host 绑定）；
> (3) P2-3 结构化失败原因（`observation.error_code` 逐层上浮 →
> `Finding.unresolved_reason`）；
> (4) P2-4 `DEFAULT_DERIVED` 语义（六条严格前置 + 诚实推迟）；
> (5) P2-5 截断打捞端到端（成功/失败/配置部分解析）。
>
> 验收：**26 个新增用例**（`test_p2_lineage.py` 4、`test_p2_provenance.py` 6、
> `test_p2_failure_reason.py` 9、`test_p2_default_derived.py` 4、
> `test_truncated_output.py` 增补 3），分布在本报告 §4 验收矩阵。
> 全量回归：**1068 passed / 10 skipped**（基线 1042 + 新增 26）
> —— P0/P1 及全部 L2 负向覆盖/适用性测试保持通过；`ruff` / `pyright` 对改动文件 0 错误。
>
> 属另一工作流、本 P2 不动：Network Context View（P2-A/B/C）、P3-F 持久化。

## 1. 结论

P2 把“证据从哪来、由谁执行、为什么没拿到”三个跨层问题补齐，并纠正了一处
“缺失即默认”的潜在误读。五个子项各落一处真实语义：

1. **P2-1 谱系去重（INV-10 / §5.5）**：`ContextPack` 新增 `evidence_lineage` 与
   逐条 `EvidenceSummary.shared_source_evidence_count`，用既有 `source_observation_ids()`
   反同源——同一次物理采样派生出的多条证据**按源去重计权**，但**绝不因共享来源删除
   语义不同的事实**；且**不同 `observation_id` 不等于统计独立**（跨源独立性未知时
   保守标记 `independence_unknown=True`）。Lineage 随整包投影交给 L4。
2. **P2-2 观测来源归属**：`ReadRequest.initiator` 只是请求方的**不可信自述**；真正落档
   `ObservationRecord` / `EvidenceRecord` 的是**可信网关在构造点绑定**的
   `initiator`（Host/Runtime 身份）与 `executor`（实际执行回显的适配器身份，取自
   `identity` 或类名）。网关在归档前**覆盖**请求/适配器携带的任何同名值，Agent 无法
   伪造“是谁发起的读”。`None` 表示未知，显式标记而不是猜；`initiator` 不是凭据，
   不参与权限判定。
3. **P2-3 结构化失败原因**：`InterpretationResult` 新增 `error_code`，`interpret_result`
   的非 `SUCCEEDED` 分支把来源观测的原始工具错误码搬进去，失败不再被折叠成
   “没有这个对象”。验证智能体对**被准入 Claim** 的 `UNKNOWN` Finding 追加
   `ACQUISITION_FAILED[<status>]: <error_code>` 到 `unresolved_reason`，并**持久化**
   进 Finding store（新增 `FindingStore.replace` 归口），让下游 ContextPack/L4 从
   store 读取时也能看到原因；**绝不把 UNKNOWN 改写成 FALSE**、不伪造负向证据、
   每条 Claim 只注解一次。
4. **P2-4 `DEFAULT_DERIVED` 诚实推迟**：在 `contracts/enums.py` 文档化六条严格前置
   （设备版本已知、配置模式已知、可信默认行为模型、确定性推导规则、负向前提已闭合、
   显式标注来源），并明确当前**没有任何生产者**：`DeviceConfigCapability` 只在读到
   真实配置片段时签发 `EXPLICIT_CONFIG`，负向证明恒 `OPEN_WORLD`，因此缺省推导被
   如实推迟到 2-c 配置语义切片 + 可信默认模型装配之后，**不是用“缺失即默认”蒙混**。
5. **P2-5 截断打捞端到端**：钉住“传输成功 ≠ 没截断 ≠ 解析完整”三方独立——打捞成功
   仍是 `SUCCEEDED` + `truncated` + `PARTIAL` 且 `error_code=None`；打捞失败才是
   `FAILED`/`OUTPUT_TRUNCATED` 并把 `error_code` 上浮到解释结果；截断的配置回显经
   打捞后是 `PARTIAL` 的 `EXPLICIT_CONFIG`，不可能是 `DEFAULT_DERIVED`，也不能证明缺失。

遗留结构性待办不变：一次回显 → 多 `EvidenceSpan`（2-c）仍未做；`DEFAULT_DERIVED`
的**可信默认行为模型**要在 2-c 之后才具备装配前提——P2 只把语义与推迟钉死，不提前放行。

## 2. 设计落点

### 2.1 P2-1 谱系去重（§4.5 / §5.5 / #13）

`source_observation_ids()`（`evidence/ledger.py`）此前**无任何消费方**（分析文档 #13）；
本 P2 把它接到 Case 层打包路径：

- `contracts/context_pack.py` 新增 `EvidenceSourceGroup`（只对派生 ≥2 条证据的源观测
  建组，`evidence_count ≥ 2`）与 `EvidenceLineage`：
  `evidence_count` / `source_observation_count` / `shared_source_evidence_count` /
  `unique_source_evidence_count` / `known_shared_sources` / `independence_unknown` /
  `deduplication_note`；`EvidenceSummary` 新增 `shared_source_evidence_count`（默认 1）。
- `ContextPack` 新增必选带默认的 `evidence_lineage: EvidenceLineage = EvidenceLineage()`，
  归入模型投影一起交给 L4。
- `case/context_pack.py` 的 `build_context_pack` 对**当前 Case 的全部活跃证据**
  （`active.values()`，而非被 limit 裁切的可见子集）计算 `_evidence_lineage` 与
  `_shared_source_counts`，并把每个源观测的共享条数传进 `_summarize_evidence`。
- 语义护栏（不变量见 §5）：
  - 共享来源只影响“独立计权”，**不改变任何 `EvidenceRecord`**，不删除语义不同的事实；
  - 只要存在多于一个源观测，`independence_unknown=True`——不同 `observation_id`
    不等于统计独立，Lineage 无法确认同设备重复采集/版本相关性等因素。

### 2.2 P2-2 观测来源归属（Provenance 四要素的发起者/操作者）

按“可信来源只在可信入口绑定，Agent 自述永不落档”原则：

- `contracts/network.py` `ReadRequest` 新增可选 `initiator: str|None`（默认 `None`，
  请求方自述的**身份提示**，文档明确“不可信、可被网关覆盖”）。
- `contracts/observations.py` `ObservationRecord`、`contracts/evidence.py`
  `EvidenceRecord` 各新增可选 `initiator` / `executor`（默认 `None`，历史记录反序列化
  为 `None`，不重算）。
- `network/gateway.py` `GatekeepingReadGateway.__init__` 新增 `initiator` 关键字；
  `executor` 派生自 `getattr(adapter, "identity", None) or type(adapter).__name__`；
  `read()` 在 `append_once` 前用 `model_copy(update=...)` 把二者**覆盖**到成功/失败
  两条分支的观测记录上。
- `network/environment.py` `ContainerlabSession.gateway(..., initiator="host")` 透传；
  `case/application.py` 的两处装配点（discovery / verification）随之获得可信来源。
- `network/adapters/containerlab.py` 新增 `identity` 属性（`containerlab:<lab_name>`）。
- `evidence/interpreter.py` `_bind_record` 从来源观测**原样搬入** `initiator`/`executor`，
  不发明来源；同一条观测派生的多条证据共享这两个身份。

### 2.3 P2-3 结构化失败原因（跨层上浮）

三层语义，失败原因拿到哪里都不会丢：

1. **解释层**：`InterpretationResult` 新增 `error_code: str|None`；`interpret_result`
   的非 `SUCCEEDED` 分支把 `observation.error_code` 搬进去
   （`PERMISSION_DENIED → BLOCKED`，`UNSUPPORTED → UNSUPPORTED`，其余 `→ ERROR`）。
2. **发现侧**：`_discovery_feedback` 早已把 `error_code` 进 `PackGap`（无需改动）。
3. **验证侧**：`diagnosis/hypothesis_verification/agent.py` 新增
   `annotate_acquisition_failure(status, error_code)`：
   - 只处理**被准入** Claim（`admission.accepted`）；
   - 只在 `assertion_truth is UNKNOWN` 的 Finding 上追加
     `ACQUISITION_FAILED[<status>]: <error_code>` 到 `unresolved_reason`；
   - 每条 Claim 只注解一次（`annotated_claims` 去重）；
   - 同步 `latest`（报告出证）、`findings`（去重表）、`evaluations`（缓存不回退）
     与 **store**（下游消费）。
   - 持久化通过新增归口 `FindingStore.replace` / `MemoryFindingStore.replace` →
     `VerificationRuntime.annotate_finding` → `VerificationHost.annotate_finding`，
     仍由验证智能体调用；`replace` 要求记录已存在（找不到报契约错误，不静默新建）。

安全边界（§5 不变量）：**无证据 ≠ 命题为假**——注解后真值仍是 `UNKNOWN`、不伪造
负向证据、不碰 `evidence_refs`；失败原因不是网络事实，不能支撑任何 TRUE/FALSE。

### 2.4 P2-4 `DEFAULT_DERIVED` 语义与诚实推迟

`contracts/enums.py` 的 `EvidenceOrigin` 文档化 **六条严格前置**（设计 3.2 关口③ /
L1-L5 “Effective State Normalization”），只有同时满足才允许把“缺省/推导值”签发为
`DEFAULT_DERIVED` 证据：

1. 设备版本已知且适用（默认行为随版本变化）；
2. 配置模式/视图已知（bgpd 视图、integrated-vtysh、所属 section/VRF）；
3. 登记了可信默认行为模型前提（如 `SemanticsProfile`），不能靠设想；
4. 有确定性推导规则（协议规范/厂商语义的缺省规则），不能“没看到某行就顺手编一个”；
5. 负向前提已闭合：`OPEN_WORLD` 配置读看到“没有某条语句”**不能**证明该配置不存在、
   更不能据此触发默认推导；必须先有 `COMPLETE` + `CLOSED_WORLD`；
6. 显式标注来源：产出时 `origin` 恒为 `DEFAULT_DERIVED`，消费方不得当
   `EXPLICIT_CONFIG` 或运行态事实。

**当前实现边界（诚实推迟）**：src 内没有任何 `DEFAULT_DERIVED` 生产者——
`DeviceConfigCapability` 只在读到真实配置语句时签发 `EXPLICIT_CONFIG`，负向证明恒为
`OPEN_WORLD`，且未登记任何可信缺省行为模型；因此六条前置无法同时成立，本层主动不产出，
把缺省推导的文件化推迟到 2-c 之后。策略检查器（`policy.py` `_config_fragment_eligible`）
只认 `origin is EXPLICIT_CONFIG`，即使塞进伪造的 `DEFAULT_DERIVED` 记录也不会被当配置
下结论（`MISSING_POLICY_SNAPSHOT` → `UNKNOWN`）。

### 2.5 P2-5 截断打捞端到端

延续 T05 三方独立 + P2-3 的 `error_code` 上浮，新增三个端到端观窗口：
打捞成功（`SUCCEEDED` + `truncated` + `PARTIAL` + `error_code=None`）、打捞失败
（`FAILED`/`OUTPUT_TRUNCATED` → 解释结果 `ERROR` + `error_code`）、截断配置回显
打捞（`PARTIAL` + `EXPLICIT_CONFIG`，`can_prove_absence=False`，绝不 `DEFAULT_DERIVED`）。

## 3. 实现清单（按文件）

### 修改（src）

| 文件 | 变更 |
| --- | --- |
| `src/anthill/contracts/network.py` | `ReadRequest.initiator`（自述、可被网关覆盖，附职责边界文档） |
| `src/anthill/contracts/observations.py` | `ObservationRecord.initiator` / `executor`（可信网关绑定） |
| `src/anthill/contracts/evidence.py` | `EvidenceRecord.initiator` / `executor`（解释器从来源观测原样搬入） |
| `src/anthill/contracts/context_pack.py` | `EvidenceSourceGroup`、`EvidenceLineage`；`EvidenceSummary.shared_source_evidence_count`；`ContextPack.evidence_lineage` |
| `src/anthill/contracts/enums.py` | `DEFAULT_DERIVED` 六条前置 + 诚实推迟边界文档 |
| `src/anthill/case/context_pack.py` | `build_context_pack` 计算全量活跃证据的 Lineage / 共享计数并投影进 `evidence_lineage` |
| `src/anthill/network/gateway.py` | `gateway.__init__(initiator=...)`；`read()` 归档前覆盖 `initiator`/`executor` |
| `src/anthill/network/environment.py` | `session.gateway(..., initiator="host")` 透传 |
| `src/anthill/network/adapters/containerlab.py` | 新增 `identity` 属性（executor 归属） |
| `src/anthill/evidence/interpreter.py` | `InterpretationResult.error_code`；非 SUCCEEDED 分支带上；`_bind_record` 搬入谱系 |
| `src/anthill/diagnosis/hypothesis_verification/agent.py` | `annotate_acquisition_failure` 注解 UNKNOWN Finding 并持久化（含缓存/报告/表同步） |
| `src/anthill/verification/checkers/runtime.py` | `FindingStore.replace` / `MemoryFindingStore.replace`；`VerificationRuntime.annotate_finding` |
| `src/anthill/case/orchestration/verification_host.py` | `VerificationHost.annotate_finding` 归口 |

### 新增测试

| 文件 | 内容 |
| --- | --- |
| `tests/unit/test_p2_lineage.py` | P2-1 谱系去重（4 用例） |
| `tests/unit/test_p2_provenance.py` | P2-2 来源归属（6 用例） |
| `tests/unit/test_p2_failure_reason.py` | P2-3 结构化失败原因（9 用例） |
| `tests/unit/test_p2_default_derived.py` | P2-4 六条前置 / 推迟 / 不混同（4 用例） |
| `tests/integration/test_truncated_output.py` | P2-5 增补端到端（3 用例，P2-3×P2-5 交叉） |

## 4. 验收矩阵（26 项）

### 4.1 P2-1 谱系去重（4 项）—— `tests/unit/test_p2_lineage.py`

| # | 验收项 | 断言 | 用例 |
| --- | --- | --- | --- |
| L1 | 同一源观测派生多条证据：按源去重、已知非独立 | `source_observation_count == 1`、`shared_source_evidence_count == 2`、`known_shared_sources` 含该组、`independence_unknown is False`（只有一个源）；逐条 `shared_source_evidence_count == 2` | `test_same_source_is_deduplicated_not_independent` |
| L2 | 共享来源不删除语义不同的事实 | 两条共享 `obs:shared` 的 CE 事实都进 `evidence_summary`；去重只影响计权 | `test_same_source_never_drops_semantically_distinct_facts` |
| L3 | 不同 `observation_id` ≠ 统计独立（保守标记） | `source_observation_count == 2`、独享计数 2、`independence_unknown is True`、note 提示独立性未知 | `test_distinct_observations_are_not_claimed_independent` |
| L4 | Lineage 随模型投影可序列化（L4 可消费） | `model_dump(mode="json")["evidence_lineage"]` 完整；`EvidenceLineage.model_validate` 往返 | `test_pack_surfaces_lineage_to_the_model_layer` |

### 4.2 P2-2 观测来源归属（6 项）—— `tests/unit/test_p2_provenance.py`

| # | 验收项 | 断言 | 用例 |
| --- | --- | --- | --- |
| P1 | 可信网关注入的 `initiator` 覆盖请求/适配器伪造值 | `observation.initiator == "host:unit"`；`executor` 取适配器类名 | `test_gateway_binds_host_initiator_over_forged_values` |
| P2 | 适配器声明 `identity` 时 `executor` 取该身份 | `executor == "containerlab:test-lab"` | `test_gateway_binds_executor_from_adapter_identity` |
| P3 | 未给可信 `initiator` → `None`（未知，不猜） | `initiator is None`；`executor` 仍为适配器身份 | `test_unknown_initiator_is_marked_none_not_guessed` |
| P4 | 失败观测（超时）同样盖上可信来源 | `TIMED_OUT`/`error_code==TIMEOUT`/`initiator`、`executor` 均落档 | `test_failure_observations_also_get_trusted_provenance` |
| P5 | `EvidenceRecord` 原样继承来源观测的可信值 | `record.initiator/executor` 与观测一致、`observation_id` 对齐 | `test_interpreter_propagates_provenance_into_evidence` |
| P6 | 历史记录反序列化为 `None`，不重算 | 无谱系字段的旧记录两字段均为 `None` | `test_legacy_records_without_provenance_are_allowed_and_unknown` |

### 4.3 P2-3 结构化失败原因（9 项）—— `tests/unit/test_p2_failure_reason.py`

| # | 验收项 | 断言 | 用例 |
| --- | --- | --- | --- |
| F1 | 失败观测的 `error_code` 上浮到 `InterpretationResult`（参数化 4 态） | `FAILED→ERROR+OUTPUT_TRUNCATED`、`TIMED_OUT→ERROR+TIMEOUT`、`PERMISSION_DENIED→BLOCKED`、`UNSUPPORTED→UNSUPPORTED`；`records == ()` | `test_error_code_rises_into_interpretation_result` |
| F2 | 成功观测 `error_code=None`、正常解析 | `error_code is None`、`records != ()` | `test_succeeded_observation_has_no_error_code_and_parses` |
| F3 | 读失败注解进 UNKNOWN Finding 并持久化 | 真值仍 `UNKNOWN`、`negative/evidence_refs == []`；`unresolved_reason` 含 `ACQUISITION_FAILED[FAILED]: OUTPUT_TRUNCATED`；report 未决条件也可见 | `test_failed_read_annotates_unknown_finding_with_reason` |
| F4 | 超时注解带 `TIMED_OUT`/`TIMEOUT` | store 读出的 Finding 含 `ACQUISITION_FAILED[TIMED_OUT]: TIMEOUT` | `test_timed_out_read_annotates_with_timeout_reason` |
| F5 | 成功读不注入失败注解 | 报告含 TRUE；全部 Finding 无 `ACQUISITION_FAILED` | `test_successful_observed_truth_is_untouched_by_annotation` |
| F6 | 注解归口只更新已提交 Finding | 对不存在记录 `store.replace` 抛 `ContractViolation` | `test_store_replace_requires_existing_finding` |

### 4.4 P2-4 `DEFAULT_DERIVED`（4 项）—— `tests/unit/test_p2_default_derived.py`

| # | 验收项 | 断言 | 用例 |
| --- | --- | --- | --- |
| D1 | 无生产者：有语义对象时草稿全为 `EXPLICIT_CONFIG` | 全部 `origin is EXPLICIT_CONFIG`，无一为 `DEFAULT_DERIVED` | `test_device_config_never_emits_default_derived` |
| D2 | 缺席不造默认：无可识别语义对象 → **零证据** | `evidence == ()`，coverage 保留 | `test_absent_semantic_object_yields_no_evidence_not_a_default` |
| D3 | 不混同：伪造 `DEFAULT_DERIVED` 不被当配置 | `check_policy_evaluates_to` → `UNKNOWN`（`MISSING_POLICY_SNAPSHOT`），非 FALSE/TRUE | `test_policy_checker_rejects_default_derived_as_config` |
| D4 | `OPEN_WORLD` 缺席不能触发默认 / 判 FALSE | 空显式闭包 → `predicate_truth / assertion_truth` 均 `UNKNOWN` | `test_absent_explicit_config_stays_unknown_not_false` |

### 4.5 P2-5 截断打捞端到端（3 项）—— `tests/integration/test_truncated_output.py`

| # | 验收项 | 断言 | 用例 |
| --- | --- | --- | --- |
| T1 | 打捞成功不是取证失败 | `SUCCEEDED` + `truncated` + `error_code is None` + `records != ()` | `test_truncated_salvage_success_is_not_an_acquisition_failure` |
| T2 | 打捞失败带结构化原因上浮 | `FAILED`/`OUTPUT_TRUNCATED` → `interpret_result` 为 `ERROR` + `error_code == "OUTPUT_TRUNCATED"` + 无记录 | `test_truncated_read_failure_carries_output_truncated_error_code` |
| T3 | 截断配置回显：`PARTIAL` + `EXPLICIT_CONFIG`，非默认 | `ConfigSnapshotResponse.completeness == PARTIAL`、诊断项保留；草稿全 `EXPLICIT_CONFIG`、无 `DEFAULT_DERIVED`、`can_prove_absence == False` | `test_truncated_config_salvage_is_partial_explicit_config_not_default_derived` |

## 5. 不变量与死契约保留

1. **无证据 ≠ 命题为假**：P2-3 注解只落在 `UNKNOWN` Finding，真值、证据引用、排除集
   一律不动；失败原因不是网络事实，不支撑任何 TRUE/FALSE。
2. **来源不可自述、不可伪造**：落档 `initiator`/`executor` 只来自可信网关构造点绑定，
   请求/适配器携带的同名值在归档前被覆盖；`None` 表示未知而非通配；`initiator` 不是
   凭据、不参与权限判定（权限在绑定前已由策略完成）。
3. **共享来源 ≠ 删除事实；不同来源 ≠ 统计独立**：Lineage 只做“已知非独立”的确定性
   去重提示，并对跨源独立性保守标记（多源 → `independence_unknown=True`）。
4. **`DEFAULT_DERIVED` 六条前置同时成立才可签发**：当前无生产者；`OPEN_WORLD` 缺席
   永不触发默认，`EXPLICIT_CONFIG` 只来自真实配置片段，策略检查器只认
   `EXPLICIT_CONFIG`。
5. **传输完成 / 截断 / 解析完整三方独立**（T05）：打捞成功仍是 `SUCCEEDED` +
   `PARTIAL`；`truncated` 不反推“没有”；整体不可解析时 `status` 仍是失败。
6. **不引入数值置信度模型**：全程无 `confidence` 数值，L4 侧仍是三值语义，
   Lineage 只描述“独立物理采样次数”。
7. **兼容性与死契约**：所有契约新增均为**可选带默认**（向后兼容）；`ReadGateway` 仍是
   runtime-checkable Protocol；`stable_claim_id` / `finding_id=sha256(内容)` /
   `put_if_absent` 幂等语义不变（`replace` 是 P2-3 注解独有的就地更新归口，保持同一
   `finding_id`）。
8. **不新增重复枚举 / 新顶层模块**：沿用既有状态层级与既有坐标系。

## 6. 边界与后续

- **2-c（一次回显 → 多 `EvidenceSpan`）仍是配置证据闭环的最后缺口**；在 2-c 落地前，
  Lineage 的“多证据共享源观测”只会来自真实 Slicer 的单观测多草稿（`DeviceConfigCapability`
  已具备），`known_shared_sources` 的典型命中场景要在 2-c 后才会频繁出现。
- **`DEFAULT_DERIVED` 的可信默认行为模型**（六条前置之 3）需要登记 `SemanticsProfile`
  级别的缺省规则并完成“闭合世界 + COMPLETE”证明能力后，才具备生产前提；本 P2 只钉死
  语义与推迟边界，不提前放行任何“缺失即默认”。
- **跨源独立性的“证明”超出 Lineage 能力**：`independence_unknown=True` 是保守标记；
  若后续要真正量化跨观测独立性（重复采集去重、版本相关性），需要引入实验设计层面的
  元数据，本 P2 不假装知道。
- **`FindingStore.replace` 是注解专用归口**：`finding_id` 保持稳定（内容哈希仍随决定性
  内容），`unresolved_reason` 的追加属于诊断元数据；若同一 Claim 在注解后被重新验证
  （delegation 重验证），新验证会按旧内容再产出一条 Finding，既有的 `put_if_absent`
  幂等与“多条 Finding”语义保持不变（INV-07）。
- **恢复路径**：`discovery_recovery` 的 Finding 恢复仍基于 store/报告快照；注解由于已
  落 store，恢复后仍可见。
