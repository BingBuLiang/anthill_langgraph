# anthill L1–L3 分阶段整改与能力完善实施计划

> **文档定位**：依据《anthill L1–L3 逐层实现对照与下一步计划》整理的、可交给开发者逐项执行的整改设计文档。目的不是重新发明框架，而是在**现有契约、Host、Network Gateway、Evidence Ledger、Context Manager、Verification Runtime** 上修复断点、补齐真实数据通路、完善语义边界。
>
> **审查基线**：分析报告记载 `HEAD=38a64fa`（2026-11-22），`src/anthill` 95 个 Python 文件、25,128 行，`639 passed / 3 skipped`。这是**上传报告的代码基线**；本文未取得该 commit 的完整仓库源码，路径和函数名来自报告。执行每项前应在实际工作树中重新确认签名、调用关系和测试文件。
>
> **范围**：L1（Task、Scoping、Context Need、Network Context）、L2（Observation/Evidence/Coverage/Validity）、L3（Atomic Claim、Requirement、Checker、Finding）以及让它们端到端可用的现有装配。**不**在本计划中完整实现 L4 General Diagnosis、L5 决策结案、独立 Scoping Agent、Obligation Graph 或新的 Agent 管理层。
>
> **核心判定**：目前最大的工程问题不是缺少 Pydantic 类型，而是**“已有类型和逻辑缺少生产入口、能力或装配”**。优先消除空转；对不完整证据继续 fail closed，不以“测试通过”为由放宽事实判断。

---

## 0. 实施准则与总路线

### 0.1 不新增无必要架构层

1. 能直接扩展 `InvestigationTarget`、`ReadCapability`、`EvaluationContext`、`EvidenceRecord`、`ContextPack` 等既有契约时，不新增一对一包装类型。
2. 对象授权、Revision CAS、预算与签发仍由 **Host / Case Runtime** 管；Agent 只提出建议。
3. Gateway 只获得数据，Observation Interpreter 解释采集结果，Evidence Ledger 保存适用材料，Checker 才能裁决 Claim。**不得在 Scoping 或拓扑投影时跳过上述层次生成真值。**
4. 对于已有 P2/P3 Discovery 持久化和恢复能力，只做必要回归验证，不再从头规划另一套 SQLite 或消息总线。
5. “可以被 Pydantic 构造 / 通过 Fake 测试 / 能够 import”不等于“在真实 Case 下有生产者并能运行”。所有新增能力至少包含一条从输入到消费方的路径测试。

### 0.2 任务实施顺序：先小、再通、后深

```text
阶段 0   复现与冻结基线、定位真断点
  ↓
阶段 1   低风险、小改动的契约与语义修复
  ↓
阶段 2   打通无 Agent 时的 L1 最小发现闭环
  ↓
阶段 3   补齐真实读取能力，打通 L3 新的纵向切片
  ↓
阶段 4   复杂的多证据片段、版本窗口与联合适用性
  ↓
阶段 5   整体集成、故障注入、文档与 L4/L5 交接
```

原分析报告按“对主线阻断程度”优先列 P0/P1/P2；本计划在**不改变依赖**的前提下按实施难度细化，适当将非常容易且风险明确的修正提前。尤其：原报告的 `P2-6 EvidenceSpan` 虽列在后面，**真正上线 `show running-config` 配置读取前必须先完成其最小片段能力**，否则会制造“大块配置全文等于一个 Evidence”的债务。

### 0.3 统一验收边界

每项整改都要求：

- **修改前失败用例**：先有能复现问题的测试，再修改行为；如原测试保护了错误行为，应同步改成新语义。
- **正常/反例/越界测试**：至少有一条预期成功、一条缺数据或失败、一条权限或版本边界。
- **真实生产调用点**：说明从 `VerificationCaseApplication.start()` 或现有 Gateway/Verifier 到新代码的路径；不能只靠单元测试手工构造数据。
- **变更最小化**：现有公共类型优先加字段、加检查或改职责，不创建替代式 `*V2` 类。
- **检查**：`ruff`、`pyright`、现有全量 `pytest`；涉及 SQLite/恢复的，还应执行重启恢复测试。
- **变更记录**：每次提交登记对应本计划任务 ID、旧语义、新语义、向后兼容行为、已知剩余限制。

### 0.4 统一测试基线命令

在当前仓库重新确认项目工具约定后执行：

```bash
# 分支与基线
git rev-parse --short HEAD
git status --short

# 报告中已使用的测试命令
.venv/bin/python -m pytest -q --basetemp=/tmp/anthill_report_base

# 仓库现有质量门禁（按项目实际命令/配置运行）
.venv/bin/ruff check src tests
.venv/bin/pyright src/anthill
```

`639 passed / 3 skipped` 是源报告记录，不应硬编码为未来完成条件；新的测试数只应非回退且所有既有测试持续通过。

---

## 1. 全局任务清单与依赖矩阵

难度标记：**XS** 纯注释/测试，**S** 一个模型或少量函数，**M** 数个文件的一条数据通路，**L** 新真实能力纵向切片，**XL** 多模块语义/存储迁移。难度是规划估计，不是人时承诺。

| ID | 难度 | 源报告映射 | 任务 | 前置 | 交付的具体能力 |
|---|---|---|---|---|---|
| T00 | XS | §2/§8/附录 B | 固定基线、存量调用和权限/持久化边界 | 无 | 再验证现状，避免改过时代码 |
| T01 | XS | §7.4 | 为预留但未接线的契约补状态说明 | T00 | 清楚区分“已实现”和“未可达” |
| T02 | S | §5.9-① / P0-2 | 修正 `InvestigationTarget` 对象身份维度 | T00 | VRRP/Interface/Route-map Entry 不再被错误判 OUT_OF_GRANTED_SCOPE |
| T03 | S | §4.8-② / P2-4 | 统一 `parser_versions` 的 None/空集语义 | T00 | 不再将“无已注册解析器”降级成无限制 |
| T04 | S–M | §5.9-② / P2-5 | 修正多 Claim Goal 完成准则 | T00 | 单 Claim 完成不再提前结束多 Claim Goal |
| T05 | M | §4.8-① / P2-3 | 恢复截断输出中**可信的正向见证** | T00 | `PARTIAL` 可有正证，不得给负证 |
| T06 | M | §4.8-③ / P0-3 | 把 ContextPack 协议摘要下移到能力侧 | T00 | 新能力不修改 `case/context_pack.py` |
| T07 | M | §3.9-① / P0-1 | 无 Agent 的最小确定性 Φ₀/N₀ 播种 | T00 | 符合条件的 Case 产生真实可执行 Need |
| T08 | M | §3.3/§3.9-① | 确定性播种接入 Host/Discovery 与无进展回退 | T07 | 无 Agent 仍可走一次有界发现或明确阻塞 |
| T09 | S–M | §3.5 / P0-4 | 为预算资源定义实际计量/拒绝策略 | T00 | 未计量 LLM 与 Scope Pivot 不能悄悄绕过预算 |
| T10 | L | §5.2-① / P1-1 | BGP 单 Peer 状态读取 + EQUALS Checker | T02、T03 | 真正验证特定 BGP Peer 状态 |
| T11 | M | §3.4 / §5.2-② / P1-3 | SemanticsProfile 装配与 pin | T00 | Policy Checker 不再因缺注入而空转 |
| T12 | L | §4.5/§7.3 / P2-6 | 最小 EvidenceSpan / EvidenceRef 生效 | T00 | 一份配置回显可派生多条带位置的 Evidence |
| T13 | L | §4.2-③ / §5.2-② / P1-2 | 配置只读能力及 EXPLICIT_CONFIG 证据生产 | T11、T12 | 配置事实能从设备进入 Ledger |
| T14 | M–L | §3.3/§5.2-② | 配置依赖关系生产 + POLICY_EVALUATES_TO E2E | T13 | `ROUTE_MAP_BOUND_TO_PEER` 有真实生产者，策略检查有证据 |
| T15 | L | §7.2 / §3.3 | VRRP / LLDP 等第二场景能力（分切片） | T02、T12（若读大配置） | 三类关系逐步拥有真实数据生产者 |
| T16 | L | §4.6 / P2-1 | 观测时间区间与 EvaluationContext 窗口 | T00、T13 前最好准备 | 能表达故障窗口，不再只能严格时点相等 |
| T17 | XL | §4.6 / P2-2 | 联合适用性和 INCONSISTENT 语义 | T16 | 对同一命题的相反证据进行正确冲突处理 |
| T18 | M–L | §4.3 / §4.6 | 证据失效生产事件与复用规则 | T16 | 状态/Epoch 改变后陈旧材料不会参与当前裁决 |
| T19 | M | §5.6 / §5.1 | Finding 审计字段、引用集合校验 | T03、T17（部分可提前） | 支持证据/排除证据/Checker 版本可审查 |
| T20 | S–M | §3.2/§3.6 | TaskContract 版本、意图三分、Frontier 语义的收尾 | T08 | 已知局限清晰、按真实场景扩展 |
| T21 | L | §7.1-③ / §7.4 | L4/L5 接线前的交接契约检查（非实现 L4/L5） | T08、T10、T14 | 防止把未实现的 Agent/结案机制误写为已完成 |
| T22 | M–XL | §6/附录 B/C | 最终纵向回归、故障注入、存储审计与文档 | 按所需切片 | 用真实输入证明功能不是测试夹具空转 |

