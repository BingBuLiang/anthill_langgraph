r"""P2-B3 / P3-C 关系派生：从 $\eta$、观测与证据得到可追溯的局部网络上下文。

**三类输入，三种语义**

- `ReportedContextItem`（只扫 `TOPOLOGY_HINT`）→ `USER_REPORTED` 的
  `REPORTED_CONNECTIVITY`，无版本锚点；
- 带规范化 `adjacencies` 载荷的观测 → `OBSERVATION_DERIVED` 的
  `PHYSICAL_LINK`，锚点含观测时间与（可缺的）config / state Epoch；
- `READ_BGP_PEER_STATUS` 的证据 → `OBSERVATION_DERIVED` 的
  `BGP_PEER_ON_DEVICE`，来源引用是真实 `evidence_id`。

派生结果交给 `anthill.network.context.register_relations` 就得到 $\widehat T_t$。
本模块不持有视图、不改 `ContextNeed.status`、不产生任何结论。

**派生不是解释**

\[
\text{report}\Rightarrow\text{relation}
\]

只在陈述形制明确时成立。形制不明确时产出 `DerivationGap`，而不是猜一条边：

| 缺口 | 触发条件 | 为什么不能猜 |
| --- | --- | --- |
| `NO_KNOWN_ENDPOINT` | 陈述里没有已知设备 | 自然语言里的名词不都是设备，未知名字不能变成对象 |
| `SINGLE_ENDPOINT` | 只认出一台设备 | 连接需要两端 |
| `AMBIGUOUS_ENDPOINT` | 多台设备且无顺序线索 | 没说谁与谁相连，凑边即编造 |
| `NO_CONNECTIVITY_CLAIM` | 有设备但没有连接词 | 拓扑线索也可能只描述部署位置 |
| `OBSERVATION_NOT_SUCCEEDED` | 观测状态不是 `SUCCEEDED` | 执行失败不等于“没有邻接” |
| `MALFORMED_ADJACENCY` | 邻接载荷条目无法解析 | 解析失败不能静默丢成“没有这条边” |
| `MALFORMED_PEER_LISTING` | BGP 邻居枚举载荷不符合能力 Schema | 解析失败不能猜邻居 |
| `NO_EVIDENCE` | 观测没有被解释成证据 | 观测 ID 可展示，但不能冒充可信材料 |
| `NO_DERIVATION_RULE` | 当前操作没有对应派生规则 | 不为未知载荷临时造关系 |

**报告连接不是物理链路**

用户说“CE 与 ISP 相连”，没有说哪个接口，也没说是直连、经交换机，还是二层网络
里的邻接。因此端点用完整的 **`DEVICE` 身份**（键只有 `device`），关系类型用
`REPORTED_CONNECTIVITY`（`kind=UNSPECIFIED`）：

```text
DEVICE(CE)         —REPORTED_CONNECTIVITY— DEVICE(ISP)            # 报告，层次未知
INTERFACE(CE/eth1) —PHYSICAL_LINK—         INTERFACE(ISP/eth1)    # 观测，物理邻接
```

这里**不**用“缺接口名的 `INTERFACE`”表示设备：那会让同一个对象类型在 L1 是设备、
在 L3 又变成需要接口名的具体端口，把身份语义搅在一起。设备与接口是两类对象，
端点类型不同，两条记录的语义键天然不同——不合并是对的，因为“某来源报告两台设备
有连接”本来就不是“某个端口与另一个端口物理直连”。

下游若需要精确邻接，必须继续收集接口身份，不能拿设备级记录顶替。

**单设备邻居枚举只能证明“邻居在这台设备上”**

一次 `READ_BGP_PEER_STATUS` 只读一台设备。它给出的远端邻居地址是**对端地址**，
不是远端设备名，也没有本地 peering 地址。因此派生的是：

```text
BGP_PEER(CE/default/ipv4/192.0.2.2) —BGP_PEER_ON_DEVICE→ DEVICE(CE)
```

而不是 `BGP_PEER_CONFIGURED`（邻居 → 邻居）。后者需要两端各自的设备身份，
把邻居 IP 塞进远端 `device` 字段等于用地址冒充设备身份：

\[
\text{BGP\_PEER\_ON\_DEVICE}\ \neq\ \text{BGP\_PEER\_CONFIGURED}.
\]

两种关系都不证明会话 `Established`，也不证明远端设备可达。

**观测的边界**

- 观测执行失败（超时 / 权限拒绝 / 不支持）不产生关系，也不产生“不存在”；
- 条目解析失败逐条留痕，不静默丢弃；
- 没有证据时不派生关系：`relations_from_observation_evidence()` 返回
  `NO_EVIDENCE`，不拿 `observation:<id>` 冒充可信来源；
- 载荷明确给出空邻接列表时派生结果为空——空结果不是负向证明，视图本身也
  没有 `absent()`（见 `anthill.network.context` 的“不推断不存在”）。

**当前载荷格式**

`adjacencies` 键下是规范化邻接条目（`ObservedAdjacency`），可附带
`config_epoch` / `state_epoch`。这是**测试夹具用的规范化格式**，不是已注册的
Gateway 能力：真实 LLDP / VLAN / VRRP 读取属于后续能力扩展，本模块不声称
任何设备支持这种载荷。BGP 邻居枚举则已经是注册能力，其载荷由
`BgpPeerResponse` 校验。**能解析某种 JSON，不代表系统具备可信的观测能力**——
正式适配器只有在注册了对应的只读 Operation 与响应 Schema 之后，才能复用这里的
派生规则；在那之前，这段解析只服务于 Fake Gateway 与测试夹具。

**预留**

- 接口级 $\eta$ 解析（“CE 的 eth1 与 ISP 的 eth1 相连”）暂未实现：当前只保留
  设备级报告关系，不按相邻文本猜接口归属；
- 拓扑 YAML（实验声明）解析为 `LAB_DECLARED` 关系未实现；
- 派生结果的持久化与事件日志未实现。
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import StrEnum

from pydantic import Field, ValidationError

from anthill.contracts.base import StrictModel
from anthill.contracts.case import ReportedContextItem, ReportedContextKind
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import EvidenceOrigin, ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord, VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.evidence.observations import ObservationRecord, observation_version_scope
from anthill.network.capabilities import (
    CONFIG_SEMANTIC_MODEL_VERSION,
    READ_BGP_PEER_STATUS,
    READ_DEVICE_CONFIG,
    READ_LLDP_NEIGHBORS,
    READ_VRRP_STATUS,
    BgpPeerResponse,
    ConfigSnapshotResponse,
    VrrpStatusResponse,
)
from anthill.network.config_slicer import json_domain

ADJACENCY_PAYLOAD_KEY = "adjacencies"
r"""假观测载荷中邻接条目的键名；缺这个键说明载荷不是邻接格式。"""

CONFIG_EPOCH_KEY = "config_epoch"
r"""载荷中的配置版本标签键。"""

STATE_EPOCH_KEY = "state_epoch"
r"""载荷中的运行状态版本标签键。"""

_ORDER_CUES = re.compile(
    r"\bin\s+(?:that\s+)?order\b(?!\s+to)|依次|串联",
    re.IGNORECASE,
)
r"""链式陈述的顺序线索。

