# Anthill P2 资源与执行收尾报告

> **性质：已授权工程整改的实施记录。**  
> **不是新的实施授权，不进入 P3，不修改诊断认知 Prompt，不重开付费 Q1。**  
> 日期：2026-12-08  
> 运行基线：`d1fdc00`  
> 两案 runtime package SHA256：`8c060fd5d3bdb7859b0cf9eb6c0670e8f2d9deafd0a1d346a5d86c5f6c6f6eda`  
> 驱动样本：`.anthill/ctbench/20261208-123435-Q1`、`.anthill/ctbench/20261208-124448-Q1`

---

## 1. 结论

本轮只修三件已确认的工程问题：

1. `MODEL_RAW_BYTES` 被当成累计发送字节，已确认范围再钉现场仍全额扣减。
2. HVA 保护只含 `LLM_CALL`，不含原文首次交付额度；五次 Assignment 都在原文额度耗尽后启动。
3. 混合批次仍走 FIRST_ACTION_ONLY 消费者：`learn` 执行后，同批独立 observe 被标 `FOLLOWUP_REQUIRED`。

未改认知 Prompt，未强制 hypothesize / verify，未增大 Case 总预算，未新增 Agent / Manager / Judge / 第二套账本。

纠正实验结论：**两案均成功提交 1 个 H 和 2 个 Claim，并启动 5 次 HVA。正式 REPORT=0 不代表 HVA 从未启动。** Host 资源阻塞不得冒充正式 REPORT。

| 项 | 状态 |
|---|---|
| 首次交付额度按主体已确认精确范围计费；REPROJECT 不决定是否重复扣减 | 已改真实账本 |
| 发送字节、Provider Token、单次上下文上限分离 | 预览与扣减已拆开 |
| HVA 保护含 `MODEL_RAW_BYTES`（两次 verifier 首次交付，不扩大总额） | 已改 |
| 额度不足 BLOCKED + 真实限制，不伪造 REPORT | 已测 |
| 独立合法 learn / look / explore / observe 同批执行，上限 5 | 已改 |
| 认知 Prompt / P3 / 付费实验 | 未做 |

---

## 2. 生产反例

### 2.1 原文额度与现场钉扎冲突（12:44 diagnosis:0 → diagnosis:1）

| 字段 | diagnosis:0 首次 HANDOFF | diagnosis:1 REPROJECT |
|---|---:|---:|
| 发送原文 | 13,396 B | 13,396 B |
| `reprojected_bytes` | 0 | 13,396 |
| `unconfirmed_at_dispatch_bytes` | 13,396 | 0 |
| `charged_bytes` | 13,396 | **13,396（错误）** |
| 剩余额度 | 88,812 B | 继续被扣 |

两案均累计扣减 131,072 B；其中 98,868 B 与 98,831 B 为重投影。13,396 B 是 HANDOFF 折叠窗口并集，不是单个 restore 窗口（`MAX_WINDOW_BYTES` 仍在）。

根因：`EvidenceAccess._new_coverage_bytes` 只看本实例 `_delivered`。GDA 每轮新 invocation 新建 `EvidenceAccess`，已确认范围被当成新覆盖。`charged_bytes` 进入真实 `BudgetLedger`，不是日志假数。

消费链：

```
open_access (session.py)
  → EvidenceAccess.dispatch_working_set
      first_delivery_charge → reserve MODEL_RAW_BYTES
  → SDK HTTP 200
  → ModelDelivery.confirm → confirm_working_set → commit
  → 失败/取消 → release_working_set → release 预留
```

预览路径曾把剩余 `MODEL_RAW_BYTES` 再减一遍发送字节（`turn_admission.py` / `verification_runner.py`），把首次交付额度当成发送字节剩余。

### 2.2 HVA 无原文保障

五次 Assignment 均在全案 `MODEL_RAW_BYTES=0` 后启动。保护配置原先只有 `{LLM_CALL: 2}`。HVA 有模型调用和 `NETWORK_READ`，没有独立首次交付额度。从归档独立交付命题相关原文会撞 `MODEL_RAW_BYTES_EXHAUSTED`。

### 2.3 混合批次

diagnosis:0 同批提交 `learn` + 两个 `observe`。`HOST_ORDERED_POOL_BATCH` 只执行 learn，observe 标 `FOLLOWUP_REQUIRED`。这是 FIRST_ACTION_ONLY 整改未完成的消费者：supervisor 要求 observe-only 才走 observe 批次。