> **建议实际提交节奏**：T00–T03 可以是几个小提交；T04–T06 各自独立；T07–T08 是一个有明确结果的 L1 milestone；T10 和 T13/T14 是两条独立能力纵向切片；T16–T19 单独按风险推进。不要一次将上述表全部放进一个 PR。

---

## 2. 阶段 0：确定基线与消除“已定义即已完成”的误判

### T00｜确认代码基线、调用链与存储事务边界（XS）

**问题依据**：源报告 §2 描述无 LLM、无 General Diagnosis；§6 列出 P3-F 已存在 Discovery 持久化恢复，附录 B 明确未逐行检查 `sqlite_store.py`/`sqlite_schema.py` 的 CAS 细节。

**做什么**：

1. 在实际仓库运行 `git rev-parse HEAD`、`ruff`、`pyright`、`pytest`，记下新基线；不要沿用更老报告的 280 测试数字。
2. 使用 `rg` 核实下面各流程是否仍与报告一致：
   - `start() → _initialize_scope() → initial_case_context() → _discover()`；
   - `--plan → _verification_result() → VerificationHost.delegate`；
   - `ScopePrior` 中 Φ/N 的来源、`ContextPack` 的调用来源；
   - `SemanticsProfileRegistry.load_directory()` 是否还没有生产调用点。
3. 查明 `DiscoveryPersistence` 的事务提交边界：Observation / Evidence / Relation / Need / Budget / Progress 分别何时写入，哪些必须一起成功，恢复是否识别中断阶段；只做审计记录，**不要把已完成的 P3-F 从头重写**。
4. 新建或扩充一条“运行可达性”测试：在无 Agent、无 `--plan` 的条件下创建 Case，记录 Need 数量、DiscoveryPass 和真实 Gateway 调用次数。该测试先描述当前表现（可能为 0），供 T07 修改为新预期。

**预期产物**：一份简洁的基线对照表和测试清单，引用实际 commit 而非报告快照；不修改领域行为。

**完成条件**：可复现基线；能定位计划中所有关键入口；知道哪些操作是多阶段可恢复提交、哪些享有 SQLite 单事务保证。

### T01｜为“预留但无生产者”的能力补清晰标注（XS）

**依据**：源报告 §7.4。这里不是清理代码，而是防止后来者误认已实现。

**修改范围**：`contracts/evidence.py`、`verification/predicates.py`、`semantics/profiles.py`、`policies/fault_targets.py` 与相应开发文档；仅在真正无生产调用者处标注。

**修改方法**：

- 在 `EvidenceRef` 标注“契约已存在，真实配置片段派生尚未接线（T12）”；
- 在 `IN_SET / COMPARE / RELATION_EXISTS / SET_CONTAINS` 标注“枚举预留，未注册 Checker，不允许将其显示为可用”；
- 在 `PolicySnapshot` 和 Profile Loader 记录生产依赖；
- `ensure_hypothesis_fault_targets` / `ensure_decision_fault_target` 说明要等 L4/L5 真正有入口时才调用，**不能强行塞进 L3 原子验证**。

**完成条件**：文档、Capability 列表与测试均不把尚无生产调用的能力标为 Available。不删除现有契约，不改变运行结果。

---

## 3. 阶段 1：小改动先修会导致错误行为的断点

### T02｜补齐 InvestigationTarget 与 ObjectIdentity 的结构映射（S，主线硬阻断）

**问题依据**：源报告 §5.9-①：`_investigation_target()` 仅检查 `identity.keys()` 是否属于 `InvestigationTarget.model_fields`；当前目标模型缺 `interface/vrid/family/sequence`，且 `INTERFACE` 的身份键为 `name`，并非现有目标字段。

**修改位置**：

- `src/anthill/contracts/scopes.py`：`InvestigationTarget`、相关目标精确匹配/包含判断；
- `src/anthill/case/orchestration/verification_admission.py`：`_investigation_target()`、`_option_target()` 的 selectors；
- 相关目标授权与 Verification Admission 测试。

**怎么改**：

1. 保留现有 `device / vrf / afi_safi / stage / table / peer / prefix / path_ref / policy_name`；根据对象模型增设 `interface / vrid / family / sequence`，使用与现有 Identity 一致的类型与校验（`vrid`、`sequence` 不随意转字符串或自动补默认）。
2. **不要只加四个字段就结束**：`INTERFACE.identity.name` 与 `InvestigationTarget.interface` 是不同命名，应建立显式、唯一的映射规则 `INTERFACE.name → InvestigationTarget.interface`；或者采用仓库已有规范化机制。不要同时加一个无意义的 `name` 目标字段来回避命名。
3. 根据 `ObjectType` 选择对应映射，不要让 `name` 一词在别的对象类型里误匹配；缺失身份时仍返回 `IncompleteObjectIdentity`，不猜接口/VRID。
4. 更新 `_option_target` 的允许选择器集合，确保授权检验、能力参数、Claim Scope 三者使用相同规范化字段。
5. 保留“目标超出已授权 Scope”的拒绝规则；Schema 能表达目标不等于 Host 自动授予读取资格。

**修改后的期望行为**：

```text
VRRP_INSTANCE{device=Core_SW_01, interface=Vlanif120, vrid=12, family=IPv4}
  → 完整 InvestigationTarget
  → 进入 Scope/Predicate/Capability 下一阶段的正常验证

INTERFACE{device=Core_SW_01, name=Vlanif120}
  → InvestigationTarget{device=Core_SW_01, interface=Vlanif120}

ROUTE_MAP_ENTRY{device=CE, policy_name=FROM-ISP, sequence=5}
  → 完整 InvestigationTarget
```

**不能误解**：“通过目标身份映射”仅表示不再因字段丢失而被误判 `OUT_OF_GRANTED_SCOPE`；如果 Checker、Predicate 或能力尚不存在，仍应分别返回 `CHECKER_UNAVAILABLE` / `UNSUPPORTED`，不能宣称 VRRP 真正可验证。

**测试**：每个新增对象类型各测合法、缺身份字段、跨设备越权、目标字段不匹配；保持原 BGP Route/Peer/Policy 的匹配行为不变；测试 `name → interface` 没有发生误映射。

**完成条件**：`_investigation_target()` 可表达现有已注册的完整对象身份；不存在“完整合法的对象身份仅因 Target 不支持字段而被拒绝”的路径。

### T03｜统一 parser_versions：None 与空集不可互换（S，语义漏洞）

**问题依据**：报告 §4.8-②：`route_support(parser_versions=None)` 表示不约束，但 `check_exists(parser_versions=frozenset())` 表示排除全部；`requirements.py` 存在 `parsers or None`，会将“没有解析器”降级为不约束。

**修改位置**：

- `src/anthill/verification/requirements.py`（报告提及约 538 行）；
- `src/anthill/verification/route_support.py` 与 `verification/checkers/core.py` 的约定；
- `tests/unit/test_parser_version_boundaries.py`（报告已有 16 条边界测试）。

**目标契约**：

```text
None           = 该调用方明确不施加解析器版本约束（允许的上下文才可使用）
frozenset()    = 已确定允许的版本集合为空 → 无版本可用 / fail closed
{v1, v2}       = 只允许这些版本
```

**具体动作**：

1. 将 `parsers or None` 替换为 `parsers if parsers is not None else None`，绝不通过容器真假值转换语义。
2. 当 Requirement Resolver 从已注册能力计算出空集合时，返回显式 `NO_SUPPORTED_PARSER`/`UNSUPPORTED` 等现有可表示状态；**不要**传 `None` 进入检查器并当无限制。
3. 审查所有传递 `parser_versions` 的调用处，确保 Planner、Admission、Runtime 对 `None` 的含义一致。
4. 将原先描述当前错误行为的测试改成保护新语义，并分别覆盖 none、空集、非空集。

**完成条件**：无可用解析器时不能误用任何 Evidence；不会因为空集被视作 falsy 而跳过版本约束。

