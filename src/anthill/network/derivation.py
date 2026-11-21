r"""P2-B3 关系派生：从 $\eta$ 与观测记录得到可追溯的局部网络上下文。

**两类输入，两种来源**

| 输入 | 来源 | `origin` | 版本锚点 |
| --- | --- | --- | --- |
| `ReportedContextItem`（只扫 `TOPOLOGY_HINT`） | 用户报告上下文 $\eta$ | `USER_REPORTED` | 无 |
| `ObservationRecord` | 设备只读观测 | `OBSERVATION_DERIVED` | 载荷中的 config / state Epoch |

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
| `MALFORMED_ADJACENCY` | 载荷条目无法解析 | 解析失败不能静默丢成“没有这条边” |

**设备级陈述只能得到不完整对象身份**

用户说“CE 与 ISP 相连”，没有说哪个接口。因此派生的端点只带 `device` 键：

\[
\operatorname{dom}(\iota)=\{\mathrm{device}\}\subsetneq K_{\mathrm{INTERFACE}} .
\]

这不是“猜一个接口”，而是把身份缺口留在记录里。接口级观测（`device` + `name`）
会得到**另一个语义键**，两条记录因此不会被合并成“同一条边”：

\[
\text{fuzzy}(u,v)\neq_{\mathrm{key}}\text{specific}(u,v).
\]

下游若需要精确邻接，必须继续收集接口身份，不能拿设备级记录顶替。

**观测的边界**

- 观测执行失败（超时 / 权限拒绝 / 不支持）不产生关系，也不产生“不存在”；
- 条目解析失败逐条留痕，不静默丢弃；
- 载荷明确给出空邻接列表时派生结果为空——空结果不是负向证明，视图本身也
  没有 `absent()`（见 `anthill.network.context` 的“不推断不存在”）。

**当前载荷格式**

`adjacencies` 键下是规范化邻接条目（`ObservedAdjacency`），可附带
`config_epoch` / `state_epoch`。这是**测试夹具用的规范化格式**，不是已注册的
Gateway 能力：真实 LLDP / VLAN / VRRP 读取属于后续能力扩展，本模块不声称
任何设备支持这种载荷。

**预留**

- 接口级 $\eta$ 解析（“CE 的 eth1 与 ISP 的 eth1 相连”）暂未实现：当前只保留
  设备级记录，不按相邻文本猜接口归属；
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
from anthill.contracts.enums import ObjectType, ObservationStatus
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.evidence.observations import ObservationRecord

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
    """

    NO_KNOWN_ENDPOINT = "NO_KNOWN_ENDPOINT"
    SINGLE_ENDPOINT = "SINGLE_ENDPOINT"
    AMBIGUOUS_ENDPOINT = "AMBIGUOUS_ENDPOINT"
    NO_CONNECTIVITY_CLAIM = "NO_CONNECTIVITY_CLAIM"
    OBSERVATION_NOT_SUCCEEDED = "OBSERVATION_NOT_SUCCEEDED"
    MALFORMED_ADJACENCY = "MALFORMED_ADJACENCY"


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
                    kind=NetworkRelationKind.PHYSICAL,
                    relation_type=NetworkRelationType.PHYSICAL_LINK,
                    source_object=_device_endpoint(left),
                    target_object=_device_endpoint(right),
                    origin=RelationOrigin.USER_REPORTED,
                    source_refs=(source_ref,),
                )
            )
    return RelationDerivation(relations=tuple(relations), gaps=tuple(gaps))


def relations_from_observation(observation: ObservationRecord) -> RelationDerivation:
    r"""从一条观测记录派生 `OBSERVATION_DERIVED` 关系。

    **执行状态先于内容**

    只有 `SUCCEEDED` 的观测才可能携带邻接数据。超时、权限拒绝、失败与不支持
    都是执行层结果：

    \[
    \text{status}\neq\mathrm{SUCCEEDED}\;\Rightarrow\;
    \text{no relation, and no absence proof}.
    \]

    **版本锚点**

    载荷同时给出 `config_epoch` 与 `state_epoch` 时，用 `collected_at` 组成
    `VersionAnchor`；缺任意一个就不给锚点——半锚点会被误认为“版本已知”，
    而 `co_temporal()` 要求两个 Epoch 都存在。

    **记录身份**

    `relation:observation:<observation_id>:<i>`：观测记录不可变，因此同一条观测
    重放会得到相同的记录身份，`register_relations()` 视为幂等；不同观测即使描述
    同一条邻接，也会各自留下记录（语义键相同，来源不同）。

    Args:
        observation: 已归档的观测记录。

    Returns:
        派生结果；失败观测只产出缺口，空邻接列表只产出空关系。

    Raises:
        ContractViolation: 观测的 `case_id` 为空白（`CASE_REQUIRED`）。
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
    for ordinal, entry in enumerate(entries):
        try:
            adjacency = ObservedAdjacency.model_validate(entry)
            relation = NetworkRelation(
                relation_id=f"relation:observation:{observation.observation_id}:{ordinal}",
                case_id=observation.case_id,
                kind=NetworkRelationKind.PHYSICAL,
                relation_type=NetworkRelationType.PHYSICAL_LINK,
                source_object=_interface_endpoint(
                    adjacency.local_device, adjacency.local_interface
                ),
                target_object=_interface_endpoint(
                    adjacency.remote_device, adjacency.remote_interface
                ),
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=(source_ref,),
                version_anchor=anchor,
            )
        except ValidationError as exc:
            gaps.append(
                DerivationGap(
                    source_ref=source_ref,
                    reason=DerivationGapReason.MALFORMED_ADJACENCY,
                    detail=f"{ADJACENCY_PAYLOAD_KEY}[{ordinal}]: {_first_error(exc)}",
                )
            )
            continue
        relations.append(relation)
    return RelationDerivation(relations=tuple(relations), gaps=tuple(gaps))


# ------------------------------------------------------------------ internals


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
    r"""设备级端点：只带 `device` 键，接口身份留作缺口。"""
    return ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": device})


def _interface_endpoint(device: str, interface: str) -> ObjectRef:
    r"""接口级端点：`device` + `name`，来自观测的两端接口名。"""
    return ObjectRef(
        object_type=ObjectType.INTERFACE,
        identity={"device": device.strip().upper(), "name": interface.strip()},
    )


def _observation_anchor(observation: ObservationRecord) -> VersionAnchor | None:
    r"""从观测载荷取版本锚点；两个 Epoch 缺一即视为未知版本。"""
    config_epoch = observation.payload.get(CONFIG_EPOCH_KEY)
    state_epoch = observation.payload.get(STATE_EPOCH_KEY)
    if not isinstance(config_epoch, str) or not config_epoch.strip():
        return None
    if not isinstance(state_epoch, str) or not state_epoch.strip():
        return None
    return VersionAnchor(
        config_epoch=config_epoch,
        state_epoch=state_epoch,
        observed_at=observation.collected_at,
    )


def _first_error(exc: ValidationError) -> str:
    r"""取第一条校验错误，作为缺口说明；不把整份错误堆栈塞进 detail。"""
    errors = exc.errors()
    if not errors:
        return "invalid adjacency entry"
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
    "relations_from_observation",
    "relations_from_reported_context",
]