批次上限：AGENTS.md「每响应最多 5 条独立 observe」；代码 `POOL_BATCH_LIMIT = 5`、`OBSERVE_BATCH_LIMIT = 5`。文档与冻结决定一致，未自行改数值。未把 FIRST_ACTION_ONLY 换名继续首项限制。

---

## 3. 修复

### 3.1 首次交付计费

`DiagnosisSession.principal_coverage` 按 `coverage_principal(actor)` 保存已确认 `(source, stream, range, digest)`。GDA 多 invocation 共用 `diagnosis:general`；HVA 每个 `assignment:…` 独立；Scoping 按 actor 独立。不跨角色、不跨 Assignment 继承。

| 事件 | 账本 |
|---|---|
| dispatch 新范围 | `reserve` |
| 可信响应 confirm | `commit`，写入主体覆盖 |
| 失败 / 取消 / 未确认 | `release` 预留，不扩大覆盖 |
| 同主体再呈现已确认范围 | `charged_bytes=0`，`raw_bytes` 仍统计发送 |
| 重叠范围 | 只扣未覆盖字节 |
| 空 dispatch | 不额外 `persist_budget` |

空 dispatch 不再 bump 预算 revision，避免 scoping topology 测试被耦合到额外写入。

### 3.2 HVA 保护

默认 `verification_protection` 增加 `MODEL_RAW_BYTES = VERIFICATION_RAW_PROTECTION`（`12288 * 2`）。Case 总额仍是 `ACCESS_LIMITS` 的 131,072 B。账本未配置该资源时不把保护条件当成硬缺口（LIMITED / 跳过该维）。租约不足时 `_bind_verification` 抛 `BudgetExceeded("MODEL_RAW_BYTES")`，验证路径返回 BLOCKED，无 `report_ref`，不自动 SUPPORTED / UNDETERMINED。

### 3.3 混合批次

独立合法 `learn` / `look` / `explore` / `observe` 可同批执行（串行）。`hypothesize` 仍不得与物理 observe 同批（保留 `SINGLE_ACTION_REQUIRED`）。认知更新可与独立 Pool 查询同批。非法项各自回执，不阻断其他独立合法项。observe 不再仅因 learn 已执行而被 `FOLLOWUP_REQUIRED`。

假 Access / 测试替身没有 `release_working_set` 时，delivery 用 `getattr` 接入，避免 Scoping 受控测试崩溃。

---

## 4. 验收 1–10

生产 Host + OpenAI SDK + MockTransport + SQLite。`tests/integration/test_p2_resource_execution_closure.py` 与 `tests/unit/test_evidence_access.py`。

| # | 验收 | 证据 |
|---|---|---|
| 1 | 13,396 B HANDOFF 后再 REPROJECT 不重复扣首次交付 | unit `test_confirmed_13396_handoff_reproject_does_not_recharge`；integration `test_reproject_after_confirmed_handoff_does_not_recharge` |
| 2 | 新范围扣减，重叠不重复扣 | `test_overlap_charges_only_the_new_range` |
| 3 | 角色 / Assignment 独立交付资格 | `test_coverage_is_not_inherited_across_roles_or_assignments`；integration `test_overlap_and_independent_principals_charge_once_each` |
| 4 | 未确认、重试、取消、失败、重复确认 | `test_unconfirmed_retry_and_release_settle_first_delivery_once` |
| 5 | GDA 多轮后 HVA 仍有受保护原文额度 | `test_hva_keeps_protected_raw_and_can_report`：`collaboration_budget.verification.MODEL_RAW_BYTES == 24576` |
| 6 | HVA 经 SDK 形成合法 REPORT，GDA 消费 | 同上，`verification_report.report_ref` 进入 GDA feedback |
| 7 | 额度不足 BLOCKED，不伪造 REPORT | `test_missing_raw_quota_blocks_hva_without_forged_report`：`execution_outcome=BLOCKED`，`report_ref is None`，`stop_reason=BUDGET_EXCEEDED` |
| 8 | learn + 两个独立合法 observe 同批 | `test_learn_and_two_observes_execute_in_one_batch`：2 条 Observation，无 FOLLOWUP_REQUIRED |
| 9 | 混合批次含非法项，其他独立合法项仍执行 | `test_illegal_mixed_item_does_not_block_other_independent_reads` |
| 10 | 折叠、版本、撤权、跨主体、C07、完整 RCA、事务 | 既有 `test_evidence_access.py` / `test_c3_report_authority.py` / `test_p0_c_knowledge_access.py`；本轮 `test_existing_fold_and_complete_rca_protections_remain` |