### T04｜修正 goal_criterion：多 Claim Goal 不得“一条出结果就停”（S–M）

**问题依据**：报告 §5.9-②：`application.py` 装配 `goal_criterion=lambda _goal, items: bool(items)`，因此多 Claim Goal 可以在第一条被处理后提前结束。

**修改位置**：`case/application.py` 中 `_assemble()` 对 `VerificationHost.goal_answered` 的配置；必要时复用 `VerificationGoal` 已有的 Claim/角色字段。

**怎么改**：

1. 先查明 `items` 究竟表示“已有 Finding”还是“已获得终局真值的 Claim”；仅 `bool(items)` 不能保证关键命题已回答。
2. 从 `VerificationGoal` 的**必需 Claim 身份集合**计算完成条件；如果当前 Goal 还没有“关键/辅助”之分，第一版默认所有 Goal 中列出的必需 Claim 均有可用 Finding。不要为此再造 Goal 完成包装对象。
3. `UNKNOWN`、被拒绝、缺身份、依赖未完成应保留未决，不应与已终局裁决的 Claim 混淆；具体是否允许 `INCONSISTENT` 视为“已有明确检查结果但有冲突”，由 Goal 决策语义显式定义。
4. 可有“预算耗尽/无合法下一步”的停止条件，但返回 `UNRESOLVED/ABSTAIN`，不是伪造 Goal Answered。

**参考伪代码**：

```python
def goal_answered(goal, findings):
    by_claim = {f.claim_id: f for f in findings}
    required = goal.required_claim_ids  # 复用已有声明；若没有先采用已有 claims 集合
    return all(
        claim_id in by_claim
        and is_acceptable_final_finding(by_claim[claim_id], goal)
        for claim_id in required
    )
```

**测试**：两条必需 Claim 时一条出结果不得结束；全部满足时结束；UNKNOWN/Unsupported、空 Finding 集合不应判 Answered；旧的一 Goal 一 Claim 继续通过。

**完成条件**：Host 不把“有任何结果”当成“Goal 已被回答”；停止与回答充分性分开。

### T05｜修复截断输出：只允许可解析正向见证，不允许错误负向证明（M）

**问题依据**：源报告 §4.8-①；`network/containerlab.py` 报 `OUTPUT_TRUNCATED`，`adapters/containerlab.py` 将其映射为 `ObservationStatus.FAILED`，导致已观察到的有效条目被丢弃。

**修改位置**：`network/containerlab.py`、`adapters/containerlab.py`、对应 `ReadCapability.interpret_payload` 与 `evidence/interpreter.py`；不改变 Gateway 的只读授权体系。

**关键区分**：**截断不是一律 SUCCEEDED**。只有输出前缀确实包含可验证的合法记录、解析器能够证明已解析部分的对象/字段没有错配时，才可产生 `Coverage.completeness=PARTIAL` 的正向 Evidence。若整体 JSON 因截断损坏无法安全解析，应保留失败/不完整，而不能使用半截数据猜状态。

**改法**：

1. 将传输完成状态、截断标记、解析完整性分开；保留 `OUTPUT_TRUNCATED` 诊断信息与原始记录来源。
2. 在能力侧增加对**可证明完整的单条记录**的部分提取路径；只要精确匹配请求的 prefix/peer 等完整条目，可作为正向见证。
3. 对缺失条目，一律禁止通过 `can_prove_absence`；只有 `Coverage.COMPLETE` 且语义闭域时才可证明不存在。
4. 保持执行错误、参数错误、目标不一致仍为失败，不能一律按“部分成功”处理。

**测试矩阵**：完整正向、截断但已见完整目标条目、截断未见目标、截断导致不可解析、前缀不匹配、解析器版本不受支持、分页/行数缺失。重点断言前者可以支持 TRUE，而中间两类不能支持 FALSE。

**完成条件**：部分观测可提供有界正向 Evidence；负向判定仍符合“完整 + 闭域 + 语义适用”三条件。

### T06｜移除 ContextPack 内的 BGP 分支，把摘要规则放到能力侧（M）

**问题依据**：报告 §4.8-③：`case/context_pack.py` 通过 `if kind == 'BGP_ROUTE'` 和 `if kind == 'BGP_PEER'` 选择 `prefix/present` 等字段。每新增协议都要改 Case 层。

**修改位置**：

- `network/capabilities.py` 已有的 `ReadCapability` 类型/注册表；
- `case/context_pack.py` 的 evidence summary 组装；
- 能力实现与对应 ContextPack 测试。

**怎么改**：

1. 为已有 `ReadCapability` 增设一个**可选且纯函数式**的摘要接口（如 `summarize_fact(fact) -> Mapping[str, Scalar]`），不要再创建一层 `EvidenceSummarizerRegistry`。
2. BGP Route/Peer 由各自能力声明摘要字段和格式；摘要只读 `fact` 的已规范化字段，不解析原始 CLI，不重新决定 Coverage/Truth。
3. `case/context_pack.py` 通过能力注册表分派摘要；不认识的能力使用通用安全 fallback（类型、主体、来源、EvidenceRef），不能盲目输出完整原始日志。
4. 按现有 ContextPack token/条目限制裁剪，必须保留 `omitted_*` 和来源，不能悄悄丢证据适用性信息。

**验收**：加入一个 Fake Capability 及规范化 `fact`，不改 `case/context_pack.py` 即能生成合理摘要；旧 BGP ContextPack 结构无回退。

---
## 4. 阶段 2：让 L1 的现有发现通路在没有 Agent 时能够启动

> **本阶段是源报告认定的最高性价比整改**。但“播种一个 Need”与“确实能查询到需要的数据”必须区分。不可因为需要演示 `DiscoveryPass.reads ≥ 1`，就自动假设 BGP 协议存在或调用不支持的工具。

### T07｜最小确定性 Φ₀ / N₀ 播种（M，首个闭环里程碑）

**问题依据**：报告 §3.3-②/④ 与 §3.9-①：`scoping.py` 只有 `reviewed.candidate_domains` / `reviewed.context_need_proposals` 的来源；无 Agent 时它们为空，`application.py` 因 `open_needs` 为空跳过 `_discover()`。

**修改位置**：`case/scoping.py`、`case/interpretation.py` 的既有 `SymptomType`、`case/scoping_prior.py` 的 Host 审查入口；如果代码膨胀，可在 `case/` 的二级内聚文件放一个纯函数 `seed_initial_scoping(task) -> ScopePrior`，**不新增一级模块或并列状态模型**。

**怎么改**：

1. 先选 **两类**真实主线症状，不一口气实现大而全规则：`REACHABILITY_FAILURE`、`VRRP_DUAL_MASTER`。已经存在 `ROUTE_ABSENCE`、`NEIGHBORSHIP_FAILURE` 类型，随后增补即可。
2. 从 `task.goal.symptoms` 的 `SymptomType`、`object_hints`、当前已接受的 `reported_context` 与 `protocol_domains` 构造**最小** `CandidateDomainProposal` 和 `ContextNeedProposal`。每条 Need 有关联症状、目的和来源，不能生成已经确认为 TRUE/FALSE 的命题。
3. **不**从 `output_spec.allowed_fault_reasons` 推协议；不可达只代表连通性/路由/转发可能相关，不能自动认定 BGP、OSPF、NAT。VRRP Dual-Master 则可以有冗余协议、实例身份、L2 依赖方向，但仍不是“VLAN 配错”的事实。
4. 内置播种与可选 Agent 提案合并前，保留一条来源分界：`DETERMINISTIC_SEED` vs `AGENT_PROPOSED`（若现有 `source_ref` 已可表达，复用 ID/事件而非另加枚举）。
5. 让两种来源**走同一 `review_scope_prior`**；Agent 可增加调查建议，但不能无条件抹去系统提供的最小合法 Need，也不能更改 π 或范围授权。
6. 按现有 `(kind, normalized_question)` 去重，避免 Agent 与内置播种重复登记同一个 Need；提交到 P2-A 已完成的 `CaseContext` 权威状态。
7. 未分类 `UNCLASSIFIED` 时可产生非常有限的 `OBJECT_IDENTITY`/`PROTOCOL_CONTEXT` Need，但若连设备/对象线索也没有，应保留缺口，不可退回“扫所有可读设备”。

**最小播种样例**（内容是调查问题，不是 Claim）：

```python
# 伪代码：尽量按仓库已存在的 Proposal 字段构造
if symptom.symptom_type == SymptomType.VRRP_DUAL_MASTER:
    candidates += [FIRST_HOP_REDUNDANCY, L2_CONNECTIVITY]
    needs += [
        need("OBJECT_IDENTITY", "Which VRRP instances/VRIDs are involved?"),
        need("LOGICAL_RELATION", "What logical path relates these instances?"),
    ]

elif symptom.symptom_type == SymptomType.REACHABILITY_FAILURE:
    candidates += [CONNECTIVITY, FORWARDING]
    needs += [
        need("PROTOCOL_CONTEXT", "Which forwarding/routing context is relevant?"),
    ]
```

