# BGP 原子谓词体系：现状核对与设计评审

> 对象：`PredicateName` / `PredicateSpec` / `ClaimScope` / `ObjectSchemaRegistry` /
> `RequirementRuleRegistry` / `Checker` / `ReadCapability` 六处代码的逐项核对结果，
> 以及对"通用谓词 + 协议差异下沉 + 三批推进"方案的可行性判断。
>
> 核对基线：`119f451`（Q11 之后），ruff / pyright 0 error，全量 751 passed / 3 skipped。

---

## 0. 结论摘要

**方向全部同意**：以通用谓词为主、协议差异下沉到对象身份与参数 Schema、按路由传播链
组织验证义务、L3 只判事实不判根因、先打通一条纵向切片。

**但有五处与当前代码结构冲突**，其中三处会让方案里的关键设计**直接落不了地**
（不是"实现得不够好"，而是写不出来或跑起来恒为空）：

| 冲突 | 后果 | 严重度 |
| --- | --- | --- |
| `PredicateRegistry` 是**一谓词一 spec** | `EXISTS(ROUTE_MAP_ENTRY)`（BGP-16）**写不进去**，不是没写 | 阻断 |
| 路由阶段在**身份**里，且 `scope.table` 必须与之一致 | "用 scope 表达阶段"（建议 B）在当前架构下**直接被拒绝**；放宽这条一致性才会产生跨阶段负向证明污染 | 阻断 |
| `EQUALS(BGP_PEER)` 是 `unimplemented=True` 占位 | BGP-02 需"新 Operation + fact Schema + 规则重写 + checker 注册"四件事，不是补 checker | 工作量误判 |
| `_ATTRIBUTE_TYPES` 只支持 `StrEnum` | `remote_as` / `LOCAL_PREF` / `MED` / `AS_PATH`（BGP-04、BGP-18）**表达不出来** | 阻断 |
| **零**配置读取能力 | BGP-01/03/13/14/16 全部缺 Evidence Producer，不只 BGP-13/15 | 阻断 |

另有一处**依赖倒置**：BGP-15（`POLICY_EVALUATES_TO`）被你标为 P0，但它依赖 T11
的 semantics profile 装配；在 T11 之前运行**必然**返回 `UNKNOWN`。

---

## 1. 现状核实

### 1.1 谓词 × 对象 × Checker × 需求规则 × 能力

| 谓词 | 可用 ObjectType | 已注册 | Runtime checker | 需求规则 | 能力 | 真实状态 |
| --- | --- | --- | --- | --- | --- | --- |
| `EXISTS` | `BGP_ROUTE` | ✅ | ✅ `core.exists.v1` | `BgpRouteRequirementRule` | `READ_BGP_ROUTE` | **端到端可运行** |
| `EQUALS` | `BGP_PEER` | ✅ | ❌ 不在分派表 | `BgpPeerRequirementRule`（`unimplemented=True`） | ❌ 无 | 仅 DEFINED |
| `POLICY_EVALUATES_TO` | `ROUTING_POLICY` | ✅ | ✅ FRR 前缀模型 | `PolicyConfigRequirementRule` | ❌ 无 | 跑起来恒 `UNKNOWN` |
| `RELATION_EXISTS` | — | ❌ | ❌ | ❌ | — | 枚举预留 |
| `IN_SET` / `COMPARE` / `SET_CONTAINS` | — | ❌ | ❌ | ❌ | — | 枚举预留 |

`Runtime` 的 checker 表只有两项：

```python
{"core.exists.v1": _exists, FRR_PREFIX_MODEL.evaluator_id: _policy}
```

`EQUALS` 的 `core.equals.v1` **不在其中**——即使谓词注册了，Admission 也会判
`CHECKER_UNAVAILABLE`。

### 1.2 路由阶段的实际载体

```python
type LocRib = Annotated[Literal["loc_rib"], BeforeValidator(_normalize_table)]

class BgpRouteIdentity(ObjectIdentity):
    vrf: IdentityName
    afi_safi: BgpFamily
    table: LocRib          # ← 阶段是身份的一部分，且只有一个取值
    prefix: RoutePrefix
```

