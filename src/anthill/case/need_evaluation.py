r"""P2-C2 Context Need Evaluation：判断现有上下文是否足以回答一条需求。

**评估与提交分开**

```text
ContextNeed + NetworkContextView + Evidence Ledger + 目标版本
        │  evaluate_context_need()      # 只读，不改任何记录
        ▼
ContextNeedAssessment (SUFFICIENT / PARTIAL / INSUFFICIENT)
        │  resolve_need_if_sufficient() # Host 决定是否提交
        ▼
CaseContext (RESOLVED + resolution_refs)
```

评估本身**不**调用 `resolve_context_need()`，也不改 `ContextNeed.status`。三个结果
是“这一次评估的结论”，不是新的生命周期状态：

\[
\text{SUFFICIENT}\Rightarrow\text{可以回答},\qquad
\text{PARTIAL}\Rightarrow\text{有关联但不足以回答},\qquad
\text{INSUFFICIENT}\Rightarrow\text{没有可用上下文}.
\]

**为什么不能按关系类型直接匹配**

需求问的是“这两台 VRRP 实例之间的二层关系是什么”，而视图里恰好有一条
`VRRP_INSTANCE_ON_INTERFACE`——这条关系与问题相关，却显然没有回答问题。把
“相关”当“充分”，等于用一条边宣布一个需要多条事实才能成立的结论。因此评估分三步：

1. **找相关关系**：按需求类型限定可用关系类型，并按对象线索匹配端点；
2. **筛适用关系**：检查来源是否具备回答网络状态的资格，检查版本是否与目标一致；
3. **判断是否充分**：只有“来源可担责 + 身份具体 + 有可信证据 + 关系类型足以回答
   这个问题”时才返回 `SUFFICIENT`。

**三条保守规则**

1. **报告不是观测**：`USER_REPORTED` / `LAB_DECLARED` / `AGENT_PROPOSED` 的关系
   只能让评估停在 `PARTIAL`。它们回答“谁说过什么”，不回答“网络现在是什么状态”。
   只有当需求本身就是“用户报告了什么”时，报告来源才可能足够——当前没有这种需求
   类型，因此本模块不提供该通道。
2. **关系记录 ID 不是证据**：`NetworkRelation.relation_id` 是视图里的投影身份，
   不能写进 `resolution_refs`。`supporting_refs` 只接受 Evidence Ledger 中真实存在、
   属于同一 Case、且当前有效的 `evidence_id`。一条关系的 `source_refs` 如果只是
   `observation:<oid>` 而没有对应证据记录，就只能算 `PARTIAL`。
3. **版本未知不当作通配**：目标上下文给出 Epoch 时，关系锚点与证据锚点都必须
   具有同一 Epoch；缺失或不同即视为不适用。未给出目标 Epoch 时，本模块**只从单条
   关系取证**，不做跨关系组合，因此不声称“这些关系同时成立”——需要跨设备时钟模型
   的推断仍不可确认。

**回答条件先于来源检查**

“哪一类材料能回答这条需求”不能由 `ContextNeedKind` 直接决定，也不能由“找到一条
相关关系”推断出来。本模块因此把回答条件显式化为 `NeedAnswerRequirement`：

\[
\operatorname{Sufficient}(n,\mathcal E)=
\mathrm{AnswerMatchesNeed}\land\mathrm{SourceAdmissible}\land\mathrm{ContextApplicable}.
\]

需求类型只决定**去哪找**，回答条件决定**找到什么才算数**：

| 需求类型 | 可回答的材料 | 第一版是否给出确定性条件 |
| --- | --- | --- |
| `OBJECT_IDENTITY` | 设备目录，或端点身份完整的观测关系 | 是 |
| `PHYSICAL_ADJACENCY` | 端点接口身份完整的 `PHYSICAL_LINK` | 是 |
| `LOGICAL_RELATION` | `VRRP_INSTANCE_ON_INTERFACE`、`BGP_PEER_*` | 是 |
| `CONFIG_DEPENDENCY` | `ROUTE_MAP_BOUND_TO_PEER` | 是 |
| `PROTOCOL_CONTEXT` | 需要实例运行状态，关系视图不携带 | **否** |
| `INTENT_CLARIFICATION` | 需要用户设计意图，当前没有该来源 | **否** |

`resolve_answer_requirement()` 返回 `None` 的需求**一律停在 `PARTIAL`**，理由记
`NO_DETERMINISTIC_ANSWER_CRITERION`。这不是缺陷，而是刻意保留：把“还没有判定标准”
的问题交给 Scoping / General Diagnosis 决定是否值得继续查，好过为了让状态好看而
临时写一条类型匹配规则。

**同一类型的两种问法：存在性与枚举**

`LOGICAL_RELATION` 默认按**枚举**解释：只给设备线索时，问的是“这台设备有哪些
BGP 邻居”，单条见证不能证明清单完整，因此要求证据覆盖 `COMPLETE`。

“先找到一条邻居线索”是另一个问题，判据更弱：需求携带
`answer_target=BGP_PEER_LEAD` 时，只要有一条身份完整、来源可担责、有活动证据的
`BGP_PEER_ON_DEVICE` 就可以回答。两种问法共用同一份关系与证据，差别只在充分性：

| 问法 | 一条正向见证 | 空清单 |
| --- | --- | --- |
| `BGP_PEER_LEAD`（存在性） | 足够 | 不足以回答，也不能断言“没有” |
| 默认（枚举） | 只有覆盖 `COMPLETE` 时足够 | 只能说明本次没列出，仍不是负向证明 |

**对象身份可以由设备目录回答**

“实验环境里哪台设备是 CE”不需要先产生一条网络关系。`AttestedInventory` 携带来源
引用，满足三条条件即可回答：

1. 需求的对象线索全部落在同一条设备身份上（`{CE}` 可以，`{CE, eth1}` 不行）；
2. 目录来源可担责（实验设备目录是 Host 核定的工件，不是模型推测）；
3. 目标版本没有和目录的部署标识冲突。

回答时写进 `resolution_refs` 的是目录的 `source_ref`，不是任何关系记录身份。
若需求问的是更细的对象（接口、实例），目录不参与：它只覆盖设备级身份。

**第一版支持的场景**

- `OBJECT_IDENTITY`：设备目录，或任意类型、两端身份完整的观测关系；
- `PHYSICAL_ADJACENCY`：只接受 `PHYSICAL_LINK`，`REPORTED_CONNECTIVITY` 只算相关；
- `LOGICAL_RELATION`：`VRRP_INSTANCE_ON_INTERFACE`、`BGP_PEER_CONFIGURED` 与
  `BGP_PEER_ON_DEVICE`。BGP 枚举关系必须匹配全部对象线索；指定邻居地址时可用
  单条正向见证，只给出设备等作用域线索时则要求枚举覆盖为 `COMPLETE`——除非需求
  带 `answer_target=BGP_PEER_LEAD`，此时明确只要求“有一条邻居线索”；
- `CONFIG_DEPENDENCY`：`ROUTE_MAP_BOUND_TO_PEER`；
- `PROTOCOL_CONTEXT`：任意关系都相关，但没有确定性条件——关系不携带实例运行状态；
- `INTENT_CLARIFICATION`：没有确定性条件——没有设计意图来源。

BGP 枚举的完整性限于证据所覆盖的设备、VRF 和地址族。视图登记的是正向关系，
空回显的负向证明由能力的 `COMPLETE + CLOSED_WORLD` 规则处理。

**本模块不做的事**

- 不发现对象、不发起查询、不调用 Gateway；
- 不把 `PARTIAL` 升级成 `BLOCKED`：缺上下文不等于没有合法下一步；
- 不修改范围、不增补候选域、不生成假设。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from anthill.case.context import resolve_context_need
from anthill.case.inventory import AttestedInventory
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedKind
from anthill.contracts.enums import CoverageCompleteness
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvidenceRecord, VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.contracts.scopes import NeedAnswerTarget
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.context import NetworkContextView
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.verification.objects import validate_object


class NeedCoverage(StrEnum):
    r"""一次评估的结论；不是需求的生命周期状态。

    | 取值 | 含义 | Host 的行为 |
    | --- | --- | --- |
    | `SUFFICIENT` | 当前可信上下文足以回答这条需求 | 可以提交 `resolve_context_need()` |
    | `PARTIAL` | 找到相关信息，但不足以回答完整问题 | 保持 `PENDING` / `ACTIVE` |
    | `INSUFFICIENT` | 当前没有能够回答问题的上下文 | 保持未决，必要时等待发现 |

    `PARTIAL` 与 `INSUFFICIENT` 都**不**等于 `BLOCKED`：缺上下文只说明还需要发现，
    直到授权、能力或预算确认走不通，才应标记阻塞（P3）。
    """

    SUFFICIENT = "SUFFICIENT"
    PARTIAL = "PARTIAL"
    INSUFFICIENT = "INSUFFICIENT"


class AssessmentReason(StrEnum):
    r"""为什么得到这个评估结果；用于审计与展示，不参与状态机。

    Attributes:
        COVERED: 找到适用且有证据的上下文，可以回答。
        NO_RELEVANT_CONTEXT: 视图里没有与需求对象线索相关的关系。
        CONTEXT_NOT_DECISIVE: 有关联信息，但该类型的关系不足以回答这个问题。
        INCOMPLETE_COVERAGE: 找到了对应 BGP 邻居，但证据覆盖不足以回答枚举需求。
        SOURCE_NOT_EVIDENCE: 关系来源是报告 / 设计声明 / 模型推测，不能回答网络状态。
        IDENTITY_INCOMPLETE: 关系端点仍是选择器，无法确认它指哪个具体对象。
        VERSION_UNKNOWN: 目标版本已给出，但关系或证据缺少对应 Epoch。
        VERSION_MISMATCH: 关系或证据的 Epoch 与目标版本不一致。
        NO_DETERMINISTIC_ANSWER_CRITERION: 该类需求还没有确定性回答条件
            （例如需要运行状态或设计意图），只能交给下游判断。
    """

    COVERED = "COVERED"
    NO_RELEVANT_CONTEXT = "NO_RELEVANT_CONTEXT"
    CONTEXT_NOT_DECISIVE = "CONTEXT_NOT_DECISIVE"
    INCOMPLETE_COVERAGE = "INCOMPLETE_COVERAGE"
    SOURCE_NOT_EVIDENCE = "SOURCE_NOT_EVIDENCE"
    IDENTITY_INCOMPLETE = "IDENTITY_INCOMPLETE"
    VERSION_UNKNOWN = "VERSION_UNKNOWN"
    VERSION_MISMATCH = "VERSION_MISMATCH"
    NO_DETERMINISTIC_ANSWER_CRITERION = "NO_DETERMINISTIC_ANSWER_CRITERION"


@dataclass(frozen=True, slots=True)
class NeedEvaluationContext:
    r"""评估时固定的目标版本。

    只保留版本维度：时间窗口与 Checker 版本属于 Claim 验证，不参与“上下文够不够”
    的判断。两个 Epoch 为 `None` 表示**未指定版本约束**，此时本模块只从单条关系
    取证，不组合跨关系结论；它不是“与所有版本兼容”。

    Attributes:
        config_epoch: 目标配置版本；`None` 表示未指定。
        state_epoch: 目标运行状态版本；`None` 表示未指定。
    """

    config_epoch: str | None = None
    state_epoch: str | None = None

    @property
    def constrained(self) -> bool:
        """是否给出了任一版本约束；只影响适用性检查，不改变评估流程。"""
        return self.config_epoch is not None or self.state_epoch is not None


@dataclass(frozen=True, slots=True)
class ContextNeedAssessment:
    r"""一次 Context Need 评估的结果。

    **它不是需求状态**

    评估结果可以被丢弃、重算或对同一需求产生多次；需求状态只在 Host 调用
    `resolve_need_if_sufficient()` 时前进一次。

    Attributes:
        need_id: 被评估的需求身份。
        kind: 需求类型；用于核对评估与需求一致。
        coverage: 本次评估的结论。
        reason: 结论的依据类别。
        supporting_refs: 可以写进 `resolution_refs` 的 Evidence 身份；
            只包含 Ledger 中真实存在的证据，绝不包含关系记录身份。
        considered_relation_ids: 本次考虑过的关系记录身份；只是审计信息，
            不能当作证据使用。
        detail: 供人工复核的一句话说明。
    """

    need_id: str
    kind: ContextNeedKind
    coverage: NeedCoverage
    reason: AssessmentReason
    supporting_refs: tuple[str, ...] = ()
    considered_relation_ids: tuple[str, ...] = ()
    detail: str = ""

    @property
    def sufficient(self) -> bool:
        r"""是否足以回答：$\text{coverage}=\mathrm{SUFFICIENT}$。"""
        return self.coverage is NeedCoverage.SUFFICIENT


_TYPE_RELEVANCE: dict[ContextNeedKind, frozenset[NetworkRelationType]] = {
    ContextNeedKind.OBJECT_IDENTITY: frozenset(NetworkRelationType),
    ContextNeedKind.PHYSICAL_ADJACENCY: frozenset(
        {
            NetworkRelationType.PHYSICAL_LINK, NetworkRelationType.REPORTED_CONNECTIVITY,
            NetworkRelationType.NEIGHBOR_REPORTED,
        }
    ),
    ContextNeedKind.LOGICAL_RELATION: frozenset(
        {
            NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
            NetworkRelationType.BGP_PEER_CONFIGURED,
            NetworkRelationType.BGP_PEER_ON_DEVICE,
        }
    ),
    ContextNeedKind.CONFIG_DEPENDENCY: frozenset(
        {NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER}
    ),
    ContextNeedKind.PROTOCOL_CONTEXT: frozenset(NetworkRelationType),
    ContextNeedKind.INTENT_CLARIFICATION: frozenset(),
}
r"""每类需求可以看哪些关系类型；空集合表示关系视图无法提供相关材料。"""

_STATE_BEARING = frozenset(
    {RelationOrigin.OBSERVATION_DERIVED, RelationOrigin.CHECKER_DERIVED}
)
r"""可以支撑“网络现在是什么状态”的来源。