`in order to` 是目的状语，不是顺序线索，因此用否定前瞻排除；
“顺序”单独出现可能表示“顺序无关”，也不作为线索。
"""

_CONNECTION_CUES = re.compile(
    r"\b(?:connected|connects?|cabled|linked|links?)\b|连接|相连|直连|串接",
    re.IGNORECASE,
)
r"""连接陈述的连接词；没有连接词的拓扑线索不生成关系。"""

_CLAUSE_SEPARATORS = re.compile(r",\s*and\s+|;|；", re.IGNORECASE)
r"""并列子句的分隔符；只在没有顺序线索时用于“分别解析每个子句”。"""


class DerivationGapReason(StrEnum):
    r"""为什么这条输入没有派生出关系。

    缺口是**留痕**，不是失败：它说明“这条报告/观测目前还不足以形成关系”，
    而不是“网络上没有这条关系”：

    \[
    \text{gap}\;\not\Rightarrow\;\text{relation absent}.
    \]

    Attributes:
        NO_KNOWN_ENDPOINT: 陈述里没有能在已知设备清单中对上的设备。
        SINGLE_ENDPOINT: 只认出一台设备，连接缺少另一端。
        AMBIGUOUS_ENDPOINT: 多台设备但没有顺序线索，无法确定配对。
        NO_CONNECTIVITY_CLAIM: 有设备，但陈述没有表达连接。
        OBSERVATION_NOT_SUCCEEDED: 观测执行状态不是 `SUCCEEDED`。
        MALFORMED_ADJACENCY: 观测载荷的邻接条目无法解析。
        MALFORMED_PEER_LISTING: BGP 邻居枚举载荷无法按能力结果 Schema 解析。
        MALFORMED_VRRP: VRRP 实例表载荷无法按能力结果 Schema 解析。
        MALFORMED_CONFIG: 设备配置观测载荷缺少可解析的规范化正文。
        NO_EVIDENCE: 观测没有对应的有效证据记录，关系缺少可追溯来源。
        NO_DERIVATION_RULE: 当前没有适用于该操作 / 载荷的派生规则。
    """

    NO_KNOWN_ENDPOINT = "NO_KNOWN_ENDPOINT"
    SINGLE_ENDPOINT = "SINGLE_ENDPOINT"
    AMBIGUOUS_ENDPOINT = "AMBIGUOUS_ENDPOINT"
    NO_CONNECTIVITY_CLAIM = "NO_CONNECTIVITY_CLAIM"
    OBSERVATION_NOT_SUCCEEDED = "OBSERVATION_NOT_SUCCEEDED"
    MALFORMED_ADJACENCY = "MALFORMED_ADJACENCY"
    MALFORMED_PEER_LISTING = "MALFORMED_PEER_LISTING"
    MALFORMED_VRRP = "MALFORMED_VRRP"
    MALFORMED_CONFIG = "MALFORMED_CONFIG"
    NO_EVIDENCE = "NO_EVIDENCE"
    NO_DERIVATION_RULE = "NO_DERIVATION_RULE"


@dataclass(frozen=True, slots=True)
class DerivationGap:
    r"""一条没有派生出关系的输入，以及原因。

    Attributes:
        source_ref: 指向原始输入的引用（`reported-context:<i>` 或
            `observation:<id>`），用于人工复核。
        reason: 缺口类别。
        detail: 供复核的补充说明（匹配到的设备、解析错误摘要等）。
    """

    source_ref: str
    reason: DerivationGapReason
    detail: str


@dataclass(frozen=True, slots=True)
class RelationDerivation:
    r"""一次派生的结果：关系记录与缺口分开保存。

    两者都不为空是合法状态：一条陈述里可能既有能配对的部分，也有必须留作
    缺口的部分（例如顺序链之后又跟了一句无法绑定的描述）。

    Attributes:
        relations: 派生出的关系记录，按出现顺序。
        gaps: 没有派生出关系的输入及其原因。
    """

    relations: tuple[NetworkRelation, ...] = ()
    gaps: tuple[DerivationGap, ...] = ()


class ObservedAdjacency(StrictModel):
    r"""一条被观测到的接口邻接（规范化夹具格式）。

    两端都给出设备与接口名，因此派生出的对象引用是**完整**的接口身份
    （`device` + `name`），与用户报告的设备级记录不共享语义键。

    Attributes:
        local_device: 本端设备名。
        local_interface: 本端接口名。
        remote_device: 对端设备名。
        remote_interface: 对端接口名。
    """

    local_device: str = Field(min_length=1)
    local_interface: str = Field(min_length=1)
    remote_device: str = Field(min_length=1)
    remote_interface: str = Field(min_length=1)


def relations_from_reported_context(
    *,
    case_id: str,
    reported_context: Sequence[ReportedContextItem],
    known_devices: Collection[str],
) -> RelationDerivation:
    r"""从报告上下文 $\eta$ 派生 `USER_REPORTED` 关系。

    **只扫 `TOPOLOGY_HINT`**

    其它类别不是连接陈述：`INTENT_ASSUMPTION` 说设计意图，`ROOT_CAUSE_HINT`
    说用户猜测的原因，`OBJECT_HINT` 只说对象线索。把它们当连接会制造关系。

    **只认已知设备**

    设备名必须在 `known_devices` 里出现（实验清单 / 已发现节点）。未在清单中的
    名词即使看起来像设备名，也不会被补成端点——那等于用自由文本编造对象身份。
    匹配按字母边界、大小写不敏感，命中的设备名统一取实验清单的大写形式。

    **端点与类型**

    端点用 `DEVICE` 身份（键只有 `device`），关系类型是 `REPORTED_CONNECTIVITY`。
    这句话没有说明连接层次（直连 / 经交换机 / 二层邻接），所以既不生成
    `PHYSICAL_LINK`，也不生成接口级端点：

    \[
    \text{REPORTED\_CONNECTIVITY}\ \neq\ \text{PHYSICAL\_LINK}.
    \]

    **三种形制**

    1. **两点陈述**：“A is connected to B” → 一条关系；
    2. **带顺序线索的链**：“A, B and C are connected in that order” → 顺序相邻的
       每一对一条关系；线索之后的剩余文本（例如“and B is connected to D”）
       继续按两点形制解析；
    3. **并列子句**：“A is connected to B, and C is connected to D” → 分别解析
       每条子句。只有每条子句都能独立说清连接时才采用拆分结果，否则整体报缺口。

    其它形制（多台设备、没有顺序线索、子句也拆不开）记为 `AMBIGUOUS_ENDPOINT`。

    Args:
        case_id: Case 身份，写入每条关系记录。
        reported_context: $\eta$ 的记录序列；同一序列在 `TaskContract` 中冻结，
            因此 `reported-context:<i>` 是稳定的来源引用。
        known_devices: 允许作为端点的设备名集合。

    Returns:
        派生结果；`relations` 与 `gaps` 都可以为空。

    Raises:
        ContractViolation: `case_id` 为空白（`CASE_REQUIRED`）。
    """
    if not case_id.strip():
        raise ContractViolation("CASE_REQUIRED: reported relations need a case id")
    relations: list[NetworkRelation] = []
    gaps: list[DerivationGap] = []
    for index, item in enumerate(reported_context):
        if item.kind is not ReportedContextKind.TOPOLOGY_HINT:
            continue
        source_ref = f"reported-context:{index}"
        pairs, reason, devices = _statement_pairs(item.statement, known_devices)
        if reason is not None:
            gaps.append(
                DerivationGap(
                    source_ref=source_ref,
                    reason=reason,
                    detail=(
                        f"matched devices: {', '.join(devices) or 'none'}; "
                        f"statement: {item.statement}"
                    ),
                )
            )
            continue
        for ordinal, (left, right) in enumerate(pairs):
            relations.append(
                NetworkRelation(
                    relation_id=f"relation:reported:{index}:{ordinal}",
                    case_id=case_id,
                    kind=NetworkRelationKind.UNSPECIFIED,
                    relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
                    source_object=_device_endpoint(left),
                    target_object=_device_endpoint(right),
                    origin=RelationOrigin.USER_REPORTED,
                    source_refs=(source_ref,),
                )
            )
    return RelationDerivation(relations=tuple(relations), gaps=tuple(gaps))


def relations_from_observation(
    observation: ObservationRecord,
    *,
    source_refs: Sequence[str] | None = None,
) -> RelationDerivation:
    r"""从一条观测记录派生 `OBSERVATION_DERIVED` 关系。

    **执行状态先于内容**

    只有 `SUCCEEDED` 的观测才可能携带邻接数据。超时、权限拒绝、失败与不支持
    都是执行层结果：

    \[
    \text{status}\neq\mathrm{SUCCEEDED}\;\Rightarrow\;
    \text{no relation, and no absence proof}.
    \]

    **版本锚点**

    观测总是带 `collected_at`，因此总是能给出锚点；Epoch 只是其中两个**可以为
    未知**的维度：

    \[
    a=(t,\nu^{cfg},\nu^{state}),\qquad
    \nu=\bot\ \text{表示该维度未知，不是通配}.
    \]

    缺一个 Epoch 并不抹掉“什么时候观测、配置/状态版本是哪一维已知”这些信息；
    是否足以用于跨版本联合推断，由 `co_temporal()` 之类的适用性检查回答——
    它仍然要求两个 Epoch 都存在且相等，因此半锚点不会被当成“版本一致”。

    **记录身份**

    `relation:observation:<observation_id>:<i>`：观测记录不可变，因此同一条观测
    重放会得到相同的记录身份，`register_relations()` 视为幂等；不同观测即使描述
    同一条邻接，也会各自留下记录（语义键相同，来源不同）。

    Args:
        observation: 已归档的观测记录。
        source_refs: 关系的来源引用；省略时用 `observation:<id>`。P3-C 会传入
            真实 `evidence_id`，让关系可以被需求评估当作可信材料；只给观测 ID
            时关系仍可展示，但不能单独回答需要证据的 Context Need。

    Returns:
        派生结果；失败观测只产出缺口，空邻接列表只产出空关系。

    Raises:
        ContractViolation: 观测的 `case_id` 为空白（`CASE_REQUIRED`），或显式传入
            空的来源引用集合。
    """
    if not observation.case_id.strip():
        raise ContractViolation("CASE_REQUIRED: observed relations need a case id")
    source_ref = f"observation:{observation.observation_id}"
    refs = (source_ref,) if source_refs is None else tuple(source_refs)
    if not refs:
        raise ContractViolation("SOURCE_REFS_REQUIRED: an observed relation needs a source")
    if observation.status is not ObservationStatus.SUCCEEDED:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.OBSERVATION_NOT_SUCCEEDED,
                    detail=(
                        f"{observation.status.value}: "
                        f"{observation.error_code or 'no error code'}"
                    ),
                ),
            )
        )
    entries = observation.payload.get(ADJACENCY_PAYLOAD_KEY)
    if not isinstance(entries, (list, tuple)):
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.MALFORMED_ADJACENCY,
                    detail=(
                        f"payload has no {ADJACENCY_PAYLOAD_KEY!r} list; "
                        f"got {type(entries).__name__}"
                    ),
                ),
            )
        )
    anchor = _observation_anchor(observation)
    relations: list[NetworkRelation] = []
    gaps: list[DerivationGap] = []
    lldp = observation.operation == READ_LLDP_NEIGHBORS
    for ordinal, entry in enumerate(entries):
        try:
            adjacency = ObservedAdjacency.model_validate(entry)
            if (
                lldp
                and adjacency.local_device.strip().upper() != observation.device.strip().upper()
            ):
                raise ValueError("LLDP reporting endpoint does not match the queried device")
            remote = _interface_endpoint(adjacency.remote_device, adjacency.remote_interface)
            if lldp:
                remote = unresolved_neighbor(remote, observation)
            relation = NetworkRelation(
                relation_id=f"relation:observation:{observation.observation_id}:{ordinal}",
                case_id=observation.case_id,
                kind=NetworkRelationKind.PHYSICAL,
                relation_type=(
                    NetworkRelationType.NEIGHBOR_REPORTED if lldp
                    else NetworkRelationType.PHYSICAL_LINK
                ),
                source_object=_interface_endpoint(
                    adjacency.local_device, adjacency.local_interface
                ),
                target_object=remote,
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=refs,
                version_anchor=anchor,
            )
        except ValueError as exc:
            gaps.append(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.MALFORMED_ADJACENCY,
                    detail=(
                        f"{ADJACENCY_PAYLOAD_KEY}[{ordinal}]: "
                        + (_first_error(exc) if isinstance(exc, ValidationError) else str(exc))
                    ),
                )
            )
            continue
        relations.append(relation)
    return RelationDerivation(relations=tuple(relations), gaps=tuple(gaps))


def relations_from_vrrp_observation(
    observation: ObservationRecord,
    refs: Sequence[str],
) -> RelationDerivation:
    r"""从 `READ_VRRP_STATUS` 观测派生 `VRRP_INSTANCE_ON_INTERFACE` 关系。

    ```text
    VRRP_INSTANCE(device/interface/vrid/family)
      —VRRP_INSTANCE_ON_INTERFACE→ INTERFACE(device/interface)
    ```

    **实例身份来自观测，不来自角色**

    实据点（source）是 `VrrpInstanceIdentity` 的四元身份键：宿主设备、绑定接口、
    VRID 与地址族。`status`（Master / Backup / Init）是可变运行状态，属于 fact，
    不能进对象身份——把角色塞进身份会让一次角色切换变成“不同的对象”。

    **解析失败即缺口，不猜角色**

    `interface` / `vrid` / `family` 任一缺失或非法都报 `MALFORMED_VRRP`，不补
    默认值、不猜接口、不把缺地址族当成“只承载 ipv4”。空 `instances` 列表派生
    出零条关系——它不代表“没有 VRRP”，负向语义由 Coverage 决定。
    """
    try:
        body = VrrpStatusResponse.model_validate(observation.payload)
    except ValidationError as exc:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=f"observation:{observation.observation_id}",
                    reason=DerivationGapReason.MALFORMED_VRRP,
                    detail=_first_error(exc),
                ),
            )
        )
    device = observation.device.strip().upper()
    anchor = _observation_anchor(observation)
    relations: list[NetworkRelation] = []
    for ordinal, entry in enumerate(body.instances):
        interface = entry.interface.strip()
        relations.append(
            NetworkRelation(
                relation_id=(
                    f"relation:vrrp-instance:{observation.observation_id}:{ordinal}"
                ),
                case_id=observation.case_id,
                kind=NetworkRelationKind.LOGICAL,
                relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
                source_object=ObjectRef(
                    object_type=ObjectType.VRRP_INSTANCE,
                    identity={
                        "device": device,
                        "interface": interface,
                        "vrid": str(entry.vrid),
                        "family": entry.family,
                    },
                ),
                target_object=_interface_endpoint(device, interface),
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=refs,
                version_anchor=anchor,
            )
        )
    return RelationDerivation(relations=tuple(relations))


_VLAN_SUBINTERFACE = re.compile(r"^([0-9A-Za-z_-]+)\.([1-9][0-9]{0,3})$")
r"""子接口命名绑定的 VLAN 号：基名（不含点）+ ``.`` + 十进制 VLAN 号。"""

_VLAN_DOT1Q = re.compile(r"^encapsulation\s+dot1q\s+([1-9][0-9]{0,3})$")
r"""接口块内显式 dot1q 封装的 VLAN 号。"""


def _explicit_vlan_bindings(raw_lines: Sequence[str]) -> list[tuple[str, int]]:
    r"""从规范化配置正文提取**显式**的接口—VLAN 绑定。

    只认两类确定性写法，不启发式猜：

    1. **子接口命名**：``interface eth0.100`` —— 接口名里的 ``.100`` 是 dot1q
       标签（1..4094），FRR/Linux 用这类子接口承载 VLAN；
    2. **块内封装**：在 ``interface <name>`` 块内出现
       ``encapsulation dot1q <vlan>`` 时，把该接口绑定到 <vlan>。

    **第 2 类优先于第 1 类**：一块里出现显式 ``encapsulation dot1q`` 时，以显式
    声明为准，忽略该块名尾缀的推断结果——名尾缀是命名约定（推断），封装行是配置
    事实。两者一致时去重合并；不一致时（如 ``eth0.100`` 里写
    ``encapsulation dot1q 5``）只保留显式声明，不把名字推断和配置事实凑成两条。

    **严格不猜**：数字越界、名字含 ``.`` 以外的分隔（如 `eth0.10.20`）、块无封装
    也无子接口尾缀……都**不**产出绑定。名字推断只在没有任何显式封装行的块上作为
    回退生效。

    Returns:
        去重后（按接口名、VLAN 号）的绑定列表，保持首次出现顺序。
    """
    bindings: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    current_interface: str | None = None
    explicit: list[int] = []
    name_candidate: int | None = None

    def _flush() -> None:
        nonlocal current_interface, explicit, name_candidate
        if current_interface is None:
            return
        candidates = explicit if explicit else ([name_candidate] if name_candidate else [])
        for vlan in candidates:
            key = (current_interface, vlan)
            if key not in seen:
                seen.add(key)
                bindings.append(key)
        current_interface = None
        explicit = []
        name_candidate = None

    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped == "!":
            continue
        if not line[:1].isspace():
            # 顶层行：结束上一块，处理 interface 块头或其它顶层配置。
            _flush()
            if stripped.startswith("interface "):
                current_interface = stripped[len("interface ") :].strip() or None
                if current_interface:
                    match = _VLAN_SUBINTERFACE.match(current_interface)
                    if match:
                        vlan = int(match.group(2))
                        if vlan <= 4094:
                            name_candidate = vlan
            continue
        # 块内行：显式 dot1q 封装只在当前接口块内计数。
        if current_interface:
            match = _VLAN_DOT1Q.match(stripped)
            if match:
                vlan = int(match.group(1))
                if vlan <= 4094:
                    explicit.append(vlan)
    _flush()
    return bindings


def relations_from_config_observation(
    observation: ObservationRecord,
    refs: Sequence[str],
) -> RelationDerivation:
    r"""从 `READ_DEVICE_CONFIG` 观测的配置正文派生 `VLAN_CONFIGURED_ON_INTERFACE`。

    **只从显式配置派生，不做二层观测**

    FRR 当前没有任何 VLAN 观测命令（`show vlan` Unknown command），因此 VLAN
    材料**只**来自配置正文 `raw_lines` 里显式写明的接口—VLAN 绑定
    （见 :func:`_explicit_vlan_bindings`）。

    **不变量：查询失败 ≠ 无 VLAN**

    本规则只消化一条**成功**的配置观测。若观测失败，上层在
    :func:`relations_from_observation_evidence` 已按 `OBSERVATION_NOT_SUCCEEDED`
    短路；配置里没有显式绑定只派生零条关系，它不构成“该设备没有 VLAN”的负向
    证明——而且这条负向语义本就不该由关系派生宣布。

    **配置读取切片的限制**

    绑定只在配置正文里出现 `interface <名>` / `encapsulation dot1q` 这类行时
    才能派生。若请求里的 section 是 'bgp' 而正文不含接口块，自然派生出零条关系；
    需要完整接口面料时应请求 section='all'。
    """
    try:
        body = ConfigSnapshotResponse.model_validate(observation.payload)
    except ValidationError as exc:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=f"observation:{observation.observation_id}",
                    reason=DerivationGapReason.MALFORMED_CONFIG,
                    detail=_first_error(exc),
                ),
            )
        )
    bindings = _explicit_vlan_bindings(body.raw_lines)
    device = observation.device.strip().upper()
    anchor = _observation_anchor(observation)
    relations: list[NetworkRelation] = []
    for ordinal, (interface, vlan_id) in enumerate(bindings):
        relations.append(
            NetworkRelation(
                relation_id=(
                    f"relation:vlan-on-interface:{observation.observation_id}:{ordinal}"
                ),
                case_id=observation.case_id,
                kind=NetworkRelationKind.LOGICAL,
                relation_type=NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE,
                source_object=ObjectRef(
                    object_type=ObjectType.VLAN,
                    identity={"device": device, "vlan_id": str(vlan_id)},
                ),
                target_object=_interface_endpoint(device, interface),
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=refs,
                version_anchor=anchor,
            )
        )
    return RelationDerivation(relations=tuple(relations))


def policy_binding_relation(record: EvidenceRecord) -> NetworkRelation | None:
    """Interpret the source-backed endpoints of one explicit config binding."""
    fact = record.fact
    if (
        record.origin is not EvidenceOrigin.EXPLICIT_CONFIG
        or record.capability != READ_DEVICE_CONFIG
        or record.semantic_model_version != CONFIG_SEMANTIC_MODEL_VERSION
        or record.source_span is None
        or record.source_config_digest is None
        or fact.get("kind") != "peer_policy_binding"
    ):
        return None
    direction = fact.get("direction")
    device, vrf, family, peer, policy = (
        fact.get("device"), fact.get("vrf"), fact.get("afi_safi"),
        fact.get("peer"), fact.get("policy"),
    )
    if (
        not isinstance(device, str)
        or not isinstance(vrf, str)
        or not isinstance(family, str)
        or not isinstance(peer, str)
        or not isinstance(policy, str)
        or direction not in ("in", "out")
        or record.subject_key != json_domain(["BGP_PEER", device, vrf, family, peer])
    ):
        return None
    return NetworkRelation(
        relation_id=f"relation:route-map-binding:{record.evidence_id}",
        case_id=record.case_id,
        kind=NetworkRelationKind.CONFIG_DEPENDENCY,
        relation_type=NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,
        source_object=ObjectRef(
            object_type=ObjectType.ROUTING_POLICY,
            identity={
                "device": device,
                "vrf": vrf,
                "afi_safi": family,
                "stage": "bgp_import" if direction == "in" else "bgp_export",
                "policy_name": policy,
            },
        ),
        target_object=_bgp_peer_endpoint(device=device, vrf=vrf, afi_safi=family, peer=peer),
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=(record.evidence_id,),
        version_anchor=record.version,
    )


def _policy_bindings_from_config(
    observation: ObservationRecord, evidence: Sequence[EvidenceRecord],
) -> tuple[NetworkRelation, ...]:
    """Project each explicit binding statement using its own evidence and anchor."""
    return tuple(
        relation for record in evidence
        if record.case_id == observation.case_id
        and record.observation_id == observation.observation_id
        and record.source_config_digest == observation.payload.get("source_config_digest")
        and record.fact.get("device") == observation.device.strip().upper()
        and (relation := policy_binding_relation(record)) is not None
    )


def relations_from_bgp_peer_evidence(
    observation: ObservationRecord,
    evidence: Sequence[EvidenceRecord],
) -> RelationDerivation:
    r"""从 BGP 邻居枚举观测派生 `BGP_PEER_ON_DEVICE` 关系。

    **单设备枚举能证明什么**

    一次 `READ_BGP_PEER_STATUS` 只读一台设备。回显里的每个邻居条目都能证明：

    \[
    \text{设备 }d\text{ 上存在邻居对象 }p=(d,v,\alpha,\mathrm{peer}),
    \]

    因此派生的是“邻居 → 宿主设备”，而不是“邻居 → 远端邻居”。后者需要远端设备
    的名称与它看到的本地地址，这些都不在一次回显里；把邻居 IP 塞进远端
    `device` 字段等于用地址冒充设备身份：

    \[
    \text{BGP\_PEER\_ON\_DEVICE}\ \neq\ \text{BGP\_PEER\_CONFIGURED}.
    \]

    **来源必须是证据**

    `source_refs` 只接受调用方给出的 `evidence_id`。没有证据记录时返回
    `NO_EVIDENCE` 缺口，而不是退回到 `observation:<id>`：观测 ID 可以展示，
    但不能单独回答需要证据的 Context Need。关系版本锚点直接取证据的
    `VersionAnchor`，确保关系与证据使用同一观测时间与 Epoch。

    **空列表不产生关系**

    空邻居列表只说明本次没有列出邻居；它是否构成“没有邻居”的负向证明由能力的
    Coverage 与 `can_prove_absence` 决定，不由本函数宣布。

    Args:
        observation: 已归档的 BGP 邻居枚举观测。
        evidence: 该观测解释出的证据记录；必须全部指向同一条观测。

    Returns:
        派生结果；每个邻居条目一条关系，空列表返回空关系。

    Raises:
        ContractViolation: 观测或证据的 Case / 观测身份不一致，或邻居条目无法
            构造为合法的 BGP 邻居身份。
    """
    if not observation.case_id.strip():
        raise ContractViolation("CASE_REQUIRED: observed relations need a case id")
    source_ref = f"observation:{observation.observation_id}"
    if observation.status is not ObservationStatus.SUCCEEDED:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.OBSERVATION_NOT_SUCCEEDED,
                    detail=(
                        f"{observation.status.value}: "
                        f"{observation.error_code or 'no error code'}"
                    ),
                ),
            )
        )
    if observation.operation != READ_BGP_PEER_STATUS:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.NO_DERIVATION_RULE,
                    detail=(
                        f"BGP peer derivation cannot interpret "
                        f"{observation.operation!r}"
                    ),
                ),
            )
        )
    refs = tuple(record.evidence_id for record in evidence)
    if not refs:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.NO_EVIDENCE,
                    detail="the observation was not interpreted into evidence",
                ),
            )
        )
    foreign_cases = sorted(
        {record.case_id for record in evidence if record.case_id != observation.case_id}
    )
    if foreign_cases:
        raise ContractViolation(
            "CASE_MISMATCH: BGP peer relations need evidence from "
            f"{observation.case_id}, got {', '.join(foreign_cases)}"
        )
    foreign = sorted(
        {
            record.observation_id
            for record in evidence
            if record.observation_id != observation.observation_id
        }
    )
    if foreign:
        raise ContractViolation(
            "OBSERVATION_MISMATCH: BGP peer relations need evidence from "
            f"{observation.observation_id}, got {', '.join(foreign)}"
        )
    try:
        body = BgpPeerResponse.model_validate(observation.payload)
    except ValidationError as exc:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.MALFORMED_PEER_LISTING,
                    detail=_first_error(exc),
                ),
            )
        )
    anchor = evidence[0].version
    device = observation.device.strip().upper()
    relations: list[NetworkRelation] = []
    for ordinal, entry in enumerate(body.peers):
        relations.append(
            NetworkRelation(
                relation_id=(
                    f"relation:bgp-peer:{observation.observation_id}:{ordinal}"
                ),
                case_id=observation.case_id,
                kind=NetworkRelationKind.LOGICAL,
                relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
                source_object=_bgp_peer_endpoint(
                    device=device,
                    vrf=body.vrf,
                    afi_safi=body.scope_afi_safi,
                    peer=str(entry.peer),
                ),
                target_object=_device_endpoint(device),
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=refs,
                version_anchor=anchor,
            )
        )
    return RelationDerivation(relations=tuple(relations))


def relations_from_observation_evidence(
    observation: ObservationRecord,
    evidence: Sequence[EvidenceRecord],
) -> RelationDerivation:
    r"""按观测的操作类型选择派生规则；证据作为关系的来源引用。

    这是发现提交层使用的统一入口：

    - 执行失败 → `OBSERVATION_NOT_SUCCEEDED`，不派生关系；
    - 没有证据 → `NO_EVIDENCE`，不拿 `observation:<id>` 凑来源；
    - `READ_BGP_PEER_STATUS` → `BGP_PEER_ON_DEVICE`（见
      :func:`relations_from_bgp_peer_evidence`）；
    - 带规范化 `adjacencies` 载荷的观测 → 现有 `PHYSICAL_LINK` 规则
      （LLDP / 假观测共用）；
    - `READ_VRRP_STATUS` → `VRRP_INSTANCE_ON_INTERFACE`（见
      :func:`relations_from_vrrp_observation`）；
    - `READ_DEVICE_CONFIG` → `VLAN_CONFIGURED_ON_INTERFACE` 和
      `ROUTE_MAP_BOUND_TO_PEER`；
    - 其它操作 → `NO_DERIVATION_RULE` 缺口，不猜关系。

    缺口是留痕，不是“没有这条关系”的证明；空关系也不会产生负向结论。

    Args:
        observation: 已归档的观测。
        evidence: 该观测解释出的证据记录；可以为空。

    Returns:
        派生结果；`relations` 与 `gaps` 都可以为空。
    """
    source_ref = f"observation:{observation.observation_id}"
    if (
        observation.status is not ObservationStatus.SUCCEEDED
        and not observation.has_partial_normalization
    ):
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.OBSERVATION_NOT_SUCCEEDED,
                    detail=(
                        f"{observation.status.value}: "
                        f"{observation.error_code or 'no error code'}"
                    ),
                ),
            )
        )
    refs = tuple(record.evidence_id for record in evidence)
    if not refs:
        return RelationDerivation(
            gaps=(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.NO_EVIDENCE,
                    detail="the observation was not interpreted into evidence",
                ),
            )
        )
    if observation.operation == READ_BGP_PEER_STATUS:
        return relations_from_bgp_peer_evidence(observation, evidence)
    if ADJACENCY_PAYLOAD_KEY in observation.payload:
        return relations_from_observation(observation, source_refs=refs)
    if observation.operation == READ_VRRP_STATUS:
        return relations_from_vrrp_observation(observation, refs)
    if observation.operation == READ_DEVICE_CONFIG:
        vlan = relations_from_config_observation(observation, refs)
        return RelationDerivation(
            relations=(*vlan.relations, *_policy_bindings_from_config(observation, evidence)),
            gaps=vlan.gaps,
        )
    return RelationDerivation(
        gaps=(
            DerivationGap(
                source_ref=source_ref,
                reason=DerivationGapReason.NO_DERIVATION_RULE,
                detail=f"no relation derivation rule for {observation.operation!r}",
            ),
        )
    )


def _statement_pairs(
    text: str, known_devices: Collection[str]
) -> tuple[list[tuple[str, str]], DerivationGapReason | None, list[str]]:
    r"""把一条连接陈述解析成设备对。

    Returns:
        `(pairs, reason, devices)`：`reason` 为 `None` 时 `pairs` 非空；
        否则 `pairs` 为空，`devices` 是这条陈述里认出的设备（供缺口说明）。
    """
    mentions = _device_mentions(text, known_devices)
    devices = [name for _, name in mentions]
    if not devices:
        return [], DerivationGapReason.NO_KNOWN_ENDPOINT, devices
    if len(devices) == 1:
        return [], DerivationGapReason.SINGLE_ENDPOINT, devices
    if _CONNECTION_CUES.search(text) is None:
        return [], DerivationGapReason.NO_CONNECTIVITY_CLAIM, devices
    order = _ORDER_CUES.search(text)
    if order is not None:
        chain = [name for position, name in mentions if position < order.start()]
        pairs: list[tuple[str, str]] = list(zip(chain, chain[1:], strict=False))
        tail_pairs, _, _ = _statement_pairs(text[order.end() :], known_devices)
        pairs.extend(tail_pairs)
        if pairs:
            return _unique_pairs(pairs), None, devices
        return [], DerivationGapReason.AMBIGUOUS_ENDPOINT, devices
    if len(devices) == 2:
        return [(devices[0], devices[1])], None, devices
    split = _clause_pairs(text, known_devices)
    if split is not None:
        return split, None, devices
    return [], DerivationGapReason.AMBIGUOUS_ENDPOINT, devices


def _clause_pairs(
    text: str, known_devices: Collection[str]
) -> list[tuple[str, str]] | None:
    r"""把并列子句分别解析成设备对；任一子句解析不了就整体视为不明。

    只有“每条子句都能独立说清连接”时才采用拆分结果，否则宁可报
    `AMBIGUOUS_ENDPOINT`：

    ```text
    CE is connected to ISP, and ORIGIN is connected to SERVER   -> 两对
    CE, ISP, and ORIGIN are all connected                        -> 不明
    ```

    Returns:
        设备对；没有可拆分的子句，或任一子句解析失败时返回 ``None``。
    """
    clauses = [part for part in _CLAUSE_SEPARATORS.split(text) if part.strip()]
    if len(clauses) < 2:
        return None
    pairs: list[tuple[str, str]] = []
    for clause in clauses:
        clause_pairs, reason, _ = _statement_pairs(clause, known_devices)
        if reason is not None:
            return None
        pairs.extend(clause_pairs)
    return _unique_pairs(pairs)


def _device_mentions(text: str, known_devices: Collection[str]) -> list[tuple[int, str]]:
    r"""按字母边界匹配已知设备名，返回 `(位置, 规范设备名)`。

    连续重复的同一设备名只保留第一次：重复提及不改变“哪两台设备”。
    """
    names = sorted({device.upper() for device in known_devices}, key=len, reverse=True)
    if not names:
        return []
    pattern = re.compile(
        r"\b(?:" + "|".join(re.escape(name) for name in names) + r")\b", re.IGNORECASE
    )
    mentions: list[tuple[int, str]] = []
    for match in pattern.finditer(text):
        device = match.group(0).upper()
        if mentions and mentions[-1][1] == device:
            continue
        mentions.append((match.start(), device))
    return mentions


def _unique_pairs(pairs: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
    r"""同一条陈述内的重复设备对只保留一次（无向关系，A—B 与 B—A 等价）。"""
    seen: set[frozenset[str]] = set()
    unique: list[tuple[str, str]] = []
    for left, right in pairs:
        key = frozenset((left, right))
        if key in seen:
            continue
        seen.add(key)
        unique.append((left, right))
    return unique


def _device_endpoint(device: str) -> ObjectRef:
    r"""设备级端点：完整的 `DEVICE` 身份，不含任何接口键。"""
    return ObjectRef(object_type=ObjectType.DEVICE, identity={"device": device})


def _interface_endpoint(device: str, interface: str) -> ObjectRef:
    r"""接口级端点：`device` + `name`，来自观测的两端接口名。"""
    return ObjectRef(
        object_type=ObjectType.INTERFACE,
        identity={"device": device.strip().upper(), "name": interface.strip()},
    )


def unresolved_neighbor(ref: ObjectRef, observation: ObservationRecord) -> ObjectRef:
    """Keep a remote LLDP name scoped to the report that supplied it."""
    return ObjectRef(
        object_type=ref.object_type,
        identity={
            "reported_device": ref.identity.get("reported_device", ref.identity.get("device", "")),
            "name": ref.identity["name"],
            "reporter": observation.device.strip().upper(),
            "observation": observation.observation_id,
        },
    )


def _bgp_peer_endpoint(
    *, device: str, vrf: str, afi_safi: str, peer: str
) -> ObjectRef:
    r"""BGP 邻居端点：与 `BgpPeerIdentity` 相同的四元身份键。

    四个键都来自同一条观测：宿主设备来自请求/回显的设备上下文，VRF 与
    AFI/SAFI 来自回显确认的作用域，`peer` 来自邻居条目。少任何一个键都会
    让邻居身份无法与 L3 对象注册表对齐，因此这里不做“缺键也能凑一条边”的
    降级。
    """
    return ObjectRef(
        object_type=ObjectType.BGP_PEER,
        identity={
            "device": device.strip().upper(),
            "vrf": vrf.strip(),
            "afi_safi": afi_safi.strip(),
            "peer": peer.strip(),
        },
    )


def _observation_anchor(observation: ObservationRecord) -> VersionAnchor:
    r"""从观测载荷取版本锚点：观测时间总是保留，Epoch 缺失即该维度未知。

    不做“缺一个 Epoch 就不要锚点”的丢弃：那会把已知的观测时间也一起丢掉，
    让下游无法判断这条关系是“旧观测”还是“没有时间信息”。返回的锚点里
    `None` 只表示该维度未声明，`co_temporal()` 仍会因为缺少 Epoch 而拒绝
    跨记录组合。查询窗口与版本作用域一并与 `ObservationInterpreter` 保持
    一致，避免关系锚点与证据锚点同源不同形。
    """
    return VersionAnchor(
        config_epoch=_payload_epoch(observation, CONFIG_EPOCH_KEY),
        state_epoch=_payload_epoch(observation, STATE_EPOCH_KEY),
        observed_at=observation.collected_at,
        collection_started_at=observation.collection_started_at,
        collection_ended_at=observation.collection_ended_at,
        version_scope=observation_version_scope(observation),
    )


def _payload_epoch(observation: ObservationRecord, key: str) -> str | None:
    r"""取载荷中的一个 Epoch；非字符串、空白或缺失都归一为 `None`。"""
    value = observation.payload.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _first_error(exc: ValidationError) -> str:
    r"""取第一条校验错误，作为缺口说明；不把整份错误堆栈塞进 detail。"""
    errors = exc.errors()
    if not errors:
        return "invalid payload entry"
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    return f"{location}: {first.get('msg', 'invalid value')}".lstrip(": ")


__all__ = [
    "ADJACENCY_PAYLOAD_KEY",
    "CONFIG_EPOCH_KEY",
    "STATE_EPOCH_KEY",
    "DerivationGap",
    "DerivationGapReason",
    "ObservedAdjacency",
    "RelationDerivation",
    "relations_from_bgp_peer_evidence",
    "relations_from_config_observation",
    "relations_from_observation",
    "relations_from_observation_evidence",
    "relations_from_reported_context",
    "relations_from_vrrp_observation",
]
