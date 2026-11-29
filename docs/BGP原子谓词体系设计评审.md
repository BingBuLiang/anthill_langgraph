# BGP 原子谓词体系：现状核对与设计评审


## 8. Q12–Q15 冻结决策记录

用户在 2026-11-22 给出最终决定。四条结论如下，**并贯穿一条总原则**：

\[
\boxed{\text{可表达的 Claim}\ \neq\ \text{可执行的验证}\ \neq\ \text{可证明的结论}}
\]

完善 Predicate Registry 与 Object Identity 只提升"能表达什么"，不构成对
Checker、Evidence Producer 或负向证明条件已齐备的任何声明。

| 编号 | 冻结结论 | 实现状态 |
| --- | --- | --- |
| **Q12** | `PredicateRegistry` 改为 `(PredicateName, ObjectType)` 联合键；同名谓词允许多个 Spec；所有运行时分派必须明确对象类型；**不改变已有 Claim ID** | ✅ Step 0-a |
| **Q13** | 保留 `ClaimScope.table`，作为 `BgpRouteIdentity.table` 的受校验投影；禁止放宽 scope/identity 一致性；扩展 RouteView 时同时检查 Peer/Path 身份完整性 | ✅ Step 0-b |
| **Q14** | 第一版段落读取仅支持 `OPEN_WORLD`；**全文读取也不自动支持 `CLOSED_WORLD`**，必须证明目标配置域完整、权威且可正确解析；将来允许按精确配置域提供闭包 | ⏳ Step 2 |
| **Q15** | 第一版 `RELATION_EXISTS` 只提供有证据支撑的正向存在性证明；无闭域证明时不存在性保持 `UNKNOWN`；**NEGATIVE Claim 仍可被正向证据反驳** | ⏳ Step 2 |

### 8.1 Q12 的落地要点

- `PredicateSpec.subject_types: frozenset[ObjectType]` → `subject_type: ObjectType`
  （单值）。一条 spec 只描述一个对象类型上的证明义务。
- `PredicateRegistry.get(name, subject_type)` 必须带对象类型；**不提供**只按谓词名的
  查找——同谓词多条 spec 时"取第一条"会让调用方在不知情的情况下用错证明义务。
- 两种缺失分开报错，下一步不同：
  - `predicate not registered: X`（谓词完全未注册 → 要注册谓词）；
  - `predicate not applicable to object type: X on Y; registered only for A, B`
    （该组合未注册 → 要注册这一组合）。
- `specifications` 按 `(谓词名, 对象类型)` 排序，规划提示因此可复现；同一谓词的多个
  对象类型相邻出现。
- 规划提示从注册表动态生成，每条是
  `{"predicate", "object_type", "args"}`，**不维护第二份手写矩阵**。
- Claim ID 不变：`stable_claim_id()` 只依赖规范化后的
  `(predicate, subject, args, scope, polarity)`，与注册表键无关。已加一条硬编码
  基线用例守护（`test_registry_key_does_not_change_an_existing_claim_id`）。

### 8.2 Q13 的落地要点

三个不变量写进契约文档与测试：

```
I-1  BgpRouteIdentity.table 必须是合法 RouteView
I-2  ClaimScope.table 若显式给出，必须与 BgpRouteIdentity.table 一致
I-3  normalized_scope() 中的 table 必须来源于已校验的 ObjectIdentity
```

I-2 与 I-3 已经实现（`_validate_scope()` / `normalized_scope()`），本次只需保证
扩展 `RouteView` 时**不放宽**它们。

**补充约束（用户提出，采纳）**：除 `loc_rib` 外的 RouteView 必须能唯一确定查询语义
的 Peer 上下文。`BgpRouteIdentity` 目前不含 `peer`，扩成四值仍不足以表达
"来自哪个 Peer 的路由"——`CE + VRF + AFI/SAFI + pre-policy + prefix` 不能唯一
指定来源，多 Peer 时会把不同来源混进同一条负向证明域。

### 8.3 Q14 的落地要点

`COMPLETE` 与 `CLOSED_WORLD` 是**两个维度**，继续独立：

| 观测情况 | completeness | negative_proof |
| --- | --- | --- |
| BGP 配置段落被截断 | `PARTIAL` | `OPEN_WORLD` |
| BGP 配置段落完整 | `COMPLETE`（相对该段落） | `OPEN_WORLD`（第一版） |
| 整机配置输出被截断 | `PARTIAL` | `OPEN_WORLD` |
| 整机完整但解析范围无法确认 | 视解析覆盖而定 | `OPEN_WORLD` |
| 整机完整 + 解析成功 + 目标配置域闭包明确 | `COMPLETE` | 可考虑 `CLOSED_WORLD` |

关键修正：**全文读取是 `CLOSED_WORLD` 的必要条件之一，不是充分条件。**
`show running-config` 成功推不出"所有有效 BGP 配置依赖都已观察"——FRR 会省略默认值、
存在 daemon 视图与北向视图差异、BGP 支持 Peer Group 间接绑定。因此
"未发现对 Peer 的直接 Route-map 绑定" ≠ "该 Peer 没有有效的入向绑定"。

实现口径（不新建 Coverage 类型，在 Capability/Interpreter 里判定）：

```python
if observation.truncated:                     return OPEN_WORLD
if not observation.is_full_config_read:       return OPEN_WORLD
if not parsed_config.complete_for(domain):    return OPEN_WORLD
if not parsed_config.authoritative_closure(domain): return OPEN_WORLD
return CLOSED_WORLD
```