报告、实验声明与模型推测分别回答“谁说过”“设计是什么”“模型认为”，
都不能替代观测。
"""


@dataclass(frozen=True, slots=True)
class NeedAnswerRequirement:
    r"""一条需求的回答条件 $(\mathcal R_\kappa,\mathrm{inv},\mathrm{state})$。

    需求类型只说明“问的是哪一类缺口”，不说明“什么材料能回答”。回答条件把两者
    分开，避免后面为了新工具反复改判定分支：

    \[
    \operatorname{Decisive}(n)=\{r\in\mathcal R_\kappa\},
    \qquad
    \operatorname{CatalogOK}(n)=\mathrm{inv}.
    \]

    其中 $\mathcal R_\kappa$ 是足以回答该类需求的关系类型集合，$\mathrm{inv}$
    表示设备目录能否独立回答。

    **为什么“相关”与“决定性”必须分开**

    `PHYSICAL_ADJACENCY` 需要的是接口级物理邻接；`REPORTED_CONNECTIVITY` 与它
    相关（都谈连接），但报告来自用户叙述，不能证明当前链路存在。把两者放进同一个
    集合，等于用“用户说过”回答“现在是不是这样”。

    Attributes:
        kind: 需求类型。
        relation_types: 足以回答该类需求的关系类型；空集合表示关系视图不能回答。
        accepts_inventory: 设备目录能否独立回答（只对设备级身份成立）。
        requires_state_bearing: 关系是否必须来自观测 / 检查器；为 `False` 时
            报告类关系也算合法材料（当前没有这种需求类型）。
        rationale: 一句话说明这条条件的边界，供展示与审计。
    """

    kind: ContextNeedKind
    relation_types: frozenset[NetworkRelationType]
    accepts_inventory: bool
    requires_state_bearing: bool
    rationale: str


_ANSWER_REQUIREMENTS: dict[ContextNeedKind, NeedAnswerRequirement | None] = {
    ContextNeedKind.OBJECT_IDENTITY: NeedAnswerRequirement(
        kind=ContextNeedKind.OBJECT_IDENTITY,
        relation_types=frozenset(NetworkRelationType),
        accepts_inventory=True,
        requires_state_bearing=True,
        rationale=(
            "device identity can come from the attested inventory or from an "
            "observed relation with complete endpoints"
        ),
    ),
    ContextNeedKind.PHYSICAL_ADJACENCY: NeedAnswerRequirement(
        kind=ContextNeedKind.PHYSICAL_ADJACENCY,
        relation_types=frozenset({NetworkRelationType.PHYSICAL_LINK}),
        accepts_inventory=False,
        requires_state_bearing=True,
        rationale="only an observed interface-level link proves adjacency",
    ),
    ContextNeedKind.LOGICAL_RELATION: NeedAnswerRequirement(
        kind=ContextNeedKind.LOGICAL_RELATION,
        relation_types=frozenset(
            {
                NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
                NetworkRelationType.BGP_PEER_CONFIGURED,
                NetworkRelationType.BGP_PEER_ON_DEVICE,
            }
        ),
        accepts_inventory=False,
        requires_state_bearing=True,
        rationale=(
            "an instance binding, a configured peer, or a peer listed on a device "
            "is itself the logical relation asked for"
        ),
    ),
    ContextNeedKind.CONFIG_DEPENDENCY: NeedAnswerRequirement(
        kind=ContextNeedKind.CONFIG_DEPENDENCY,
        relation_types=frozenset({NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER}),
        accepts_inventory=False,
        requires_state_bearing=True,
        rationale="a resolved config reference answers which object a policy binds to",
    ),
    ContextNeedKind.PROTOCOL_CONTEXT: None,
    ContextNeedKind.INTENT_CLARIFICATION: None,
}
r"""每类需求的回答条件；`None` 表示第一版还没有确定性条件。"""


@dataclass(frozen=True, slots=True)
class NeedAnswerTargetCriterion:
    r"""一条**具名回答目标**的固定判据。

    `ContextNeedKind` 决定“去哪找”，具名目标决定“找到什么才算数”。每个目标在
    这里写死三件事，而不是让提议方传关系类型集合：

    - 哪些关系类型可以回答（`relation_types`）；
    - 是否要求枚举覆盖完整（`requires_complete_enumeration`）；
    - 一句话说明边界（`rationale`），供展示与审计。

    Attributes:
        target: 对应的封闭枚举值。
        relation_types: 足以回答该目标的关系类型。
        requires_complete_enumeration: 为 `True` 时只接受 `COMPLETE` 覆盖的
            证据；为 `False` 时一条可信正向见证即可（空结果仍不是负向证明）。
        rationale: 边界说明。
    """

    target: NeedAnswerTarget
    relation_types: frozenset[NetworkRelationType]
    requires_complete_enumeration: bool
    rationale: str


_ANSWER_TARGETS: dict[NeedAnswerTarget, NeedAnswerTargetCriterion] = {
    NeedAnswerTarget.BGP_PEER_LEAD: NeedAnswerTargetCriterion(
        target=NeedAnswerTarget.BGP_PEER_LEAD,
        relation_types=frozenset({NetworkRelationType.BGP_PEER_ON_DEVICE}),
        requires_complete_enumeration=False,
        rationale=(
            "one observed, fully identified BGP peer on the named device is a usable "
            "lead; it does not claim the listing is complete or the session is up"
        ),
    ),
}
r"""具名回答目标 → 判据。新增一种问题必须在这里新增一条判据。"""


def resolve_answer_requirement(need: ContextNeed) -> NeedAnswerRequirement | None:
    r"""取得这条需求的回答条件；没有确定性条件时返回 `None`。

    返回 `None` **不**意味着“无法回答”，而是“本模块不能自动裁决”。调用方应保留
    需求未决，把已找到的相关材料交给 Scoping / General Diagnosis。

    Args:
        need: 待回答的需求。

    Returns:
        回答条件；`PROTOCOL_CONTEXT` 与 `INTENT_CLARIFICATION` 当前返回 `None`。
    """
    return _ANSWER_REQUIREMENTS[need.kind]


def evaluate_context_need(
    need: ContextNeed,
    *,
    network_view: NetworkContextView,
    ledger: InMemoryEvidenceLedger,
    inventory: AttestedInventory | None = None,
    context: NeedEvaluationContext | None = None,
) -> ContextNeedAssessment:
    r"""评估一条需求是否已被当前上下文回答；**只读**。

    步骤：

    1. 先取回答条件；没有确定性条件的需求直接停在 `PARTIAL`
       （`NO_DETERMINISTIC_ANSWER_CRITERION`）；
    2. 若该条件允许设备目录，先试目录：对象线索必须全部落在同一条设备身份上，
       且版本不与部署标识冲突；
    3. 再按需求类型取相关关系，用 `related_object_hints` 匹配端点身份值
       （大小写不敏感、精确匹配，不做别名归一化）；
    4. 逐条检查版本适用性（关系锚点与目标 Epoch）与来源资格；
    5. 只有找到“适用 + 来源可担责 + 两端身份完整 + 至少一条真实 Evidence”的
       **决定性**关系才返回 `SUFFICIENT`，并把那批 `evidence_id` 放进
       `supporting_refs`；
    6. 否则返回 `PARTIAL` 或 `INSUFFICIENT`，并说明原因。

    Args:
        need: 待评估的需求。
        network_view: 当前局部网络关系视图 $\widehat T_t$；它只提供相关关系，
            不提供证据身份。
        ledger: 证据账本 $\mathcal E_t$；`supporting_refs` 只从中取活动证据。
        inventory: Host 核定的设备目录；它只回答设备级身份，不参与其它需求。
        context: 目标版本；省略表示不指定版本约束。

    Returns:
        评估结果；不修改需求、视图、账本或任何其它记录。

    Raises:
        ContractViolation: 视图与需求不属于同一 Case（`CASE_MISMATCH`）。
    """
    if need.case_id != network_view.case_id:
        raise ContractViolation(
            f"CASE_MISMATCH: need {need.need_id} belongs to {need.case_id}, "
            f"view belongs to {network_view.case_id}"
        )
    target = context or NeedEvaluationContext()
    requirement = resolve_answer_requirement(need)
    if requirement is None:
        return ContextNeedAssessment(
            need_id=need.need_id,
            kind=need.kind,
            coverage=NeedCoverage.PARTIAL,
            reason=AssessmentReason.NO_DETERMINISTIC_ANSWER_CRITERION,
            detail=(
                f"a {need.kind.value} need has no deterministic answer criterion yet; "
                "keep it open for scoping or general diagnosis"
            ),
        )
    criterion = _answer_target_criterion(need)
    if criterion is not None:
        # 具名目标只收窄“哪些关系能回答”，不改变来源、身份与版本要求。
        requirement = replace(requirement, relation_types=criterion.relation_types)

    answered_by_inventory = _inventory_answer(need, requirement, inventory, target)
    if answered_by_inventory is not None:
        return answered_by_inventory

    active = {record.evidence_id: record for record in ledger.active_for_case(need.case_id)}

    candidates = _relevant_relations(need, network_view)
    if not candidates:
        return ContextNeedAssessment(
            need_id=need.need_id,
            kind=need.kind,
            coverage=NeedCoverage.INSUFFICIENT,
            reason=AssessmentReason.NO_RELEVANT_CONTEXT,
            detail="no relation in the local view mentions the objects this need asks about",
        )

    decisive = requirement.relation_types
    hints = {hint.casefold() for hint in need.related_object_hints}
    incomplete_coverage = False
    for relation in candidates:
        if relation.relation_type not in decisive:
            continue
        version_issue = _version_issue(relation.version_anchor, target)
        if version_issue is not None:
            continue
        if requirement.requires_state_bearing and relation.origin not in _STATE_BEARING:
            continue
        if not (_specific(relation.source_object) and _specific(relation.target_object)):
            continue
        refs = _supporting_evidence(relation, active, target)
        if not refs:
            continue
        if relation.relation_type is NetworkRelationType.BGP_PEER_ON_DEVICE:
            if not hints or not hints <= _identity_values(relation):
                continue
            peer = relation.source_object.identity["peer"]
            if _requires_complete_listing(need, hints, peer):
                refs = tuple(
                    ref
                    for ref in refs
                    if active[ref].coverage.completeness is CoverageCompleteness.COMPLETE
                )
                if not refs:
                    incomplete_coverage = True
                    continue
        return ContextNeedAssessment(
            need_id=need.need_id,
            kind=need.kind,
            coverage=NeedCoverage.SUFFICIENT,
            reason=AssessmentReason.COVERED,
            supporting_refs=refs,
            considered_relation_ids=tuple(
                candidate.relation_id for candidate in candidates
            ),
            detail=(
                f"{relation.relation_type.value} is applicable and backed by "
                f"{len(refs)} active evidence record(s)"
            ),
        )

    reason = (
        AssessmentReason.INCOMPLETE_COVERAGE
        if incomplete_coverage
        else _partial_reason(candidates, active, target)
    )
    return ContextNeedAssessment(
        need_id=need.need_id,
        kind=need.kind,
        coverage=NeedCoverage.PARTIAL,
        reason=reason,
        considered_relation_ids=tuple(candidate.relation_id for candidate in candidates),
        detail=_partial_detail(need.kind, reason, len(candidates)),
    )


def resolve_need_if_sufficient(
    context: CaseContext, assessment: ContextNeedAssessment
) -> CaseContext:
    r"""只有评估为 `SUFFICIENT` 时才提交 `RESOLVED`；否则原样返回。

    这是评估与生命周期之间**唯一**的连接点：`evaluate_context_need()` 不写状态，
    本函数才可能写。提交前核对需求身份与类型，避免把一条需求的评估结果应用到
    另一条需求上。

    Args:
        context: 当前 Case Context。
        assessment: 针对某条需求的评估结果。

    Returns:
        新版本 Case Context；不足以回答时返回输入本身（版本不变）。

    Raises:
        ContractViolation: 需求未知或类型与评估不一致
            （`CONTEXT_NEED_ASSESSMENT_MISMATCH`）；证据引用与既有答案冲突时由
            `resolve_context_need()` 抛出 `CONTEXT_NEED_ANSWER_CONFLICT`。
    """
    if not assessment.sufficient:
        return context
    need = context.need(assessment.need_id)
    if need is None or need.kind is not assessment.kind:
        raise ContractViolation(
            f"CONTEXT_NEED_ASSESSMENT_MISMATCH: {assessment.need_id} is "
            f"{need.kind.value if need is not None else 'unknown'}, "
            f"assessment is {assessment.kind.value}"
        )
    return resolve_context_need(
        context, assessment.need_id, resolution_refs=assessment.supporting_refs
    )


# ------------------------------------------------------------------ internals


def _answer_target_criterion(need: ContextNeed) -> NeedAnswerTargetCriterion | None:
    r"""取这条需求的具名回答目标判据；`answer_target=None` 时返回 `None`。

    返回 `None` 表示“沿用需求类型的默认条件”，不是“任何材料都算”。枚举是封闭的，
    因此这里不需要兜底分支：新增取值必须同时新增判据，否则导入期就会失败。
    """
    if need.answer_target is None:
        return None
    return _ANSWER_TARGETS[need.answer_target]


def _requires_complete_listing(
    need: ContextNeed, hints: Collection[str], peer: str
) -> bool:
    r"""`BGP_PEER_ON_DEVICE` 能否只凭一条见证回答这条需求。

    两条来源不同的规则，顺序不能颠倒：

    1. **具名目标优先**：`BGP_PEER_LEAD` 明确只要求“有一条线索”，因此即使线索
       里只有设备名、没有邻居地址，一条可信见证也足够；
    2. **默认按枚举语义**：`LOGICAL_RELATION` 没点名邻居时，问的是“有哪些邻居”，
       单条见证不能证明清单完整，必须要求 `COMPLETE` 覆盖。

    点名了邻居地址时，默认规则本来就不要求穷举：一条正向见证已经回答了
    “这个邻居在不在”。
    """
    criterion = _answer_target_criterion(need)
    if criterion is not None:
        return criterion.requires_complete_enumeration
    return need.kind is ContextNeedKind.LOGICAL_RELATION and peer.casefold() not in hints


def _inventory_answer(
    need: ContextNeed,
    requirement: NeedAnswerRequirement,
    inventory: AttestedInventory | None,
    target: NeedEvaluationContext,
) -> ContextNeedAssessment | None:
    r"""设备目录能否直接回答这条需求；不能判断时返回 `None`（交给关系通路）。

    **三条准入条件**

    1. 该需求类型允许目录作答（只有设备级身份成立）；
    2. 需求的对象线索**全部**落在同一条设备身份上：

       \[
       \emptyset\neq\operatorname{hints}\subseteq\{\mathrm{device}\}.
       \]

       线索为空说明不了问的是哪台设备；线索多出一个 `eth1` 说明问的是接口，
       目录不覆盖。
    3. 目标版本与目录的部署标识不冲突（目录没有状态版本，因此只比较配置维度）。

    版本冲突时返回 `PARTIAL` 而不是 `None`：目录确实匹配到了对象，只是版本不适用，
    静默退回关系通路会把原因丢掉。
    """
    if not requirement.accepts_inventory or inventory is None:
        return None
    hints = {hint.casefold() for hint in need.related_object_hints}
    if not hints:
        return None
    matched = [device for device in sorted(inventory.devices) if device.casefold() in hints]
    if len(matched) != 1:
        return None
    device = matched[0]
    if hints != {device.casefold()}:
        # 线索里还有别的键（例如接口名）：这是更细的对象，目录不回答。
        return None

    issue = _inventory_version_issue(inventory, target)
    if issue is not None:
        return ContextNeedAssessment(
            need_id=need.need_id,
            kind=need.kind,
            coverage=NeedCoverage.PARTIAL,
            reason=issue,
            detail=(
                f"inventory {inventory.source_ref} identifies {device} but is not "
                f"applicable to the target version ({issue.value})"
            ),
        )
    return ContextNeedAssessment(
        need_id=need.need_id,
        kind=need.kind,
        coverage=NeedCoverage.SUFFICIENT,
        reason=AssessmentReason.COVERED,
        supporting_refs=(inventory.source_ref,),
        detail=(
            f"{device} is a device in lab {inventory.lab_name} according to "
            f"{inventory.source_ref}"
        ),
    )


def _inventory_version_issue(
    inventory: AttestedInventory, target: NeedEvaluationContext
) -> AssessmentReason | None:
    r"""目录的部署标识是否适用于目标配置版本。

    目录没有运行状态维度，因此只比较 `config_epoch`：设备是“哪次部署里的设备”
    与配置版本同源，而“现在是否 UP”与它无关。
    """
    expected = target.config_epoch
    if expected is None:
        return None
    if inventory.config_epoch is None:
        return AssessmentReason.VERSION_UNKNOWN
    if inventory.config_epoch != expected:
        return AssessmentReason.VERSION_MISMATCH
    return None


def _relevant_relations(
    need: ContextNeed, view: NetworkContextView
) -> tuple[NetworkRelation, ...]:
    r"""按类型与对象线索挑出相关关系；线索只做精确值匹配。"""
    allowed = _TYPE_RELEVANCE[need.kind]
    hints = {hint.casefold() for hint in need.related_object_hints}
    relevant: list[NetworkRelation] = []
    for relation in view.relations:
        if relation.relation_type not in allowed:
            continue
        if hints and not hints & _identity_values(relation):
            continue
        relevant.append(relation)
    return tuple(relevant)


def _identity_values(relation: NetworkRelation) -> frozenset[str]:
    r"""关系两端身份值的规范化集合；不补键，也不做别名归一化。"""
    values = {
        value.casefold()
        for endpoint in (relation.source_object, relation.target_object)
        for value in endpoint.identity.values()
    }
    return frozenset(values)


def _version_issue(
    anchor: VersionAnchor | None, target: NeedEvaluationContext
) -> AssessmentReason | None:
    r"""关系锚点是否适用于目标版本；`None` 表示没有版本冲突。

    未给出任何目标 Epoch 时不做版本筛选（`relationship=True` 时只影响单条关系，
    不产生跨关系组合）。给出目标 Epoch 时，缺失与不等都算不适用：

    \[
    \nu^{target}\neq\bot\ \land\ (\nu^{anchor}=\bot\ \lor\ \nu^{anchor}\neq\nu^{target})
    \;\Rightarrow\;\text{not applicable}.
    \]
    """
    if not target.constrained:
        return None
    if anchor is None:
        return AssessmentReason.VERSION_UNKNOWN
    for expected, actual in (
        (target.config_epoch, anchor.config_epoch),
        (target.state_epoch, anchor.state_epoch),
    ):
        if expected is None:
            continue
        if actual is None:
            return AssessmentReason.VERSION_UNKNOWN
        if actual != expected:
            return AssessmentReason.VERSION_MISMATCH
    return None


def _supporting_evidence(
    relation: NetworkRelation,
    active: dict[str, EvidenceRecord],
    target: NeedEvaluationContext,
) -> tuple[str, ...]:
    r"""从关系的来源引用里挑出真实、有效、版本适用的 Evidence 身份。

    关系记录身份不参与：`relation_id` 是视图投影，不是可信材料。
    """
    refs: list[str] = []
    for ref in relation.source_refs:
        record = active.get(ref)
        if record is None or (
            relation.relation_type is NetworkRelationType.PHYSICAL_LINK
            and record.capability == READ_LLDP_NEIGHBORS
        ):
            continue
        if _version_issue(record.version, target) is not None:
            continue
        if ref not in refs:
            refs.append(ref)
    return tuple(refs)


def _specific(ref: ObjectRef) -> bool:
    r"""端点是否具有完整对象身份；缺键的引用只是选择器。"""
    try:
        validate_object(ref)
    except ContractViolation:
        return False
    return True


def _partial_reason(
    candidates: Sequence[NetworkRelation],
    active: dict[str, EvidenceRecord],
    target: NeedEvaluationContext,
) -> AssessmentReason:
    r"""选择最能解释“为什么还不够”的原因；版本问题优先于来源问题。"""
    version_reasons = [
        reason
        for reason in (
            _version_issue(relation.version_anchor, target)
            for relation in candidates
        )
        if reason is not None
    ]
    if AssessmentReason.VERSION_MISMATCH in version_reasons:
        return AssessmentReason.VERSION_MISMATCH
    if AssessmentReason.VERSION_UNKNOWN in version_reasons:
        return AssessmentReason.VERSION_UNKNOWN
    if any(relation.origin not in _STATE_BEARING for relation in candidates):
        return AssessmentReason.SOURCE_NOT_EVIDENCE
    if any(
        not (_specific(relation.source_object) and _specific(relation.target_object))
        for relation in candidates
    ):
        return AssessmentReason.IDENTITY_INCOMPLETE
    if any(not _supporting_evidence(relation, active, target) for relation in candidates):
        return AssessmentReason.SOURCE_NOT_EVIDENCE
    return AssessmentReason.CONTEXT_NOT_DECISIVE


def _partial_detail(
    kind: ContextNeedKind, reason: AssessmentReason, candidate_count: int
) -> str:
    return (
        f"{candidate_count} relevant relation(s); none can answer a "
        f"{kind.value} need ({reason.value})"
    )


__all__ = [
    "AssessmentReason",
    "ContextNeedAssessment",
    "NeedAnswerRequirement",
    "NeedCoverage",
    "NeedEvaluationContext",
    "evaluate_context_need",
    "resolve_answer_requirement",
    "resolve_need_if_sufficient",
]
