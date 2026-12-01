"""交给诊断调用方的有界、可序列化上下文视图。"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, JsonValue, StringConstraints

from anthill.contracts.base import StrictModel
from anthill.contracts.case import DiagnosisGoal
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import ContextNeed
from anthill.contracts.discovery import DiscoveryIntent
from anthill.contracts.enums import (
    BudgetResource,
    EvidenceOrigin,
    EvidenceReadStatus,
    ObservationStatus,
)
from anthill.contracts.evidence import Coverage, VersionAnchor
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.explanation import ExplanationGraphSummary
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import EvidenceAssessment
from anthill.contracts.intent import NetworkIntent
from anthill.contracts.network import ReadRequest
from anthill.contracts.observations import ArchiveStatus, NormalizationStatus, RawOutputRef
from anthill.contracts.paths import PathGoal, PathResult
from anthill.contracts.relations import NetworkRelation
from anthill.contracts.scopes import CandidateDomainProposal, ScopeReadiness
from anthill.contracts.scoping import RelationApplicability, ScopingResult, StructuralRelationGroup

FocusRef = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ContextPackFocus(StrictModel):
    """显式对象线索或需求身份；省略时由当前调查范围提供线索。"""

    object_hints: tuple[FocusRef, ...] = ()
    need_ids: tuple[FocusRef, ...] = ()
    # 请求按证据 ID 投影**已提交**证据的明细（如被裁剪的 prefix-list 条目 /
    # route-map 序号）。只读已入库的 EvidenceRecord，绝不触发新的网络读取。
    evidence_detail_ids: tuple[FocusRef, ...] = ()
    relation_refs: tuple[FocusRef, ...] = ()
    max_items: int = Field(default=12, ge=1, le=100)
    evidence_max_items: int | None = Field(default=None, ge=1, le=100)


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
    candidate_domains: tuple[CandidateDomainProposal, ...]
    omitted_candidate_domains: int = 0


class RelationSummary(StrictModel):
    relation: NetworkRelation
    epoch_match: EpochMatch
    applicability: RelationApplicability | None = None


class PackNetworkContext(StrictModel):
    revision: int
    relevant_relations: tuple[RelationSummary, ...]
    omitted: int = 0
    relation_groups: tuple[StructuralRelationGroup, ...] = ()
    omitted_groups: int = 0
    omitted_relevant_conflict_groups: int = 0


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
    shared_source_evidence_count: int = 1
    r"""本次 Case 里与该证据共享同一源观测（`observation_id`）的证据条数，$\ge 1$。

    等于 1 表示该源观测只派生出这一条可见证据；大于 1 表示这条事实与其它
    派生记录**共享同一物理采样**（INV-10 谱系去重），不能被当作多次独立的
    交叉验证计权。
    """
    # P0-2 按需明细：命中了 `ContextPackFocus.evidence_detail_ids` 的已提交证据，
    # 在此投影其完整事实（不裁剪条目），且只读已入库记录、绝不触发网络读取。
    detail_requested: bool = False


class EvidenceSourceGroup(StrictModel):
    r"""证据 Lineage 里一个“多证据共享同一源观测”的分组（INV-10 谱系去重）。

    只对派生了**至少两条证据**的源观测建立分组；单证据独享源观测不进入本组。
    分组只说明“这些 `evidence_id` 来自同一次物理采样”，不下任何真值结论，
    也不断言这些派生证据语义相同——不能因为共享来源就删除语义不同的事实。

    Attributes:
        observation_id: 共享的源观测标识 $\mathrm{oid}$。
        evidence_count: 该源观测派生的证据条数（$\ge 2$）。
        evidence_ids: 该源观测派生的证据标识（有序展示，不保证全集）。
    """

    observation_id: str
    evidence_count: int = Field(ge=2)
    evidence_ids: tuple[str, ...] = ()


class EvidenceLineage(StrictModel):
    r"""面向 L4 的谱系去重视图：有多少条证据、来自多少次独立物理采样。

    **为什么不能只看 `evidence_count`**：同一次观测（一次物理回显）可以派生出
    多条 `EvidenceRecord`（§3.5）。在“多个独立证据交叉验证”的评估里，它们来自
    同一个 Source Observation，必须**按源去重**计权，否则会把同一次采样重复计数。
    本结构用 `ledger.source_observation_ids()` 反同源（INV-10）。

    **“不同源观测 ≠ 统计独立”**：本结构**不**断言不同 `observation_id` 之间
    互相独立。跨观测的独立性受同一设备/同一实验重复采集、版本相关性等因素影响，
    从 Lineage 本身无法确认；因此只要存在多于一个源观测，`independence_unknown`
    就是 `True`（保守标记）。Lineage 只能**确定性地指出同一源（已知非独立）**，
    不能把“来源不同”读成“足以独立交叉印证”。

    **不能因此删除事实**：一份证据记录一旦被观察到就不可删除；共享来源只影响
    “独立计权”，不影响“这条事实是否已观察”。本结构不改变任一 `EvidenceRecord`。

    Attributes:
        evidence_count: 参与统计的证据条数（当前 Case 的活跃证据）。
        source_observation_count: 去重后的源观测数（`source_observation_ids`）。
        shared_source_evidence_count: 归属多证据共享源观测的证据条数
            （**已知非独立**，重复计权前必须先去除）。
        unique_source_evidence_count: 独享源观测的证据条数（每条各对应一次
            物理采样，可作独立正向前提；不同源之间仍不自动视为统计独立）。
        known_shared_sources: 多证据共享源观测的分组明细（`evidence_count >= 2`）；
            单证据独享源观测不出现在这里。
        independence_unknown: 跨源观测的独立性是否无法确认的**保守标记**；
            当存在多于一个源观测时恒为 `True`（不同 `observation_id` 不等于
            统计独立）。`False` 仅当全部证据来自**同一个**源观测（此时没有
            需要评估“跨源独立性”的对子）。
        deduplication_note: 面向消费方的一句话提醒语义，例如提示
            “跨源观测独立性未知，勿把来源不同当作互相印证”。
    """

    evidence_count: int = 0
    source_observation_count: int = 0
    shared_source_evidence_count: int = 0
    unique_source_evidence_count: int = 0
    known_shared_sources: tuple[EvidenceSourceGroup, ...] = ()
    independence_unknown: bool = True
    deduplication_note: str = ""


class FindingSummary(StrictModel):
    claim: AtomicClaim
    finding: VerificationFinding
    epoch_match: EpochMatch
    unavailable_evidence_refs: tuple[str, ...] = ()


class HypothesisLineage(StrictModel):
    r"""面向 L4 的**单条假设级**谱系去重投影（Phase 2，经 E-C-H 引用聚合）。

    与 `ContextPack.evidence_lineage`（全 Case 级）不同，这里只统计**被该假设
    引用**的 Findings（`Hypothesis.finding_refs`）所依托的证据来源：

    \[
    H \xrightarrow{\texttt{finding\_refs}} F
    \xrightarrow{\texttt{evidence\_refs}} E
    \xrightarrow{\texttt{observation\_id}} \{\mathrm{oid}\}
    \]

    - 经 `ledger.source_observation_ids()` 反同源聚合（INV-10），只描述“多次
      独立物理采样”的**上界**：同源派生多条证据不得重复计权；
    - **不删除同源语义不同的事实**：`lineage` 只做计数，不改变任一
      `EvidenceRecord`（Phase 2 不变式 2）；
    - **缓存重放不新增物理采集**：同一缓存观测重放复用同一 `observation_id`，
      `source_observation_count` 不会因重放增长（Phase 2 不变式 3）；
    - **单一充分源不强制再采集**：`lineage` 本身不产生任何读取计划，消费方
      （L4 准入）据此判断“是否把共享来源误当独立交叉印证”，而不是据此要求
      补采（Phase 2 不变式 4）。
    """

    hypothesis_ref: str
    lineage: EvidenceLineage = EvidenceLineage()


class CapabilitySummary(StrictModel):
    """任务允许提议的已注册能力，具体读取仍由 Host 准入。"""

    operation: str
    discovery_intents: tuple[DiscoveryIntent, ...]
    required_parameters: tuple[str, ...]
    parameters: dict[str, JsonValue] | None = None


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


class SkillCatalogEntry(StrictModel):
    """Stage K1 bounded Skill catalog entry (metadata only, no body)."""

    skill_id: str
    version: str
    kind: Literal["vendor", "diagnostic"]
    summary: str
    topics: tuple[str, ...] = ()
    references: tuple[str, ...] = ()
    applicability_status: str
    related_capabilities: tuple[str, ...] = ()
    loaded_sections: tuple[str, ...] = ()


class KnowledgeSlice(StrictModel):
    """Stage K2/K3 bounded Skill instruction or reference slice.

    Strictly isolated from ObservationRecord, EvidenceSpan, EvidenceRecord, and Finding.
    """

    skill_id: str
    skill_version: str
    section_id: str
    source_ref: str
    content_digest: str
    applicability_status: str
    version_verified: bool = False
    content: str
    truncated: bool = False
    referenced_by_hypotheses: tuple[str, ...] = ()


class SkillLoadFeedback(StrictModel):
    """Feedback from the latest Host-reviewed Skill discovery/loading action."""

    status: Literal[
        "LOADED",
        "REUSED",
        "NOT_FOUND",
        "SECTION_NOT_FOUND",
        "PLATFORM_INAPPLICABLE",
        "BUDGET_EXHAUSTED",
        "CATALOG_SEARCHED",
        "IDENTITY_CONFLICT",
    ]
    skill_id: str | None = None
    section_id: str | None = None
    applicability_status: str | None = None
    message: str
    matching_skills: tuple[SkillCatalogEntry, ...] = ()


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


class HypothesisAssessmentAudit(StrictModel):
    r"""L4-P2 某次**已受理**的假设档位变更的确定性审计痕。

    宿主在受理 `DiagnosisTurn` 时，把该假设上一快照与本次快照做纯函数对比，
    记录“这轮档位为什么变了”的结构化证据（新增 Finding、声明冲突、声明解释档），
    并给出一条**不读语义**的判定 `note`：

    - `DOWNGRADE_CONFLICT_BACKED`：降档且本轮声明了至少一条冲突 Finding；
    - `DOWNGRADE_INSUFFICIENT_BACKED` / `DOWNGRADE_CONTRADICTED_BACKED`：降档但
      解释档位声明为 `INSUFFICIENT`/`CONTRADICTED`（机制不足/决定性反证）；
    - `DOWNGRADE_WITHOUT_CONFLICT_BACKING`：降档但既无冲突 Finding 也无
      `INSUFFICIENT`/`CONTRADICTED` 声明——收入审计而非拒绝（定位迁移式弱化也
      合法），由审计把“这次弱化的理由滞留在自由文本”这个问题显性化；
    - `PROMOTION_FRESH_EVIDENCE` / `PROMOTION_WITHOUT_FRESH_EVIDENCE`：升档
      是否伴随本轮新增 Finding。
    """

    revision: int
    previous_assessment: str | None = None
    assessment: str = ""
    finding_delta: tuple[str, ...] = ()
    supported_findings: tuple[str, ...] = ()
    conflicting_findings: tuple[str, ...] = ()
    explanation_status: str | None = None
    mechanism_changed: bool = False
    note: str = ""


class HypothesisBasis(StrictModel):
    meaning: FocusRef = Field(max_length=600)
    basis_ids: tuple[FocusRef, ...] = Field(
        default=(), max_length=8,
        description=(
            "Cite current delivered Evidence, Findings, retained spans with delivered content, or grounded Claim IDs from the reasoning graph. "
            "Each source keeps its original scope and authority. An observation ID resolves only "
            "when it has a unique current delivered Evidence record. Omit IDs for an untested lead."
        ),
    )


class HypothesisStateSummary(StrictModel):
    r"""L4-P1/P2 持久假设状态的**单条投影**（宿主侧累加，确定性、无 LLM 输入）。

    每次被受理的 `DiagnosisTurn` 都会 upsert 这条假设快照；`assessment`、
    `rationale`、`finding_refs`、`fault_targets`、`explanation_status`、
    `supported/conflicting_findings`、`unresolved_preconditions`、
    `most_specific_localization` 或 `alternative_to` 与上一轮不同时向
    `revisions` 追加一条，并生成一条确定性审计 `audits`（§5.4 档位变更的
    证据基础）。它给出 Case 级“这条假设现在什么状态、为何改档、依据哪些
    Finding”，是被轮内 `approved_turn` 之外可以跨轮引用的唯一事实来源。
    """

    investigation_priority: Literal["PRIMARY", "COMPETING", "DEPRIORITIZED"] | None = None
    ref: str
    assessment: str
    rationale: str = ""
    mechanism: str = ""
    finding_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    fault_targets: tuple[str, ...] = ()
    explanation_status: str | None = None
    supported_findings: tuple[str, ...] = ()
    conflicting_findings: tuple[str, ...] = ()
    unresolved_preconditions: tuple[str, ...] = ()
    necessary_unknown_refs: tuple[str, ...] = ()
    most_specific_localization: str | None = None
    alternative_to: tuple[str, ...] = ()
    evidence_assessment: EvidenceAssessment | None = None
    supports: tuple[HypothesisBasis, ...] = ()
    conflicts: tuple[HypothesisBasis, ...] = ()
    unavailable_assessment_basis: tuple[str, ...] = ()
    audits: tuple[HypothesisAssessmentAudit, ...] = ()
    first_revision: int = 0
    last_revision: int = 0
    revisions: tuple[int, ...] = ()


class CriticalUnknownResolution(StrictModel):
    r"""一次把该关键未知判为 `RESOLVED` 的验证决议（宿主侧记录）。

    只由 `VerificationReport`（答案是 ANSWERED/REUSED_RESULT 且引用该 CU 的
    Goal）写入：`revision` 是该决议发生时被受理的轮次（goal.diagnosis_revision），
    `question` 是决议发生时该 CU 的问题形态，`finding_refs` 是支撑该决议的
    终结 Finding。绝不由模型声明。
    """

    revision: int
    question: str = ""
    finding_refs: tuple[str, ...] = ()


class QuestionActionLink(StrictModel):
    action_ref: str
    question_id: str
    question_ref: str
    revision: int
    action: str


class QuestionInvestigationResult(StrictModel):
    link: QuestionActionLink
    outcome: Literal["EXECUTED", "REJECTED"]
    status: str
    error_code: str | None = None
    observation_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    span_refs: tuple[str, ...] = ()
    finding_refs: tuple[str, ...] = ()
    assessment_refs: tuple[str, ...] = ()
    requires_disposition: bool = False


class CriticalUnknownStateSummary(StrictModel):
    """Current question judgment plus a separately tracked formal obligation.

    The full view includes revision and formal resolution history. The GDA
    projection omits the histories while preserving the current question and basis.
    """

    ref: str
    question_id: str | None = None
    question: str
    questions: tuple[str, ...] = ()
    hypothesis_refs: tuple[str, ...] = ()
    investigation_value: str | None = None
    target_objects: tuple[str, ...] = ()
    disposition: Literal["OPEN", "ANSWERED", "DROPPED"] = "OPEN"
    disposition_reason: str | None = None
    answer: str | None = None
    answer_basis_refs: tuple[str, ...] = ()
    latest_investigation: QuestionInvestigationResult | None = None
    # Formal verification status; ordinary dispositions cannot discharge it.
    status: Literal["OPEN", "BLOCKED", "RESOLVED", "SUPERSEDED", "STALE"] = "OPEN"
    blocked_reason: str | None = None
    supersedes_ref: str | None = None
    superseded_by: str | None = None
    first_revision: int = 0
    last_revision: int = 0
    resolutions: tuple[CriticalUnknownResolution, ...] = ()


class EpistemicStateSummary(StrictModel):
    r"""L4-P1 Case 级持久认识状态投影（宿主侧确定性累加）。

    只包含经 `_review_turn` 受理的假设/未知，与经验证报告决议的解析——
    两个权威来源都不是模型自述。默认空元组。
    """

    hypotheses: tuple[HypothesisStateSummary, ...] = ()
    critical_unknowns: tuple[CriticalUnknownStateSummary, ...] = ()


class ReadFeedback(StrictModel):
    request: ReadRequest
    observation_id: str
    status: ObservationStatus
    evidence_status: EvidenceReadStatus
    coverage: Coverage | None = None
    evidence_refs: tuple[str, ...] = ()
    error_code: str | None = None
    capture_scope: dict[str, str | None] | None = None
    archived_stdout: dict[str, JsonValue] | None = None
    truncated: bool = False
    adapter_calls: int = Field(ge=0, le=1)
    physical_reads: int | None = Field(default=None, ge=0, le=1)
    omitted_evidence_refs: int = Field(default=0, ge=0)
    reused: bool = False


class ObservationSummary(StrictModel):
    observation_id: str
    device: str
    operation: str
    status: ObservationStatus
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
    capability_probe_issues: dict[str, str] = {}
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
    evidence_lineage: EvidenceLineage = EvidenceLineage()
    r"""谱系去重视图：同源观测派生多条证据不重复计权（INV-10 / §5.5）。

    由 `ledger.source_observation_ids()` 反同源；它只描述“独立物理采样的数量”，
    不断言跨源独立，也不删除任何语义不同的事实。归入 `evidence_summary` 一起
    交给 L4，使“多次独立交叉验证”的表述落到真实采样次数。
    """
    hypothesis_lineage: tuple[HypothesisLineage, ...] = ()
    r"""**假设级**谱系去重投影（Phase 2，经 E-C-H 引用聚合）。

    L4 提出 Hypothesis 后，按 `finding_refs → findings → evidence_refs →
    observation_id` 聚合每一条假设所依托的源观测；只描述“该假设的支撑来自
    多少次独立物理采样”，不删除同源语义不同的事实，不因重放新增物理采集，
    也不据此强制再采集。默认空元组（尚未提出假设或未投影）。
    """
    epistemic_state: EpistemicStateSummary = EpistemicStateSummary()
    r"""L4-P1 Case 级持久认识状态（宿主侧确定性累加投影）。

    假设与关键未知的跨轮状态（当前档位、修订历史、决议记录），由受理的
    `DiagnosisTurn` 与已提交验证报告确定性推导；模型不声明自己的生命周期。
    默认空——尚未提出假设或构造方未注入时为零投影。
    """
    finding_summary: tuple[FindingSummary, ...]
    available_capabilities: tuple[CapabilitySummary, ...]
    capability_transparency: PackCapabilityTransparency = PackCapabilityTransparency()
    """L1 能力透明投影：区分模型可表达 / 适配器可读 / 策略允许 / 案例已观察到。"""
    budget_stage: Literal["DISCOVERY", "VERIFICATION"]
    remaining_budget: dict[BudgetResource, int]
    discovery_feedback: DiscoveryFeedback | None = None
    read_feedback: ReadFeedback | None = None
    question_result: QuestionInvestigationResult | None = None
    authorized_investigation: dict[str, JsonValue] = {}
    observation_summary: tuple[ObservationSummary, ...] = ()
    omitted_observations: int = 0
    reasoning_graph: ExplanationGraphSummary | None = None
    scoping_result: ScopingResult | None = None
    path_result: PathResult | None = None
    prior_path_goals: tuple[PathGoal, ...] = ()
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
    omitted_findings: int = 0
