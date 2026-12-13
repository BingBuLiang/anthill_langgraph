from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints

from anthill.case.records import DiagnosisGoal
from anthill.contracts.base import StrictModel
from anthill.evidence.epochs import ContextEpochs, EpochMatch
from anthill.evidence.excerpts import EvidenceSpan
from anthill.evidence.feedback import ReadFeedback
from anthill.evidence.observation_records import ArchiveStatus, NormalizationStatus, RawOutputRef
from anthill.evidence.records import Coverage, VersionAnchor
from anthill.evidence.status import EvidenceOrigin, ObservationStatus
from anthill.host.resources import BudgetResource
from anthill.host.scopes import ScopeReadiness
from anthill.host.scoping_records import ScopingResult
from anthill.knowledge.skill_material import KnowledgeSlice, SkillCatalogEntry, SkillLoadFeedback
from anthill.network.intent import NetworkIntent
from anthill.reasoning.records import Hypothesis
from anthill.topology.details import TopologyEdgeDetail
from anthill.topology.relations import ReferenceAssociations, TopologyNode

FocusRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ContextPackFocus(StrictModel):
    """显式对象线索；省略时由当前调查范围提供线索。"""

    object_hints: tuple[FocusRef, ...] = ()
    # 请求按证据 ID 投影**已提交**证据的明细（如被裁剪的 prefix-list 条目 /
    # route-map 序号）。只读已入库的 EvidenceRecord，绝不触发新的网络读取。
    evidence_detail_ids: tuple[FocusRef, ...] = ()
    topology_refs: tuple[FocusRef, ...] = ()
    observation_refs: tuple[FocusRef, ...] = ()
    max_items: int = Field(default=12, ge=1, le=100)
    evidence_max_items: int | None = Field(default=None, ge=1, le=100)


class PackTaskConstraints(StrictModel):
    revision: int
    readable_devices: tuple[str, ...]
    denied_read_devices: tuple[str, ...]
    excluded_fault_targets: tuple[str, ...]
    allowed_operations: tuple[str, ...]
    denied_operations: tuple[str, ...]
    allowed_config_sections: tuple[str, ...] = ()
    denied_config_sections: tuple[str, ...] = ()


class PackScope(StrictModel):
    scope_id: str
    revision: int
    readiness: ScopeReadiness
    readiness_detail: str
    observation_targets: tuple[str, ...]
    fault_search_targets: tuple[str, ...]
    frontier_targets: tuple[str, ...]
    protocol_domains: tuple[str, ...]


class PackTopology(StrictModel):
    nodes: tuple[TopologyNode, ...] = ()
    edges: tuple[TopologyEdgeDetail, ...] = ()
    omitted_nodes: int = 0
    omitted_edges: int = 0
    reference_associations: tuple[ReferenceAssociations, ...] = ()
    omitted_reference_associations: int = 0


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
    shared_source_evidence_count: int = 1
    """同一源观测派生的证据数量。"""


class EvidenceSourceGroup(StrictModel):
    """证据 Lineage 里一个“多证据共享同一源观测”的分组（INV-10 谱系去重）。"""

    observation_id: str
    evidence_count: int = Field(ge=2)
    evidence_ids: tuple[str, ...] = ()


class EvidenceLineage(StrictModel):
    """按源观测汇总采样次数。保留同源的不同事实，不推断不同来源相互独立。"""

    evidence_count: int = 0
    source_observation_count: int = 0
    shared_source_evidence_count: int = 0
    unique_source_evidence_count: int = 0
    known_shared_sources: tuple[EvidenceSourceGroup, ...] = ()
    independence_unknown: bool = True
    deduplication_note: str = ""


class CapabilitySummary(StrictModel):
    """任务允许提议的已注册能力，具体读取仍由 Host 准入。"""

    operation: str
    required_parameters: tuple[str, ...]
    parameters: dict[str, JsonValue] | None = None


class PackCapabilityTransparency(StrictModel):
    """区分可表达、适配器支持、策略允许与实际已观察的能力。"""

    model_expressible_relation_types: tuple[str, ...] = ()
    adapter_can_read_operations: tuple[str, ...] = ()
    policy_allowed_operations: tuple[str, ...] = ()
    observed_relation_types: tuple[str, ...] = ()
    observed_evidence_operations: tuple[str, ...] = ()


class HypothesisStateSummary(Hypothesis):
    """A projection of the current hypothesis and its record revisions."""

    mechanism_version: int = 1
    snapshot_version: int = 1
    first_revision: int = 0
    last_revision: int = 0
    revisions: tuple[int, ...] = ()


class EpistemicStateSummary(StrictModel):
    hypotheses: tuple[HypothesisStateSummary, ...] = ()


class ObservationSummary(StrictModel):
    observation_id: str
    device: str
    operation: str
    status: ObservationStatus
    command: str | None = None
    collected_at: datetime | None = None
    error_code: str | None = None
    raw_archive_status: ArchiveStatus | None = None
    raw_archive_error: str | None = None
    raw_output_refs: tuple[RawOutputRef, ...] = ()
    normalization_status: NormalizationStatus | None = None
    normalization_error: str | None = None
    truncated: bool = False
    epochs: ContextEpochs = ContextEpochs()


class ContextPack(StrictModel):
    """面向当前调查问题的快照，各部分沿用原有权威修订号。"""

    case_id: str
    diagnosis_goal: DiagnosisGoal
    question: str = ""
    inventory_devices: tuple[str, ...] = ()
    omitted_inventory_devices: int = 0
    device_platforms: dict[str, str] = {}
    device_capabilities: dict[str, dict[str, str]] = {}
    task_constraints: PackTaskConstraints
    investigation_scope: PackScope
    target_epochs: ContextEpochs
    topology: PackTopology
    network_intents: tuple[NetworkIntent, ...] = ()
    """用户报告与 Agent 推断不能升级为显式意图。"""
    evidence_summary: tuple[EvidenceSummary, ...]
    evidence_lineage: EvidenceLineage = EvidenceLineage()
    """同源证据只计一次采样。"""
    epistemic_state: EpistemicStateSummary = EpistemicStateSummary()
    """只投影已提交的认识。"""
    cognition_graph: dict[str, JsonValue] | None = None
    prior_verification_reports: list[dict[str, JsonValue]] = Field(default_factory=list)
    available_capabilities: tuple[CapabilitySummary, ...]
    capability_transparency: PackCapabilityTransparency = PackCapabilityTransparency()
    """L1 能力透明投影：区分模型可表达 / 适配器可读 / 策略允许 / 案例已观察到。"""
    budget_stage: Literal["INITIALIZATION", "VERIFICATION"]
    remaining_budget: dict[BudgetResource, int | None]
    read_feedback: ReadFeedback | None = None
    authorized_investigation: dict[str, JsonValue] = {}
    observation_summary: tuple[ObservationSummary, ...] = ()
    omitted_observations: int = 0
    scoping_result: ScopingResult | None = None
    retained_spans: tuple[EvidenceSpan, ...] = ()
    omitted_retained_spans: int = 0
    evidence_access_options: dict[str, JsonValue] = {}
    evidence_access_feedback: dict[str, JsonValue] | None = None
    skill_catalog: tuple[SkillCatalogEntry, ...] = ()
    omitted_skills: int = 0
    knowledge_slices: tuple[KnowledgeSlice, ...] = ()
    omitted_knowledge_slices: int = 0
    skill_feedback: SkillLoadFeedback | None = None
    omitted_evidence: int = 0
