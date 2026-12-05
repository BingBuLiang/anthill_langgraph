from types import SimpleNamespace as NS

import pytest

from anthill.case.orchestration.diagnosis import _bind_hypothesis_updates
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.context_pack import EpochMatch
from anthill.contracts.errors import ContractViolation
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal, GeneralDiagnosisAgent


def finding(ref, epoch=EpochMatch.MATCH, unavailable=(), truth="TRUE"):
    return NS(finding=NS(finding_id=ref, evidence_refs=("ev:proof",), assertion_truth=truth), epoch_match=epoch,
              unavailable_evidence_refs=unavailable)


def evidence(ref, active=True, epoch=EpochMatch.MATCH):
    return NS(evidence_id=ref, active=active, epoch_match=epoch)


def proposal(refs):
    return DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "h", "mechanism": "m", "rationale": "r",
                         "supports": [{"meaning": "support", "basis_ids": refs}]}],
        "action": {"kind": "REVISE_SCOPE",
                   "proposed_targets": [{"device": "r1"}], "rationale": "r"},
    })


@pytest.mark.parametrize("ref,accepted", [
    ("ev:visible", True), ("finding:delivered", True),
    ("finding:undelivered", False), ("ev:undelivered", False), ("ev:inactive", False),
    ("finding:stale", False), ("finding:gap", False), ("cross-case", False),
    ("unknown", False), ("collision", False),
])
def test_basis_admission_and_feedback_share_availability(ref, accepted):
    from anthill.diagnosis.general_diagnosis.supervisor import unavailable_hypothesis_basis

    pack = NS(finding_summary=[finding("finding:delivered"), finding("finding:undelivered"),
                               finding("finding:stale", EpochMatch.MISMATCH), finding("collision"),
                               finding("finding:gap", truth="UNKNOWN")],
              evidence_summary=[evidence("ev:visible"), evidence("ev:inactive", False),
                                evidence("collision"), evidence("ev:undelivered")], retained_spans=[],
              epistemic_state=NS(critical_unknowns=[]))
    delivered = {"finding:delivered", "finding:gap", "collision", "ev:visible"}
    update = proposal([ref])
    if accepted:
        _bind_hypothesis_updates(update, {}, pack, delivered)
    else:
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_BASIS"):
            _bind_hypothesis_updates(update, {}, pack, delivered)
    assert unavailable_hypothesis_basis(update, pack, delivered) == ({} if accepted else {"h": [ref]})


def test_rivals_accept_same_batch_and_deduplicate_without_partial_commit():
    pack = NS(finding_summary=[], evidence_summary=[], retained_spans=[],
              epistemic_state=NS(critical_unknowns=[]))
    payload = {"hypotheses": [
        {"ref": "h1", "mechanism": "m1", "rationale": "r1", "rivals": ["h2", "h2"]},
        {"ref": "h2", "mechanism": "m2", "rationale": "r2", "rivals": ["h1"]},
    ], "action": {"kind": "ABSTAIN", "reason": "done"}}
    state = EpistemicState(case_id="case:rivals")
    turn = _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), {}, pack)
    assert turn.hypotheses[0].alternative_to == ("h2",)
    state.record_turn(turn, revision=1)
    assert set(state.hypothesis_refs) == {"h1", "h2"}
    rows = {row.ref: row for row in state.summary().hypotheses}
    assert rows["h1"].alternative_to == ("h2",)
    assert rows["h2"].alternative_to == ()
    # One side can retract its declaration without erasing the other's declaration.
    state.record_turn(_bind_hypothesis_updates(DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "h1", "rivals": []}],
        "action": {"kind": "ABSTAIN", "reason": "done"},
    }), {ref: track.current for ref, track in state._hypotheses.items()}, pack), revision=2)
    assert state.summary().hypotheses[0].alternative_to == ("h2",)

    for invalid in ("h1", "missing"):
        payload["hypotheses"][0]["rivals"] = [invalid]
        previous = {ref: track.current for ref, track in state._hypotheses.items()}
        before = state.summary()
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_RIVALS") as error:
            _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), previous, pack)
        assert error.value.feedback["field_path"] == "hypotheses[0].rivals"
        assert error.value.feedback["invalid_refs"] == [invalid]
        assert state.summary() == before


