"""Hypothesis basis admission, revision and projection."""

from types import SimpleNamespace

import pytest

from anthill.case.orchestration.diagnosis import (
    _bind_hypothesis_updates,
    _bind_interpretation_evidence_refs,
    _review_turn,
    _span_reference_verdict,
)
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.case import DiagnosisGoal, TaskContract
from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.context_pack import (
    ContextEpochs,
    ContextPack,
    EpochMatch,
    EvidenceSummary,
    FindingSummary,
    PackContextNeeds,
    PackNetworkContext,
    PackScope,
    PackTaskConstraints,
)
from anthill.contracts.diagnosis import CandidateInterpretation
from anthill.contracts.enums import (
    ObjectType,
    PredicateName,
    TruthValue,
)
from anthill.contracts.errors import (
    ContractViolation,
    PermissionDenied,  # noqa: F401  (契约可读性参考)
)
from anthill.contracts.evidence import EvaluationContext
from anthill.contracts.findings import VerificationFinding
from anthill.contracts.scopes import ScopeReadiness
from anthill.diagnosis.general_diagnosis.supervisor import (
    AbstainAction,
    DiagnosisProposal,
    DiagnosisTurn,
    Hypothesis,
)

_CASE = "case:p2"
_EPOCHS = ContextEpochs(config_epoch="config:2", state_epoch="state:2")
_RTR = "rtr-1"
_POL = "POL-1"


# --------------------------------------------------------------------------- #
# fixture 工厂：沿用 test_p2_hypothesis_lineage 的 E-C-H 构造 pattern。
# --------------------------------------------------------------------------- #
def _finding(finding_id: str, *, truth: TruthValue = TruthValue.TRUE) -> VerificationFinding:
    return VerificationFinding(
        finding_id=finding_id,
        claim_id=f"claim:{finding_id}",
        evaluation=EvaluationContext(
            config_epoch="config:2", state_epoch="state:2", checker_model_version="bgp-1"
        ),
        predicate_truth=truth,
        assertion_truth=truth,
        evidence_refs=(f"ev:{finding_id}",),
        checker_version="bgp-1",
    )


def _summary(*finding_ids: str) -> tuple[FindingSummary, ...]:
    return tuple(
        FindingSummary(
            claim=AtomicClaim(
                predicate=PredicateName.EXISTS,
                subject=ObjectRef(
                    object_type=ObjectType.DEVICE,
                    identity={"device": _RTR},
                ),
                scope=ClaimScope(device=_RTR),
            ),
            finding=_finding(fid),
            epoch_match=EpochMatch.MATCH,
        )
        for fid in finding_ids
    )


def _pack(finding_summaries: tuple[FindingSummary, ...] = ()) -> ContextPack:
    return ContextPack(
        case_id=_CASE,
        diagnosis_goal=DiagnosisGoal.single_symptom("route missing", object_hints=(_RTR,)),
        task_constraints=PackTaskConstraints(
            revision=0,
            readable_devices=(),
            denied_read_devices=(),
            excluded_fault_targets=(),
            allowed_operations=(),
            denied_operations=(),
        ),
        investigation_scope=PackScope(
            scope_id="scope:t",
            revision=0,
            readiness=ScopeReadiness.READY,
            readiness_detail="",
            observation_targets=(),
            fault_search_targets=(),
            frontier_targets=(),
            protocol_domains=(),
            candidate_domains=(),
        ),
        target_epochs=_EPOCHS,
        network_context=PackNetworkContext(revision=0, relevant_relations=()),
        context_needs=PackContextNeeds(revision=0),
        evidence_summary=(),
        finding_summary=finding_summaries,
        available_capabilities=(),
        budget_stage="VERIFICATION",
        remaining_budget={},
    )


def _task() -> TaskContract:
    return TaskContract(
        question="Why is the route missing?",
        goal=DiagnosisGoal.single_symptom("route missing", object_hints=(_RTR,)),
        readable_devices=frozenset({_RTR}),
        denied_read_devices=frozenset(),
        excluded_fault_targets=frozenset(),
    )


def _hypothesis(
    ref: str,
    *,
    assessment: str = "PROPOSED",
    support: tuple[str, ...] = (),
    conflict: tuple[str, ...] = (),
    explanation_status: str | None = None,
    unresolved_preconditions: tuple[str, ...] = (),
    most_specific_localization: str | None = None,
    alternative_to: tuple[str, ...] = (),
) -> Hypothesis:
    return Hypothesis(
        ref=ref,
        mechanism=f"{ref} mechanism",
        rationale=f"{ref} rationale",
        assessment=assessment,
        fault_targets=(),
        supports=({"meaning": "Support", "basis_ids": support},) if support else (),
        conflicts=({"meaning": "Counterevidence", "basis_ids": conflict},) if conflict else (),
        explanation_status=explanation_status,
        unresolved_preconditions=unresolved_preconditions,
        most_specific_localization=most_specific_localization,
        alternative_to=alternative_to,
    )


