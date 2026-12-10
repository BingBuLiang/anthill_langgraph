"""Read-admission boundary probes for states not concurrent in the production loop."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration.diagnosis_read import admit_cli_read, admit_diagnosis_read
from anthill.case.orchestration.epistemic_state import EpistemicState
from anthill.case.orchestration.session import DiagnosisSession
from anthill.case.orchestration.turn_admission import TurnAdmissionService
from anthill.case.orchestration.verification_runner import _VerificationAssignmentSession
from anthill.case.references import ReferenceIssue
from anthill.contracts.cognition import BoundRef, CognitionCommit, Hypothesis, Producer
from anthill.contracts.diagnosis import CliReadProposal, DiagnosisReadProposal
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.goals import VerificationTargetBinding


@pytest.mark.parametrize("variant", ("cli", "structured"))
@pytest.mark.parametrize(
    ("role", "mode"),
    [
        ("gda", "T06"),
        ("hva", "T06"),
        ("hva", "T13-pinned"),
        ("hva", "T13-new"),
        ("hva", "T13-mechanism"),
        ("gda", "T15"),
        ("hva", "T15"),
        ("gda", "T19"),
        ("hva", "T19"),
    ],
)
def test_snapshot_read_authority(variant, role, mode):
    hyp = Hypothesis(
        ref="hyp:bound",
        mechanism="A local condition.",
        rationale="A fact needs to be tested.",
        fault_targets=("CE",),
    )
    case = SimpleNamespace(case_id="case:test-read", revision=1)
    state = EpistemicState(case_id=case.case_id)
    for revision in range(1, 3 if mode in {"T13-pinned", "T13-new", "T13-mechanism"} else 2):
        current = (
            hyp
            if revision == 1
            else hyp.model_copy(
                update={
                    "rationale": "Updated notes.",
                    **(
                        {"mechanism": "A genuinely different mechanism."}
                        if mode == "T13-mechanism"
                        else {}
                    ),
                }
            )
        )
        state.record_cognition(
            CognitionCommit(
                case_id=case.case_id,
                revision=revision,
                producer=Producer(role="diagnosis.general"),
                invocation=f"turn-{revision}",
                tool_call_id=f"call-{revision}",
                request_digest=str(revision),
                hypotheses=(current,),
            )
        )
    delivered = {} if mode == "T06" else {hyp.ref: {1, 2} if mode == "T13-new" else {1}}
    session = SimpleNamespace(
        epistemic=state,
        delivered_cognition_versions=delivered,
        request_cognition_versions={},
    )
    if role == "gda":
        session.bind_cognition_version = DiagnosisSession.bind_cognition_version.__get__(session)
        service = SimpleNamespace(session=session)
        service.bind_hypothesis = TurnAdmissionService.bind_hypothesis.__get__(service)
        bind = TurnAdmissionService.bind_read_hypothesis_version.__get__(service)
    else:
        service = SimpleNamespace(
            runner=SimpleNamespace(session=session),
            goal=SimpleNamespace(
                target_bindings=(
                    VerificationTargetBinding(
                        hypothesis=BoundRef(ref=hyp.ref, version=1),
                        mechanism_version=1,
                        mechanism=hyp.mechanism,
                        fault_targets=hyp.fault_targets,
                    ),
                ),
            ),
            delivered_cognition_versions=delivered,
            request_cognition_versions={},
        )
        service.bind_cognition_version = (
            _VerificationAssignmentSession.bind_cognition_version.__get__(service)
        )
        bind = _VerificationAssignmentSession.bind_read_hypothesis_version.__get__(service)

    version = 2 if mode == "T13-new" else 1
    base = {
        "device": "CE",
        "purpose": "Read material.",
        "hypothesis_refs": [f"{hyp.ref}@{version}"],
    }
    gateway = Mock()
    gateway.admit_cli_request.side_effect = lambda req: (req, None)
    budget = BudgetLedger({BudgetResource.NETWORK_READ: 0 if mode == "T19" else 2})
    if variant == "cli":
        proposal = CliReadProposal(**base, command="show ip ospf neighbor json")
        admission, extra = admit_cli_read, {}
    else:
        proposal = DiagnosisReadProposal(**base, operation="READ_DEVICE_CONFIG")
        admission, extra = admit_diagnosis_read, {"visible_evidence_ids": ()}

    def admit():
        return admission(
            case=case,
            proposal=proposal,
            hypothesis_refs={hyp.ref},
            budget=budget,
            gateway=gateway,
            observations=Mock(),
            remaining_seconds=1,
            bind_hypothesis_version=bind,
            **extra,
        )

    expected = {
        "T06": "HYPOTHESIS_NOT_DELIVERED",
        "T13-new": "HYPOTHESIS_OUTSIDE_SCOPE",
        "T13-mechanism": "HYPOTHESIS_STALE",
    }.get(mode)
    if expected:
        with pytest.raises(ReferenceIssue, match=expected):
            admit()
        assert not gateway.method_calls
    elif mode == "T19":
        with pytest.raises(BudgetExceeded, match="NETWORK_READ_BUDGET_EXHAUSTED"):
            admit()
        assert gateway.method_calls  # Admission policy still precedes the budget gate.
    else:
        assert admit().hypothesis_refs == (hyp.ref,)
        assert gateway.method_calls
    assert not gateway.read.called
    assert not budget.used
    assert proposal.hypothesis_refs == (f"{hyp.ref}@{version}",)