def test_support_and_conflict_findings_keep_their_directions_across_turns():
    pack = NS(finding_summary=[finding("finding:s"), finding("finding:c"), finding("finding:both")],
              evidence_summary=[evidence("ev:raw")], retained_spans=[],
              epistemic_state=NS(critical_unknowns=[]))
    payload = proposal(["finding:s", "finding:s", "finding:both", "ev:raw", "ev:raw"]).model_dump()
    payload["hypotheses"][0]["conflicts"] = [
        {"meaning": "counter", "basis_ids": ["finding:c", "finding:c", "finding:both"]},
    ]
    update = DiagnosisProposal.model_validate(payload)
    first_turn = _bind_hypothesis_updates(update, {}, pack)
    (bound,) = first_turn.hypotheses
    assert bound.supports[0].basis_ids == ("finding:s", "finding:both", "ev:raw")
    assert bound.conflicts[0].basis_ids == ("finding:c", "finding:both")
    assert bound.evidence_refs == ("ev:raw",)

    state = EpistemicState(case_id="case:test")
    state.record_turn(first_turn, revision=1)
    prior = state._hypotheses["h"].current
    next_update = DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "h", "supports": [
            {"meaning": "repeat", "basis_ids": ["finding:s", "finding:s"]},
        ]}],
        "action": {"kind": "ABSTAIN", "reason": "done"},
    })
    second_turn = _bind_hypothesis_updates(next_update, {"h": prior}, pack)
    (rebound,) = second_turn.hypotheses
    assert rebound.supports[0].basis_ids == ("finding:s", "finding:both", "ev:raw")
    assert rebound.conflicts[0].basis_ids == ("finding:c", "finding:both")
    assert rebound.evidence_refs == ("ev:raw",)
    state.record_turn(second_turn, revision=2)
    (history,) = state.summary().hypotheses
    assert history.revisions == (1, 2)
    assert state._hypotheses["h"].history[0] == prior


async def test_next_turn_feedback_accepts_visible_evidence():
    payloads = []
    pack = NS(
        finding_summary=[],
        evidence_summary=[evidence("ev:visible")],
        case_id="case:test",
        investigation_scope=NS(scope_id="scope:fixture", revision=1),
        available_capabilities=[],
        model_dump=lambda **kwargs: {},
    )

    class Model:
        async def propose(self, role, instructions, payload, schema):
            payloads.append(payload)
            if len(payloads) == 1:
                return proposal(["ev:visible"])
            return DiagnosisProposal.model_validate({"action": {"kind": "ABSTAIN", "reason": "done"}})

    async def revise(action):
        return "revised"

    async def verify(action):
        raise AssertionError("unexpected verification")

    await GeneralDiagnosisAgent(Model(), max_turns=3).run(
        context_pack=lambda: pack, verify_hypothesis=verify, revise_scope=revise,
        review_turn=lambda *args: None, required_stop=lambda: None,
        verification_operations=frozenset(), delivered_hypothesis_findings=lambda: {"ev:visible"},
    )
    assert payloads[1]["unavailable_hypothesis_basis"] == {}


@pytest.mark.parametrize("assessment", ["SUPPORTED", "REFUTED", "PROVISIONAL"])
def test_directional_evidence_keeps_roles_and_expires_without_rewriting_history(assessment):
    payload = {
        "hypotheses": [{
            "ref": "h", "mechanism": "m", "rationale": "r", "evidence_assessment": assessment,
            "supports": [{"meaning": "positive reading", "basis_ids": ["ev:positive"]}],
            "conflicts": [{"meaning": "counterexample", "basis_ids": ["ev:negative"]}],
        }],
        "action": {"kind": "SUBMIT_REASONING_UPDATE"},
    }
    pack = NS(finding_summary=[], evidence_summary=[evidence("ev:positive"), evidence("ev:negative")],
              retained_spans=[], epistemic_state=NS(critical_unknowns=[]))
    turn = _bind_hypothesis_updates(DiagnosisProposal.model_validate(payload), {}, pack)
    state = EpistemicState(case_id="case:directional")
    state.record_turn(turn, revision=1)
    prior = state._hypotheses["h"].current
    assert prior.supports[0].basis_ids == ("ev:positive",)
    assert prior.conflicts[0].basis_ids == ("ev:negative",)
    assert prior.conflicts[0].meaning == "counterexample"
    assert prior.unresolved_preconditions == ()
    revision = DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "h", "rationale": "New rationale"}], "action": {"kind": "SUBMIT_REASONING_UPDATE"},
    })
    assert _bind_hypothesis_updates(revision, {"h": prior}, pack).hypotheses[0].evidence_assessment == assessment
    cleared = revision.model_copy(update={"hypotheses": (
        revision.hypotheses[0].model_copy(update={"evidence_assessment": None}),
    )})
    assert _bind_hypothesis_updates(cleared, {"h": prior}, pack).hypotheses[0].evidence_assessment is None
    pack.evidence_summary = [evidence("ev:positive", active=False), evidence("ev:negative", active=False)]
    retired = _bind_hypothesis_updates(revision, {"h": prior}, pack)
    assert retired.hypotheses[0].evidence_assessment is None
    state.record_turn(retired, revision=2)
    assert state._hypotheses["h"].history[0].evidence_assessment == assessment
    revision = revision.model_copy(update={"hypotheses": (
        revision.hypotheses[0].model_copy(update={"evidence_assessment": assessment}),
    )})
    with pytest.raises(ContractViolation, match="HYPOTHESIS_ASSESSMENT_REQUIRES_EVIDENCE"):
        _bind_hypothesis_updates(revision, {"h": prior}, pack)


