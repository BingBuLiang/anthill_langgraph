"""从已提交的 Case 材料构造 General Diagnosis 所需的上下文。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, Protocol

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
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
    PackTopology,
    PackScope,
    PackTaskConstraints,
    ReadFeedback,
    SkillCatalogEntry,
    SkillLoadFeedback,
)
from anthill.contracts.enums import EvidenceOrigin, TruthValue
from anthill.contracts.errors import ContractViolation, UnsupportedCapability
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.evidence_access import EvidenceSpan
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.relations import RELATION_SPECS, RelationOrigin
from anthill.contracts.scopes import InvestigationScope
from anthill.contracts.scoping import PremiseStatus, RelationApplicability
from anthill.evidence.ledger import source_observation_ids
from anthill.network.capabilities import CapabilityRegistry, ReadCapability, capability_parameters
from anthill.network.context import TopologyPool
from anthill.network.topology_query import (
    EdgeQuery,
    TopologySelection,
    select_topology,
    edge_detail,
    object_within_devices,
)
from anthill.network.vrp_topology import FACT as VRP_TOPOLOGY_FACT

# P0-2 按需明细的条目上限：比默认 `limit` 更宽，但仍是有界投影，绝不整块塞进 Pack。
EVIDENCE_DETAIL_LIMIT = 200


class ContextPackEvidence(Protocol):
    def active_for_case(self, case_id: str) -> tuple[EvidenceRecord, ...]: ...

    def get(self, evidence_id: str) -> EvidenceRecord | None: ...


def build_context_pack(
    *,
    case: CaseRecord,
    scope: InvestigationScope,
    context: CaseContext,
    network_view: TopologyPool,
    ledger: ContextPackEvidence,
    capabilities: CapabilityRegistry,
    budget: BudgetLedger,
    budget_stage: Literal["INITIALIZATION", "VERIFICATION"],
    epochs: ContextEpochs | None = None,
    focus: ContextPackFocus | None = None,
    findings: Sequence[tuple[AtomicClaim, VerificationFinding]] = (),
    hypotheses: Mapping[str, Sequence[str]] | None = None,
    read_feedback: ReadFeedback | None = None,
    observations: Sequence[ObservationRecord] = (),
    relation_projection: TopologySelection | None = None,
    skill_catalog: tuple[SkillCatalogEntry, ...] = (),
    omitted_skills: int = 0,
    knowledge_slices: tuple[KnowledgeSlice, ...] = (),
    omitted_knowledge_slices: int = 0,
    skill_feedback: SkillLoadFeedback | None = None,
    retained_spans: Sequence[EvidenceSpan] = (),
    scoped_operations: frozenset[str] | None = None,
    permitted_context_material: Callable[[str], bool] | None = None,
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
    target = epochs or ContextEpochs()
    selection = focus or ContextPackFocus()
    limit = selection.max_items
    selected_needs, hints = _select_needs(case, scope, context, selection)
    needs = selected_needs[:limit]
    if permitted_context_material is not None:
        needs = [
            need.model_copy(update={
                "answer_summary": None, "answer_refs": (), "resolution_refs": (),
                "status": ContextNeedStatus.PENDING if need.status is ContextNeedStatus.RESOLVED else need.status,
            })
            if need.answer_refs and not all(permitted_context_material(ref) for ref in need.answer_refs)
            else need
            for need in needs
        ]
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
    requested_relations = set(selection.topology_refs)
    recent_read_refs = set(read_feedback.evidence_refs) if read_feedback else set()
    projection = relation_projection or select_topology(
        topology=network_view,
        observations=observations, ledger=ledger, capabilities=capabilities, epochs=target,
        invalidations=getattr(ledger, "invalidations", None),
    )
    specific_topology_hints = (
        hints | _normalized(tuple(hint for symptom in case.task.goal.symptoms for hint in symptom.object_hints))
    ) - _normalized(tuple(case.task.readable_devices))
    selected_groups = _select_relation_groups(
        projection, hints, requested_relations, recent_read_refs, specific_topology_hints,
    )
    visible_groups = selected_groups[:limit]
    relations = tuple(
        edge_detail(
            tuple(row for row in group.rows if row.source.applicability is RelationApplicability.CURRENT),
            group.summary.conflicting_relation_refs,
            group.summary.compositions,
        )
        for group in visible_groups
    )
    nodes = sorted(
        projection.nodes,
        key=lambda row: (
            row.id not in requested_relations,
            not bool(specific_topology_hints & _selection_tokens(row.object)),
            not bool(hints & _selection_tokens(row.object)),
        ),
    )
    visible_devices = frozenset(scope.observation_targets)
    leads = tuple(
        lead for lead in context.leads
        if all(object_within_devices(obj, visible_devices) for obj in lead.objects)
        and (
            not lead.basis_refs
            or permitted_context_material is not None and all(
                permitted_context_material(ref) for ref in lead.basis_refs
            )
        )
    )[:limit]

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
        {ref for item in relations for source in item.sources for ref in source.evidence_refs}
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
    read_refs = set(read_feedback.evidence_refs) & active.keys() if read_feedback else set()
    # A graph citation is metadata. Deliver bounded, complete fact rows separately
    # when they support already-visible Scoping knowledge.
    shown_sources = set(source_refs)
    for node in nodes[:limit]:
        shown_sources.update(
            ref for key in node.attributes for source in node.attribute_sources.get(key, ())
            if source.origin is RelationOrigin.OBSERVATION_DERIVED for ref in source.refs
        )
    scoped_facts = {
        ref for ref in shown_sources if scoped_operations is not None
        and (record := active.get(ref)) is not None and record.fact.get("kind") == VRP_TOPOLOGY_FACT
        and permitted_context_material is not None and permitted_context_material(ref)
        and _epoch_match(record.version, target) is EpochMatch.MATCH
    }
    def fact_rank(ref: str) -> tuple:
        row = active[ref]
        obj = ObjectRef.model_validate(row.fact["object"])
        specific = bool(specific_topology_hints & _selection_tokens(obj))
        return (not specific, obj.object_type != "INTERFACE", row.origin is not EvidenceOrigin.EXPLICIT_CONFIG,
                -len(row.fact.get("attributes", {})), obj.identity.get("device", ""), ref)

    priority_facts = {ref: index for index, ref in enumerate(sorted(scoped_facts, key=fact_rank)[:max(1, limit // 2)])}
    source_refs.update(scoped_facts)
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
            priority_facts.get(record.evidence_id, limit),
            record.evidence_id not in recent_detail,
            record.evidence_id not in detail_ids,
            record.evidence_id not in relevant_read_refs,
            record.evidence_id not in source_refs,
            record.evidence_id not in read_refs,
            record.evidence_id not in active,
            _epoch_match(record.version, target) is not EpochMatch.MATCH,
        )
    )
    # P2-1 谱系去重：对**当前 Case 的全部活跃证据**（而非被 limit 裁切的可见子集）
    # 计算 Lineage。同源派生多条证据必须按源去重计权（INV-10），但不得因此删除
    # 任何语义不同的事实；不同源观测也不等于统计独立（见 `EvidenceLineage`）。
    lineage = _evidence_lineage(tuple(active.values())) if scoped_operations is None else EvidenceLineage()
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
            include_scoping_fact=record.evidence_id in scoped_facts,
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
    if scoped_operations is not None:
        allowed_operations &= scoped_operations
    # P0-3 能力透明：模型可表达 / 适配器可读 / 策略允许 / 案例已观察到 四面对齐。
    # 模型能表达 VRRP 关系 ≠ 适配器能采集 VRRP（注册表无该操作）；被拒绝或未注册
    # 的操作在读取授权层以 PermissionDenied / UnsupportedCapability 显式拒绝，
    # 不会回落成本例观测里的“空”。
    capability_transparency = PackCapabilityTransparency() if scoped_operations is not None else PackCapabilityTransparency(
        model_expressible_relation_types=tuple(
            relation_type.value for relation_type in sorted(RELATION_SPECS, key=lambda t: t.value)
        ),
        adapter_can_read_operations=tuple(sorted(capabilities.operations)),
        policy_allowed_operations=tuple(sorted(allowed_operations)),
        observed_relation_types=tuple(
            sorted(
                {
                    row.key[0] for group in projection.edges for row in group.rows
                    if row.source.origin is RelationOrigin.OBSERVATION_DERIVED
                }
            )
        ),
        observed_evidence_operations=tuple(
            sorted({record.capability for record in active.values() if record.capability})
        ),
    )
    # Group material cited by each hypothesis by its physical observation source.
    hypothesis_lineage = (
        aggregate_hypothesis_lineage(hypotheses, finding_summaries, tuple(active.values()))
        if hypotheses
        else ()
    )
    visible_observations = tuple(
        row
        for row in reversed(observations)
        if row.case_id == case.case_id and task.can_read(row.device)
        and row.operation in task.allowed_operations - task.denied_operations
    )
    focused_observations = set(selection.observation_refs)
    ordered_observations = sorted(visible_observations, key=lambda row: row.observation_id not in focused_observations)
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
        for index, row in enumerate(ordered_observations)
        if index < limit or row.observation_id in focused_observations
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
        target_epochs=target,
        topology=PackTopology(
            nodes=tuple(nodes[:limit]),
            edges=relations,
            omitted_nodes=max(0, len(nodes) - limit),
            omitted_edges=max(0, len(selected_groups) - limit),
        ),
        leads=leads,
        context_needs=context_needs,
        network_intents=derive_network_intents(task) if scoped_operations is None else (),
        evidence_summary=visible_evidence,
        evidence_lineage=lineage,
        hypothesis_lineage=hypothesis_lineage,
        omitted_evidence=len(evidence) - len(visible_evidence),
        finding_summary=tuple(visible_findings),
        omitted_findings=len(finding_summaries) - len(visible_findings),
        available_capabilities=tuple(
            CapabilitySummary(
                operation=capability.operation,
                required_parameters=capability.required_parameters,
                parameters=capability_parameters(capability),
            )
            for capability in (capabilities.get(name) for name in sorted(allowed_operations))
        ),
        capability_transparency=capability_transparency,
        budget_stage=budget_stage,
        remaining_budget={
            resource: budget.available(resource) for resource in sorted(budget.limits)
        } if scoped_operations is None else {},
        read_feedback=read_feedback,
        observation_summary=summaries,
        omitted_observations=len(visible_observations) - len(summaries),
        skill_catalog=skill_catalog,
        omitted_skills=omitted_skills,
        knowledge_slices=knowledge_slices,
        omitted_knowledge_slices=omitted_knowledge_slices,
        skill_feedback=skill_feedback,
        retained_spans=visible_retained_spans,
        omitted_retained_spans=omitted_retained_spans,
    )
    return pack.model_copy(deep=True)


def _has_relation_conflict(group: EdgeQuery) -> bool:
    return (
        bool(group.summary.conflicting_relation_refs)
        or any(
            "IDENTITY_CONFLICT" in row.source.reasons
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
    projection: TopologySelection, hints: set[str], requested: set[str],
    recent: set[str], specific_hints: set[str],
) -> list[EdgeQuery]:
    direct, nearby = [], []
    neighborhood = set()
    directly_matched = set()
    for group in projection.edges:
        if not any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows):
            continue
        endpoints = set(group.rows[0].key[1:])
        explicit = any(row.source.edge_ref in requested for row in group.rows)
        just_read = any(recent.intersection(row.source.evidence_refs) for row in group.rows)
        summary = group.summary
        related = bool(hints & (
            _selection_tokens(summary.source_object) | _selection_tokens(summary.target_object)
        ))
        current = any(
            row.source.applicability is RelationApplicability.CURRENT for row in group.rows
        )
        leads = any(
            row.source.origin in (
                RelationOrigin.USER_REPORTED, RelationOrigin.LAB_DECLARED,
            ) for row in group.rows
        )
        if explicit or just_read or (related and (current or leads)):
            direct.append(group)
            directly_matched.add(group.rows[0].key)
            neighborhood.update(endpoints)
    for group in projection.edges:
        if not any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows):
            continue
        if (
            group.rows[0].key not in directly_matched
            and neighborhood.intersection(group.rows[0].key[1:])
            and any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows)
        ):
            nearby.append(group)
    return sorted([*direct, *nearby], key=lambda group: (
        not any(row.source.edge_ref in requested for row in group.rows),
        not _has_relation_conflict(group),
        not any(composition.unmet_premises for composition in group.summary.compositions),
        not bool(specific_hints & (
            _selection_tokens(group.summary.source_object) | _selection_tokens(group.summary.target_object)
        )),
        not any(row.source.applicability is RelationApplicability.CURRENT for row in group.rows),
        not any(recent.intersection(row.source.evidence_refs) for row in group.rows),
    ))


def _select_needs(
    case: CaseRecord,
    scope: InvestigationScope,
    context: CaseContext,
    focus: ContextPackFocus,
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
    current.sort(
        key=lambda need: (
            need.need_id not in explicit,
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
    include_scoping_fact: bool = False,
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
    if include_scoping_fact and record.fact.get("kind") == VRP_TOPOLOGY_FACT:
        fact = dict(record.fact)
        omitted = 0
    elif capability is not None:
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
    """Group cited Evidence and Checker provenance by physical observation."""
    evidence_by_id = {record.evidence_id: record for record in active_records}
    finding_by_id = {item.finding.finding_id: item for item in finding_summary}

    projections: list[HypothesisLineage] = []
    for hypothesis_ref, basis_refs in hypothesis_refs.items():
        evidence_ids = set(basis_refs) & evidence_by_id.keys()
        for ref in basis_refs:
            if (item := finding_by_id.get(ref)) is not None:
                evidence_ids.update(item.finding.evidence_refs)
        records = [evidence_by_id[ref] for ref in sorted(evidence_ids & evidence_by_id.keys())]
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