对比 `ClaimScope`：

```python
class ClaimScope(StrictModel):
    device: str
    vrf: str | None = None
    afi_safi: str | None = None
    table: str | None = None      # ← 自由字符串；只做与身份的一致性检查
```

`ClaimScope.table` 的唯一消费者是 `_validate_scope()`（要求它与身份一致）与
`normalized_scope()`（把身份的字段回填进来）。**需求解析与判定都不读它**：
`BgpRouteRequirementRule._resolve_route()` 只用 `subject.domain`（其中已含 `table`）
去匹配 `record.coverage.domain`，`check_exists()` 的签名里根本没有 scope。

### 1.3 关系侧

| 关系类型 | `RelationSpec` | 派生生产者 | 需求判据 |
| --- | --- | --- | --- |
| `BGP_PEER_ON_DEVICE` | ✅ | ✅ `derivation.py:445` | ✅ |
| `ROUTE_MAP_BOUND_TO_PEER` | ✅ | ❌ **无** | ✅ `need_evaluation.py:263,354` |

`ROUTE_MAP_BOUND_TO_PEER` 在源码里**只出现在注释与枚举**中，没有任何派生实现。

### 1.4 目标侧已经比命题侧宽

`InvestigationTarget` 已有 `stage` / `table` / `peer` / `path_ref` / `policy_name`
等 13 个字段（T02 扩展），而 `ClaimScope` 只有 4 个自由字符串、`BgpRouteIdentity.table`
只有 `loc_rib`。**能表达调查目标，却写不出对应 Claim**——这个不对称会在接入
BGP-07/08/09 时立刻变成"目标能授权、命题写不出"的僵局。

---

## 2. 五处冲突的细节与修法

### 2.1 谓词注册表是一维的

```python
class PredicateRegistry:
    def __init__(...) -> None:
        self._specs: dict[PredicateName, PredicateSpec] = {}

    def register(self, spec: PredicateSpec) -> None:
        if spec.name in self._specs:
            raise ContractViolation(f"duplicate predicate: {spec.name.value}")
```

`PredicateSpec.subject_types: frozenset[ObjectType]` 让**一个谓词只能有一条 spec**。
`EXISTS` 已注册给 `BGP_ROUTE`，于是 `EXISTS(ROUTE_MAP_ENTRY)` 不是"待注册"，是
**注册即抛异常**。

**修法**：键改为 `(PredicateName, ObjectType)`，`subject_types` 改为单值
`subject_type`。

```python
self._specs: dict[tuple[PredicateName, ObjectType], PredicateSpec] = {}

def register(self, spec: PredicateSpec) -> None:
    key = (spec.name, spec.subject_type)
    if key in self._specs:
        raise ContractViolation(f"duplicate predicate: {key}")
```

这是"规则 2"（同一谓词、不同对象类型、不同验证 Schema）的**唯一实现方式**。
不改这里，规则 2 只是一句口号。

注意这是**破坏性变更**：`specifications` 的消费方（规划提示）会从"7 条谓词"变成
"(谓词, 对象类型) 组合"，提示词模板需要同步。

### 2.2 路由阶段必须进身份：架构已经这么要求了，但只留了一个取值

这是全篇最重要的一条，而且结论与你我的初判都略有不同。

你的建议 B 是"不同 RIB 阶段不需要不同谓词，优先用 `EXISTS(BGP_ROUTE)` + 严格的路由
阶段 Scope"。**谓词部分对；"阶段放在 scope"在当前架构下写不出来。**

`ObjectSchemaRegistry._validate_scope()` 强制 scope 与身份一致：

```python
expected = fields.get(name)                    # 来自 identity 的 table
elif name == "table":
    supplied = _normalize_table(supplied)
if expected is not None and supplied != expected:
    raise ContractViolation(f"claim scope {name} conflicts with object identity")
```

