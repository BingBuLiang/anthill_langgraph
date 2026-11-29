"""Plan 02.5-P1 Part B tests: question protocol, closure relevance, material refs, duplicate reads."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from anthill.case.orchestration.decision_admission import admit_conclusion
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.case.orchestration.explanation_graph import build_decision_input
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EvidenceSummary,
    EpochMatch,
    EpistemicStateSummary,
    FindingSummary,
)
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.observations import ObservationRecord
from anthill.contracts.enums import (
    CaseStatus,
    EvidenceOrigin,
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvaluationContext, EvidenceRecord, VersionAnchor
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn


def _admission_fixture() -> tuple[
    CaseRecord, ContextPack, dict[str, EvidenceRecord], dict[str, FindingSummary],
]:
    now = datetime.now(UTC)
    task = TaskContract(
        question="BGP peer is down.",
        goal=DiagnosisGoal.model_validate({"symptoms": [{"symptom_id": "S1", "description": "BGP down"}]}),
        readable_devices=frozenset({"CE"}),
        allowed_operations=frozenset({"READ_BGP_PEER"}),
    )
    case = CaseRecord(case_id="case:partb", revision=1, task=task, status=CaseStatus.RUNNING)
    ev = EvidenceRecord(
        evidence_id="ev:1",
        observation_id="obs:1",
        case_id="case:partb",
        subject_key="CE/bgp_peer/192.0.2.6",
        origin=EvidenceOrigin.OBSERVED_STATE,
        capability="READ_BGP_PEER",
        parser_version="frr-1.0",
        fact={"peer": "192.0.2.6", "session_state": "Active"},
        coverage=Coverage(domain="bgp-peer", completeness="COMPLETE", negative_proof="CLOSED_WORLD"),
        version=VersionAnchor(observed_at=now, config_epoch="cfg1", state_epoch="st1"),
    )
    claim = AtomicClaim.model_validate({
        "predicate": PredicateName.EQUALS,
        "subject": {
            "object_type": ObjectType.BGP_PEER,
            "identity": {"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "192.0.2.6"},
        },
        "scope": {"device": "CE", "vrf": "default", "afi_safi": "ipv4"},
        "args": {"attribute": "session_state", "expected": "Established"},
    })
    finding = VerificationFinding(
        finding_id="vf-1",
        claim_id="claim:1",
        predicate_truth=TruthValue.FALSE,
        assertion_truth=TruthValue.FALSE,
        evaluation=EvaluationContext(
            target_time=now,
            config_epoch="cfg1",
            state_epoch="st1",
            checker_model_version="1.0",
        ),
        evidence_refs=("ev:1",),
        checker_id="bgp-peer",
        checker_version="1.0",
    )
    fs = FindingSummary(claim=claim, finding=finding, epoch_match=EpochMatch.MATCH)
    ctx = ContextPack.model_construct(
        case_id="case:partb",
        target_epochs=ContextEpochs(config_epoch="cfg1", state_epoch="st1"),
        question=task.question,
        diagnosis_goal=task.goal,
        finding_summary=(fs,),
        epistemic_state=EpistemicStateSummary(),
        evidence_summary=(EvidenceSummary(
            evidence_id=ev.evidence_id, observation_id=ev.observation_id, subject_key=ev.subject_key,
            origin=ev.origin, coverage=ev.coverage, version=ev.version, epoch_match=EpochMatch.MATCH,
            active=True, parser_version=ev.parser_version, semantic_model_version=None, fact=ev.fact,
        ),),
    )
    return case, ctx, {"ev:1": ev}, {"vf-1": fs}


def _observations(evidence):
    return {row.observation_id: ObservationRecord(
        observation_id=row.observation_id, request_id="request:fixture", case_id=row.case_id,
        device="CE", operation=row.capability, status="SUCCEEDED", collected_at=row.version.observed_at,
    ) for row in evidence.values()}


@pytest.mark.parametrize(
    "scenario", [
        "current", "committed", "insufficient", "override", "invalid", "unknown",
        "stale_support", "unresolved", "multiple_blockers", "blocking_unknown", "duplicate",
    ],
)
def test_closure_skips_historical_ordinary_questions_without_backfill(scenario: str) -> None:
    case, ctx, evidence, _ = _admission_fixture()
    state = EpistemicState(case_id="case:partb")
    state.record_turn({
        "hypotheses": [
            {"ref": "H1", "assessment": "PROPOSED", "mechanism": "Session Active.", "rationale": "Check CE."},
            {"ref": "H2", "assessment": "PROPOSED", "mechanism": "Hold timer expired.", "rationale": "Check timer."},
        ],
        "critical_unknowns": [
            {"ref": "Q-hist-h2", "hypothesis_refs": ["H2"], "question": "What is hold timer on H2?"},
            {"ref": "Q-ans-h1", "hypothesis_refs": ["H1"], "question": "Was BGP config checked?"},
            {"ref": "Q-drop-h1", "hypothesis_refs": ["H1"], "question": "Are interface counters clean?"},
        ],
        "question_dispositions": [
            {"question_ref": "Q-ans-h1", "outcome": "ANSWERED", "reason": "Confirmed.", "answer": "Yes", "basis_refs": ["ev:1"]},
            {"question_ref": "Q-drop-h1", "outcome": "DROPPED", "reason": "Irrelevant once Active observed."},
        ],
    }, revision=0)
    state.record_turn({
        "hypotheses": [
            {
                "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
                "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
                "evidence_refs": ["ev:1"],
                "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            },
            {
                "ref": "H2", "assessment": "WEAKENED", "mechanism": "Hold timer expired.",
                "rationale": "Refuted.", "fault_targets": ["CE"],
                "conflicting_findings": ["vf-1"], "explanation_status": "CONTRADICTED",
            },
        ],
    }, revision=1)
    projected = state.summary()
    resolved_turn = DiagnosisTurn.model_validate({
        "hypotheses": [
            {
                "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
                "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
                "evidence_refs": ["ev:1"],
                "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            },
            {
                "ref": "H2", "assessment": "WEAKENED", "mechanism": "Hold timer expired.",
                "rationale": "Refuted.", "fault_targets": ["CE"],
                "conflicting_findings": ["vf-1"], "explanation_status": "CONTRADICTED",
            },
        ],
        "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H1"],
            "explained_symptoms": ["S1"],
            "causal_adequacy": {"evidence_refs": ["ev:1"], "rationale": "Session Active."},
            "anchors": [{
                "hypothesis_ref": "H1", "kind": "NON_CONFIGURATION", "device": "CE",
                "subject_key": "CE/bgp_peer/192.0.2.6", "evidence_ref": "ev:1",
                "contribution": "Peer Active.",
            }],
            "alternatives": [{"hypothesis_ref": "H2", "disposition": "REFUTED", "evidence_refs": ["ev:1"], "rationale": "Contradicted by observation."}],
        },
    })
    resolved_turn = resolved_turn.model_copy(update={
        "decision_proposal": resolved_turn.action.to_decision_proposal(
            case_revision=1, scope_revision=0, evidence_version="sha256:0",
        ),
    })
    ready = build_decision_input(
        case_id=case.case_id, scope_revision=0, evidence_version="sha256:0",
        hypotheses=[row.model_dump(mode="json") for row in projected.hypotheses],
        critical_unknowns=[row.model_dump(mode="json") for row in projected.critical_unknowns],
        available_findings={"vf-1": "FALSE"}, budget_used={}, budget_limits={}, constraints=(),
        decision_category="CONCLUDE", selected_refs=frozenset({"H1"}),
        grounded_anchor_refs=frozenset({"H1"}),
    )
    assert projected.hypotheses[0].explanation_status == "ADEQUATE"
    assert ready.conclude_eligible is False
    if scenario != "current":
        committed = projected.hypotheses[0]
        if scenario == "insufficient":
            committed = committed.model_copy(update={"explanation_status": "INSUFFICIENT"})
        elif scenario == "invalid":
            committed = committed.model_copy(update={"assessment": "INVALID"})
        elif scenario == "unresolved":
            committed = committed.model_copy(update={"unresolved_preconditions": ("Q-missing",)})
        ctx = ctx.model_copy(update={"epistemic_state": projected.model_copy(update={
            "hypotheses": (committed, *projected.hypotheses[1:]),
        })})
        if scenario == "override":
            revised = resolved_turn.hypotheses[0].model_copy(update={
                "explanation_status": "INSUFFICIENT",
            })
            resolved_turn = resolved_turn.model_copy(update={"hypotheses": (revised,)})
        elif scenario != "multiple_blockers":
            resolved_turn = resolved_turn.model_copy(update={"hypotheses": ()})
        if scenario == "multiple_blockers":
            first = resolved_turn.hypotheses[0].model_copy(update={
                "unresolved_preconditions": ("peer established", "route present"),
            })
            second = resolved_turn.hypotheses[1].model_copy(update={
                "unresolved_preconditions": ("timer verified",),
                "explanation_status": "INSUFFICIENT",
            })
            resolved_turn = resolved_turn.model_copy(update={
                "hypotheses": (first, second),
                "decision_proposal": resolved_turn.decision_proposal.model_copy(update={
                    "selected_hypotheses": ("H1", "H2"),
                    "blocking_unknown_refs": ("Q-block",),
                }),
            })
        elif scenario == "blocking_unknown":
            resolved_turn = resolved_turn.model_copy(update={
                "decision_proposal": resolved_turn.decision_proposal.model_copy(update={
                    "blocking_unknown_refs": ("Q-block",),
                }),
            })
        if scenario == "unknown":
            ctx = ctx.model_copy(update={"epistemic_state": EpistemicStateSummary()})
        elif scenario == "stale_support":
            ctx = ctx.model_copy(update={"evidence_summary": ()})
        elif scenario == "duplicate":
            proposal = resolved_turn.decision_proposal.model_copy(update={
                "selected_hypotheses": ("H1", "H1"),
            })
            resolved_turn = resolved_turn.model_copy(update={"decision_proposal": proposal})
        error = {
            "invalid": "INVALID_COMMITTED_HYPOTHESIS",
            "unknown": "UNKNOWN_SELECTED_HYPOTHESIS",
            "duplicate": "UNKNOWN_SELECTED_HYPOTHESIS",
        }.get(scenario)
        if error:
            with pytest.raises(ContractViolation, match=error):
                admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence, _observations(evidence))
            return
        if scenario == "multiple_blockers":
            with pytest.raises(ContractViolation, match="HYPOTHESIS_EVIDENCE_REQUIRED"):
                admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence, _observations(evidence))
            return
    result = admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence, _observations(evidence))
    assert result.proposal.selected_hypotheses == ("H1",)


def test_necessary_superseded_question_is_separate_from_structural_admission() -> None:
    case, ctx, evidence, _ = _admission_fixture()
    state = EpistemicState(case_id="case:partb")
    state.record_turn({
        "hypotheses": [{
            "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
            "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
            "evidence_refs": ["ev:1"],
            "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
            "necessary_unknown_refs": ["Q-nec"],
        }],
        "critical_unknowns": [
            {"ref": "Q-open", "hypothesis_refs": ["H1"], "question": "Unassessed open question?"},
            {"ref": "Q-nec", "hypothesis_refs": ["H1"], "question": "Necessary formal check?"},
        ],
    }, revision=0)
    # Superseding Q-nec and dropping Q-open still cannot bypass C1_NECESSARY_UNKNOWN_OPEN.
    state.record_turn({
        "hypotheses": [],
        "critical_unknowns": [
            {"ref": "Q-nec-2", "hypothesis_refs": ["H1"], "question": "Rephrased?", "supersedes_ref": "Q-nec"},
        ],
        "question_dispositions": [
            {"question_ref": "Q-open", "outcome": "DROPPED", "reason": "No longer needed."},
            {"question_ref": "Q-nec-2", "outcome": "ANSWERED", "reason": "Answered informally.", "answer": "Yes", "basis_refs": ["ev:1"]},
        ],
    }, revision=1)
    projected = state.summary()
    from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn
    resolved_turn = DiagnosisTurn.model_validate({
        "hypotheses": [{
            "ref": "H1", "assessment": "SUPPORTED", "mechanism": "Session Active.",
            "rationale": "Confirmed by vf-1.", "fault_targets": ["CE"],
            "evidence_refs": ["ev:1"],
            "explanation_status": "ADEQUATE", "most_specific_localization": "CE peer 192.0.2.6",
        }],
        "action": {
            "kind": "CONCLUDE", "selected_hypotheses": ["H1"],
            "explained_symptoms": ["S1"],
            "causal_adequacy": {"evidence_refs": ["ev:1"], "rationale": "Session Active."},
            "anchors": [{
                "hypothesis_ref": "H1", "kind": "NON_CONFIGURATION", "device": "CE",
                "subject_key": "CE/bgp_peer/192.0.2.6", "evidence_ref": "ev:1",
                "contribution": "Peer Active.",
            }],
        },
    })
    resolved_turn = resolved_turn.model_copy(update={
        "decision_proposal": resolved_turn.action.to_decision_proposal(
            case_revision=1, scope_revision=0, evidence_version="sha256:0",
        ),
    })
    ready = build_decision_input(
        case_id=case.case_id, scope_revision=0, evidence_version="sha256:0",
        hypotheses=[row.model_dump(mode="json") for row in projected.hypotheses],
        critical_unknowns=[row.model_dump(mode="json") for row in projected.critical_unknowns],
        available_findings={"vf-1": "FALSE"}, budget_used={}, budget_limits={}, constraints=(),
        decision_category="CONCLUDE", selected_refs=frozenset({"H1"}),
        grounded_anchor_refs=frozenset({"H1"}),
    )
    assert ready.conclude_eligible is False
    result = admit_conclusion(case, resolved_turn, ctx, projected, ready, evidence, _observations(evidence))
    assert result.proposal.selected_hypotheses == ("H1",)