**关键取舍**：内置映射仅提供**有限初始问题**，不是编写“症状→固定诊断工作流”。Scoping Agent 未来仍负责陌生症状、语义歧义与跨域扩展。内置播种属于 L1 的 fallback，不应压过 Agent 的合理判断。

**测试与完成条件**：

- 不传 `--scoping-agent`、不传 `--plan`，可在 CaseContext 得到带来源的初始 Need；
- 未知设备不触发全设备退化；`READY + protocol_domains=∅` 仍合法；
- 同一 Question 与相同 ID 重放不产生重复 Need，也不多涨 Revision；
- 用户报告 NAT 不部署不会引入 NAT 机制或 NAT 读取；
- **本任务完成条件是 Need 有生产者**，不是强行要求每个环境已经有能力读它。

### T08｜接通播种 Need → Discovery Planning → Host Admission（M）

**问题依据**：报告 §2：无 Plan 路径已调用 `_initial_result() → _discover()`；当前只因没有 `open_needs` 而从 `application.py` 提前退出。P3 的规划、发现、进展、持久化已存在，不能复制新流程。

**修改位置**：`case/application.py`、`case/discovery_planning.py`、`case/discovery.py`、`case/context.py` 和现有 P3-F 测试。

**怎么改**：

1. 让 T07 的已接受 Need 从 `initial_case_context()` 进入 `run_context_discovery()`，仍沿用现有 Host 签发、预算预留、Capability Registry、Gateway、Interpreter、Ledger、Relation 投影、Need Evaluation 和 SQLite 恢复路径。
2. 审查首次发现时的能力选择：`READ_BGP_PEER_STATUS` 若当前是**枚举邻居**能力，可在 Need 明确涉及 BGP 时调用；不可因路由不可达而默认涉及 BGP，也不可把枚举结果直接当作某 Peer 已 `Established`。
3. **没有合适 Capability** 时应得到结构化 `NO_SUPPORTED_CAPABILITY`/`MISSING_OBJECT_IDENTITY` 等阻塞反馈，不产生无效 Tool Request，不将 Gateway 失败当作网络不存在。
4. `DISCOVERY_REQUIRED` 的空 Scope 不能绕过设备级读取限制；可以执行的环境级发现能力必须单独注册和授权；发现目标后须经 Host 修改 Scope 再发设备级读取。
5. 保持 `DiscoveryProgress`、`CaseContext`、`NetworkContextView` 与 `InvestigationScope` 三类 Revision 的独立推进；一次发现没有实质增量时不要无限循环。
6. 保持无 `--plan` 的对外状态为合法的 `CREATED` / 未完成诊断；**不要为了测试 Discovery 跑通而伪造 RCA 结论**。

**两条纵向测试必须分开**：

- **可读场景**：构造明确 BGP 邻居上下文、合法授权和已注册能力，内置 Need 触发至少一条真实 Fake Gateway 只读调用，并形成 Observation/Evidence/Need 更新；
- **不可读场景**：只有“目的地址不可达”，没有协议/对象绑定或没有能力，Discovery 合法返回缺口或阻塞，网络读取次数为 0 且没有伪 Evidence。

**完成条件**：`--scoping-agent` 不再是整个 Discovery 通道唯一启动条件；既能在可行动时真实读取，也能在不可行动时解释为什么停止。

### T09｜预留预算维度：引入 LLM/Scope Pivot 时不得无计量运行（S–M）

**问题依据**：报告 §3.5：`LLM_CALL`、`LLM_TOKEN`、`SCOPE_PIVOT` 枚举已经有，当前默认额度只给 `VERIFY_STEP/NETWORK_READ`。但仓库还没有真实 LLM，不能凭空补“调用成功”的计费记录。

**修改位置**：`case/budget.py` 及未来 Agent 调用、`revise_scope()` 的已有 Host 准入边界，必要时 `case/application.py` 预算配置。

**怎么改**：

1. 列出已产生真实消耗的资源 vs 尚未启用的资源；当前只读与验证预算继续保持原逻辑。
2. 对尚无调用点的 LLM 类资源，先定义**可执行的拒绝或预留 API**（未配置额度不得调用真实 LLM），不要用固定零消耗伪装“未来已实现”。
3. 当接入真实 LLM 时：调用前预留 `LLM_CALL`，返回后根据实际 usage 结算 `LLM_TOKEN`；超时/未知用量遵循明确的保守结算/对账策略。一次模型调用重放必须有稳定 attempt 身份。
4. `SCOPE_PIVOT` 可按 Host 接受的**实质性** Scope Revision 计费；重复或无变化的提议不能重复扣费；未启用时明确标注非计量状态。
5. 不让 `CaseContext` 的 Need Revision 或 Network View Revision 随意计作 Scope Pivot。

**完成条件**：无隐藏“无限额度的 LLM/扩域路径”；P3-F 既有预算流水和幂等机制继续有效。

---

## 5. 阶段 3：给 L3 提供真实、可裁决的数据通路

### T10｜一条完整 BGP Peer State 纵向切片（L，优先实现）

**问题依据**：报告 §5.2-①：当前邻居枚举能力存在，但**不是单 Peer 状态验证能力**；`EQUALS(BGP_PEER)` 的 `core.equals.v1` Checker 未安装。不能从邻居列表“看见它”偷换成“Established”。

**修改位置**：

- `network/capabilities.py`：新增**单 Peer 状态** ReadCapability 与请求/响应 Schema；
- `network/frr.py`、`network/containerlab.py` / `adapters/containerlab.py`：安全参数编译与结果解析；
- `verification/checkers/core.py` 或现有 Checker 实现集合：安装 `core.equals.v1`（若现有字典）；
- `verification/predicates.py`、`verification/requirements.py`、`verification/checkers/runtime.py`：将该能力与 Γ、Finding 接通；
- 回归 `verification_admission.py` 的参数与目标校验。

**怎么改**：

1. 保留已有邻居枚举能力作为对象发现用，不改变其语义；新能力要求明确 `peer`，必要时还要 `device, vrf, afi_safi`。
2. `peer` 的身份来自已绑定对象或被授权的 Goal/Claim，不能由 Agent 随意猜地址；缺少 Peer 应返回 `UNRESOLVED_BINDING/MISSING_PARAMETER`，不是 `UNKNOWN` 网络事实。
3. 输出中区分会话状态枚举、查询失败、邻居根本未配置及观测覆盖未知；为“未见该 Peer”提供严格的完整性条件，不得空查询自动证明 Down。
4. Checker 只读取与 Claim Subject、Scope 和 EvaluationContext 相匹配的 Evidence；将观测状态与目标状态比较，生成 `predicate_truth/assertion_truth`，保留极性，状态不确定给 UNKNOWN。
5. `EQUALS` 的 Checker 不能无条件适用于所有 ObjectType；只注册明确定义了有效比较语义的 PredicateSpec/对象组合。
6. 存在 Evidence 与 Checker 并不代表其使用了相同 Epoch；保持现有版本检查，特别覆盖状态变化后的陈旧 Evidence。

**端到端验收**：

```text
有精确 BGP Peer + SUCCEEDED 且覆盖适用的状态观测
→ Evidence Ledger
→ Γ 满足
→ core.equals.v1
→ VerificationFinding(TRUE/FALSE/UNKNOWN 与极性一致)
```

反例：缺 Peer；只有邻居枚举；观察时间/Epoch 不适用；查询失败；越权设备；没有注册 Checker。

**完成条件**：不仅 Checker 单测能运行，而且通过 Host Admission 的真实 Claim 能产生可解释 Finding。

### T11｜把 SemanticsProfileRegistry 接进实际运行时（M）

**问题依据**：报告 §3.4、§5.2-②：`SemanticsProfileRegistry.load_directory()` 没有生产调用；`admit_verification_plan(profiles=None)` 导致 `POLICY_EVALUATES_TO` 在受理阶段就被 `SEMANTIC_PROFILE_UNAVAILABLE` 拒绝。

**修改位置**：`entrypoints/bootstrap.py` 或 `case/application.py::_assemble()` 的**现有装配位置**、`semantics/profiles.py`、`verification_admission.py`、`VerificationHost`/Runtime 的参数传递。

**怎么改**：