所以下面这个 Claim 会**当场抛 `ContractViolation`**：

```python
AtomicClaim(
    predicate=EXISTS,
    subject=BGP_ROUTE(device=CE, vrf=default, afi_safi=ipv4, table="loc_rib", prefix=...),
    scope=ClaimScope(device=CE, table="PRE_POLICY"),   # ← 抛异常
)
```

这是一个**好的失败**：它没有静默地把 Loc-RIB 证据当成 pre-policy 结论。反过来说，
如果有人为了"让阶段能用 scope 表达"而去放宽这条一致性检查（或把 `table` 从
`BgpRouteIdentity` 里挪走），就会得到真正的跨阶段污染——因为
`BgpRouteRequirementRule._resolve_route()` 与 `check_exists()` **都只读
`subject.domain`**，而 `domain` 里的 `table` 是唯一能区分阶段的信息：

```python
# objects.py
parts = ["BGP_ROUTE", device, vrf, afi_safi, table, prefix]   # domain 含 table
```

于是结论是：**阶段必须在身份里（现有不变量已如此），缺的只是身份只允许
`loc_rib` 一个取值。**

**修法**：扩宽 `BgpRouteIdentity.table` 的值域，由需求规则按 `subject.table` 分派。

```python
type RouteView = Annotated[
    Literal["loc_rib", "adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy"],
    BeforeValidator(_normalize_table),
]
```

三条好处：

- `domain` 已含 `table`，**不同阶段的证据天然分离**，负向证明不会串味；
- `PredicateSpec` 仍只有一条 `EXISTS(BGP_ROUTE)`，谓词没有增殖；
- 需求规则可以按 `subject.table` 给出不同义务：`loc_rib` 要 RIB 完整覆盖，
  `adj_rib_in_pre_policy` 还要额外要求"该视图可读"（FRR 的 `received-routes`
  依赖 inbound soft-reconfiguration，不是默认可读）。

**注意**：阶段值必须由**能力声明**，不能由 Agent 填。`EXISTS(..., table="adj_rib_in_pre_policy")`
能否被验证，取决于注册表里有没有声明该视图的能力；没有就是
`NO_SUPPORTED_CAPABILITY`，与 T08 的协议域闸同一套 fail closed 逻辑。

这也解释了 §1.4 那个不对称：`InvestigationTarget.table` 早就能写
`adj_rib_in_pre_policy`（T02 留的扩展位），但 `BgpRouteIdentity.table` 还不能——
目标能授权、命题写不出。

### 2.3 BGP-02 不是"缺 Checker"

`BgpPeerStatusCapability` 的类文档已经把边界写死了：

> 本能力**不需要** `peer` 参数……这也意味着它不能反过来被当成"某个特定邻居存在且
> Established"的检验工具——那需要一次带 `peer` 参数的读取，并配套独立的 Operation
> Schema。

`required_parameters = ()`。而 `InvestigationTarget.peer` 已存在（T02），
T02 的 Q4 也记录了"`READ_BGP_PEER_STATUS` 无参数 → `_option_target` 的 peer=None
无法比对"。

所以 BGP-02 的完整清单是：

1. 新 Operation `READ_BGP_PEER`（`required_parameters=("peer",)`）+ 响应 Schema；
2. fact Schema（`session_state` / `peer` / `remote_as` / `uptime`…）；
3. `BgpPeerRequirementRule` 从 `unimplemented=True` 改写为真实规则；
4. `core.equals.v1` checker 实现并注册进 `VerificationRuntime`。

**这不是"已注册，缺 Checker"，是"只剩谓词名注册了"。** 工作量按 4 项估，不要按
1 项估。

### 2.4 `EQUALS` 的值域只支持枚举

```python
_ATTRIBUTE_TYPES: Mapping[ObjectType, Mapping[str, type[StrEnum]]] = {
    ObjectType.BGP_PEER: {"session_state": BgpSessionState},
}

def validate_attribute_value(self, object_type, attribute, value) -> str:
    value_type = _ATTRIBUTE_TYPES.get(object_type, {}).get(attribute)
    if value_type is None:
        raise ContractViolation(f"unknown attribute {attribute!r} for {object_type.value}")
    for member in value_type: ...
```

