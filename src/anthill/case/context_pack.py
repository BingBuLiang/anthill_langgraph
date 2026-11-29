"""从已提交的 Case 材料构造 General Diagnosis 所需的上下文与发现反馈。"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.discovery import (
    DiscoveryExecution,
    DiscoveryIncrement,
    DiscoveryPass,
    DiscoverySkip,
)
from anthill.case.discovery_progress import DiscoveryProgress
from anthill.case.intent import derive_network_intents
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim, ObjectRef
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedStatus
from anthill.contracts.context_pack import (
    CapabilitySummary,
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    DiscoveryFeedback,
    EpochMatch,
    EvidenceLineage,
    EvidenceSourceGroup,
    EvidenceSummary,
    FindingSummary,
    HypothesisLineage,
    KnowledgeSlice,
    ObservationSummary,
    PackCapabilityTransparency,
    PackContextNeeds,
    PackForensicLead,
    PackGap,
    PackNetworkContext,
    PackProtocolKnowledge,
    PackScope,
    PackTaskConstraints,
    ReadFeedback,
    RelationSummary,
    SkillCatalogEntry,
    SkillLoadFeedback,
)
from anthill.contracts.enums import ObservationStatus, TruthValue
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RELATION_SPECS, NetworkRelationType, RelationOrigin
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import CandidateDisposition, PremiseStatus, RelationApplicability
from anthill.evidence.ledger import source_observation_ids
from anthill.knowledge import knowledge_for_domains
from anthill.network.capabilities import CapabilityRegistry, ReadCapability, capability_parameters
from anthill.network.context import NetworkContextView
from anthill.network.relation_projection import (
    ProjectedGroup,
    RelationProjection,
    project_relations,
    summarize_group,
)

# P0-2 按需明细的条目上限：比默认 `limit` 更宽，但仍是有界投影，绝不整块塞进 Pack。
EVIDENCE_DETAIL_LIMIT = 200


class ContextPackEvidence(Protocol):
    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]: ...

    def get(self, evidence_id: str) -> EvidenceRecord | None: ...


@dataclass(frozen=True, slots=True)
class RecoveredDiscoveryFeedback:
    """Projection inputs available even when the discovery round did not finish."""

    case_id: str
    round_number: int
    progress: DiscoveryProgress
    executions: tuple[DiscoveryExecution, ...]
    increments: tuple[DiscoveryIncrement, ...]
    skips: tuple[DiscoverySkip, ...]
    deferred: tuple[str, ...]
    resolved_need_ids: tuple[str, ...]

    @property
    def reads(self) -> int:
        return len(self.executions)


def build_context_pack(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    context: CaseContext,
    network_view: NetworkContextView,
    ledger: ContextPackEvidence,
    capabilities: CapabilityRegistry,
    budget: BudgetLedger,
    budget_stage: Literal["DISCOVERY", "VERIFICATION"],
    epochs: ContextEpochs | None = None,
    focus: ContextPackFocus | None = None,
    discovery: DiscoveryPass | RecoveredDiscoveryFeedback | None = None,
    findings: Sequence[tuple[AtomicClaim, VerificationFinding]] = (),
    hypotheses: Mapping[str, Sequence[str]] | None = None,
    read_feedback: ReadFeedback | None = None,
    observations: Sequence[ObservationRecord] = (),
    relation_projection: RelationProjection | None = None,
    skill_catalog: tuple[SkillCatalogEntry, ...] = (),
    omitted_skills: int = 0,
    knowledge_slices: tuple[KnowledgeSlice, ...] = (),
    omitted_knowledge_slices: int = 0,
    skill_feedback: SkillLoadFeedback | None = None,
    retained_spans: Sequence[EvidenceSpan] = (),
) -> ContextPack:
    """只读投影同一个 Case 的已提交状态，并用对象线索和条目上限控制材料范围。

    默认沿用活动范围和报告对象线索。调用方可指定需求身份或确切对象线索来提取
    更窄的视图。已有版本、来源和覆盖声明原样保留；Epoch 匹配只用于提示时效。
    可见 Finding 携带裁决时的逐证据原因，投影不会为历史记录重新生成原因。

    **协议无关**：证据事实里哪些字段可见、列表怎么裁剪、哪些标识可用于相关性
    匹配，全部由产出该事实的能力（`ReadCapability.summarize_fact`）决定。
    本模块只按 `EvidenceRecord.capability` 分派，新增协议不需要改这里；
    找不到能力时退化为不依赖协议的安全摘要。
    """
    if not scope.case_id == context.case_id == network_view.case_id == case.case_id:
        raise ContractViolation("CASE_MISMATCH: context pack inputs belong to different cases")
    if scope.task_contract_revision != case.task.revision:
        raise ContractViolation("TASK_REVISION_MISMATCH: context pack scope has a different task")
    if read_feedback is not None and read_feedback.request.case_id != case.case_id:
        raise ContractViolation("READ_FEEDBACK_CASE_MISMATCH")
    if discovery is not None and discovery.case_id != case.case_id:
        raise ContractViolation("DISCOVERY_SNAPSHOT_MISMATCH: feedback belongs to another Case")
    if isinstance(discovery, DiscoveryPass) and (
        discovery.context != context
        or discovery.network_view != network_view
        or (discovery.scope is not None and discovery.scope != scope)
    ):
        raise ContractViolation("DISCOVERY_SNAPSHOT_MISMATCH: feedback needs its committed state")

    target = epochs or ContextEpochs()
    selection = focus or ContextPackFocus()
    limit = selection.max_items
    selected_needs, hints = _select_needs(case, scope, context, selection, discovery)
    needs = selected_needs[:limit]
    context_needs = PackContextNeeds(
        revision=context.revision,
        open=tuple(
            need
            for need in needs
            if need.status
            in (
                ContextNeedStatus.PENDING,
                ContextNeedStatus.ACTIVE,
            )
        ),
        resolved=tuple(need for need in needs if need.status is ContextNeedStatus.RESOLVED),
        blocked=tuple(need for need in needs if need.status is ContextNeedStatus.BLOCKED),
        omitted=len(selected_needs) - len(needs),
    )

    active = {record.evidence_id: record for record in ledger.active_for_case(case.case_id)}
    detail_ids = {ref for ref in selection.evidence_detail_ids if ref in active}
    unknown_detail = set(selection.evidence_detail_ids) - detail_ids
    if unknown_detail:
        # P0-2 按需明细只针对**已入库**证据：引用未知/未提交的 evidence_id 是
        # 宿主侧错误，显式拒绝而不是悄悄忽略（明细不应触发任何网络读取）。
        raise ContractViolation(
            "UNKNOWN_EVIDENCE_DETAIL: " + ", ".join(sorted(unknown_detail))
        )
    new_relations = set(() if discovery is None else discovery.progress.new_relation_refs)
    requested_relations = set(selection.relation_refs)
    recent_read_refs = set(read_feedback.evidence_refs) if read_feedback else set()
    projection = relation_projection or project_relations(
        view=network_view, results=(), spans=(),
        observations=observations, ledger=ledger, capabilities=capabilities, epochs=target,
        findings=findings, invalidations=getattr(ledger, "invalidations", None),
    )
    selected_groups = _select_relation_groups(
        projection, hints, requested_relations, recent_read_refs, new_relations,
    )
    visible_groups = selected_groups[:limit]
    relation_summaries: list[RelationSummary] = []
    for group in visible_groups:
        if group.summary.conflicting_relation_refs:
            continue
        records = sorted(group.rows, key=lambda row: (
            row.source.record_ref not in requested_relations,
            row.source.applicability is not RelationApplicability.CURRENT,
            not recent_read_refs.intersection(row.source.evidence_refs),
            row.source.record_ref not in new_relations,
        ))
        visible = [
            row for row in records if row.record is not None and (
                row.source.applicability is RelationApplicability.CURRENT
                or row.source.record_ref in requested_relations
                or row.source.origin in (RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED)
            )
        ]
        for row in visible[:1]:
            relation = row.record
            assert relation is not None
            if relation.relation_type.value != row.key[0]:
                relation = relation.model_copy(update={
                    "relation_type": NetworkRelationType(row.key[0]),
                    "target_object": row.right,
                })
            applicability = row.source.applicability
            relation_summaries.append(RelationSummary(
                relation=relation, epoch_match=_epoch_match(relation.version_anchor, target),
                applicability=applicability,
            ))
    relations = relation_summaries

    finding_summaries: list[FindingSummary] = []
    for claim, finding in findings:
        if stable_claim_id(case.case_id, claim) != finding.claim_id:
            raise ContractViolation(
                "FINDING_CLAIM_MISMATCH: finding is unrelated to this Case claim"
            )
        if hints & _normalized((*claim.subject.identity.values(), claim.scope.device)):
            finding_summaries.append(
                FindingSummary(
                    claim=claim,
                    finding=finding,
                    epoch_match=_epoch_match(finding.evaluation, target),
                    unavailable_evidence_refs=tuple(
                        ref for ref in finding.evidence_refs if ref not in active
                    ),
                )
            )
    finding_summaries.sort(
        key=lambda item: (
            item.epoch_match is not EpochMatch.MATCH,
            bool(item.unavailable_evidence_refs),
            item.finding.assertion_truth is TruthValue.UNKNOWN,
        )
    )
    visible_findings = finding_summaries[:limit]

    source_refs = (
        {ref for item in relations for ref in item.relation.source_refs}
        | {ref for need in needs for ref in (*need.source_refs, *need.resolution_refs)}
        | {
            ref
            for item in visible_findings
            for ref in (
                *item.finding.evidence_refs,
                *item.finding.excluded_evidence_refs,
            )
        }
    )
    new_evidence = set(() if discovery is None else discovery.progress.new_evidence_refs)
    read_refs = set(read_feedback.evidence_refs) & active.keys() if read_feedback else set()
    # Give the new read a bounded window in the same evidence projection. Within
    # that window prefer subject matches and the capability's related fact tokens.
    relevant_read_refs = {
        ref for ref in read_refs if _evidence_matches(active[ref], hints, capabilities)
    }
    recent_detail = set(sorted(
        read_refs, key=lambda ref: (ref not in relevant_read_refs, active[ref].subject_key),
    )[:max(1, limit // 2)])
    detail_ids.update(recent_detail)
    evidence = _select_evidence(
        case.case_id, ledger, active, hints, source_refs, capabilities, detail_ids=detail_ids
    )
    evidence.sort(
        key=lambda record: (
            record.evidence_id not in recent_detail,
            record.evidence_id not in detail_ids,
            record.evidence_id not in relevant_read_refs,
            record.evidence_id not in source_refs,
            record.evidence_id not in read_refs,
            record.evidence_id not in new_evidence,
            record.evidence_id not in active,
            _epoch_match(record.version, target) is not EpochMatch.MATCH,
        )
    )
    # P2-1 谱系去重：对**当前 Case 的全部活跃证据**（而非被 limit 裁切的可见子集）
    # 计算 Lineage。同源派生多条证据必须按源去重计权（INV-10），但不得因此删除
    # 任何语义不同的事实；不同源观测也不等于统计独立（见 `EvidenceLineage`）。
    lineage = _evidence_lineage(tuple(active.values()))
    shared_source_counts = _shared_source_counts(tuple(active.values()))
    visible_evidence = tuple(
        _summarize_evidence(
            record,
            capabilities=capabilities,
            active=record.evidence_id in active,
            target=target,
            hints=hints,
            limit=limit,
            shared_source_count=shared_source_counts.get(record.observation_id, 1),
            detail_requested=record.evidence_id in detail_ids,
        )
        for record in evidence[: selection.evidence_max_items or limit]
    )

    if read_feedback:
        refs = tuple(row.evidence_id for row in visible_evidence if row.evidence_id in read_refs)
        read_feedback = read_feedback.model_copy(update={
            "evidence_refs": refs,
            "omitted_evidence_refs": len(read_feedback.evidence_refs) - len(refs),
        })

    task = case.task
    allowed_operations = (
        task.allowed_operations & capabilities.operations
    ) - task.denied_operations
    # P0-3 能力透明：模型可表达 / 适配器可读 / 策略允许 / 案例已观察到 四面对齐。
    # 模型能表达 VRRP 关系 ≠ 适配器能采集 VRRP（注册表无该操作）；被拒绝或未注册
    # 的操作在读取授权层以 PermissionDenied / UnsupportedCapability 显式拒绝，
    # 不会回落成本例观测里的“空”。
    capability_transparency = PackCapabilityTransparency(
        model_expressible_relation_types=tuple(
            relation_type.value for relation_type in sorted(RELATION_SPECS, key=lambda t: t.value)
        ),
        adapter_can_read_operations=tuple(sorted(capabilities.operations)),
        policy_allowed_operations=tuple(sorted(allowed_operations)),
        observed_relation_types=tuple(
            sorted(
                {
                    row.key[0] for group in projection.groups for row in group.rows
                    if row.record is not None
                }
            )
        ),
        observed_evidence_operations=tuple(
            sorted({record.capability for record in active.values() if record.capability})
        ),
    )
    feedback = (
        None
        if discovery is None
        else _discovery_feedback(
            discovery,
            needs,
            relations,
            visible_evidence,
        )
    )
    # Phase 2 假设级谱系：把「假设 → Finding（E-C-H 中的 C-H 桥）→ 支撑证据 →
    # 源观测」按 `source_observation_ids` 反同源聚合成每一条假设的谱系去重投影，
    # 并随整包交给 L4。没有给出假设时不产出任何条目（默认空元组）。
    hypothesis_lineage = (
        aggregate_hypothesis_lineage(hypotheses, finding_summaries, tuple(active.values()))
        if hypotheses
        else ()
    )
    committed_observations = observations or (
        discovery.observations if isinstance(discovery, DiscoveryPass) else ()
    )
    visible_observations = tuple(
        row
        for row in reversed(committed_observations)
        if row.case_id == case.case_id and task.can_read(row.device)
        and row.operation in task.allowed_operations - task.denied_operations
    )
    summaries = tuple(
        ObservationSummary(
            observation_id=row.observation_id,
            device=row.device,
            operation=row.operation,
            status=row.status,
            collected_at=row.collected_at,
            error_code=row.error_code,
            raw_archive_status=row.raw_archive_status,
            raw_archive_error=row.raw_archive_error,
            raw_output_refs=row.raw_output_refs,
            normalization_status=row.normalization_status,
            normalization_error=row.normalization_error,
            truncated=row.truncated,
            epochs=ContextEpochs(
                config_epoch=row.payload.get("config_epoch"),
                state_epoch=row.payload.get("state_epoch"),
            ),
        )
        for row in visible_observations[:limit]
    )
    deduped_spans: list[EvidenceSpan] = []
    seen_span_ids: set[str] = set()
    for span in retained_spans:
        if span.span_id not in seen_span_ids:
            seen_span_ids.add(span.span_id)
            deduped_spans.append(span)
    visible_retained_spans = tuple(deduped_spans[:limit])
    omitted_retained_spans = len(deduped_spans) - len(visible_retained_spans)
    pack = ContextPack(
        case_id=case.case_id,
        diagnosis_goal=task.goal,
        task_constraints=PackTaskConstraints(
            revision=task.revision,
            readable_devices=tuple(sorted(task.readable_devices)),
            denied_read_devices=tuple(sorted(task.denied_read_devices)),
            excluded_fault_targets=tuple(sorted(task.excluded_fault_targets)),
            allowed_operations=tuple(sorted(task.allowed_operations)),
            denied_operations=tuple(sorted(task.denied_operations)),
            allowed_config_sections=tuple(sorted(task.allowed_config_sections)),
            denied_config_sections=tuple(sorted(task.denied_config_sections)),
        ),
        investigation_scope=PackScope(
            scope_id=scope.scope_id,
            revision=scope.revision,
            readiness=scope.readiness,
            readiness_detail=scope.readiness_detail,
            observation_targets=tuple(sorted(scope.observation_targets)),
            fault_search_targets=tuple(sorted(scope.fault_search_targets)),
            frontier_targets=tuple(sorted(scope.frontier_targets)),
            protocol_domains=tuple(sorted(scope.protocol_domains)),
            candidate_domains=scope.candidate_domains[:limit],
            omitted_candidate_domains=max(0, len(scope.candidate_domains) - limit),
        ),
        protocol_knowledge=_protocol_knowledge(scope.protocol_domains),
        target_epochs=target,
        network_context=PackNetworkContext(
            revision=network_view.revision,
            relevant_relations=tuple(relations),
            omitted=len(selected_groups) - len(visible_groups),
            relation_groups=tuple(
                summarize_group(
                    group.rows, group.summary.conflicting_relation_refs, group.summary.compositions,
                    requested=requested_relations,
                ) for group in visible_groups
            ),
            omitted_groups=len(projection.groups) - len(visible_groups),
            omitted_relevant_conflict_groups=sum(
                _has_relation_conflict(group) for group in selected_groups[limit:]
            ),
        ),
        context_needs=context_needs,
        network_intents=derive_network_intents(task),
        evidence_summary=visible_evidence,
        evidence_lineage=lineage,
        hypothesis_lineage=hypothesis_lineage,
        omitted_evidence=len(evidence) - len(visible_evidence),
        finding_summary=tuple(visible_findings),
        omitted_findings=len(finding_summaries) - len(visible_findings),
        available_capabilities=tuple(
            CapabilitySummary(
                operation=capability.operation,
                discovery_intents=tuple(sorted(capability.discovery_intents)),
                required_parameters=capability.required_parameters,
                parameters=capability_parameters(capability),
            )
            for capability in (capabilities.get(name) for name in sorted(allowed_operations))
        ),
        capability_transparency=capability_transparency,
        budget_stage=budget_stage,
        remaining_budget={
            resource: budget.available(resource) for resource in sorted(budget.limits)
        },
        discovery_feedback=feedback,
        read_feedback=read_feedback,
        observation_summary=summaries,
        omitted_observations=max(0, len(visible_observations) - limit),
        skill_catalog=skill_catalog,
        omitted_skills=omitted_skills,
        knowledge_slices=knowledge_slices,
        omitted_knowledge_slices=omitted_knowledge_slices,
        skill_feedback=skill_feedback,
        retained_spans=visible_retained_spans,
        omitted_retained_spans=omitted_retained_spans,
    )
    return pack.model_copy(deep=True)


def _protocol_knowledge(
    protocol_domains: frozenset[str],
) -> tuple[PackProtocolKnowledge, ...]:
    r"""把范围已确立协议域投影成面向辅助 Agent 的结构化知识。

    只投影已登记条目；未登记协议域在这里表现为“没有知识条目”，显式而不是伪造。
    """
    items: list[PackProtocolKnowledge] = []
    for entry in knowledge_for_domains(protocol_domains):
        items.append(
            PackProtocolKnowledge(
                domain=entry.domain,
                name=entry.name,
                version=entry.version,
                description=entry.description,
                object_types=tuple(
                    sorted(object_type.value for object_type in entry.object_types)
                ),
                operations=tuple(sorted(entry.operations)),
                relation_types=tuple(
                    sorted(relation_type.value for relation_type in entry.relation_types)
                ),
                candidate_domains=tuple(
                    (domain.value, rationale)
                    for domain, rationale in entry.candidate_domains
                ),
                forensic_leads=tuple(
                    PackForensicLead(
                        question=lead.question,
                        object_types=tuple(
                            sorted(object_type.value for object_type in lead.object_types)
                        ),
                        relation_types=tuple(
                            sorted(
                                relation_type.value
                                for relation_type in lead.relation_types
                            )
                        ),
                        rationale=lead.rationale,
                    )
                    for lead in entry.forensics
                ),
                source=entry.source,
            )
        )
    return tuple(items)


def _has_relation_conflict(group: ProjectedGroup) -> bool:
    return (
        bool(group.summary.conflicting_relation_refs)
        or any(
            row.source.disposition in (
                CandidateDisposition.CONTRADICTED, CandidateDisposition.DISPUTED,
            ) or "IDENTITY_CONFLICT" in row.source.reasons
            for row in group.rows
        )
        or any(
            premise.status is PremiseStatus.REFUTED
            or premise.reason == "REVERSE_TABLE_REPORTS_CONFLICT"
            for composition in group.summary.compositions
            for premise in composition.required_premises
        )
    )


def _selection_tokens(endpoint: ObjectRef) -> set[str]:
    return _normalized(tuple(
        value for key, value in endpoint.identity.items()
        if key not in {"observation", "vrf", "afi_safi", "stage"}
    ))


def _select_relation_groups(
    projection: RelationProjection, hints: set[str], requested: set[str],
    recent: set[str], new: set[str],
) -> list[ProjectedGroup]:
    direct, nearby = [], []
    neighborhood = set()
    directly_matched = set()
    for group in projection.groups:
        endpoints = set(group.rows[0].key[1:])
        explicit = any(row.source.record_ref in requested for row in group.rows)
        just_read = any(recent.intersection(row.source.evidence_refs) for row in group.rows)
        summary = group.summary
        related = bool(hints & (
            _selection_tokens(summary.source_object) | _selection_tokens(summary.target_object)
        ))
        current = any(
            row.source.applicability is RelationApplicability.CURRENT for row in group.rows
        )
        leads = any(
            row.source.candidate is not None or row.source.origin in (
                RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED,
            ) for row in group.rows
        )
        if explicit or just_read or (related and (current or leads)):
            direct.append(group)
            directly_matched.add(group.rows[0].key)
            neighborhood.update(endpoints)
    for group in projection.groups:
        if (
            group.rows[0].key not in directly_matched
            and neighborhood.intersection(group.rows[0].key[1:])
            and any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows)
        ):
            nearby.append(group)
    return sorted([*direct, *nearby], key=lambda group: (
        not any(row.source.record_ref in requested for row in group.rows),
        not _has_relation_conflict(group),
        not any(composition.unmet_premises for composition in group.summary.compositions),
        not any(row.source.record_ref in new for row in group.rows),
        not any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows),
        not any(recent.intersection(row.source.evidence_refs) for row in group.rows),
    ))


def _select_needs(
    case: CaseRecord,
    scope: InvestigationScope,
    context: CaseContext,
    focus: ContextPackFocus,
    discovery: DiscoveryPass | RecoveredDiscoveryFeedback | None,
) -> tuple[list[ContextNeed], set[str]]:
    current = [need for need in context.needs if need.status is not ContextNeedStatus.SUPERSEDED]
    explicit = set(focus.need_ids)
    unknown = explicit - {need.need_id for need in current}
    if unknown:
        raise ContractViolation("UNKNOWN_CONTEXT_NEED: " + ", ".join(sorted(unknown)))
    hints = _normalized(focus.object_hints)
    hints.update(
        hint
        for need in current
        if need.need_id in explicit
        for hint in _normalized(need.related_object_hints)
    )
    if explicit and not hints:
        symptoms = case.task.goal.symptoms
        for need in current:
            if need.need_id in explicit:
                for index in need.related_symptom_indices:
                    if index < len(symptoms):
                        hints.update(_normalized(symptoms[index].object_hints))
    if focus.object_hints or explicit:
        current = [
            need
            for need in current
            if need.need_id in explicit or bool(hints & _normalized(need.related_object_hints))
        ]
    else:
        hints = _normalized(tuple(scope.observation_targets))
        hints.update(
            hint
            for symptom in case.task.goal.symptoms
            for hint in _normalized(symptom.object_hints)
        )
        for need in current:
            hints.update(_normalized(need.related_object_hints))
    changed = set(() if discovery is None else discovery.progress.changed_need_ids)
    current.sort(
        key=lambda need: (
            need.need_id not in explicit,
            need.need_id not in changed,
            need.status is ContextNeedStatus.RESOLVED,
        )
    )
    return current, hints


def _normalized(values: Sequence[str | None]) -> set[str]:
    return {value.strip().casefold() for value in values if value and value.strip()}


def _epoch_match(
    actual: ContextEpochs | VersionAnchor | EvaluationContext | None, target: ContextEpochs
) -> EpochMatch:
    if actual is None:
        return EpochMatch.UNKNOWN
    pairs = ((actual.config_epoch, target.config_epoch), (actual.state_epoch, target.state_epoch))
    if any(observed and expected and observed != expected for observed, expected in pairs):
        return EpochMatch.MISMATCH
    if all(observed and expected for observed, expected in pairs):
        return EpochMatch.MATCH
    return EpochMatch.UNKNOWN


def _select_evidence(
    case_id: str,
    ledger: ContextPackEvidence,
    active: dict[str, EvidenceRecord],
    hints: set[str],
    source_refs: set[str],
    capabilities: CapabilityRegistry,
    detail_ids: set[str] | None = None,
) -> list[EvidenceRecord]:
    records = [
        record
        for record in active.values()
        if (
            record.evidence_id in source_refs
            or (detail_ids is not None and record.evidence_id in detail_ids)
            or _evidence_matches(record, hints, capabilities)
        )
    ]
    # An invalidated source remains useful for explaining provenance, but is marked inactive.
    for ref in sorted(source_refs - active.keys()):
        record = ledger.get(ref)
        if record is not None and record.case_id == case_id:
            records.append(record)
    return records


def _capability_for(
    record: EvidenceRecord, capabilities: CapabilityRegistry
) -> ReadCapability | None:
    """按能力指纹找回产出该事实的能力；缺失或已下线时返回 `None`。

    这里**不能**退化成“按 `subject_key` 前缀猜协议”或“按 `evidence_id` 后缀猜
    能力”：那正是 T06 要从 Case 层移除的知识。找不到指纹就老实走安全摘要，
    让缺失可见，而不是猜一个可能解释错字段的能力。
    """
    if record.capability is None:
        return None
    try:
        return capabilities.get(record.capability)
    except UnsupportedCapability:
        return None


def _evidence_matches(
    record: EvidenceRecord, hints: set[str], capabilities: CapabilityRegistry
) -> bool:
    """主体域命中即相关；否则由能力声明该事实内部的额外匹配标识。

    列表型事实（例如邻居清单）里的单个条目不是主体键的一部分，却可能是当前
    关心的对象。哪些字段可以当匹配依据属于能力的知识，Case 层不解析 `fact`。
    """
    if hints & _normalized(_subject_parts(record.subject_key)):
        return True
    if record.fact.get("kind") == "raw_cli":
        return bool(hints & _normalized((record.fact.get("device"),)))
    capability = _capability_for(record, capabilities)
    if capability is None:
        return False
    # `limit=0` 表示只取匹配标识、不取展示条目，避免为了判断相关性而搬运列表。
    summary = capability.summarize_fact(record.fact, limit=0, relevant=hints)
    return bool(hints & _normalized(summary.match_tokens))


def _subject_parts(key: str) -> tuple[str, ...]:
    try:
        parts = json.loads(key)
    except ValueError:
        return (key, key)
    if isinstance(parts, list) and all(isinstance(part, str) for part in parts):
        return tuple(parts) if parts else (key, key)
    return (key, key)


def _summarize_evidence(
    record: EvidenceRecord,
    *,
    capabilities: CapabilityRegistry,
    active: bool,
    target: ContextEpochs,
    hints: set[str],
    limit: int,
    shared_source_count: int = 1,
    detail_requested: bool = False,
) -> EvidenceSummary:
    """由产出该事实的能力决定显示哪些字段，并按条目上限裁剪。

    没有能力指纹（旧记录）或能力已不在注册表里时，退化为**不依赖协议**的安全摘要：
    保留类型、主体、来源、覆盖、版本与引用，不展示任何 `fact` 字段，
    但把未展示的条目数如实记进 `omitted_fact_items`。
    原始回显由调用方在授权和预算允许时单独投影，不在此处读取归档。

    `detail_requested`（P0-2）表示调用方按 `evidence_detail_ids` 指名要看这条
    **已入库**证据的明细：此时把能力投影的条目上限放宽到 `EVIDENCE_DETAIL_LIMIT`，
    让被普通裁剪掉的 prefix-list 条目 / route-map 序号在 Pack 里完整可见。这只读
    已提交的 `EvidenceRecord.fact`，**绝不触发网络读取**，也不会重放观测。

    `shared_source_count` 是 P2-1 谱系去重视图：本 Case 里与该证据共享同一
    源观测的证据条数（`>=1`），由 `_shared_source_counts` 在全量活跃证据上算好
    传入，不随可见子集的裁剪变化。
    """
    capability = _capability_for(record, capabilities)
    fact: dict[str, JsonValue] = {}
    omitted = len(record.fact)
    if capability is not None:
        effective_limit = EVIDENCE_DETAIL_LIMIT if detail_requested else limit
        summary = capability.summarize_fact(
            record.fact, limit=effective_limit, relevant=hints
        )
        fact = dict(summary.fields)
        omitted = summary.omitted
    elif record.fact.get("kind") == "raw_cli":
        fact = {key: value for key, value in record.fact.items() if key != "raw_output_refs"}
        omitted -= len(fact)
    return EvidenceSummary(
        evidence_id=record.evidence_id,
        observation_id=record.observation_id,
        subject_key=record.subject_key,
        origin=record.origin,
        coverage=record.coverage,
        version=record.version,
        epoch_match=_epoch_match(record.version, target),
        active=active,
        parser_version=record.parser_version,
        semantic_model_version=record.semantic_model_version,
        fact=fact,
        omitted_fact_items=omitted,
        shared_source_evidence_count=max(1, shared_source_count),
        detail_requested=detail_requested,
    )


def _shared_source_counts(records: Sequence[EvidenceRecord]) -> dict[str, int]:
    """统计每个源观测在给定证据集内派生了几条证据（P2-1 谱系）。

    返回 `observation_id -> 证据条数`；只表达“共享次数”，不改变任何记录。
    消费方据此把同一源派生的多条证据按源去重计权（INV-10）。
    """
    counts: dict[str, int] = {}
    for record in records:
        counts[record.observation_id] = counts.get(record.observation_id, 0) + 1
    return counts


def aggregate_hypothesis_lineage(
    hypothesis_refs: Mapping[str, Sequence[str]],
    finding_summary: Sequence[FindingSummary],
    active_records: Sequence[EvidenceRecord],
) -> tuple[HypothesisLineage, ...]:
    r"""按 **E-C-H 引用**聚合每条假设的谱系去重投影（Phase 2）。

    \[
    H \xrightarrow{\texttt{finding\_refs}} F
    \xrightarrow{\texttt{evidence\_refs}} E
    \xrightarrow{\texttt{observation\_id}} \{\mathrm{oid}\}
    \]

    「反同源聚合」复用 `ledger.source_observation_ids()`：只把同一条源观测
    派生出的多条证据按一次物理采样计权（INV-10），**不删除同源语义不同的
    事实**、**不因缓存重放增计物理采集**、**不据此生成任何读取计划**。

    Args:
        hypothesis_refs: `假设 ref -> 它引用的 Finding id 集合`。
        finding_summary: 当前已提交 Findings 的摘要（E-C 中的 C-H 桥）。
        active_records: 当前 Case 活跃 `EvidenceRecord` 全集；按
            `evidence_id` 解析 `finding.evidence_refs`。

    Returns:
        与 `hypothesis_refs` 键序一致（`mapping` 迭代序）的假设级谱系投影。
        未匹配任何证据的假设仍返回一条 `HypothesisLineage`（空 `EvidenceLineage`），
        表示“该假设无可用支撑来源”，不静默丢弃。
    """
    evidence_by_id = {record.evidence_id: record for record in active_records}
    finding_by_id = {item.finding.finding_id: item for item in finding_summary}

    projections: list[HypothesisLineage] = []
    for hypothesis_ref, finding_refs in hypothesis_refs.items():
        records: list[EvidenceRecord] = []
        for finding_ref in finding_refs or ():
            item = finding_by_id.get(finding_ref)
            if item is None:
                continue
            for evidence_ref in (
                *item.finding.evidence_refs,
                *item.finding.positive_evidence_refs,
                *item.finding.negative_evidence_refs,
            ):
                record = evidence_by_id.get(evidence_ref)
                if record is not None and record not in records:
                    records.append(record)
        projections.append(
            HypothesisLineage(
                hypothesis_ref=hypothesis_ref,
                lineage=_evidence_lineage(records),
            )
        )
    return tuple(projections)


def _evidence_lineage(records: Sequence[EvidenceRecord]) -> EvidenceLineage:
    r"""从证据记录集合构造谱系去重视图（P2-1，消费 `source_observation_ids`）。

    - 只把派生 >=2 条证据的源观测记为 `known_shared_sources`（已知非独立）；
    - 独享源观测的证据是“一次物理采样对应一条事实”的正向前提；
    - 只要存在多于一个源观测，`independence_unknown=True`：不同 `observation_id`
      不等于统计独立（同设备重复采集、版本相关性等因素无法从 Lineage 确认）。
    """
    counts = _shared_source_counts(records)
    source_count = len(source_observation_ids(records))
    shared = {
        observation_id: [
            record.evidence_id
            for record in records
            if record.observation_id == observation_id
        ]
        for observation_id, count in counts.items()
        if count >= 2
    }
    groups = tuple(
        EvidenceSourceGroup(
            observation_id=observation_id,
            evidence_count=len(ids),
            evidence_ids=tuple(sorted(ids)),
        )
        for observation_id, ids in sorted(shared.items())
    )
    shared_evidence = sum(count for count in counts.values() if count >= 2)
    unique_evidence = sum(1 for count in counts.values() if count == 1)
    if shared_evidence:
        note = (
            f"shared sources: {shared_evidence} evidence derive from "
            f"{len(shared)} observations; deduplicate by source before independent "
            f"weighting; different observation IDs do not imply statistical independence."
        )
    else:
        note = (
            "no known shared-source evidence; each evidence maps to a distinct "
            "observation, yet different observation IDs still do not imply statistical "
            "independence."
        )
    return EvidenceLineage(
        evidence_count=len(records),
        source_observation_count=source_count,
        shared_source_evidence_count=shared_evidence,
        unique_source_evidence_count=unique_evidence,
        known_shared_sources=groups,
        independence_unknown=source_count > 1,
        deduplication_note=note,
    )


def _discovery_feedback(
    discovery: DiscoveryPass | RecoveredDiscoveryFeedback,
    needs: Sequence[ContextNeed],
    relations: Sequence[RelationSummary],
    evidence: Sequence[EvidenceSummary],
) -> DiscoveryFeedback:
    visible_needs = {need.need_id for need in needs}
    visible_relations = {item.relation.relation_id for item in relations}
    visible_evidence = {item.evidence_id for item in evidence}
    remaining = set(discovery.progress.remaining_need_ids)
    skips = {skip.need_id: skip for skip in discovery.skips}
    executions = {item.need_id: item for item in discovery.executions}
    increments = {item.need_id: item for item in discovery.increments}
    gaps: list[PackGap] = []
    for need in needs:
        if need.need_id not in remaining:
            continue
        execution = executions.get(need.need_id)
        observation = None if execution is None else execution.observation
        increment = increments.get(need.need_id)
        skip = skips.get(need.need_id)
        source = None if observation is None else observation.observation_id
        if need.status is ContextNeedStatus.BLOCKED:
            code = need.status.value if need.block_code is None else need.block_code.value
            detail = need.blocked_reason
        elif need.need_id in discovery.deferred:
            code, detail = "DEFERRED", "discovery read limit reached for this round"
        elif skip is not None:
            code, detail = (skip.admission_status or skip.plan_status).value, skip.detail
        elif observation is not None and observation.status is not ObservationStatus.SUCCEEDED:
            code = observation.status.value
            detail = (
                observation.error_code or "device read did not produce a successful observation"
            )
        elif increment is not None and increment.processing_error is not None:
            code, detail = "INTERPRETATION_ERROR", increment.processing_error
        elif increment is not None and increment.derivation_gaps:
            gap = increment.derivation_gaps[0]
            code, detail = gap.reason.value, gap.detail
        elif increment is not None and increment.assessment is not None:
            code, detail = increment.assessment.reason.value, increment.assessment.detail
        else:
            code, detail = need.status.value, need.question
        gaps.append(PackGap(need_id=need.need_id, code=code, detail=detail, source_ref=source))
    resolved = (
        tuple(item.need_id for item in discovery.resolutions)
        if isinstance(discovery, DiscoveryPass)
        else discovery.resolved_need_ids
    )
    return DiscoveryFeedback(
        round_number=discovery.round_number,
        reads=discovery.reads,
        scope_changed=discovery.progress.scope_changed,
        new_evidence_refs=tuple(
            ref for ref in discovery.progress.new_evidence_refs if ref in visible_evidence
        ),
        new_relation_refs=tuple(
            ref for ref in discovery.progress.new_relation_refs if ref in visible_relations
        ),
        changed_need_ids=tuple(
            ref for ref in discovery.progress.changed_need_ids if ref in visible_needs
        ),
        resolved_need_ids=tuple(need_id for need_id in resolved if need_id in visible_needs),
        remaining_gaps=tuple(gaps),
    )