def test_current_undetermined_hva_is_neutral_context_without_directional_basis():
    from anthill.case.orchestration.turn_admission import TurnAdmissionService
    from anthill.case.references import ReferenceIssue

    ref = "assess:fixture"
    current = NS(
        assessment_id=ref, case_id="case:fixture", proposal=NS(assessment="UNDETERMINED")
    )
    session = NS(
        case=NS(case_id="case:fixture"),
        completed_assessments={"g": (NS(assessments=lambda _: [current]), object())},
        delivered_claims={ref},
    )
    host = NS(
        session=session,
        projector=NS(assessment_records=lambda _: ({ref: current}, {})),
    )
    check = TurnAdmissionService.check_hypothesis_basis
    with pytest.raises(ReferenceIssue, match="ASSESSMENT_NO_DIRECTIONAL_BASIS"):
        check(host, ref, "hypotheses[0].conflicts[0].basis_ids", {})
    check(host, ref, "hypotheses[0].basis_refs", {}, neutral=True)
    host.projector.assessment_records = lambda _: ({}, {})
    with pytest.raises(ReferenceIssue, match="ASSESSMENT_STALE"):
        check(host, ref, "hypotheses[0].conflicts[0].basis_ids", {})


def test_reasoning_relation_identity_preserves_meaning_and_direction():
    from anthill.case.orchestration.explanation_graph import build_explanation_graph

    pack = NS(
        finding_summary=[], evidence_summary=[evidence("ev:a"), evidence("ev:b")],
        retained_spans=[], epistemic_state=NS(critical_unknowns=[]),
    )
    state = EpistemicState(case_id="case:directional")
    claim = {"meaning": "Master IP is its own address.", "basis_ids": ["ev:a", "ev:b"]}
    other = {"meaning": "Master IP is CORE_SW_01's real address.", "basis_ids": ["ev:a", "ev:b"]}

    def submit(edit, revision):
        proposal = DiagnosisProposal.model_validate({
            "hypotheses": [{"ref": "h", **edit}], "action": {"kind": "SUBMIT_REASONING_UPDATE"},
        })
        prior = {key: track.current for key, track in state._hypotheses.items()}
        state.record_turn(_bind_hypothesis_updates(proposal, prior, pack), revision=revision)

    submit({"mechanism": "m", "rationale": "r", "supports": [claim]}, 1)
    submit({"supports": [{"meaning": " " + claim["meaning"], "basis_ids": ["ev:b", "ev:a"]}]}, 2)
    assert state.summary().hypotheses[0].revisions == (1,)
    submit({"supports": [other], "conflicts": [claim]}, 3)
    [hypothesis] = state.summary().hypotheses
    assert hypothesis.revisions == (1, 3)
    assert [row.meaning for row in hypothesis.supports] == [claim["meaning"], other["meaning"]]
    assert hypothesis.conflicts[0].meaning == claim["meaning"]
    graph = build_explanation_graph(
        case_id=state.case_id, revision=3, evidence_version="fixture",
        hypotheses=[hypothesis.model_dump()], critical_unknowns=[], findings=[],
        evidence=[{"evidence_id": ref, "observation_id": f"obs:{ref}"} for ref in ("ev:a", "ev:b")],
    )
    assert {(row.kind.value, row.rationale) for row in graph.edges if row.source == "ev:a"} == {
        ("SUPPORTS", claim["meaning"]), ("SUPPORTS", other["meaning"]),
        ("WEAKENS", claim["meaning"]),
    }