好消息：**你担心的"Agent 任意输入字段名"已经被挡住了**——未知属性直接
`ContractViolation`，大小写归一化也已实现。这条不用改。

坏消息：值域类型写死为 `StrEnum`。BGP-04 的 `remote_as`（整数）、BGP-18 的
`LOCAL_PREF` / `MED`（整数）、`AS_PATH` / `COMMUNITY`（列表）**全部无法表达**。

**修法**：把 `_ATTRIBUTE_TYPES` 的值类型从 `type[StrEnum]` 换成一个小协议：

```python
class AttributeDomain(Protocol):
    def normalize(self, value: object) -> object: ...   # 非法输入抛 ContractViolation
```

提供三个实现：`EnumDomain(BgpSessionState)`、`IntegerRangeDomain(1, 4294967295)`、
`PrefixSetDomain(...)`。`validate_attribute_value` 只依赖协议，不关心具体形状。

在此之前，BGP-04 与 BGP-18 只能标记为 `DEFINED`，不能标 `CHECKER_READY`。

### 2.5 零配置读取能力

`READ_BGP_ROUTE`、`READ_BGP_PEER_STATUS`——就这两个 operation。
`PolicyConfigRequirementRule` 自己写着：

> `MISSING_POLICY_SNAPSHOT: no eligible complete profile-pinned snapshot; no policy
> read capability is registered.`

`ROUTE_MAP_BOUND_TO_PEER` 有 `RelationSpec`、有需求判据，**没有派生实现**。

所以 BGP-01（Peer 配置存在）、BGP-03（AFI/SAFI 使能）、BGP-13/14（策略绑定）、
BGP-16（Entry 存在）共享**同一个前置能力**：一次带完整性覆盖的配置全文读取。

建议把它作为**一个**能力设计，而不是五项：

```text
READ_DEVICE_CONFIG(device, section)  →  Evidence(origin=EXPLICIT_CONFIG,
                                              coverage.domain = CONFIG(device)/<section>,
                                              completeness = 该 section 内是否完整,
                                              negative_proof = 是否可做闭域否定)
```

有了它，BGP-01/03/13/14/16 全是**同一条证据上的不同投影**，而不是五次新能力。

但"section 内完整"不等于"整机完整"：`completeness=COMPLETE` 只能说明这个段没被
截断，`negative_proof` 才能决定"没看到就等于不存在"。两者的关系见 Q14。

---

## 3. 对 A / B / C / D 的逐条回答

| 问题 | 你的建议 | 我的意见 |
| --- | --- | --- |
| **A** 通用 vs 专用 | 通用谓词为主，协议差异放 Object/Scope/Args/Schema | **同意，但要收紧措辞**：协议差异只能放在**受校验的对象身份与参数 Schema**里。`ClaimScope` 的 `table` 只做一致性检查、不参与解析与判定，它不是承载语义差异的合法位置（见 2.2） |
| **B** 阶段是否要新谓词 | 不需要，用 `EXISTS` + 严格阶段 Scope | **谓词同意，载体不同意**：`_validate_scope()` 会拒绝"scope.table 与 identity.table 不一致"，所以阶段只能进 `BgpRouteIdentity.table` 的值域。不是新增约束，而是现有不变量只放行了一个取值 |
| **C** 策略绑定如何表达 | `RELATION_EXISTS`，关系类型与方向固定 | **同意**，再加两条：args 必须固定 `direction ∈ {IMPORT, EXPORT}`、`vrf`、`afi_safi`；关系类型只允许 `ROUTE_MAP_BOUND_TO_PEER`，不能接受任意字符串 |
| **D** 条件性与跨设备推理 | L3 局部可证明，L4 组合因果 | **完全同意**。补充：`BGP_PEER_ON_DEVICE` / `ROUTE_MAP_BOUND_TO_PEER` 的 `RelationSpec.caveat` 已经把"不证明什么"写死了，L4 组合时应直接读这份 caveat，而不是另行表述 |