def _turn(*hypotheses) -> DiagnosisTurn:
    return DiagnosisTurn(
        hypotheses=hypotheses,
        critical_unknowns=(),
        action=AbstainAction(reason="unit-test abstain placeholder"),
    )


# --------------------------------------------------------------------------- #
# 1. `_review_turn` 最小解释结构闸门（硬拒绝、结构化反馈）
# --------------------------------------------------------------------------- #
def test_interpretation_evidence_refs_and_span_feedback() -> None:
    evidence = SimpleNamespace(evidence_id="ev:one", active=True, epoch_match=EpochMatch.MATCH)
    pack = _pack().model_copy(update={"evidence_summary": (evidence,)})
    interp = CandidateInterpretation(ref="i1", claim_text="reading", evidence_refs=("ev:one",))
    turn = _turn().model_copy(update={"candidate_interpretations": (interp,)})
    assert _review_turn(
        turn, context=pack, task=_task(), known_hypotheses=set(), revision=0,
        required_stop=None,
    ) is None
    state = EpistemicState(case_id=_CASE)
    state.record_turn(turn, revision=1)
    assert state.interpretations()[0]["evidence_refs"] == ["ev:one"]
    replay = EpistemicState(case_id=_CASE)
    replay.record_turn(turn.model_dump(mode="json"), revision=1)
    assert replay.interpretations()[0]["evidence_refs"] == ["ev:one"]

    invalid = interp.model_copy(update={"evidence_refs": ("ev:missing",)})
    verdict = _review_turn(
        turn.model_copy(update={"candidate_interpretations": (invalid,)}), context=pack,
        task=_task(), known_hypotheses=set(), revision=0, required_stop=None,
    )
    assert verdict is not None
    assert verdict.feedback["field_path"] == "candidate_interpretations[0].evidence_refs"
    assert verdict.feedback["invalid_refs"] == ["ev:missing"]

    misplaced = interp.model_copy(update={"span_refs": ("ev:one", "span:missing")})
    access = SimpleNamespace(has_span=lambda ref: ref == "span:valid")
    verdict = _span_reference_verdict(
        turn.model_copy(update={"candidate_interpretations": (misplaced,)}), pack, access,
    )
    assert verdict is not None
    assert verdict.feedback["field_path"] == "candidate_interpretations[0].span_refs"
    assert verdict.feedback["invalid_refs"] == ["ev:one", "span:missing"]
    assert verdict.feedback["misplaced_evidence_refs"] == ["ev:one"]
    valid = interp.model_copy(update={"span_refs": ("span:valid",)})
    assert _span_reference_verdict(
        turn.model_copy(update={"candidate_interpretations": (valid,)}), pack, access,
    ) is None


def test_host_binds_only_visible_misplaced_evidence() -> None:
    evidence = SimpleNamespace(evidence_id="ev:one", active=True, epoch_match=EpochMatch.MATCH)
    pack = _pack().model_copy(update={"evidence_summary": (evidence,)})
    interp = CandidateInterpretation(
        ref="i1", claim_text="reading", span_refs=("ev:one", "span:missing"),
    )
    turn = _turn().model_copy(update={"candidate_interpretations": (interp,)})
    access = SimpleNamespace(has_span=lambda ref: False)
    bound = _bind_interpretation_evidence_refs(turn, pack, pack, access)
    assert bound.candidate_interpretations[0].evidence_refs == ("ev:one",)
    assert bound.candidate_interpretations[0].span_refs == ("span:missing",)
    assert _span_reference_verdict(bound, pack, access) is not None
    assert _bind_interpretation_evidence_refs(turn, pack, _pack(), access) == turn
    assert _bind_interpretation_evidence_refs(turn, _pack(), pack, access) == turn