1. 选择唯一装配点：由 Composition Root 读取受信任的 Profile 目录，并在启动时调用已有 `load_directory()`；不要每轮 Agent 请求重新读取 YAML。
2. 用仓库已有的版本与 digest 校验确保 YAML 声明与代码支持模型一致；解析失败或不支持版本 fail closed。
3. 将有效 Registry/当前选定的 Profile **沿既有 `EvaluationContext` 或现有 Admission 参数**传入 Checker；优先扩展现有 `EvaluationContext`，不要创建 `PinnedEvaluationContext` 之类一对一包装。
4. 在 Evidence、Finding 或引用的评估上下文里保留实际使用的模型 ID、digest/版本锚点，避免同一个 Claim 在不同语义模型下得到的结果被误读为同一裁决。
5. 无 Profile 的环境继续明确返回 `SEMANTIC_PROFILE_UNAVAILABLE`，而不是悄悄退回宽松默认模型。

**验收**：启动时加载受支持 Profile 并成功下传；无文件/非法 digest/声明与实现不一致必须拒绝；同一 Profile 重载不改变内容身份；**本项只解决装配，不假称已经取得配置证据**。

### T12｜先做最小 EvidenceSpan，避免配置全文变成单条 Evidence（L）

**问题依据**：报告 §4.5：`ObservationRecord.payload` 已唯一保存原始回显，但 Interpreter 恒 `records=(record,)`；`EvidenceRef` 没有生产调用，缺少字段路径/AST/文本区间选择器。接大块配置读取前这是必要前置任务。

**修改位置**：`contracts/evidence.py`（复用 `EvidenceRef` / `EvidenceRecord`）、`evidence/interpreter.py`、`evidence/ledger.py`、`network/capabilities.py`；必要时扩展 SQLite 已有 Schema/仓储迁移，不新建平行 Evidence Store。

**第一版只支持一种可靠的 Span 选择器**，例如已解析 JSON 的路径或解析后配置 AST 节点路径；不要同时发明多套通用 AST、文本段、树编辑框架。需要文本行号时由 Parser 明确给出范围，不能用字符串搜索随意定位。

**怎么改**：

1. 一个 Observation 仍保存一份原始 payload；从中解析出多个逻辑 `EvidenceRecord` 或其 `EvidenceRef`，每条绑定 `observation_id`、主体、具体字段/路径、来源和覆盖语义。
2. Evidence 的身份由稳定 Observation 身份 + 规范化 selector + 语义种类决定；相同内容重放幂等，不同选择器不能合并。
3. 片段必须与原始 Observation 仍可追溯；引用坏的字段路径、越界行号或不在实际对象中的路径应拒绝。
4. **片段 Evidence 不继承整个 CLI 回显的“完整性”**。例如配置中明确出现的 route-map 绑定可作为正向事实，但未找到某条配置不能天然证明默认值或未配置；负向覆盖要由对应能力声明。
5. Checker 接受具体 EvidenceRefs/片段，不能再将几百行配置作为一个不透明大字符串进行普遍证明。
6. 如已投入 SQLite，先写向后兼容 Schema 迁移及旧 1:1 记录读取测试，再开启多 Span 生产者。

**测试**：一份 Observer 结果包含三段配置 → 三条 Evidence 且原始 payload 只存一份；相同 selector 重放幂等；不同 selector ID 不同；坏 selector 拒绝；缺省配置不能凭没看到判 FALSE；旧 BGP 1:1 路径继续可用。

**完成条件**：真实 Capability 可返回多个有对象身份与选择器的 Evidence；旧单 Evidence 行为作为特例兼容，不破坏 Evidence Ledger 的来源追踪。

### T13｜新增配置只读能力，打通 EXPLICIT_CONFIG（L）

**问题依据**：报告 §4.2-③、§5.2-②：`PolicySnapshot` 和 Policy Checker 存在，但 `EXPLICIT_CONFIG` 无生产者；没有配置读取与解析入口，导致策略配置谓词空转。

**范围取舍**：原报告建议 interface / VRRP / route-map 三个 View。这里建议**先只选 BGP F1 所需的 route-map 绑定和目标 policy 规则**，验证稳定后再扩 interface/VRRP；这是“简单到难”的依赖切分，不改变长期目标。

**修改位置**：`network/capabilities.py`（注册 `READ_POLICY_CONFIG` 或等价只读 Operation）、`network/frr.py`（受限 argv 和解析）、`network/gateway.py`、`evidence/interpreter.py`（多 Span 入口）、`contracts/evidence.py`、已有 `PolicySnapshot` 的构造/核验路径。

**怎么改**：

1. 明确输入：`device`、策略名/引用目标、相关 `vrf/afi_safi/stage` 或必要的绑定对象；不允许自由字符串直接变成可执行 shell。
2. FRR Adapter 只执行有限、只读的配置查询；把原始设备输出和已解析的配置 AST/结构化事实分离保存；解析器版本、设备/FRR 版本和时间范围进入 Provenance。
3. 只在**确实读取到显式配置语句**时产出 `EvidenceOrigin.EXPLICIT_CONFIG`；没出现的配置项保持 UNKNOWN，不能自动产出 DEFAULT_DERIVED。
4. 将 route-map 匹配、顺序、作用方向和引用项结构化；必要时发多条 EvidenceRef，避免一个 Evidence 既代表策略存在又代表其效果。
5. 保留“绑定关系已观察”和“该前缀被策略拒绝”之间的严格区别；后者必须由受支持的语义 Profile/Checker 结合输入路由属性进行判断。
6. Capability 注册、参数校验、Observation Interpreter、Ledger、受理 Γ、Checker 这一整链都要进行集成测试，不能只做 parse 单测。

**验收 Case**：BGP F1 中已知 CE 的入向策略 `FROM-ISP deny 5`，需要同时证明它实际绑定在相关邻居/方向、匹配规则适用于目标路由、规则顺序/前置条件满足，才能得到策略影响结论。只看到 `deny 5` 不足以输出根因。

**完成条件**：至少一份真实或被严格模拟的受控 FRR 配置输出，经 Gateway → Observation → 多 EvidenceSpan 进入 Ledger，并能被已加载 Profile 的 Policy Checker 消费。

### T14｜配置依赖 NetworkRelation 生产者 + POLICY_EVALUATES_TO 端到端（M–L）

**问题依据**：报告 §3.3-③：`ROUTE_MAP_BOUND_TO_PEER` 类型已注册却没有生产者；§5.2-② Checker 目前空转。

**修改位置**：`network/derivation.py`、`network/context.py`、`contracts/relations.py`（如关系限定参数不够）、`verification/checkers/policy.py`、`case/application.py` 的上下文汇总路径。

**怎么改**：

1. 从 T13 产生的可信**显式配置 Evidence** 派生已注册的 `ROUTE_MAP_BOUND_TO_PEER`，需要明确邻居、入/出方向、策略名、AFI/SAFI 等限定；关系 `source_refs` 指向实际 Evidence。
2. 如果缺少 peer 或方向，记录无法建成完整关系的缺口，不填一个默认 peer，不将用户报告关系升级为配置事实。
3. `NetworkContextView` 同语义多来源可以聚合但不覆盖原记录；新增关系不会自动让 Context Need RESOLVED，也不会自动修改 Scope 或 Φ。
4. 从相同输入构建 `PolicySnapshot`，Profile 已 pin 且 Γ 已满足时运行 `POLICY_EVALUATES_TO` Checker。
5. 使用不同前缀/属性、不同顺序和缺少输入属性的反例，证明不会把“有 deny 规则”误判为“目标路由一定被拒”。
6. 更新上下文视图和 `ContextPack` 能够显示配置依赖且保留来源，不要重复输出全部配置原文。

**完成条件**：真正出现第一条**有生产数据的配置类网络关系**；`POLICY_EVALUATES_TO` 不再只靠测试手工造快照运行。

### T15｜继续按场景补 VRRP / LLDP 的真实能力（L，可按研究优先级选做）

**问题依据**：报告 §7.2：VRRP/LLDP 能力缺失，尽管三类 NetworkRelation 语义存在。

**建议顺序**：

1. **VRRP 实例/角色读取**：明确 device+interface+VRID+family 身份，读取主/备角色及版本；不能仅因两台设备各报告 MASTER 就直接推出它们属于同一 VRRP 实例。
2. **接口与 VLAN 配置读取**：形成 `VRRP_INSTANCE_ON_INTERFACE`、VLAN 绑定/Trunk 依赖相关结构化材料；物理链路与 VLAN 承载分开。
3. **LLDP/实际邻接只读**：只有设备支持相应能力并且权限允许时，才派生接口级 `PHYSICAL_LINK`；不从 Containerlab 节点清单推导链路。

**每条能力单独完成**：Operation Schema → Adapter/Parser → Observation/Coverage → Evidence → NetworkRelation/ContextNeed → 对应测试。不要把这些能力塞进一个名叫 `READ_ALL_NETWORK_CONTEXT` 的大而不可审计接口。