对"不该注册为 L3 谓词"的四项（`BGP_IMPORT_POLICY_MISCONFIGURED` 等）**完全同意**，
理由与你的相同：它们含"是否错误""是否为根因"两个判断，属于 L4。

---

## 4. 六类语义的成熟度（规则 4 的落地）

用你给的四档标签，当前真实状态：

| 语义 | DEFINED | CHECKER_READY | EVIDENCE_READY | END_TO_END_READY |
| --- | --- | --- | --- | --- |
| ① Peer State（BGP-02） | ✅ 谓词+身份 | ❌ 无 `core.equals.v1` | ❌ 无带 peer 的能力 | ❌ |
| ② Route Presence（BGP-06） | ✅ | ✅ | ✅ | ✅ |
| ③ Advertisement / Reception（BGP-07~09） | ⚠️ 身份只允许 `loc_rib` | ✅ 复用 `check_exists` | ❌ 无阶段能力 | ❌ |
| ④ Policy Binding（BGP-13） | ✅ 关系类型 | ❌ 无 `RELATION_EXISTS` | ❌ 无配置读取 | ❌ |
| ⑤ Policy Evaluation（BGP-15） | ✅ | ⚠️ 有 Checker，但空 profile 恒 `UNKNOWN` | ❌ 无配置读取 | ❌ |
| ⑥ Route Selection（BGP-10） | ⚠️ 无 Best Path 身份 | ❌ | ❌ | ❌ |

**建议这张表就是研发矩阵的正式版本**，随代码更新；不要新增 Runtime 状态枚举。

---

## 5. 重排后的落地顺序

你的三批划分在**语义**上是对的，但有两处依赖顺序需要前移：

### Step 0：结构改造（无新语义，必须先做）

1. `PredicateRegistry` 键二维化（`(PredicateName, ObjectType)`）——**必做**，
   否则 BGP-16 注册不进去；
2. `RouteView` 值域替换 `LocRib`——**必做**，否则 BGP-07/08/09 写不出；
3. `AttributeDomain` 协议替换 `type[StrEnum]`——**BGP-04 之前必须做**，
   但 BGP-02 用得到 `session_state`（本来就是枚举），所以它可以和 Step 1 并行。

前两项只改契约与分派，不改判定逻辑，是全套改动里风险最低的部分。第 3 项一旦动手，
`_ATTRIBUTE_TYPES` 的所有条目都要换成新类型，建议和 BGP-04 一起做，避免中间态。

### Step 1：第一个纵向切片 = BGP-02（你标 P0，判断正确）

`READ_BGP_PEER(device, vrf, afi_safi, peer)` → fact → `core.equals.v1` → Finding。

选它做第一片的理由：只需**一种**能力、**一条** checker、**一个** fact Schema，
且能立刻验证"带参数的精确读取 + 目标绑定 + 状态证据"这条链路——这正是当前
`READ_BGP_PEER_STATUS` 无参数所缺的那一环。

### Step 2：配置基线（一个能力，五项语义）

`READ_DEVICE_CONFIG(device, section)` + `ROUTE_MAP_BOUND_TO_PEER` 派生 +
`RELATION_EXISTS` 注册 → 一次性打通 BGP-01 / 03 / 13 / 14 / 16。

这一步的产出物里，**BGP-13 是 F1 场景的关键一环**，且它不需要策略语义求值，
只需要"配置里确实把 FROM-ISP 绑在这个 Peer 的 import 方向上"这个结构事实。

### Step 3：T11（profile 装配）→ 然后才是 BGP-15

`POLICY_EVALUATES_TO` 的 Checker 已存在，但 `VerificationHost` 以空 profile 表
构造，运行恒返回 `UNKNOWN + SEMANTIC_PROFILE_UNCONFIRMED`。