同时**不要把 `section_read ⇒ OPEN_WORLD` 写成永久不变量**：冻结的是"当前 FRR 实现
的声明与证明条件"，将来若有设备 API 能可靠返回某个精确配置域的完整有效配置，
应允许它对该域声明 `CLOSED_WORLD`，不必每次读整机。

### 8.4 Q15 的落地要点

第一版 `RELATION_EXISTS` 只做正向存在性证明：

| 证据情况 | Predicate Truth |
| --- | --- |
| 可信配置证明目标绑定确实有效 | `TRUE` |
| 完整配置中未发现目标绑定，但闭域证明未实现 | `UNKNOWN` |
| 只有用户报告某策略被绑定 | `UNKNOWN` |
| 读取失败/权限不足/输出不完整且无有效正向见证 | `UNKNOWN` |
| 两份版本不兼容的配置给出不同结果 | 不直接推出 `INCONSISTENT` |

**但负极性 Claim 仍可被正向证据反驳**（与 Q10 的派生语义一致）：

```
Claim: NOT RELATION_EXISTS(CE.Peer, IMPORT, FROM-ISP)
找到可信正向绑定 → Predicate Truth = TRUE, Assertion Truth = FALSE
```

第一版缺的是 `Predicate Truth = FALSE` 所需的"关系不存在性"证明，不是
"NEGATIVE Claim 一律无法验证"。这一点必须写清，否则后人会把所有负极性 Claim
当成不可验证。

第一版 BGP-13 的适用范围收窄为：明确 Peer、明确 VRF/AFI-SAFI、明确
Import/Export 方向、已支持的绑定形式、明确 Config Epoch。**Peer Group 等间接绑定
未支持时，不能归类为"不存在"。**

### 8.5 `RELATION_EXISTS` 不得以 NetworkContextView 命中即判 TRUE

`NetworkRelation` 的 `origin` 可能是 `USER_REPORTED` / `LAB_DECLARED` /
`OBSERVATION_DERIVED` / `CHECKER_DERIVED` / `AGENT_PROPOSED`，可信度不同。

所以 Checker 的形态必须是

\[
\operatorname{CheckRelation}(\text{Claim},\ \text{Evidence},\ \text{EvaluationContext})
\]

检查来源、覆盖、版本与关系语义，**而不是** `if network_view.find(relation): return TRUE`。
`NetworkContextView` 是帮助定位与理解关系的投影，验证结论只能由可追溯、满足
Proof Obligation 的证据产生。

对 F1 尤其重要，因为"配置中存在某条绑定语句""该绑定在指定上下文下有效"
"该策略实际拒绝目标前缀"是三个层次的结论。

### 8.6 Step 0 的拆分与验收

**两个破坏性修改分开提交**（Q12 一个、Q13 一个），不合成大提交。

Step 0 需固定的测试：

```
test_same_predicate_different_object_types_allowed          ✅ Step 0-a
test_duplicate_predicate_object_pair_rejected               ✅ Step 0-a
test_existing_bgp_route_claim_id_unchanged                   ✅ Step 0-a
test_claim_scope_table_must_match_identity_table             ✅ Step 0-b（既有约束，新增用例）
test_adj_rib_route_requires_peer_identity                    ✅ Step 0-b
test_evidence_from_other_route_view_not_accepted             ✅ Step 0-b
```

Step 0-b 的实际落点（`f93a322` 之后的下一个提交）：

- `RouteView` 四值替代 `LocRib`；别名（`adj-rib-in-pre-policy`）在身份与 scope
  两侧用**同一套**归一化，否则同一个视图会因写法不同被误判为 scope 冲突。
- `BgpRouteIdentity.peer` 条件必填：`loc_rib` 必须为 `None`，三个逐 Peer 视图必须给出。
- 缺 `peer` 报 `IncompleteObjectIdentity`（**不是** `ContractViolation`）：前者触发
  **对象发现**，后者只会被记成一条被拒的断言。"知道要看 pre-policy 的这条前缀、
  但还没确定是哪个邻居"是真实状态，正确下一步是去发现 Peer。
- `domain` 对 `loc_rib` 保持六段历史形状，只有逐 Peer 视图追加 Peer 段——历史证据
  继续匹配，而不同视图 / 不同 Peer 永远不会共用一个覆盖域。
- 需求层加**视图闸**：非 `loc_rib` 的 `EXISTS(BGP_ROUTE)` 返回
  `unimplemented=True` + `NO_ROUTE_VIEW_CAPABILITY`，且**不产生任何查询候选**。
  这是"可表达 ≠ 可执行"的具体落地：不复用 Loc-RIB 的证明计划，避免读一次注定
  不匹配的 Loc-RIB 再给出误导性缺口。
- `ObjectRef.identity` 统一剔除 `None` 值：可空选择子在 `model_dump()` 里是 `null`，
  转成字面量 `"None"` 会污染 Claim 身份，透传会被 `dict[str, str]` 拒绝；缺键才表示
  "这个维度没有约束"。

Step 2（配置证据的正负不对称）待定的测试：

```
test_complete_section_supports_positive_binding
test_complete_section_does_not_automatically_prove_absence
test_full_config_without_domain_closure_cannot_prove_absence
test_truncated_config_can_preserve_valid_positive_witness
test_negative_binding_claim_is_refuted_by_positive_evidence
test_unknown_peer_group_binding_does_not_prove_absence
```
