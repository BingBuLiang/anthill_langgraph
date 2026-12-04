from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from anthill.case.orchestration.diagnosis import (
    _active_hypothesis_refs,
    _has_completed_verification_handoff,
    _has_relevant_assessment,
)
from anthill.case.orchestration.diagnosis_read import diagnosis_read_key
from anthill.contracts.context_pack import ContextEpochs, HypothesisStateSummary
from anthill.contracts.enums import NextAction
from anthill.contracts.network import ReadRequest
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn

EMPTY = {"hypotheses": [], "critical_unknowns": []}
READ = {
    "device": "CE",
    "operation": "READ_DEVICE_CONFIG",
    "args": {"section": "bgp"},
    "purpose": "Inspect the import binding associated with the reported route.",
}


def test_action_schema_separates_read_and_lifecycle() -> None:
    turn = DiagnosisTurn.model_validate(EMPTY | {"action": {"kind": "READ_NETWORK", "request": READ}})
    assert turn.next_action is NextAction.READ_NETWORK
    with pytest.raises(ValidationError):
        DiagnosisTurn.model_validate(EMPTY)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(EMPTY | {
            "action": {"kind": "READ_NETWORK", "request": READ, "reason": "Stop."}
        })
    for field in ("case_id", "request_id", "initiator", "observation_id", "config_epoch"):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            DiagnosisTurn.model_validate(EMPTY | {
                "action": {"kind": "READ_NETWORK", "request": READ | {field: "forged"}}
            })


def test_read_deduplication_is_query_and_version_bound() -> None:
    request = ReadRequest(
        case_id="case:p0a", request_id="read-1", device="CE", operation="READ_DEVICE_CONFIG",
        args={"section": "bgp"},
    )
    first = ContextEpochs(config_epoch="C1", state_epoch="S1")
    assert diagnosis_read_key(request, first) == diagnosis_read_key(
        request.model_copy(update={"request_id": "read-2"}), first,
    )
    assert diagnosis_read_key(request, first) != diagnosis_read_key(
        request.model_copy(update={"args": {"section": "all"}}), first,
    )
    assert diagnosis_read_key(request, first) != diagnosis_read_key(
        request, ContextEpochs(config_epoch="C2", state_epoch="S1"),
    )


def test_gate_uses_only_active_hypotheses() -> None:
    rows = tuple(HypothesisStateSummary(ref=ref, assessment=status) for ref, status in (
        ("active", "PROPOSED"), ("refuted", "REFUTED"), ("retired", "RETIRED"),
    ))
    assert _active_hypothesis_refs(rows) == {"active"}


@pytest.mark.parametrize(("kind", "rounds", "error", "completed"), [
    ("verification_report", 1, None, True),
    ("verification_report", 0, None, False),
    ("verification_report", 1, "MODEL_CLIENT_ERROR", False),
    ("verification_interrupted", 1, None, False),
])
def test_handoff_requires_issued_started_and_committed_result(
    kind, rounds, error, completed,
) -> None:
    ref = "assignment:1"
    issued = {"kind": "verification_assignment", "payload": {"assignment_ref": ref}}
    started = {"kind": "verification_started", "payload": {"assignment_ref": ref}}
    result = {"kind": kind, "payload": {"assignment_ref": ref, "rounds": rounds,
                                      "interaction_error": error},
              "epistemic_commit": {"assignment": {"assignment_ref": ref}}}
    assert not _has_completed_verification_handoff([result])
    assert not _has_completed_verification_handoff([issued, result])
    assert not _has_completed_verification_handoff([started, issued, result])
    assert not _has_completed_verification_handoff([issued, started, result | {"epistemic_commit": {}}])
    assert _has_completed_verification_handoff([issued, started, result]) is completed


def test_relevant_assessment_requires_current_binding_and_applicable_record() -> None:
    hypothesis = HypothesisStateSummary(ref="H1", assessment="PROPOSED", last_revision=3)
    assignment = SimpleNamespace(assignment_ref="a", goal=SimpleNamespace(hypothesis_refs=("H1",)))
    host = SimpleNamespace(
        reports={"a": SimpleNamespace(agent_reported=True, reported_assessment_refs=("r",))},
        assessment_projection=lambda _: SimpleNamespace(applicable_assessment_refs=("r",)),
        current_assessments=lambda _: (SimpleNamespace(assessment_id="r"),),
    )
    assert _has_relevant_assessment((hypothesis,), [(host, assignment)], {"a": (("H1", 3),)})
    assert not _has_relevant_assessment((hypothesis,), [(host, assignment)], {"a": (("H1", 2),)})
    host.current_assessments = lambda _: (SimpleNamespace(assessment_id="other"),)
    assert not _has_relevant_assessment((hypothesis,), [(host, assignment)], {"a": (("H1", 3),)})
