r"""局部网络关系视图 $\widehat T_t$ 的关系记录（P2-B1）。

**$\widehat T_t$ 不是拓扑真值**

P2-B 要给系统一种新能力：在来源不同、可能矛盾、并且一定不完整的网络信息里，
构建一个可追溯的局部关系视图。因此必须先把两条等式写清楚：

\[
\widehat T_t\neq T,
\qquad
(u,v)\notin\widehat T_t \;\not\Rightarrow\; (u,v)\notin T .
\]

第一条说“视图不是全网拓扑”，第二条说“视图里没有某条边，不等于网络里不存在这条边”。
局部视图没有负向覆盖保证：节点清单里有 CE 和 ISP，只说明两台设备都在跑，
不说明它们相连；一次查询没看到某个邻居，只说明这次没看到。

**一条关系记录由四个要素构成**

\[
\boxed{
\text{NetworkRelation}
=\text{Typed Relation}
+\text{Object Identity}
+\text{Provenance}
+\text{Validity Context}
}
\]

对应本模块的字段：

| 要素 | 字段 | 缺了会怎样 |
| --- | --- | --- |
| 类型化关系 | `relation_type`（+ `kind`） | 只剩“两点之间有事”，无法判断方向与语义 |
| 对象身份 | `source_object` / `target_object` | 关系挂在自由文本上，无法与 Claim 对齐 |
| 来源 | `origin` / `source_refs` | 推断与观测混为一谈，无法追溯 |
| 有效期 | `version_anchor` | 不同网络状态版本的关系被拼成一条“路径” |

**特别不能混同的事**

- 关系不是因果：`ROUTE_MAP_BOUND_TO_PEER` 只说明“这条策略绑在这个邻居上”，
  不说明它拒绝或放行了任何前缀；
- 关系不是 Claim 真值：一条关系记录没有 `TRUE/FALSE`，只有“谁在什么版本下这样记录”；
- 关系不是 Finding：没有 Checker 参与，`CHECKER_DERIVED` 也只表示“某 Checker 判过”，
  判定内容仍在 Finding 里；
- `AGENT_PROPOSED` 的关系可以进视图供推理参考，但**不能**被升级成观测事实：
  来源是记录的一部分，不是可以随手改写的元数据。

**本模块的边界**

只定义关系记录自身的一致性（类型 / 方向 / 端点 / 来源）。登记、去重、聚合与
查询属于 `anthill.network.context`（P2-B2）；从 $\eta$ 或观测生成关系属于 P2-B3。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from pydantic import Field, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.evidence import VersionAnchor

type ObjectFingerprint = tuple[str, tuple[tuple[str, str], ...]]
r"""对象引用的规范化指纹 $(\tau,\operatorname{sorted}(\iota))$。

用于构造关系语义键：同一对象的不同书写顺序得到同一指纹，
但**不**补齐缺失的身份键——指纹只忠实反映记录里已有的身份。
"""

type RelationSemanticKey = tuple[str, ObjectFingerprint, ObjectFingerprint]
r"""关系语义键 $(\tau_{\mathrm{rel}}, \operatorname{fp}(u), \operatorname{fp}(v))$。