**完成条件**：至少一条 VRRP 相关的真实上下文通路在完整接口身份下可消费；如果缺少目标设备类型/Adapter，明确标注暂不支持，不伪造测试环境已具备能力。

---
## 6. 阶段 4：高风险的证据适用性、时间与审计语义

> **实施原则**：这阶段会触及 L2/L3 的 soundness 边界，应先补精确反例，再修改判断；不能用“把 NOT_APPLICABLE 放宽成 UNKNOWN”一条规则就宣称跨设备联合证明已经解决。

### T16｜观测时间区间与 EvaluationContext 时间窗口（L，序列化迁移）

**问题依据**：源报告 §4.1、§4.3、§4.6：`ObservationRecord` 只有 `collected_at`；`VersionAnchor` 只有 `observed_at`；`assess_applicability()` 对 `target_time` 使用精确时间相等，不能合理表达“故障发生于 09:00–09:05”的查询。

**修改位置**：`contracts/observations.py`、`contracts/evidence.py` 中 `VersionAnchor` 和**现有 `EvaluationContext`**、`evidence/applicability.py`、`network/gateway.py`/Adapter 采集时间，以及 SQLite 版本/Schema 的读写路径。

**怎么改**：

1. 在 Observation 层记录 `started_at / finished_at`（或仓库现有命名），坚持 `started_at ≤ finished_at`；`collected_at` 可以暂保留作为现有结果时间或兼容字段。
2. **直接扩展现有 `VersionAnchor`**：支持 `observed_from / observed_to`，保留既有 `observed_at` 的兼容解析；不能新建一对一 `ExtendedVersionAnchor`。若旧记录只有单点，定义精确的兼容规则（可看成退化单点区间，但保留“未知采集跨度”的限制）。
3. **直接扩展现有 `EvaluationContext`** 表达目标评估时间窗口，如 `target_from/target_to` 或 `target_window`；保留旧 `target_time` API 的兼容映射。不能默默把旧 `target_time` 解释成宽松任意时刻。
4. `assess_applicability()` 对窗口执行有依据的时间关系判断，且区分“窗口不重叠 → NOT_APPLICABLE”“部分重叠/覆盖不明 → UNKNOWN”“足够满足窗口条件 → APPLICABLE”；**时间相交不自动证明状态在整个窗口持续成立**。
5. 保留 config/state Epoch 的已知作用域；不同设备上的 Epoch 字符串不能被当作共享全局时钟，也不能因为同名就判同步。
6. 若 Evidence 只在观测瞬间有效，严禁将 09:01 看到邻居 UP 直接推广为 09:00–09:05 全程 UP；Claim 的存在性/持续性量词需另行定义。
7. 读取旧 SQLite 数据时保留原始时间字段与语义，执行一次显式数据迁移或兼容读取；新/旧序列化分别有测试。

**验收测试**：完整重叠、完全不重叠、端点触及、未知采集时长、只知 observed_at、跨设备不同作用域 Epoch、target_time 兼容、非法倒序时间。明确断言“不知道持续时间”不会被误提升为覆盖整个窗口。

**完成条件**：能够表达目标时间窗口且保持保守适用性；不因把单点时间改成区间就制造未经证明的时序事实。

### T17｜重做联合适用性：同一命题、来源一致性与四值冲突（XL，最高语义风险）

**问题依据**：报告 §4.6、§5.4：`assess_joint_applicability` 目前要求同 subject、同时刻、同 parser 等条件近乎全等，使跨设备/时序的联合分析难以成立；相反证据配对失败时可能将冲突清空为 UNKNOWN。

**这项不能简单照搬报告的“跨设备 UNKNOWN 而非 NOT_APPLICABLE”建议**，必须先分清两类情形：

- **同一 Atomic Claim 的相反证据**：若它们确实声称同一对象、作用域、时间及语义条件下的相反状态，且可联合使用，可以形成 `INCONSISTENT`。
- **不同设备、不同对象的两条观测**：即使一台 UP、一台 DOWN，也不自动是“同一命题的冲突”。它们可能共同支撑一个更高层的多对象 Claim，但要由对应 Predicate/模型定义推理规则。

**修改位置**：`evidence/applicability.py`、`verification/checkers/core.py`（相反证据配对）、`verification/route_support.py`、`verification/truth.py` 相关回归；必要时扩展现有 Evaluator 的上下文，而不是新建 ConflictEngine。

**设计四步**：

1. **可比较性**：两份材料是否在评估**同一个命题含义**？Predicate、标准化 Subject、关键 Scope/Polarity/时间限定必须一致或有明确建模映射。
2. **来源独立性与证明方向**：分别获得 `R_pos / R_neg / R_excl`；同一 Evidence 不能因重复读取或复制引用被算成两个独立支持来源。
3. **联合适用性**：在具体配置/状态 Epoch、时间窗口和版本作用域上判 `JOINT_APPLICABLE / JOINT_UNKNOWN / JOINT_INAPPLICABLE`（可用现有三值适用性表达，不必增加一个新持久化枚举）。Epoch unknown 不等于通配。
4. **四值聚合**：只有正反双方都满足自身证明条件且**可在同一评价情境下联合成立**时，才给 `INCONSISTENT`；相反来源却上下文不明时应保持未知并保留双方候选及被排除原因，而不是静默“清空矛盾”。

**必须先写的反例**：

- 同一 BGP Route Claim：两份可联合、正反闭域证据 → `INCONSISTENT`；
- 同一前缀、不同 Epoch：不可直接给 `INCONSISTENT`；
- 两台设备各自一条不同对象 Claim 的相反观测：不构成同一原子命题冲突；
- 不同 parser 但规范化结果经相同可信语义契约：不应仅因 parser 字符串不同就全否；前提是版本与模型已明确定义兼容；
- 正向见证存在、反向缺闭域覆盖 → 仅正向支持；
- 只有部分时间重叠但状态持续性不明 → UNKNOWN 或不可联合，不得轻易冲突。

**完成条件**：`INCONSISTENT` 至少在构造的**合法同命题、同评价情境**用例中可达；跨时间/跨主体的非可比证据不会被误判为冲突；四值极性表保持正确。

### T18｜让 EvidenceValidity 真正参与运行时失效与复用（M–L）

**问题依据**：报告 §4.3：`EvidenceValidity` 和 `ledger.mark_invalid()` 已有，但只有测试使用，没有真实配置/状态版本变化触发者。

**修改位置**：`evidence/ledger.py`、`evidence/applicability.py`、`case/application.py` / P3 Discovery Progress 的既有事件入口、`case/context_pack.py`、SQLite 已有证据状态写入路径。

**怎么改**：

1. 列出失效事件：设备配置 Epoch 变更、运行 State Epoch 变更、解析器/语义模型不兼容、采集语义被撤销、原来源身份发现错误。
2. **尽可能采用按当前 EvaluationContext 计算适用性**，不要仅因 Scope Revision 增长就把全部 Evidence 永久标成 INVALID。
3. 对确实需要“撤销资格”的事件，调用现有 `mark_invalid()` 并保留原 Evidence 与原因；不要删除历史 Observation 或静默覆盖 EvidenceRecord。
4. 如果配置发生变更，配置类关系和依赖它的 Finding 需重新检查；状态观测是否陈旧由对应 State Epoch/时间条件判定，不能全量一刀切。
5. ContextPack 的证据摘要必须显示有效/失效或适用性未知；自动 Need Resolution 不能使用当前不适用的旧 Evidence 引用。
6. 真实输入/事件尚未可达时，可以先以 Case Runtime 显式 `on_epoch_changed` 事件完成纵向测试，再接真实 Gateway；**不要让“所有 Evidence 已失效”的条件依赖未实现的监控代理**。

**测试**：状态 Epoch 变更后旧状态 Evidence 不可用于新评价；同配置 Epoch 的有效配置 Evidence 可以复用；失效历史仍可审计；重复失效事件幂等；Case Scope Revision 自身不会无故失效 Evidence。

**完成条件**：失效不再是纯测试 API；至少有一个真实 Case 事件能使旧证据在当前决策中失去准入资格。

### T19｜Finding 审计契约加固（M，部分可与 T03 并行）

**问题依据**：报告 §5.6：`checker_version` 当前存的是 Checker ID；`R_pos/R_neg ⊆ R_ev` 没有模型层校验；`excluded_evidence_refs` 无逐条排除原因；§5.4 的内部默认极性重复计算。

**修改位置**：`contracts/findings.py`、`verification/checkers/runtime.py`、`verification/checkers/core.py`、原有 `CheckerRegistry` 中版本标识与 Evidence/Parser/Model 版本字段。

