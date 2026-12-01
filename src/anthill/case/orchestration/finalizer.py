"""Case-side authority and persistence for the diagnosis supervisor's tools."""

from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast

from pydantic import JsonValue

from anthill.case.budget import BudgetLedger
from anthill.case.diagnosis_trace import DiagnosisTrace
from anthill.case.epistemic_history import EpistemicCommit
from anthill.case.evidence_access import EvidenceAccess
from anthill.case.orchestration.epistemic_state import (
    EpistemicState,
)
from anthill.case.orchestration.explanation_graph import (
    build_explanation_graph,
    build_reasoning_state,
    decisive_finding_ids,
    reasoning_state_projection,
)
from anthill.case.orchestration.verification_host import (
    VerificationHost,
)
from anthill.case.presentation import render_diagnosis_result, render_diagnosis_stop
from anthill.case.sqlite_store import DomainTransaction
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.commands import CaseRunResult
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpistemicStateSummary,
)
from anthill.contracts.diagnosis import (
    DiagnosisResult,
)
from anthill.contracts.enums import (
    CaseStatus,
    DiagnosisDecision,
)
from anthill.contracts.explanation import DiagnosisDecisionInput
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.goals import (
    VerificationAssignment,
    VerificationReport,
)
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.scopes import InvestigationScope
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    ConcludeAction,
    DiagnosisStop,
    DiagnosisTurn,
)
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.evidence.observations import InMemoryObservationStore
from anthill.knowledge.skills import SkillSessionState


class _DecisionInput(Protocol):
    def __call__(
        self, context: ContextPack, *, category: DiagnosisDecision, turn: DiagnosisTurn | None,
    ) -> DiagnosisDecisionInput: ...


