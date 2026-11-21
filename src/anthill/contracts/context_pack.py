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


class ContextPack(StrictModel):
    """面向当前调查问题的快照，各部分沿用原有权威修订号。"""

    case_id: str
    diagnosis_goal: DiagnosisGoal
    task_constraints: PackTaskConstraints
    investigation_scope: PackScope
    target_epochs: ContextEpochs
    network_context: PackNetworkContext
    context_needs: PackContextNeeds
    evidence_summary: tuple[EvidenceSummary, ...]
    finding_summary: tuple[FindingSummary, ...]
    available_capabilities: tuple[CapabilitySummary, ...]
    budget_stage: Literal["DISCOVERY", "VERIFICATION"]
    remaining_budget: dict[BudgetResource, int]
    discovery_feedback: DiscoveryFeedback | None = None
    omitted_evidence: int = 0
    omitted_findings: int = 0