**怎么改**：

1. **分开 Checker 身份与实现版本**：保留当前字段兼容或执行显式迁移，明确 `checker_id` 与 `checker_version` 的含义；若已通过 `core.exists.v1` 编码版本，不要“v1 后再附加一个不一致的 v2”造成双真值。
2. 在 `VerificationFinding` 添加 Pydantic 一致性：`positive_evidence_refs`、`negative_evidence_refs`、`excluded_evidence_refs` 与输入 Evidence 集合关系明确；至少防止引用未提交 Evidence、使用与排除集合重叠。具体是否采用完整划分应与现有 `check_exists()` 的实际输出契约保持一致。
3. 为排除集合添加**逐条原因**（如不适用 Epoch、Subject 不符、Coverage 不足、Parser 不支持），优先扩展现有 Finding 的映射字段；如果已有 `AssessmentReason` 可复用，避免新发明另一套标签。
4. 消除 Runtime 对 `assertion_truth` 的重复/默认极性计算：Predicate Truth 来自 Checker，Assertion Truth 仅在统一边界由 AtomicClaim.polarity 转换一次。
5. 保持 finding_id 内容寻址与 P3-F SQLite 重放幂等；修订存储模型需同时升级 ID 的规范化内容和旧版本可读性，不可无提示地改变历史 Finding 解释。

**测试**：R+ / R− / Rexcl 交叠拒绝；无来源 Evidence ID 拒绝；排除原因覆盖所有 Rexcl；否定式 Claim 四值映射不变；旧 Finding 可迁移/明确降级读取。

**完成条件**：看到 Finding 就能说明“用哪个 Checker/语义模型算的、用了哪些证据、舍弃了哪些证据及为什么”。

---

## 7. 阶段 5：完善边界而不越权实现 L4/L5

### T20｜低优先级的 L1 契约收尾：TaskContract 修订、意图和 Frontier（S–M 分项）

**依据**：报告 §3.2、§3.6、§3.9-③。它们是有价值的缺口，但目前不阻断 BGP F1 的纵向验证。

**T20-A：TaskContract 修订入口**

- **现状**：`TaskContract.revision` 已有，`revise_scope()` 只负责 ρ，不负责修改 `g,π,ω,η`。
- **改法**：用户修改目标、权限或输出要求时，由 Host 根据可信请求建立 `TaskContract(revision=v+1)`；保留旧版与变更原因。Scope 和正在执行的 Goal/Admission 需要依据新的权限/核心版本重新核定或失效；**不能让 Scope Revision 代替 TaskContract Revision**。
- **先做什么**：先冻结接口与测试，不必在没有交互式修改需求时开发整个交互工作流。

**T20-B：意图三分**

- **现状**：`INTENT_ASSUMPTION` 可表示用户显式声明，`I_inferred / I_unknown` 没有独立生产者。
- **改法**：复用现有 `ReportedContextItem`、ContextNeed 与来源机制，在 ContextPack 中分别投影“报告的设计意图”“推测的预期（有来源）”“尚需澄清的意图”；推测意图不得直接变成 Verified Fact。可用已有 ContextNeedKind.INTENT_CLARIFICATION 表达未知，不需另建 IntentTruth 账本。
- **时机**：等配置读取与 L4 的意图推理真正使用这些字段时再引入。

**T20-C：Frontier 语义扩展**

- **现状**：`frontier_targets` 主要记录已知但不可读设备，不能完整表达“可读但尚未纳入调查”及接口级依赖对象。
- **改法**：保留 Frontier 的总含义“有相关性但尚未纳入当前活动调查的对象”，让成员拥有可追溯关系依据、授权/身份状态；需要更细粒度时复用 `ObjectRef` 而非单纯设备字符串。加入 Scope 前统一走 Host 扩域准入。
- **时机**：第二场景实际出现跨设备/接口动态扩域时实现，勿预先铺设大而复杂的 Frontier Manager。

### T21｜L4/L5 入口交接检查（L，但不在本计划实现 L4/L5）

**问题依据**：报告 §2 与 §7.1-③：当前没有真实 LLM/General Diagnosis/Decision Proposal；VerificationGoal 只能手工 `--plan` 或硬编码装配；归因排除闸门无生产调用。

**本项是“接口准备和明确不做”，不是宣称完成 Agent 架构。**

1. 保留 `--plan` 作为 L3 开发/回归测试入口，不把它伪装成真实 Agent 的动态决策。
2. 交给未来 General Diagnosis 的 `ContextPack` 应保留已确认的 Scope、各 Revision、ContextNeed、Relation 的 Origin、可适用 Evidence、Finding、未决条件、预算与工具 Capability；不能传一个无来源的“拓扑已经建立”。
3. 下一阶段 `VerificationGoal` 需有真实的 `hypothesis_refs / critical_unknown_refs / expected_decision_impact`，不能继续用硬编码空字段宣称 RCA 已闭环。
4. `ensure_hypothesis_fault_targets()` / `ensure_decision_fault_target()` 在未来的 L4 Proposal 与 L5 Decision Gate 处接入；**不应在 L3 原子 Claim 检查器中判定故障归因权限**。
5. `OutputSpec` 的真实最终答案投影留给 L5；当前 `CREATED` / `ABSTAINED` 不应该输出虚构的 `fault-node;destination-IP;fault-reason` 完成记录。
6. 如果计划加入真实 LLM/ LangGraph，应先确保 T09 预算与既有恢复协议可复用；图 checkpoint 只记录流程游标/领域引用，不复制 Evidence/Need 的第二套权威状态。

**验收**：文档/CLI/示例明确区分“L3 验证路径可用”与“自主配置级 RCA 具备 L4/L5”；任何测试不通过 Fake Planner 冒充真实 Agent 完成。

### T22｜最终集成验收、故障注入与文档更新（M–XL）

**问题依据**：报告附录 B/C 提醒，尽管 639 个测试通过，未在真实 Containerlab `--execute`，也未审计全部 SQLite CAS/恢复路径。

**执行方式**：

1. **纵向业务验收分三档**：
   - **单元档**：类型校验、Checker 纯函数、Coverage、版本兼容、身份映射；
   - **Fake 集成档**：从 CLI/Case Application 输入，经过 Gateway、Interpreter、Ledger、Need Evaluation、Verifier 与展示，且没有测试直接手工将其判为成功；
   - **真实 Lab 档（环境可用时）**：`ANTHILL_LIVE_LAB=1` 和真实部署节点执行**只读**查询；对每个能力记录成功和明确失败的日志/Observation 关联。没有环境时明确标记为未验证，不能把 Fake 集成当成真实验证。
2. **持久化故障注入**：重放 Action/Attempt，崩溃前/后重启，验证同一 Evidence/Relation 不重复登记、Budget 不重复结算、Need Revision CAS 不覆盖旧状态、未消费 Progress 事件仍可恢复。
3. **语义回归**：完整/部分正向、部分负向、未知版本、冲突证据、跨设备不可联合、未知对象、越权、没有 Capability、被排除根因设备等边界。
4. **审计文档**：更新已知可用 Operation/Predicate/Checker/Γ 的矩阵，并标注“注册但无生产者”“Fake 可用”“已过真实 Lab”；不要让总计 639+ 测试数替代功能矩阵。
5. **使用说明**：保留 CLI 例子分别展示无 Agent、有测试 Plan、真实 Scoping Agent（以后实现）、每种情况下的可达结果及未决原因。
6. **可维护性**：新增功能优先放在已有包的二级聚合下；如果 `case/application.py` 或 `network/capabilities.py` 因此次变更急剧增长，再按照职责对纯函数/协议适配/策略选择拆分文件，**不是再增加一级包**。

**完成条件**：一个开发者仅根据文档能复现至少两条有效纵向切片与其失败路径；在真实 Lab 尚未运行的能力均有显式状态说明；不会把 L4/L5 空缺混入 L1–L3 的完成率。

---

## 8. 建议的开发里程碑与停止点

| 里程碑 | 建议包含 | 可独立对外说明的成果 | 何时进入下一步 |
|---|---|---|---|
| **M0：最小安全整改** | T00–T05（T01 可并行） | 目标身份映射、版本约束、停止条件和部分正向证据的已知错误消除 | 最小反例测试与全量测试通过 |
| **M1：L1 可启动** | T07–T08，T06 可并行 | 无 Agent 的合法报告能够产生 Context Need，并在能力可用时主动只读、否则明确阻塞 | Fake Gateway 下观察到真实增量和无增量回退 |
| **M2：新的可验证能力** | T10 + T09 | 特定 BGP Peer 的 `EQUALS` 真正端到端可用 | Host Admission + Γ + Checker + Finding 都有真实调用点 |
| **M3：配置语义切片** | T11 → T12 → T13 → T14 | 有来源的显式配置证据及 route-map 策略检查能力 | 不靠手写 PolicySnapshot 即可完成配置谓词验证 |
| **M4：复杂语义完整性** | T16 → T17，T18/T19 | 时间窗口、联合适用性、证据失效及可审计 Finding | 同命题矛盾可正确处理，跨主体未误报冲突 |
| **M5：第二协议与最终交接** | T15、T20–T22 | VRRP/LLDP 至少一条新增场景、文档可复现、为 L4/L5 保持边界 | 真实/假环境的能力状态均有可复核记录 |