def test_current_delivered_findings_are_bound_once_to_the_hypothesis() -> None:
    good, stale, opposing, undelivered, remote = _summary(
        "f:good", "f:stale", "f:opposes", "f:hidden", "f:remote",
    )
    stale = stale.model_copy(update={"epoch_match": EpochMatch.MISMATCH})
    remote = remote.model_copy(update={
        "claim": remote.claim.model_copy(update={"scope": ClaimScope(device="other")}),
    })
    pack = _pack((good, stale, opposing, undelivered, remote))
    pack = pack.model_copy(update={
        "task_constraints": pack.task_constraints.model_copy(
            update={"readable_devices": (_RTR, "other")},
        ),
    })
    cited = ["f:good", "f:stale", "f:opposes", "f:hidden", "f:remote"]
    read = {"device": _RTR, "operation": "READ_DEVICE_CONFIG", "purpose": "Check the policy."}
    proposal = DiagnosisProposal.model_validate({
        "action": {"kind": "READ_NETWORK", "request": read},
        "hypotheses": [{
            "ref": "H", "mechanism": "A local policy drops the route.",
            "rationale": "Evaluate the local policy.", "fault_targets": [_RTR],
            "supports": [{"meaning": "Local policy supports the hypothesis", "basis_ids": ["f:good"]}],
            "conflicts": [{"meaning": "Opposing evidence", "basis_ids": ["f:opposes"]}],
        }],
    })
    turn = _bind_hypothesis_updates(proposal, {}, pack, set(cited) - {"f:hidden"})
    assert turn.hypotheses[0].supports[0].basis_ids == ("f:good",)

    state = EpistemicState(case_id=_CASE)
    state.record_turn(turn, revision=0)
    snapshots = {"H": state._hypotheses["H"].current}
    revised = DiagnosisProposal.model_validate({
        "action": {"kind": "READ_NETWORK", "request": read},
        "hypotheses": [{"ref": "H", "mechanism": "No input arrived on the local device."}],
    })
    changed = _bind_hypothesis_updates(revised, snapshots, pack).hypotheses[0]
    assert changed.supports == changed.conflicts == ()
    assert changed.explanation_status == "INCOMPLETE"


@pytest.mark.parametrize("edit", [
    {"mechanism": "Different mechanism"},
    {"fault_targets": ["other"]},
    {"fault_targets": []},
])
def test_changed_hypothesis_requires_explicit_new_basis(edit) -> None:
    pack = _pack(_summary("f:good", "f:opposes"))
    state = EpistemicState(case_id=_CASE)
    state.record_turn(_turn(_hypothesis(
        "H", support=("f:good",),
        conflict=("f:opposes",),
    ).model_copy(update={"mechanism": "Original mechanism", "fault_targets": (_RTR,)})), revision=0)
    snapshots = {"H": state._hypotheses["H"].current}
    payload = {"action": {"kind": "ABSTAIN", "reason": "Review"},
               "hypotheses": [{"ref": "H", **edit}]}
    changed = _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), snapshots, pack).hypotheses[0]
    assert changed.supports == changed.conflicts == ()
    assert changed.explanation_status == "INCOMPLETE"
    payload["hypotheses"][0]["supports"] = [{"meaning": "Reassessed", "basis_ids": ["f:good"]}]
    rebound = _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), snapshots, pack, {"f:good"}).hypotheses[0]
    assert rebound.supports[0].basis_ids == ("f:good",)
    assert rebound.explanation_status == "ADEQUATE"


def test_unchanged_hypothesis_retains_support_when_basis_omitted() -> None:
    pack = _pack(_summary("f:good"))
    state = EpistemicState(case_id=_CASE)
    state.record_turn(_turn(_hypothesis(
        "H", support=("f:good",),
    ).model_copy(update={"mechanism": "Original mechanism", "fault_targets": (_RTR, "other")})), revision=0)
    snapshots = {"H": state._hypotheses["H"].current}
    for edit in ({}, {"mechanism": " Original  mechanism ", "fault_targets": ["other", _RTR]},
                 {"supports": [{"meaning": "No new basis"}]}):
        proposal = DiagnosisProposal.model_validate({
            "action": {"kind": "ABSTAIN", "reason": "Review"},
            "hypotheses": [{"ref": "H", **edit}],
        })
        result = _bind_hypothesis_updates(proposal, snapshots, pack).hypotheses[0]
        assert result.supports[0].basis_ids == ("f:good",)
        assert result.explanation_status == "ADEQUATE"


def test_committed_open_unknown_constrains_hypothesis_without_redeclaration() -> None:
    from anthill.contracts.context_pack import CriticalUnknownStateSummary, EpistemicStateSummary

    pack = _pack(_summary("f:good"))
    pack = pack.model_copy(update={"epistemic_state": EpistemicStateSummary(critical_unknowns=(
        CriticalUnknownStateSummary(ref="U", question="Is it true?", hypothesis_refs=("H",),
                                    disposition="OPEN"),
    ))})
    proposal = DiagnosisProposal.model_validate({
        "action": {"kind": "ABSTAIN", "reason": "Review"},
        "hypotheses": [{"ref": "H", "mechanism": "Mechanism", "rationale": "Reason",
                        "supports": [{"meaning": "Support", "basis_ids": ["f:good"]}]}],
    })
    hypothesis = _bind_hypothesis_updates(proposal, {}, pack).hypotheses[0]
    assert hypothesis.explanation_status == "INCOMPLETE"
    assert hypothesis.supports[0].basis_ids == ("f:good",)
    assert hypothesis.necessary_unknown_refs == ()


