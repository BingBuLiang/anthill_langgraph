import pytest
from pydantic import ValidationError

from anthill.case.orchestration.diagnosis import _active_hypothesis_refs
from anthill.case.orchestration.diagnosis_read import diagnosis_read_key
from anthill.contracts.context_pack import ContextEpochs, HypothesisStateSummary
from anthill.contracts.enums import NextAction
from anthill.contracts.network import ReadRequest
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn

EMPTY = {}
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
    rows = tuple(HypothesisStateSummary(
        ref=ref, mechanism="An interface fault", rationale="Check interface behavior",
        evidence_assessment=status,
    ) for ref, status in (("active", None), ("refuted", "REFUTED")))
    assert _active_hypothesis_refs(rows) == {"active"}
