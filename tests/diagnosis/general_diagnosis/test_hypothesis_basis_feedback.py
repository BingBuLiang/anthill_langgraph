from types import SimpleNamespace as NS

import pytest

from anthill.case.orchestration.diagnosis import _bind_hypothesis_updates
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
    ("finding:undelivered", False), ("ev:inactive", False),
    ("finding:stale", False), ("cross-case", False),
    ("unknown", False), ("collision", False),
])
def test_basis_admission_and_feedback_share_availability(ref, accepted):
    from anthill.diagnosis.general_diagnosis.supervisor import unavailable_hypothesis_basis

    pack = NS(finding_summary=[finding("finding:delivered"), finding("finding:undelivered"),
                               finding("finding:stale", EpochMatch.MISMATCH), finding("collision")],
              evidence_summary=[evidence("ev:visible"), evidence("ev:inactive", False),
                                evidence("collision")], retained_spans=[],
              epistemic_state=NS(critical_unknowns=[]))
    delivered = {"finding:delivered", "collision"}
    update = proposal([ref])
    if accepted:
        _bind_hypothesis_updates(update, {}, pack, delivered)
    else:
        with pytest.raises(ContractViolation, match="INVALID_HYPOTHESIS_BASIS"):
            _bind_hypothesis_updates(update, {}, pack, delivered)
    assert unavailable_hypothesis_basis(update, pack, delivered) == ({} if accepted else {"h": [ref]})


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
        verification_operations=frozenset(), delivered_hypothesis_findings=lambda: set(),
    )
    assert payloads[1]["unavailable_hypothesis_findings"] == {}
