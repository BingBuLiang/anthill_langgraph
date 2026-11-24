"""交给诊断调用方的有界、可序列化上下文视图。"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints

from anthill.contracts.base import StrictModel
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import ContextNeed
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import BudgetResource, EvidenceOrigin
from anthill.contracts.evidence import Coverage, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.intent import NetworkIntent
from anthill.contracts.relations import NetworkRelation
from anthill.contracts.scopes import CandidateDomainProposal, ScopeReadiness

FocusRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ContextPackFocus(StrictModel):
    """显式对象线索或需求身份；省略时由当前调查范围提供线索。"""

    object_hints: tuple[FocusRef, ...] = ()
    need_ids: tuple[FocusRef, ...] = ()
    max_items: int = Field(default=12, ge=1, le=100)


class ContextEpochs(StrictModel):
    """调用方关注的配置和运行状态版本。"""

    config_epoch: str | None = None
    state_epoch: str | None = None


class EpochMatch(StrEnum):
    MATCH = "MATCH"
    MISMATCH = "MISMATCH"
    UNKNOWN = "UNKNOWN"


class PackTaskConstraints(StrictModel):
    revision: int
    readable_devices: tuple[str, ...]
    denied_read_devices: tuple[str, ...]
    excluded_fault_targets: tuple[str, ...]
    allowed_operations: tuple[str, ...]
    denied_operations: tuple[str, ...]


class PackScope(StrictModel):
    scope_id: str
    revision: int
    readiness: ScopeReadiness
    readiness_detail: str
    observation_targets: tuple[str, ...]
    fault_search_targets: tuple[str, ...]
    frontier_targets: tuple[str, ...]
    protocol_domains: tuple[str, ...]
    candidate_domains: tuple[CandidateDomainProposal, ...]
    omitted_candidate_domains: int = 0


class RelationSummary(StrictModel):
    relation: NetworkRelation
    epoch_match: EpochMatch


class PackNetworkContext(StrictModel):
    revision: int
    relevant_relations: tuple[RelationSummary, ...]
    omitted: int = 0


class PackContextNeeds(StrictModel):
    revision: int
    open: tuple[ContextNeed, ...] = ()
    resolved: tuple[ContextNeed, ...] = ()
    blocked: tuple[ContextNeed, ...] = ()
    omitted: int = 0


class EvidenceSummary(StrictModel):
    evidence_id: str
    observation_id: str
    subject_key: str
    origin: EvidenceOrigin
    coverage: Coverage
    version: VersionAnchor
    epoch_match: EpochMatch
    active: bool
    parser_version: str
    semantic_model_version: str | None
    fact: dict[str, JsonValue]
    omitted_fact_items: int = 0


class FindingSummary(StrictModel):
    claim: AtomicClaim
    finding: VerificationFinding
    epoch_match: EpochMatch
    unavailable_evidence_refs: tuple[str, ...] = ()


class CapabilitySummary(StrictModel):
    """任务允许提议的已注册能力，具体读取仍由 Host 准入。"""

    operation: str
    discovery_intents: tuple[DiscoveryIntent, ...]
    required_parameters: tuple[str, ...]


class PackGap(StrictModel):
    need_id: str
    code: str
    detail: str
    source_ref: str | None = None


class DiscoveryFeedback(StrictModel):
    """本轮变化；引用指向同一份 Pack 中的关系、证据或需求摘要。"""

    round_number: int
    reads: int
    scope_changed: bool
    new_evidence_refs: tuple[str, ...] = ()
    new_relation_refs: tuple[str, ...] = ()
    changed_need_ids: tuple[str, ...] = ()
    resolved_need_ids: tuple[str, ...] = ()
    remaining_gaps: tuple[PackGap, ...] = ()


class PackForensicLead(StrictModel):
    r"""面向辅助 Agent 的一条主动取证线索（协议知识投影）。

    它只描述“这一协议域可以主动看什么”，不执行任何判定：`object_types` /
    `relation_types` 用名称给出语义面（可被 Agent 拿去对能力与关系视图），
    不携带工具操作，也不携带证据。
    """

    question: str
    object_types: tuple[str, ...] = ()
    relation_types: tuple[str, ...] = ()
    rationale: str


class PackProtocolKnowledge(StrictModel):
    r"""范围已确立协议域的结构化知识投影（供辅助 Agent 直接消费）。

    只投影**已登记**的协议域；未登记协议域的空缺由 `protocol_domains` 表达为
    “知识不足”，而不是伪造一份知识或声称“协议不存在”。

    Attributes:
        domain: 协议域规范标识（``"bgp"`` 等）。
        name: 人类可读名称。
        version: 该知识条目的语义版本。
        description: 语义面说明。
        object_types / operations / relation_types: 与该协议域相关的登记项名称。
        candidate_domains: 已确立协议域时的候选机制方向 `(方向, 理由)`。
        forensic_leads: 面向 Agent 的主动取证线索。
        source: 知识来源。
    """

    domain: str
    name: str
    version: str
    description: str
    object_types: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    relation_types: tuple[str, ...] = ()
    candidate_domains: tuple[tuple[str, str], ...] = ()
    forensic_leads: tuple[PackForensicLead, ...] = ()
    source: str = ""


class PackCapabilityTransparency(StrictModel):
    r"""L1 能力透明投影：四个互相独立的面（P0-3）。

    目的是把“模型能表达”与“适配器能读”“策略允许”“本 Case 已观察到”四个
    维度分开，避免看到空缺就当成“网络上不存在”。

    - `model_expressible_relation_types`：知识语义模型**能表达**的关系类型
      （固定于 `RELATION_SPECS`）。模型能表达 ≠ 适配器能采集：例如 VRRP 关系
      模型可表达，但当前注册表没有 VRRP 采集操作。
    - `adapter_can_read_operations`：注册表中**适配器真正可读**的操作集合。
    - `policy_allowed_operations`：策略允许 **且** 适配器可读的操作
      （`allowed_operations ∩ 适配器可读 − denied`）；这是模型被允许请求的集合。
    - `observed_relation_types`：本 Case 网络视图里**实际观察到**的关系类型。
    - `observed_evidence_operations`：本 Case 已有证据**实际由**哪些操作产出。

    某类型/操作不在 `observed_*` 里，只表示“本 Case 尚未观察到”，不等于
    “网络中不存在”。模型的任何请求都需要落到 `policy_allowed_operations`；
    请求未注册操作由读取授权层以 `UnsupportedCapability` 拒绝，请求被拒操作
    以 `PermissionDenied` 拒绝，两者都不是“查询结果为空”。
    """

    model_expressible_relation_types: tuple[str, ...] = ()
    adapter_can_read_operations: tuple[str, ...] = ()
    policy_allowed_operations: tuple[str, ...] = ()
    observed_relation_types: tuple[str, ...] = ()
    observed_evidence_operations: tuple[str, ...] = ()


class ContextPack(StrictModel):
    """面向当前调查问题的快照，各部分沿用原有权威修订号。"""

    case_id: str
    diagnosis_goal: DiagnosisGoal
    task_constraints: PackTaskConstraints
    investigation_scope: PackScope
    target_epochs: ContextEpochs
    network_context: PackNetworkContext
    context_needs: PackContextNeeds
    protocol_knowledge: tuple[PackProtocolKnowledge, ...] = ()
    r"""范围已确立协议域的结构化知识投影（供辅助 Agent 消费）。

    `protocol_domains` 只给名字，这份知识给语义面：相关对象 / 观测 / 关系、
    值得优先调查的机制方向、以及可以主动看什么的取证线索。它的版本与来源
    随条目记录，使“改了协议知识”可审计；未登记协议域不在这里伪造条目。
    """
    network_intents: tuple[NetworkIntent, ...] = ()
    r"""$\widehat I_t$：网络意图的分层记录（$\eta$ 的投影，永不写回 $K^{\mathrm{core}}$）。

    `EXPLICIT` 仅来自可信来源；用户报告与 Agent 推断恒为 `INFERRED` / `UNKNOWN`。
    """
    evidence_summary: tuple[EvidenceSummary, ...]
    finding_summary: tuple[FindingSummary, ...]
    available_capabilities: tuple[CapabilitySummary, ...]
    capability_transparency: PackCapabilityTransparency = PackCapabilityTransparency()
    """L1 能力透明投影：区分模型可表达 / 适配器可读 / 策略允许 / 案例已观察到。"""
    budget_stage: Literal["DISCOVERY", "VERIFICATION"]
    remaining_budget: dict[BudgetResource, int]
    discovery_feedback: DiscoveryFeedback | None = None
    omitted_evidence: int = 0
    omitted_findings: int = 0
