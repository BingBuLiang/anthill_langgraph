from types import SimpleNamespace as NS

import pytest

from anthill.case.orchestration.diagnosis import _bind_hypothesis_updates
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.contracts.context_pack import EpochMatch
from anthill.contracts.errors import ContractViolation
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal, GeneralDiagnosisAgent


def finding(ref, epoch=EpochMatch.MATCH, unavailable=()):
    return NS(finding=NS(finding_id=ref, assertion_truth=None), epoch_match=epoch,
              unavailable_evidence_refs=unavailable)


def evidence(ref, active=True, epoch=EpochMatch.MATCH):
    return NS(evidence_id=ref, active=active, epoch_match=epoch)


def proposal(refs):
    return DiagnosisProposal.model_validate({
        "hypotheses": [{"ref": "h", "mechanism": "m", "rationale": "r",
                         "supports": [{"meaning": "support", "basis_ids": refs}]}],
        "action": {"kind": "REVISE_SCOPE", "base_revision": 0,
                   "proposed_targets": [{"device": "r1"}], "rationale": "r"},
    })


@pytest.mark.parametrize("ref,accepted", [
    ("ev:visible", True), ("finding:delivered", True),
    ("finding:undelivered", False), ("ev:undelivered", False), ("ev:inactive", False),
    ("finding:stale", False), ("cross-case", False),
    ("unknown", False), ("collision", False),
])
def test_basis_admission_and_feedback_share_availability(ref, accepted):
    from anthill.diagnosis.general_diagnosis.supervisor import unavailable_hypothesis_basis

    pack = NS(finding_summary=[finding("finding:delivered"), finding("finding:undelivered"),
                               finding("finding:stale", EpochMatch.MISMATCH), finding("collision")],
              evidence_summary=[evidence("ev:visible"), evidence("ev:inactive", False),
                                evidence("collision"), evidence("ev:undelivered")], retained_spans=[],
              epistemic_state=NS(critical_unknowns=[]))
    delivered = {"finding:delivered", "collision", "ev:visible"}
    update = proposal([ref])
    if accepted:
        _bind_hypothesis_updates(update, {}, pack, delivered)
    else:
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_BASIS"):
            _bind_hypothesis_updates(update, {}, pack, delivered)
    assert unavailable_hypothesis_basis(update, pack, delivered) == ({} if accepted else {"h": [ref]})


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
    assert bound.finding_refs == ("finding:s", "finding:both")
    assert bound.supported_findings == ("finding:s", "finding:both")
    assert bound.conflicting_findings == ("finding:c", "finding:both")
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
    assert rebound.finding_refs == ("finding:s", "finding:both")
    assert rebound.supported_findings == ("finding:s", "finding:both")
    assert rebound.conflicting_findings == ("finding:c", "finding:both")
    assert rebound.evidence_refs == ("ev:raw",)
    state.record_turn(second_turn, revision=2)
    (history,) = state.summary().hypotheses
    assert history.revisions == (1, 2)
    assert history.audits[0].finding_delta == ("finding:both", "finding:s")
    assert history.audits[1].finding_delta == ()
    assert history.audits[0].conflicting_findings == ("finding:c", "finding:both")
    assert state._hypotheses["h"].history[0] == prior


async def test_next_turn_feedback_accepts_visible_evidence():
    payloads = []
    pack = NS(finding_summary=[], evidence_summary=[evidence("ev:visible")], case_id="case:test",
              available_capabilities=[], model_dump=lambda **kwargs: {})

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
    assert payloads[1]["unavailable_hypothesis_findings"] == {}


@pytest.mark.parametrize("assessment", ["SUPPORTED", "REFUTED", "PROVISIONAL"])
def test_directional_evidence_keeps_roles_and_expires_without_rewriting_history(assessment):
    payload = {
        "hypotheses": [{
            "ref": "h", "mechanism": "m", "rationale": "r", "evidence_assessment": assessment,
            "supports": [{"meaning": "positive reading", "basis_ids": ["ev:positive"]}],
            "conflicts": [{"meaning": "counterexample", "basis_ids": ["ev:negative"]}],
        }],
        "action": {"kind": "REASSESS"},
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
        "hypotheses": [{"ref": "h", "rationale": "New rationale"}], "action": {"kind": "REASSESS"},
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