d1fdc00 删除的是旧工具/进度合同测试（含 repair）。本轮不恢复废弃 repair/tool 测试。仍有效的安全和交付行为已落在新合同测试与既有 unit/integration，而不是恢复旧夹具。

---

## 5. 规格

已跟踪规格：`docs/Anthill_Cognitive_Primitives_and_Function_Calling_Specification.md`

- `MODEL_RAW_BYTES`：当前主体尚未确认交付的精确原文范围；重复呈现仍统计发送字节，不重复扣首次交付额度。
- Case 启动保护 HVA / 收尾：现有 BudgetLedger 预留 `LLM_CALL` 与 `MODEL_RAW_BYTES`（两次 verifier 首次交付，不扩大总额）；不足 BLOCKED，不伪造 REPORT。

工作区规格（`docs/.gitignore` 忽略 `*.md`，未纳入本提交，正文已同步）：

- `Anthill_Workbench_and_Context_Lifecycle_Specification.md`：HVA 预留不再写「04/05 待定」。
- `Anthill_GDA_HVA_Cognitive_Collaboration_Specification.md`：按主体已确认精确范围计费；租约不足 BLOCKED。

未提交用户工作区：`AGENTS.md`、`.gitignore`、repair 源码删除。它们不是本收尾的授权产物。

---

## 6. 回归

定向（开发中多次）：

```
.venv/bin/pytest tests/unit/test_evidence_access.py \
  tests/diagnosis/general_diagnosis/test_native_tools.py \
  tests/integration/test_p2_resource_execution_closure.py \
  tests/integration/test_scoping_topology_update.py \
  tests/integration/test_diagnose_entry.py::test_gda_cannot_combine_first_hypothesis_with_a_physical_read \
  tests/diagnosis/scoping/test_native_controlled.py::test_auto_echo_submits_all_candidates_and_confirms_only_after_model_response \
  tests/integration/test_initial_scoping_handoff.py::test_initial_scoping_handoff_without_automatic_probe
```

全量免费：

```
OPENAI_API_KEY=anthill-free-regression .venv/bin/python -m pytest -q --tb=short
```

结果：**1245 passed、1 skipped，146.95 秒**。真实 Provider 请求 **0**，USD **0**。当前套件规模小于 P1 报告的 1497，是因为 `d1fdc00` 已按新合同删除旧测试，不是本轮漏跑。

回归中修过的耦合，不属于新设计：

- Scoping 假 Access 无 `release_working_set`：delivery 用 `getattr`。
- 无 `MODEL_RAW_BYTES` 账本的 Case：保护条件不把缺失维度当成硬失败。
- `test_initial_scoping_handoff_without_automatic_probe`：保护租约允许 verification 同时持有 LLM_CALL 与 MODEL_RAW_BYTES。
- hypothesize + 物理 observe 仍拒绝同批。

---

## 7. Git 与指纹

- 基线 HEAD：`d1fdc00`
- 本轮 git commit：见仓库 HEAD（`Charge MODEL_RAW_BYTES on first delivery and keep mixed-batch reads.`）
- 本轮 runtime package SHA256：`12e2828e94f09ad5b40d18d2562a4f8a8d5493f1a3b48136a75e0a43e7f2d3e4`（`runtime_source_identity()`，覆盖 `src/anthill` 的 `.py/.md/.yaml/.json`；不含本报告）
- 不要把 Q1 的 `8c060fd5…` 当作修复后指纹。

未纳入提交：用户修改的 `AGENTS.md`、`.gitignore`、repair 删除、`docs/archive_gda/`、pycache / pytest_cache。

---

## 8. 未解决

- 真实模型是否会在额度内自主完成 HVA REPORT，本轮未验证。
- 12:34 / 12:44 Q1 未重跑；工程合同已用 MockTransport 闭合。
- 发送字节与 Provider Token 仍独立统计；本轮不宣称成本下降比例。
- Workbench / GDA-HVA 规格文件因 `docs/.gitignore` 未进本提交。
- 不进入 P3。
