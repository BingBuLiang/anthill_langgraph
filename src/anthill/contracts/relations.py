"""Relationship types, endpoint rules, and topology material contracts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from pydantic import Field, JsonValue, model_validator

from anthill.contracts.base import StrictModel
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType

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


class TopologySource(StrictModel):
    """Origin and material locators supporting one current assertion."""

    origin: RelationOrigin
    refs: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct_refs(self) -> Self:
        if len(set(self.refs)) != len(self.refs) or any(not ref.strip() for ref in self.refs):
            raise ValueError("topology source references must be unique and non-blank")
        return self


class TopologyNode(StrictModel):
    id: str
    object: ObjectRef
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    sources: tuple[TopologySource, ...] = Field(min_length=1)
    attribute_sources: dict[str, tuple[TopologySource, ...]] = Field(default_factory=dict)


class TopologyEdge(StrictModel):
    id: str
    source: str
    target: str
    relation_type: NetworkRelationType
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    sources: tuple[TopologySource, ...] = Field(min_length=1)
    attribute_sources: dict[str, tuple[TopologySource, ...]] = Field(default_factory=dict)


def require_relation_endpoints(
    relation_type: NetworkRelationType, source: ObjectRef, target: ObjectRef,
) -> None:
    spec = RELATION_SPECS[relation_type]
    if source.object_type not in spec.source_types or target.object_type not in spec.target_types:
        raise ValueError(f"{relation_type.value} requires {spec.endpoint_signature()}")
    if "reported_device" in source.identity or (
        "reported_device" in target.identity and (
            relation_type is not NetworkRelationType.NEIGHBOR_REPORTED
            or target.identity.get("reporter") != source.identity.get("device")
        )
    ):
        raise ValueError("a report-local endpoint requires its reporting interface")
    if object_fingerprint(source) == object_fingerprint(target):
        raise ValueError("a topology edge requires distinct endpoints")
    if any(not value.strip() for obj in (source, target) for value in obj.identity.values()):
        raise ValueError("topology endpoint identities must be non-blank")


class RelationInput(StrictModel):
    """A deterministic producer's update before the Host assigns graph identities."""

    case_id: str
    relation_type: NetworkRelationType
    source_object: ObjectRef
    target_object: ObjectRef
    material: TopologySource

    @model_validator(mode="after")
    def valid_endpoints(self) -> Self:
        require_relation_endpoints(self.relation_type, self.source_object, self.target_object)
        return self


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