**BGP-15 现在的瓶颈不是谓词，是装配。** 在 T11 之前投入 BGP-15 只会得到
"已注册、已实现、永远 UNKNOWN"的第三种状态，比没有更糟——它会让人误以为链路通了。

### Step 4：BGP-07 / 08 / 09（阶段）

每个阶段 = 一个 `RouteView` 取值 + 一个能力 + 能力侧对 `can_prove_absence` 的声明。
FRR 的 `received-routes` 依赖 soft-reconfiguration 这件事，必须由能力声明，
不能由阶段字符串推断——这是你说的"不能仅以 `stage="PRE_POLICY"` 就认为语义等价"
的正确落点：**落在能力声明与 `negative_proof` 上，而不是落在文档注释里**。

### Step 5：BGP-10 / 11 / 12（决策与跨层）

保持你的判断：尚无 Evidence Producer 时不注册。

---

## 6. 编码前想请你确认的四点

### Q12：注册键二维化是否接受破坏性变更

`PredicateRegistry.specifications` 目前直接喂规划提示。改成二维后，提示里会出现
"`EXISTS` 可用于 `BGP_ROUTE` / `ROUTE_MAP_ENTRY`"两条而不是一条。
需要确认：提示模板是否允许同一谓词出现多次（我倾向允许，这是事实）。

### Q13：`ClaimScope.table` 保留为冗余声明，还是删除

一致性检查**已经存在**（`_validate_scope` 会拒绝与身份冲突的 `scope.table`），
所以问题不是"要不要加校验"，而是"这份冗余还要不要留"。

- **(a) 保留**：`ClaimScope` 仍是四元组 $\sigma=(d,v,\alpha,\theta)$，与契约文档
  里的数学定义一致；冗余由 `_validate_scope` 兜住；`normalized_scope()` 需要它来
  回填。成本是同一信息存两份。
- **(b) 删除 `table`**：阶段只存在于身份里，scope 只剩 `device` / `vrf` / `afi_safi`。
  唯一真相，但要改 $\sigma$ 的定义、`normalized_scope()`、`_SCOPE_FIELDS`，
  以及所有把 `table` 写进 `ClaimScope` 的历史数据与测试。

我倾向 **(a)**：四元组定义已经写进契约文档与大量注释，移除会牵动 T02 刚做完的
身份/目标投影逻辑，收益只是"少一个可被校验的冗余字段"。

### Q14：配置读取的覆盖语义

`READ_DEVICE_CONFIG` 的 `coverage.completeness` 什么时候可以是 `COMPLETE`？

- 只读到 `bgp` 段（`show running-config bgp`）：该段完整，但整机配置不完整；
- 读到全文（`show running-config`）：整机完整，但可能被 `| section` 或分页截断。

这决定 BGP-16（Entry 存在性）能否做**负向**判定。我倾向：**只有全文读取且无截断
才允许 `CLOSED_WORLD`**，段落读取一律 `OPEN_WORLD`——即"没看到这个 entry"不能
证明它不存在。需要你确认是否接受这个保守口径。

### Q15：`RELATION_EXISTS` 的负向证明

"某 Peer 没有绑定 FROM-ISP"是负向命题，需要配置节的完整覆盖。
如果按 Q14 的保守口径，段落读取不能支撑否定，那么 BGP-13 的反向命题会长期停在
`UNKNOWN`。是否接受"第一版只做正向绑定验证，负向留给全文读取"？

---

## 7. 与既有待确认问题的关系

- 本篇 Q12–Q15 是在 `docs/整改任务_待确认问题.md` 的 Q1–Q7 之后追加的第二组，
  主题从"任务整改"转为"BGP 谓词体系设计"，因此单独成文；结论确认后回填一份
  摘要到 `整改任务_待确认问题.md`，保持单一入口。
- Q4（`READ_BGP_PEER_STATUS` 无参数）在本篇 2.3 中已给出闭环方案：
  不是给枚举能力加参数，而是新增 `READ_BGP_PEER`。建议 Q4 以本篇结论为准。

---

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