def _build_certainty_disclaimer(
    *,
    stop_code: str,
    stop_reason: str,
    unresolved_unknowns: Sequence[object],
    trace_events: Sequence[Mapping[str, object]],
    observations: Sequence[object],
    competing_hypotheses: bool,
    archive_failed: bool,
) -> str:
    """Build an accurate certainty disclaimer from actual stop reasons and unresolved state."""
    reason_codes: set[str] = {stop_code}
    has_open_unknown = bool(unresolved_unknowns)

    for event in trace_events:
        if event.get("kind") != "verification_report":
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            continue
        report_stop = payload.get("stop_reason")
        if isinstance(report_stop, str):
            reason_codes.add(report_stop)
        for code in payload.get("reason_codes", ()):
            if isinstance(code, str):
                reason_codes.add(code)

    obs_failed = archive_failed or any(
        getattr(obs, "raw_archive_status", None) == "FAILED"
        or getattr(getattr(obs, "status", None), "value", getattr(obs, "status", None))
        in {"FAILED", "TIMED_OUT"}
        for obs in observations
    )
    obs_permission = any(
        getattr(obs, "error_code", None) in {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED"}
        for obs in observations
    )

    all_codes = reason_codes
    limitations: list[str] = []
    if all_codes & {"UNSUPPORTED", "UNSUPPORTED_SEMANTICS", "PREDICATE_UNREGISTERED", "CAPABILITY_UNAVAILABLE"}:
        limitations.append("predicate or verification capability unsupported")
    if all_codes & {"CHECKER_UNAVAILABLE", "REQUIREMENT_RULE_UNAVAILABLE"}:
        limitations.append("deterministic Checker unavailable")
    if (
        obs_permission
        or bool(all_codes & {"PERMISSION_DENIED", "READ_NOT_AUTHORIZED", "ASSIGNMENT_REJECTED"})
        or "READ_NOT_AUTHORIZED" in stop_reason
        or "PERMISSION_DENIED" in stop_reason
    ):
        limitations.append("read or verification permission denied")
    if all_codes & {
        "INVESTIGATION_BUDGET_EXHAUSTED",
        "LLM_CALL_BUDGET_EXHAUSTED",
        "BUDGET_EXCEEDED",
        "VERIFICATION_BUDGET_EXHAUSTED",
        "SUPERVISOR_TURN_LIMIT",
        "ROUND_LIMIT",
        "DEADLINE_REACHED",
        "DIAGNOSIS_READ_DEADLINE",
        "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED",
    }:
        limitations.append("resource budget or turn/deadline limit exhausted")
    if obs_failed or bool(
        all_codes & {
            "RAW_OUTPUT_ARCHIVE_FAILED",
            "SUPERVISOR_MODEL_FAILED",
            "PLANNER_MODEL_FAILED",
            "CHECKER_EXECUTION_FAILED",
        }
    ):
        limitations.append("read or verification execution failed")
    if (
        has_open_unknown
        or bool(all_codes & {"NO_PROGRESS", "EVIDENCE_REQUIRED", "MISSING_EVIDENCE"})
        or (stop_code == "ABSTAIN" and not limitations)
    ):
        limitations.append("insufficient field evidence or unresolved critical unknowns")
    if competing_hypotheses:
        limitations.append("multiple competing explanations remain unresolved")
    if not limitations:
        limitations.append(f"undetermined limitation ({stop_code})")

    return (
        "Diagnosis abstained due to: "
        + "; ".join(limitations)
        + ". Candidate interpretations and hypotheses grounded in raw EvidenceSpans "
        "do not constitute deterministic Checker verdicts and do not grant repair authorization."
    )


def finalize_diagnosis(
    *,
    stop: DiagnosisStop,
    formal_result: DiagnosisResult | None,
    get_case: Callable[[], CaseRecord],
    scope: InvestigationScope,
    ledger: InMemoryEvidenceLedger,
    trace: DiagnosisTrace,
    budget: BudgetLedger,
    epochs: ContextEpochs,
    epistemic: EpistemicState,
    approved_turn: DiagnosisTurn | None,
    access: EvidenceAccess | None,
    skill_state: SkillSessionState,
    committed_observations: Sequence[ObservationRecord],
    completed_assessments: Mapping[str, tuple[VerificationHost, VerificationAssignment]],
    completed_reports: Mapping[str, VerificationReport],
    hypothesis_bindings: Mapping[str, tuple[tuple[str, int], ...]],
    epistemic_commits: Sequence[EpistemicCommit],
    historical_findings: Mapping[str, VerificationFinding],
    archive_failed: bool,
    no_progress: int,
    consecutive_rejections: JsonValue,
    persist_material: Callable[
        [DomainTransaction, str, InMemoryObservationStore, InMemoryEvidenceLedger], None
    ],
    persist_budget: Callable[[DomainTransaction], None],
    pack: Callable[[], ContextPack],
    current_epistemic: Callable[[], EpistemicStateSummary],
    decision_input: _DecisionInput,
    current_pairs: Callable[[], tuple[tuple[AtomicClaim, VerificationFinding], ...]],
) -> CaseRunResult:
    status = (
        CaseStatus.COMPLETED if formal_result is not None else
        CaseStatus.FAILED if stop.code == "SUPERVISOR_MODEL_FAILED" else CaseStatus.ABSTAINED
    )

    def persist_stop(tx: DomainTransaction) -> None:
        persist_material(tx, get_case().case_id, InMemoryObservationStore(), ledger)
        persist_budget(tx)
        case = get_case()
        tx.replace(case.advance(status), expected_revision=case.revision)

    final_pack = pack()
    _final_epistemic = current_epistemic()
    _l5_input = decision_input(
        final_pack, category=stop.decision, turn=approved_turn if formal_result else None,
    )
    if formal_result is not None:
        _l5_input = _l5_input.model_copy(update={
            "conclude_eligible": True,
            "note": "Conclusion accepted by Host; checks record the pre-admission projection.",
        })
    _hypotheses_json = [
        {
            **h.model_dump(mode="json"),
            "knowledge_refs": list(
                epistemic._hypotheses[h.ref].current.knowledge_refs
                if h.ref in epistemic._hypotheses else ()
            ),
        }
        for h in _final_epistemic.hypotheses
    ]
    open_assessments = [
        {
            "assessment": assessment.model_dump(mode="json"),
            "hypothesis_refs": list(source_assignment.goal.hypothesis_refs),
            "binding_current": all(
                any(row.ref == ref and row.last_revision == revision
                    for row in _final_epistemic.hypotheses)
                for ref, revision in hypothesis_bindings[source_assignment.assignment_ref]
            ),
            "goal_analysis_history": [
                row.model_dump(mode="json")
                for row in assessment_host.goal_analysis_history(source_assignment)
            ],
            "historical_status": (
                report.agent_assessment.status if report.agent_assessment else None
            ),
            "historical_stop": (
                report.investigation.assessment_stop.model_dump(mode="json")
                if report.investigation and report.investigation.assessment_stop else None
            ),
        }
        for goal_ref, (assessment_host, source_assignment) in completed_assessments.items()
        if (assessment := assessment_host.assessment_projection(source_assignment)) is not None
        and (report := completed_reports.get(goal_ref)) is not None
    ]
    _spans_json = [span.model_dump(mode="json") for span in (access.spans(limit=None) if access else ())]
    _interps_json = [
        row for row in epistemic.interpretations()
        if epistemic.interpretation_is_current(row["ref"], row["revision"])
    ]
    projected_knowledge = {
        skill_state.canonical_ref(item): item for item in skill_state.historical_slices()
    }
    for checkpoint in epistemic_commits:
        for item in checkpoint.knowledge:
            projected_knowledge.setdefault(item.ref, item.slice)
    _knowledge_json = [item.model_dump(mode="json") for item in projected_knowledge.values()]
    finding_claims = {ref: claim for checkpoint in epistemic_commits
                      for ref, claim in checkpoint.finding_claims.items()}
    final_finding_refs = {row.finding.finding_id for row in final_pack.finding_summary}
    _explanation_graph = build_explanation_graph(
        case_id=get_case().case_id,
        revision=scope.revision,
        evidence_version=_l5_input.evidence_version,
        hypotheses=_hypotheses_json,
        critical_unknowns=[u.model_dump(mode="json") for u in _final_epistemic.critical_unknowns],
        findings=[
            {
                "finding_id": item.finding.finding_id,
                "claim_id": item.finding.claim_id,
                "assertion_truth": item.finding.assertion_truth.value,
                "evidence_refs": list(item.finding.evidence_refs),
                # 判据所需的三项**必须**一起传：少了它们，投影只能退回"只看真值"，
                # 而这正是审计 R-02 指出的"图谱与准入判据不一致"的根因。
                "epoch_match": item.epoch_match.value,
                "unavailable_evidence_refs": list(item.unavailable_evidence_refs),
                "checker_id": item.finding.checker_id,
                "checker_version": item.finding.checker_version,
            }
            for item in final_pack.finding_summary
        ] + [
            {**finding.model_dump(mode="json"), "epoch_match": "MISMATCH"}
            for ref, finding in historical_findings.items() if ref not in final_finding_refs
        ],
        evidence=[
            record.model_dump(mode="json") for record in ledger.all_for_case(get_case().case_id)
        ],
        spans=_spans_json,
        interpretations=_interps_json,
        knowledge_slices=_knowledge_json,
        knowledge_resolver=lambda ref: ref if ref in projected_knowledge
        else skill_state.resolve_knowledge_ref(ref),
        observations=[row.model_dump(mode="json") for row in committed_observations],
        assessment_records=(row for entry in epistemic_commits for row in entry.records),
        open_assessments=open_assessments,
        interpretation_history=epistemic.interpretation_history.values(),
        current_interpretations=frozenset(
            (row["ref"], row["revision"]) for row in _interps_json
        ),
        assessment_interpretation_revisions={
            row.assessment_id: entry.interpretation_revisions
            for entry in epistemic_commits for row in entry.records
        },
        finding_claims=finding_claims,
    )
    _reasoning = build_reasoning_state(
        case_id=get_case().case_id,
        config_epoch=epochs.config_epoch or "",
        trace_events=trace.events,
        hypotheses=_hypotheses_json,
    )

    terminal_refs = decisive_finding_ids(final_pack.finding_summary)
    fallback_blockers = {
        ref for row in _l5_input.hypotheses for ref in row.necessary_unknown_refs
    } & {row.ref for row in _l5_input.unresolved_critical_unknowns}
    blocking_refs = (
        approved_turn.action.blocking_unknown_refs
        if approved_turn and isinstance(approved_turn.action, AbstainAction)
        else tuple(sorted(fallback_blockers))
    )
    partial: dict[str, JsonValue] = {
        "decision_stop_code": (
            stop.code if approved_turn and isinstance(approved_turn.action, (ConcludeAction, AbstainAction)) else None
        ),
        "candidate_localizations": {
            item.ref: item.most_specific_localization
            for item in _l5_input.hypotheses if item.most_specific_localization
            and item.explanation_status != "CONTRADICTED"
        },
        "candidate_hypotheses": [
            item.ref for item in _l5_input.hypotheses if item.explanation_status != "CONTRADICTED"
        ],
        "localization_support": {
            item.ref: [ref for basis in item.supports for ref in basis.basis_ids]
            for item in _l5_input.hypotheses
        },
        "open_critical_unknowns": cast(
            list[JsonValue],
            [item.model_dump(mode="json") for item in _l5_input.unresolved_critical_unknowns],
        ),
        "blocking_unknown_refs": [ref for ref in blocking_refs],
        "follow_up": (
            approved_turn.action.follow_up
            if approved_turn and isinstance(approved_turn.action, AbstainAction) else None
        ),
        "candidate_interpretations": cast(list[JsonValue], _interps_json),
        "supporting_spans": cast(list[JsonValue], _spans_json),
        "used_knowledge": cast(
            list[JsonValue],
            [
                {
                    "skill_id": ks["skill_id"],
                    "skill_version": ks["skill_version"],
                    "section_id": ks["section_id"],
                    "content_digest": ks["content_digest"],
                    "applicability_status": ks["applicability_status"],
                }
                for ks in _knowledge_json
            ],
        ),
        "verified_claims": cast(list[JsonValue], sorted(terminal_refs)),
        "verified_claim_details": [
            {
                "claim": claim.model_dump(mode="json"),
                **finding.model_dump(mode="json"),
                "applicability": "CURRENT",
            }
            for claim, finding in current_pairs() if finding.finding_id in terminal_refs
        ],
        "open_assessments": cast(list[JsonValue], open_assessments),
        "competing_hypotheses": [
            [item.ref, other]
            for item in _l5_input.hypotheses
            for other in item.alternative_to
        ],
        "explanation_graph_summary": {
            "nodes": len(_explanation_graph.nodes),
            "edges": len(_explanation_graph.edges),
            "source_observation_count": _explanation_graph.source_observation_count,
        },
        "certainty_disclaimer": _build_certainty_disclaimer(
            stop_code=stop.code,
            stop_reason=stop.reason,
            unresolved_unknowns=_l5_input.unresolved_critical_unknowns,
            trace_events=trace.events,
            observations=final_pack.observation_summary,
            competing_hypotheses=bool(
                [item.ref for item in _l5_input.hypotheses if item.explanation_status != "CONTRADICTED"][1:]
                or [
                    (item.ref, other)
                    for item in _l5_input.hypotheses
                    for other in item.alternative_to
                ]
            ),
            archive_failed=archive_failed,
        ),
    }
    if _l5_input.unresolved_critical_unknowns and not partial["follow_up"]:
        partial["follow_up"] = (
            "Resolve the remaining decision-relevant conditions before repair analysis."
        )
    trace.append(
        "diagnosis_stopped",
        {
            "reason": stop.reason,
            "status": status.value,
            "stop_code": stop.code,
            "partial_diagnosis": partial if status is CaseStatus.ABSTAINED else None,
            "consecutive_no_progress": no_progress,
            "consecutive_rejections": consecutive_rejections,
            "verification_budget_used": {key.value: value for key, value in budget.used.items()},
            "verification_budget_limits": {
                key.value: value for key, value in budget.limits.items()
            },
            # L4-P1：收口时把持久认识状态落到审计（假设生命周期 + CU 决议）。
            "epistemic_state": _final_epistemic.model_dump(mode="json"),
            # L4-P3：E–C–H 投影、解释审计容器、L5 输入准备。
            "reasoning_state": reasoning_state_projection(_reasoning),
            "explanation_graph": _explanation_graph.model_dump(mode="json"),
            "l5_input": _l5_input.model_dump(mode="json"),
        },
        commit=persist_stop if formal_result is None else persist_budget,
    )
    return CaseRunResult(
        case_id=get_case().case_id,
        status=status,
        diagnosis_ref=(f"diagnosis-result:{get_case().case_id}" if formal_result
                       else f"diagnosis-trace:{get_case().case_id}"),
        diagnosis_result=formal_result,
        partial_diagnosis=partial if status is CaseStatus.ABSTAINED else None,
        rendered_answer=(
            render_diagnosis_result(formal_result, get_case().task.output_spec, get_case().task)
            if formal_result else render_diagnosis_stop(status, stop.reason, partial)
        ),
        context_pack=final_pack,
        diagnosis_trace=tuple(trace.events),
    )