无向关系（如 `PHYSICAL_LINK`）的两端在键内按规范序排列，因此
`A—B` 与 `B—A` 是同一个语义键；有向关系保持记录时的方向。
"""


class NetworkRelationKind(StrEnum):
    r"""关系属于哪一类网络语义。

    | 类别 | 回答的问题 | 典型关系 |
    | --- | --- | --- |
    | `PHYSICAL` | 哪些端口在物理上相连？ | `PHYSICAL_LINK` |
    | `LOGICAL` | 实例挂在哪个接口、逻辑邻接在哪两端？ | `VRRP_*`、`BGP_PEER_*` |
    | `CONFIG_DEPENDENCY` | 哪项配置引用或绑定哪个对象？ | `ROUTE_MAP_BOUND_TO_PEER` |
    | `UNSPECIFIED` | 谁报告了“这两台设备之间有连接”？ | `REPORTED_CONNECTIVITY` |

    **为什么物理与逻辑必须分开**

    LLDP 看到物理邻居，不证明 VLAN 120 在这个方向上被承载；配置里存在 BGP 邻居，
    不证明会话 `Established`。把三类关系压成一个“边”集合，就会让
    “物理可达”悄悄变成“逻辑可通”。

    **为什么还需要 `UNSPECIFIED`**

    用户说“CE 与 ISP 相连”，既没说哪个接口，也没说是直连、经交换机，还是二层
    网络里的邻接。这时把它写成 `PHYSICAL_LINK` 就是编造连接层次：

    \[
    \text{reported connectivity}\neq\text{physical link}\neq\text{verified reachability}.
    \]

    `UNSPECIFIED` 明确表示“连接层次未确定”，下游不能把它当作物理解释，
    只能当作待细化的线索。

    **类别不表达可信度**

    `kind` 只说“这是哪种关系”，来源与可信度由 `RelationOrigin` 表达，
    两者不能互相替代：配置解析出来的 `LOGICAL` 关系仍然是配置声明，不是运行状态。
    """

    PHYSICAL = "PHYSICAL"
    LOGICAL = "LOGICAL"
    CONFIG_DEPENDENCY = "CONFIG_DEPENDENCY"
    UNSPECIFIED = "UNSPECIFIED"


class RelationOrigin(StrEnum):
    r"""这条关系从哪来；来源、可信性与适用性是三个不同维度。

    | 来源 | 含义 | 它**不**证明什么 |
    | --- | --- | --- |
    | `USER_REPORTED` | 用户 / 工单描述“A 与 B 相连” | 不证明链路当前 UP |
    | `LAB_DECLARED` | 实验拓扑声明存在这条连接 | 不证明链路当前 UP，也不证明配置一致 |
    | `OBSERVATION_DERIVED` | 由设备观测解析得到 | 受时间、解析器与覆盖范围限制 |
    | `CHECKER_DERIVED` | 某个已注册 Checker 在特定模型与证据下判定 | 不证明该判定在此后仍成立 |
    | `AGENT_PROPOSED` | Agent 依据上下文推测 | 不是可供 Checker 使用的网络事实 |

    **为什么不用 `VERIFIED / UNVERIFIED`**

    那会把“谁说的”和“可不可信”压成一维。`LAB_DECLARED` 与 `OBSERVATION_DERIVED`
    都可能是 `UNVERIFIED`，但它们的**适用条件**完全不同：前者描述设计意图，
    后者描述某时刻的回显。用两值枚举承载这个差别，等于丢掉了判断依据。

    **`AGENT_PROPOSED` 必须隔离**

    模型推断不能冒充观测：一条 `AGENT_PROPOSED` 记录即使看起来完全合理，
    也不能被改写成 `OBSERVATION_DERIVED`，更不能据此宣称某条链路存在。
    它可以进入视图作为推理上下文，但下游必须能按来源过滤。
    """

    USER_REPORTED = "USER_REPORTED"
    LAB_DECLARED = "LAB_DECLARED"
    OBSERVATION_DERIVED = "OBSERVATION_DERIVED"
    CHECKER_DERIVED = "CHECKER_DERIVED"
    AGENT_PROPOSED = "AGENT_PROPOSED"

    @property
    def model_proposed(self) -> bool:
        r"""$\omega=\mathrm{AGENT\_PROPOSED}$：这条记录是模型推测，不是观测或声明。"""
        return self is RelationOrigin.AGENT_PROPOSED


class NetworkRelationType(StrEnum):
    r"""具体关系类型；第一版只实现少量类型，避免“万物皆 LOGICAL”。

    **为什么不能只有 `kind`**

    `VRRP` 实例绑定接口与 BGP 邻居建立会话都属于 `LOGICAL`，但它们的端点类型、
    语义方向与诊断价值完全不同。只给类别，下游只能靠字符串猜。

    **第一版实现的关系**

    | 类型 | 类别 | 方向 | 端点 |
    | --- | --- | --- | --- |
    | `REPORTED_CONNECTIVITY` | `UNSPECIFIED` | 无向 | 设备 — 设备 |
    | `PHYSICAL_LINK` | `PHYSICAL` | 无向 | 接口 — 接口 |
    | `NEIGHBOR_REPORTED` | `PHYSICAL` | 有向 | 本地接口 → LLDP 对端报告 |
    | `VRRP_INSTANCE_ON_INTERFACE` | `LOGICAL` | 有向 | VRRP 实例 → 接口 |
    | `BGP_PEER_CONFIGURED` | `LOGICAL` | 有向 | BGP 邻居 → BGP 邻居 |
    | `BGP_PEER_ON_DEVICE` | `LOGICAL` | 有向 | BGP 邻居 → 设备 |
    | `ROUTE_MAP_BOUND_TO_PEER` | `CONFIG_DEPENDENCY` | 有向 | 路由策略 → BGP 邻居 |
    | `VLAN_CONFIGURED_ON_INTERFACE` | `LOGICAL` | 有向 | VLAN → 接口 |

    每种类型**不**证明什么，写在 `RELATION_SPECS` 的 `caveat` 里：报告连接不证明
    直连或链路 UP，物理邻接不证明链路 UP，实例绑定不证明它是 Master，配置邻居
    不证明会话已建立，策略绑定不证明任何前缀被拒绝或放行，VLAN 绑定不证明接口
    活着或标签上有流量。

    **报告连接与物理链路是两种类型，不只是两种来源**

    端点类型不同——`DEVICE` 与 `INTERFACE`——因此它们天然不会共享语义键：

    ```text
    DEVICE(CE)    —REPORTED_CONNECTIVITY— DEVICE(ISP)        # 用户报告，层次未知
    INTERFACE(CE/eth1) →NEIGHBOR_REPORTED→ INTERFACE(ISP/eth1)  # 本地 LLDP 报告
    ```

    即使将来用户报告了接口（“CE 的 eth1 连着 ISP 的 eth1”），那也仍然只是
    **报告**：它可以是一条 `PHYSICAL_LINK` 记录，但 `origin` 仍是 `USER_REPORTED`，
    不会因为端点变具体就自动变成观测。

    **报告路径的顺序**

    链式陈述（“CLIENT、CE、ISP 依次连接”）只派生相邻设备对，不补首尾边。
    这些记录是无向的：叙述顺序不是流量方向，把它写成有向关系会让同一对设备的
    两份反向报告无法聚合，也会让下游误以为方向被观测过。若将来确实需要表达
    路径方向，应另立有向的报告路径类型，而不是给本类型加方向。

    **刻意没有实现的类型**

    分析文档还提到 `ROUTE_MAP_REFERENCES_PREFIX_LIST`。它需要 `PREFIX_LIST`
    这一类对象身份，而当前 `ObjectType` 注册表里没有——补对象类型属于 L3 对象
    注册表的工作，不该在网络视图里临时造一套分类。因此这里先不声明：宁可少一种
    关系，也不要一个端点类型无处校验的“空壳类型”。

    （`VLAN_CONFIGURED_ON_INTERFACE` 原先也在第二行，但 `ObjectType.VLAN`
    已随 Part-3 落地，两端身份都有注册的对象类型可校验，因此它现在是正向实现的
    关系类型，见 `RELATION_SPECS`。）

    **配置声明与运行状态分离**

    `BGP_PEER_CONFIGURED` 是配置关系。会话是否 `Established` 属于对象属性 / Claim，
    绝不能因为读到了这条关系就推断会话已建立——这正是 P2-B 要避免的第二个语义错误。

    **为什么还需要 `BGP_PEER_ON_DEVICE`**

    一次 `READ_BGP_PEER_STATUS` 只读一台设备，能证明的是“这台设备上存在这个邻居
    对象”，而不是“两个邻居对象已经互相配置”。后者的两端需要分别来自两台设备：
    远端设备的名称与它看到的本地地址都不在一次回显里。把观测到的邻居地址硬塞进
    远端 `device` 字段，等于用 IP 冒充设备身份；因此单设备枚举只能派生
    `BGP_PEER_ON_DEVICE`（邻居 → 宿主设备），不能冒充 `BGP_PEER_CONFIGURED`
    （邻居 → 邻居）：

    \[
    \text{peer on device}\ \neq\ \text{peer configured with peer}.
    \]

    两者都只说明逻辑存在，都不证明会话 `Established`，也都不证明远端可达。
    """

    REPORTED_CONNECTIVITY = "REPORTED_CONNECTIVITY"
    PHYSICAL_LINK = "PHYSICAL_LINK"
    NEIGHBOR_REPORTED = "NEIGHBOR_REPORTED"
    VRRP_INSTANCE_ON_INTERFACE = "VRRP_INSTANCE_ON_INTERFACE"
    BGP_PEER_CONFIGURED = "BGP_PEER_CONFIGURED"
    BGP_PEER_ON_DEVICE = "BGP_PEER_ON_DEVICE"
    ROUTE_MAP_BOUND_TO_PEER = "ROUTE_MAP_BOUND_TO_PEER"
    VLAN_CONFIGURED_ON_INTERFACE = "VLAN_CONFIGURED_ON_INTERFACE"


@dataclass(frozen=True, slots=True)
class RelationSpec:
    r"""一种关系类型的端点与方向约束。

    Attributes:
        kind: 该关系类型所属的语义类别。
        directed: 是否有向。无向关系的两端在语义键内按规范序排列。
        source_types: 允许作为起点（无向关系为任意一端）的对象类型。
        target_types: 允许作为终点（无向关系为任意一端）的对象类型。
        caveat: 这条关系**不**证明什么；用于避免下游把它当成更强的事实。
    """

    kind: NetworkRelationKind
    directed: bool
    source_types: frozenset[ObjectType]
    target_types: frozenset[ObjectType]
    caveat: str

    def endpoint_signature(self) -> str:
        source = "/".join(sorted(kind.value for kind in self.source_types))
        target = "/".join(sorted(kind.value for kind in self.target_types))
        arrow = "->" if self.directed else "<->"
        return f"{source} {arrow} {target}"


RELATION_SPECS: dict[NetworkRelationType, RelationSpec] = {
    NetworkRelationType.REPORTED_CONNECTIVITY: RelationSpec(
        kind=NetworkRelationKind.UNSPECIFIED,
        directed=False,
        source_types=frozenset({ObjectType.DEVICE}),
        target_types=frozenset({ObjectType.DEVICE}),
        caveat=(
            "a reported connection does not prove a direct physical link, its layer, "
            "or that it is currently up"
        ),
    ),
    NetworkRelationType.PHYSICAL_LINK: RelationSpec(
        kind=NetworkRelationKind.PHYSICAL,
        directed=False,
        source_types=frozenset({ObjectType.INTERFACE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="physical adjacency does not prove the link is up or carries any VLAN",
    ),
    NetworkRelationType.NEIGHBOR_REPORTED: RelationSpec(
        kind=NetworkRelationKind.PHYSICAL,
        directed=True,
        source_types=frozenset({ObjectType.INTERFACE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="one local LLDP report; reciprocal reporting and forwarding require other evidence",
    ),
    NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.VRRP_INSTANCE}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat="binding to an interface does not make the instance master or its peer reachable",
    ),
    NetworkRelationType.BGP_PEER_CONFIGURED: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.BGP_PEER}),
        target_types=frozenset({ObjectType.BGP_PEER}),
        caveat="a configured neighbor does not prove the session reached Established",
    ),
    NetworkRelationType.BGP_PEER_ON_DEVICE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.BGP_PEER}),
        target_types=frozenset({ObjectType.DEVICE}),
        caveat=(
            "a peer listed on a device does not prove the session reached Established, "
            "nor that the remote device is reachable"
        ),
    ),
    NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER: RelationSpec(
        kind=NetworkRelationKind.CONFIG_DEPENDENCY,
        directed=True,
        source_types=frozenset({ObjectType.ROUTING_POLICY}),
        target_types=frozenset({ObjectType.BGP_PEER}),
        caveat=(
            "an explicit binding records a configured reference only; policy definition, "
            "validity, evaluation, runtime processing and causal impact require separate evidence"
        ),
    ),
    NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE: RelationSpec(
        kind=NetworkRelationKind.LOGICAL,
        directed=True,
        source_types=frozenset({ObjectType.VLAN}),
        target_types=frozenset({ObjectType.INTERFACE}),
        caveat=(
            "a VLAN bound to an interface does not prove the interface is up, that the "
            "link carries that tag, or that any traffic actually flows"
        ),
    ),
}


def relation_spec(relation_type: NetworkRelationType) -> RelationSpec:
    """取某种关系类型的端点与方向约束。"""
    return RELATION_SPECS[relation_type]


def object_fingerprint(ref: ObjectRef) -> ObjectFingerprint:
    r"""对象引用的规范化指纹：$(\tau,\operatorname{sorted}(\iota))$。

    只忠实反映记录里已有的身份键，**不**补齐缺失键：一个缺少 `vrid` 的
    `VRRP_INSTANCE` 引用与一个补了 `vrid` 的引用得到不同指纹，因此不会被
    悄悄合并成“唯一对象”。
    """
    return (ref.object_type.value, tuple(sorted(ref.identity.items())))


class NetworkRelation(StrictModel):
    r"""一条有明确语义、来源与适用版本的关系记录 $r$。

    **形式化定义**

    \[
    r=(\mathrm{rid},c,\kappa,\tau,u,v,\omega,A,a),
    \]

    其中：

    - $\mathrm{rid}$ 是**关系记录**身份（某个来源、某个版本下的这一次记录）；
    - $c$ 是所属 Case；
    - $\kappa$ 是关系类别（`kind`）；
    - $\tau$ 是具体关系类型（`relation_type`）；
    - $u,v$ 是两端对象引用（`source_object` / `target_object`）；
    - $\omega$ 是来源（`origin`）；
    - $A$ 是来源引用集合（`source_refs`），必须非空；
    - $a$ 是版本锚点（`version_anchor`），可以为空——用户报告的关系通常没有 Epoch。

    **语义键与记录身份是两件事**

    \[
    \operatorname{key}(r)=
    \begin{cases}
    (\tau,\operatorname{fp}(u),\operatorname{fp}(v)), & \tau\ \text{有向},\\
    (\tau,\min\{\operatorname{fp}(u),\operatorname{fp}(v)\},
    \max\{\operatorname{fp}(u),\operatorname{fp}(v)\}), & \tau\ \text{无向}.
    \end{cases}
    \]

    $\operatorname{key}$ 用于聚合显示，$\mathrm{rid}$ 用于保留各自的来源：
    “用户说 A—B 相连”和“LLDP 观测到 A—B 相连”是同一个语义键下的两条记录，
    不能因为去重而丢掉其中任何一条的 Provenance。

    **不变量**

    1. **类别与类型一致**：$\kappa=\operatorname{kind}(\tau)$；
    2. **端点类型受类型约束**：$u.\tau\in\operatorname{src}(\tau)$、
       $v.\tau\in\operatorname{tgt}(\tau)$（无向关系两端都需在两侧允许集合内）；
    3. **端点必须不同**：$u\neq v$，自环在诊断上没有意义；
    4. **来源可追溯**：$|A|\ge1$，元素非空且不重复；
    5. **身份值非空**：端点身份中的任何值都不能是空白字符串。

    **刻意没有的字段**

    - 没有 `verified` / `confidence`：那是下游的判断，不是关系记录的一部分；
    - 没有 `target_kind` 这类限定条件袋：`ROUTE_MAP_BOUND_TO_PEER` 需要区分
      `IMPORT` / `EXPORT`，应通过端点身份（`ROUTING_POLICY.stage`）表达，
      而不是往无约束的 `dict` 里塞参数；
    - 没有 `epoch_consistent`：跨记录的时间一致性要靠视图比较锚点，
      不是单条记录能声明的性质。

    Attributes:
        relation_id: 关系记录身份 $\mathrm{rid}$；同一语义可以有多条记录。
        case_id: 所属 Case。
        kind: 关系类别 $\kappa$；必须与 `relation_type` 的声明一致。
        relation_type: 具体关系类型 $\tau$。
        source_object: 起点对象引用 $u$（无向关系中只是记录时的一端）。
        target_object: 终点对象引用 $v$（无向关系中只是记录时的一端）。
        origin: 来源 $\omega$。
        source_refs: 来源引用 $A$：报告、观测、Finding 或配置快照的身份。
        version_anchor: 版本锚点 $a$；`None` 表示这条关系没有可信的版本信息，
            不是“与所有版本兼容”。
    """

    relation_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    kind: NetworkRelationKind
    relation_type: NetworkRelationType
    source_object: ObjectRef
    target_object: ObjectRef
    origin: RelationOrigin
    source_refs: tuple[str, ...] = Field(min_length=1)
    version_anchor: VersionAnchor | None = None

    @model_validator(mode="after")
    def endpoints_follow_spec(self) -> Self:
        r"""类型、方向与端点必须与 `RELATION_SPECS` 一致（见类文档不变量 1–5）。"""
        spec = RELATION_SPECS[self.relation_type]
        if self.kind is not spec.kind:
            raise ValueError(
                f"{self.relation_type.value} is a {spec.kind.value} relation, "
                f"not {self.kind.value}"
            )
        for role, endpoint, allowed in (
            ("source", self.source_object, spec.source_types),
            ("target", self.target_object, spec.target_types),
        ):
            if endpoint.object_type not in allowed:
                names = ", ".join(sorted(item.value for item in allowed))
                raise ValueError(
                    f"{self.relation_type.value} cannot use {endpoint.object_type.value} "
                    f"as {role}; expected one of {names}"
                )
            if any(not value.strip() for value in endpoint.identity.values()):
                raise ValueError(f"{role} object identity values must not be blank")
        if object_fingerprint(self.source_object) == object_fingerprint(self.target_object):
            raise ValueError("a network relation needs two distinct endpoints")
        if any(not ref.strip() for ref in self.source_refs):
            raise ValueError("source_refs must be non-blank")
        if len(set(self.source_refs)) != len(self.source_refs):
            raise ValueError("source_refs must be unique")
        return self

    @property
    def spec(self) -> RelationSpec:
        """这条关系类型的方向与端点约束。"""
        return RELATION_SPECS[self.relation_type]

    @property
    def directed(self) -> bool:
        r"""$\tau$ 是否区分方向；无向关系的两端可对称查询。"""
        return self.spec.directed

    @property
    def semantic_key(self) -> RelationSemanticKey:
        r"""聚合用的语义键 $\operatorname{key}(r)$；不参与记录身份。"""
        left = object_fingerprint(self.source_object)
        right = object_fingerprint(self.target_object)
        if self.directed:
            return (self.relation_type.value, left, right)
        first, second = sorted((left, right))
        return (self.relation_type.value, first, second)


class PremiseStatus(StrEnum):
    SATISFIED = "SATISFIED"
    REFUTED = "REFUTED"
    UNKNOWN = "UNKNOWN"


class RelationPremise(StrictModel):
    requirement: str
    status: PremiseStatus
    reason: str | None = None
    observation_refs: tuple[str, ...] = ()
    relation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    finding_refs: tuple[str, ...] = ()
