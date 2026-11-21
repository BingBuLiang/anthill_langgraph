"""从已提交的 Case 材料构造 General Diagnosis 所需的上下文与发现反馈。"""

from __future__ import annotations

import json
from collections.abc import Sequence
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
from anthill.case.orchestration.verification_admission import stable_claim_id
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context import CaseContext, ContextNeed, ContextNeedStatus
from anthill.contracts.context_pack import (
    CapabilitySummary,
    ContextEpochs,
    ContextPack,
    ContextPackFocus,
    DiscoveryFeedback,
    EpochMatch,
    EvidenceSummary,
    FindingSummary,
    PackContextNeeds,
    PackGap,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
    RelationSummary,
)
from anthill.contracts.enums import ObservationStatus, TruthValue
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import InvestigationScope
from anthill.network.capabilities import CapabilityRegistry
from anthill.network.context import NetworkContextView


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
) -> ContextPack:
    """只读投影同一个 Case 的已提交状态，并用对象线索和条目上限控制材料范围。

    默认沿用活动范围和报告对象线索。调用方可指定需求身份或确切对象线索来提取
    更窄的视图。已有版本、来源和覆盖声明原样保留；Epoch 匹配只用于提示时效。
    """
    if not scope.case_id == context.case_id == network_view.case_id == case.case_id:
        raise ContractViolation("CASE_MISMATCH: context pack inputs belong to different cases")
    if scope.task_contract_revision != case.task.revision:
        raise ContractViolation("TASK_REVISION_MISMATCH: context pack scope has a different task")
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

    new_relations = set(() if discovery is None else discovery.progress.new_relation_refs)
    relation_summaries: list[RelationSummary] = []
    for relation in network_view.relations:
        identities = (
            *relation.source_object.identity.values(),
            *relation.target_object.identity.values(),
        )
        if hints & _normalized(identities):
            relation_summaries.append(
                RelationSummary(
                    relation=relation, epoch_match=_epoch_match(relation.version_anchor, target)
                )
            )
    relation_summaries.sort(
        key=lambda item: (
            item.relation.relation_id not in new_relations,
            item.epoch_match is not EpochMatch.MATCH,
        )
    )
    relations = relation_summaries[:limit]

    active = {record.evidence_id: record for record in ledger.active_for_case(case.case_id)}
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
    evidence = _select_evidence(case.case_id, ledger, active, hints, source_refs)
    evidence.sort(
        key=lambda record: (
            record.evidence_id not in source_refs,
            record.evidence_id not in new_evidence,
            record.evidence_id not in active,
            _epoch_match(record.version, target) is not EpochMatch.MATCH,
        )
    )
    visible_evidence = tuple(
        _summarize_evidence(
            record, active=record.evidence_id in active, target=target, hints=hints, limit=limit
        )
        for record in evidence[:limit]
    )

    task = case.task
    allowed_operations = (
        task.allowed_operations & capabilities.operations
    ) - task.denied_operations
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
        network_context=PackNetworkContext(
            revision=network_view.revision,
            relevant_relations=tuple(relations),
            omitted=len(relation_summaries) - len(relations),
        ),
        context_needs=context_needs,
        evidence_summary=visible_evidence,
        omitted_evidence=len(evidence) - len(visible_evidence),
        finding_summary=tuple(visible_findings),
        omitted_findings=len(finding_summaries) - len(visible_findings),
        available_capabilities=tuple(
            CapabilitySummary(
                operation=capability.operation,
                discovery_intents=tuple(sorted(capability.discovery_intents)),
                required_parameters=capability.required_parameters,
            )
            for capability in (capabilities.get(name) for name in sorted(allowed_operations))
        ),
        budget_stage=budget_stage,
        remaining_budget={
            resource: budget.available(resource) for resource in sorted(budget.limits)
        },
        discovery_feedback=feedback,
    )
    return pack.model_copy(deep=True)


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
) -> list[EvidenceRecord]:
    records = [
        record
        for record in active.values()
        if record.evidence_id in source_refs or _evidence_matches(record, hints)
    ]
    # An invalidated source remains useful for explaining provenance, but is marked inactive.
    for ref in sorted(source_refs - active.keys()):
        record = ledger.get(ref)
        if record is not None and record.case_id == case_id:
            records.append(record)
    return records


def _evidence_matches(record: EvidenceRecord, hints: set[str]) -> bool:
    kind, *identities = _subject_parts(record.subject_key)
    if hints & _normalized((record.subject_key, *identities)):
        return True
    if kind != "BGP_PEER":
        return False
    peers = record.fact.get("peers")
    return isinstance(peers, list) and any(
        isinstance(row, dict)
        and isinstance(address := row.get("peer"), str)
        and address.casefold() in hints
        for row in peers
    )


def _subject_parts(key: str) -> tuple[str, ...]:
    try:
        parts = json.loads(key)
    except ValueError:
        return (key, key)
    if isinstance(parts, list) and all(isinstance(part, str) for part in parts):
        return tuple(parts) if parts else (key, key)
    return (key, key)


def _summarize_evidence(
    record: EvidenceRecord, *, active: bool, target: ContextEpochs, hints: set[str], limit: int
) -> EvidenceSummary:
    """从当前安装能力的规范化字段取出可读事实，限制邻居列表长度。"""
    kind = _subject_parts(record.subject_key)[0]
    fact: dict[str, JsonValue] = {}
    omitted = 0
    if kind == "BGP_ROUTE":
        for key in ("prefix", "present"):
            if key in record.fact:
                value = record.fact[key]
                if isinstance(value, (str, bool)):
                    fact[key] = value
    elif kind == "BGP_PEER":
        for key in ("peer_count", "router_id", "local_as"):
            value = record.fact.get(key)
            if isinstance(value, (str, int)):
                fact[key] = value
        peers: list[dict[str, JsonValue]] = []
        raw_peers = record.fact.get("peers")
        if isinstance(raw_peers, list):
            for peer in raw_peers:
                if isinstance(peer, dict):
                    peers.append(
                        {
                            key: value
                            for key in ("peer", "remote_as", "state")
                            if isinstance(value := peer.get(key), (str, int))
                        }
                    )
            peers.sort(key=lambda peer: str(peer.get("peer", "")).casefold() not in hints)
            fact["peers"] = list(peers[:limit])
            omitted = len(peers) - min(len(peers), limit)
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