def test_visible_raw_evidence_is_bound_without_becoming_a_finding() -> None:
    pack = _pack(_summary("f:verified")).model_copy(update={"evidence_summary": (
        EvidenceSummary.model_construct(
            evidence_id="ev:current", active=True, epoch_match=EpochMatch.MATCH,
        ),
        EvidenceSummary.model_construct(
            evidence_id="ev:stale", active=True, epoch_match=EpochMatch.MISMATCH,
        ),
        EvidenceSummary.model_construct(
            evidence_id="ev:inactive", active=False, epoch_match=EpochMatch.MATCH,
        ),
    )})
    payload = {
        "action": {"kind": "ABSTAIN", "reason": "Review"},
        "hypotheses": [{
            "ref": "H", "mechanism": "Mechanism", "rationale": "Reason",
            "supports": [{"meaning": "Observation", "basis_ids": ["ev:current", "f:verified"]}],
            "conflicts": [{"meaning": "Possible counterexample", "basis_ids": ["ev:current"]}],
        }],
    }
    turn = _bind_hypothesis_updates(
        DiagnosisProposal.model_validate(payload), {}, pack, {"f:verified", "ev:current"},
    )
    hypothesis = turn.hypotheses[0]
    assert hypothesis.evidence_refs == ("ev:current",)
    assert hypothesis.supports[0].basis_ids == ("ev:current", "f:verified")
    assert hypothesis.conflicts[0].basis_ids == ("ev:current",)
    assert hypothesis.unresolved_preconditions == ()
    assert hypothesis.conflicts[0].basis_ids == ("ev:current",)
    assert _review_turn(
        turn, context=pack, task=_task(), known_hypotheses=set(), revision=0, required_stop=None,
    ) is None
    for ref in ("ev:stale", "ev:inactive", "ev:missing"):
        payload["hypotheses"][0]["supports"][0]["basis_ids"] = [ref]
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_BASIS"):
            _bind_hypothesis_updates(
                DiagnosisProposal.model_validate(payload), {}, pack, {"f:verified", "ev:current"},
            )


def test_basis_must_be_current_and_delivered_and_omission_adds_no_support() -> None:
    good, stale, hidden = _summary("f:good", "f:stale", "f:hidden")
    stale = stale.model_copy(update={"epoch_match": EpochMatch.MISMATCH})
    pack = _pack((good, stale, hidden))
    payload = {
        "action": {"kind": "ABSTAIN", "reason": "Insufficient evidence."},
        "hypotheses": [{"ref": "H", "mechanism": "A mechanism", "rationale": "A rationale",
                        "supports": [{"meaning": "Support"}]}],
    }
    proposal = DiagnosisProposal.model_validate(payload)
    assert _bind_hypothesis_updates(proposal, {}, pack, {"f:good"}).hypotheses[0].supports[0].basis_ids == ()
    for ref in ("f:stale", "f:hidden", "f:missing"):
        payload["hypotheses"][0]["supports"][0]["basis_ids"] = [ref]
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_BASIS"):
            _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), {}, pack, {"f:good", "f:stale"})
    properties = DiagnosisProposal.model_json_schema()["$defs"]["HypothesisUpdate"]["properties"]
    assert {"finding_refs", "supported_findings", "explanation_status", "assessment"}.isdisjoint(properties)
    assert {"supports", "conflicts", "fault_targets"} <= properties.keys()


# --------------------------------------------------------------------------- #
# 3. `EpistemicState` 确定性审计：档位变更的“为什么”结构化
# --------------------------------------------------------------------------- #
def test_summary_exposes_p2_explanation_fields() -> None:
    state = EpistemicState(case_id=_CASE)
    state.record_turn(_turn(_hypothesis(
        "H1", assessment="SUPPORTED", support=("finding:f1",), explanation_status="ADEQUATE",
    )), revision=1)
    (h,) = state.summary().hypotheses
    assert h.explanation_status == "ADEQUATE"
    assert h.supports[0].basis_ids == ("finding:f1",)
    assert h.audits[0].revision == 1


def test_p2_contract_roundtrips_through_context_pack() -> None:
    from anthill.contracts.context_pack import (
        EpistemicStateSummary,
        HypothesisAssessmentAudit,
        HypothesisStateSummary,
    )

    h = HypothesisStateSummary(
        ref="H1",
        assessment="WEAKENED",
        conflicts=({"meaning": "Counterexample", "basis_ids": ("finding:f2",)},),
        explanation_status="INCOMPLETE",
        audits=(
            HypothesisAssessmentAudit(
                revision=3,
                previous_assessment="RETAINED",
                assessment="WEAKENED",

                explanation_status="INCOMPLETE",

            ),
        ),
    )
    summary = EpistemicStateSummary(hypotheses=(h,))
    assert EpistemicStateSummary.model_validate_json(summary.model_dump_json()) == summary