**可以提前停止的三个有价值位置**：

- 完成 **M0**：已有 BGP 验证路径更可信，但还不能称为自主发现。
- 完成 **M1**：L1 已形成端到端受控发现闭环，仍不等于能够给出 RCA 根因。
- 完成 **M3**：已有实质配置语义证据和 Checker，才能认真评估配置级 RCA 的可实现边界。

---

## 9. 源报告问题 → 本计划任务的对应表

| 源报告缺口 / 偏离 | 本计划任务 | 是否要求现在完成 |
|---|---|---|
| Φ₀/N₀ 只有 Scoping Agent 提供，默认链路空转 | T07、T08 | **优先** |
| InvestigationTarget 不支持 VRRP/route-map/interface 完整身份 | T02 | **优先** |
| ContextPack 硬编码 BGP 摘要 | T06 | 第三项能力前完成 |
| LLM_CALL / LLM_TOKEN / SCOPE_PIVOT 无计量 | T09 | 接真实 LLM 前完成 |
| 带 peer 的会话状态读取与 core.equals.v1 缺失 | T10 | **优先能力切片** |
| SemanticsProfile 加载和运行时注入缺失 | T11 | 配置 Checker 使用前完成 |
| PolicySnapshot / EXPLICIT_CONFIG 无数据生产者 | T12、T13、T14 | **配置级验证关键** |
| VRRP/LLDP 读取缺失 | T15 | 根据第二场景需要 |
| EvidenceRef / 多 EvidenceSpan 未接线 | T12 | **配置整块读取前** |
| target_time 只能精确匹配 | T16 | 复杂时序分析前 |
| 联合证据太严格、INCONSISTENT 实际不可达 | T17 | T16 后，高风险 |
| 截断输出丢失有效正向见证 | T05 | **前置安全修复** |
| parser_versions None 与空集语义相反 | T03 | **前置安全修复** |
| goal_criterion 任一 Claim 有结果即停止 | T04 | 多 Claim Goal 前 |
| EvidenceValidity 无生产调用 | T18 | Epoch 失效/复用前 |
| Finding 无排除理由、Checker 版本混淆 | T19 | 研究评测与可审计性阶段 |
| TaskContract revision 有字段无修订入口 | T20-A | 任务更新真实需要时 |
| 网络意图仅 explicit，缺 inferred/unknown | T20-B | L4 意图推理阶段 |
| frontier_targets 仅不可读已知设备 | T20-C | 跨域动态扩展场景前 |
| excluded_fault_targets 闸门无实际调用 | T21 | **L4/L5 入口**，不塞进 L3 |
| 输出格式 ω 尚未投影最终答案 | T21 | **L5**，不伪造现有结案 |
| 无 General Diagnosis / 无真实 LLM / LangGraph 不编排 | T21 | **本计划之外**，交接明确 |
| 未真实 Lab 验证、SQLite CAS 未全审 | T00、T22 | 分阶段进行 |

---

## 10. 每次提交的标准执行模板

建议每个 PR/commit 保持以下内容，避免改完一个阶段才发现契约和消费者不一致。

```text
任务 ID：Txx

1. 当前事实
   - 报告中的代码位置：...
   - 当前 HEAD 的实际代码位置：...
   - 当前行为及其失败/误判示例：...

2. 必须保持的不变量
   - 权限范围：...
   - Evidence 负向/版本边界：...
   - 领域状态的权威所有者：...

3. 要修改的现有类型/函数
   - 类型及字段：...
   - 入口和调用链：...
   - 持久化/序列化兼容：...

4. 修改后的具体行为
   - 输入：...
   - 正常输出：...
   - 缺能力/缺对象/拒绝/超预算：...

5. 测试
   - 原 bug 的最小反例：...
   - 正常正例：...
   - 对照负例：...
   - 对现有 BGP F1 的回归：...

6. 完成判定
   - 新功能是否有生产调用点？
   - 是否仍然只是 Fake 或测试手工构造？
   - ruff / pyright / pytest 是否通过？
   - 哪些限制仍明确存在？
```

建议提交粒度：一项任务一个或少量连续提交；每个变更的测试能独立证明其目标。不推荐“修复全部 L1–L3 问题”单个巨大提交，也不推荐在没有消费方时先注册五个新 Predicate 或空壳 Capability。

---

## 11. 全局非目标与工程风险清单

### 11.1 当前明确不做

- 不重建 `TaskContract`、`InvestigationScope`、`CaseContext`、`NetworkContextView` 或 Evidence Ledger 为另一套包装模型。
- 不新增一级 `TopologyEngine`、`DiscoveryAgentManager`、`ProofGraphManager`、`PolicyProfileManager`。
- 不因为文档有数学 `Scope(K,T̂,E,Q)` 就把全部对象强塞给一个 Python 函数参数列表；保持可追溯的逻辑依赖即可。
- 不提前构建 L3 Obligation Graph；现有验证轮次、租约与 Requirement 可以继续使用。
- 不提前实现未有场景驱动的 `IN_SET / COMPARE / SET_CONTAINS / RELATION_EXISTS` Checker。
- 不将一次用户报告或 Agent Proposal 当成可信网络事实；不让 ScopePrior 直接裁决根因。
- 不用“Schema 通过/人工造 Evidence 可通过”替代“真实 Gateway 和 Interpreter 产生了可信 Evidence”。
- 不重做 P3-F 持久化；如发现 CAS/事务问题，以具体失败测试驱动现有仓储修复。

### 11.2 特别容易形成隐性错误的七处

1. **对象身份错配**：目标 Schema 补了字段，却忘了 `INTERFACE.name → target.interface` 和真实 Host 授权检查。
2. **规则化播种过度**：看到“不可达”就默认 BGP/NAT 或自动访问所有可读设备。
3. **解析器空集放宽**：`parsers or None` 让“没有可用解析器”变成无限制。
4. **截断成功滥用**：一律将 `OUTPUT_TRUNCATED` 标为 SUCCESS，进而把没有出现的记录判为不存在。
5. **配置命令即效果**：看到 route-map `deny` 就断言路由被拒，而不核对方向、绑定、输入属性、规则顺序和 Profile。
6. **联合证据错把不同对象当冲突**：不同设备的不同事实不能因时间接近就形成同一个 Claim 的 `INCONSISTENT`。
7. **测试全绿但生产侧空转**：只有 Fake Capability / Fake Planner / 手工 PolicySnapshot，没有真实 Scoping、Gateway 或 Checker 消费链路。

---

## 12. 本计划的最小最终交付定义

在本计划范围内，不要求输出自动配置修复或最终 RCA 结案，但应至少能做到：

1. 用户只提供症状，也能构建正确的 `TaskContract(g,π,ω,η)` 与初始合法 Scope；能生成少量有根据的 Context Need，且不得越权。
2. 若已有受支持的只读 Capability，Need 能触发一次有界调查并获得 Observation、Evidence、Network Relation 与可审计的 Need 结果；若没有 Capability 则明确报告缺口，不虚构状态。
3. 至少两条真实 L3 纵向切片成立：路由存在性与明确 Peer 状态；在配置切片完成后，策略效果有可追溯的输入配置和语义 Profile。
4. 不完整观测可提供严格局部正向见证；无法证明缺失时仍为 UNKNOWN；对同一 Claim 的反向证据遵循明确可联合条件。
5. 原始数据、引用、证据版本、Checker/语义模型版本与审查原因可复核；重试和恢复不会重复制造已提交领域结果。
6. 文档能够明确告诉后继开发者：当前仍**没有** L4 General Diagnosis、L5 Decision Gate 和真实 Agent 编排，哪些能力是 Fake/实验支持，哪些已在真实环境验证。

**推荐的第一个实际修改**：先完成 T02（目标身份映射）和 T03（parser_versions 语义），两项都相对局部，并能直接堵住已知错误；之后推进 **T07 → T08**，让已有 L1 发现通道实际产生第一个有来源的 Discovery 结果。这比继续增加抽象模型更能检验 anthill 目前的架构是否真正协同工作。
