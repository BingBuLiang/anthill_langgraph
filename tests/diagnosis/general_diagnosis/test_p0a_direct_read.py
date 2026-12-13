import pytest
from pydantic import ValidationError

from anthill.contracts.context_pack import ContextEpochs
from anthill.contracts.diagnosis import DiagnosisReadProposal
from anthill.contracts.network import ReadRequest
from anthill.evidence.read_reuse import diagnosis_read_key

READ = {
    "device": "CE",
    "operation": "READ_DEVICE_CONFIG",
    "args": {"section": "bgp"},
    "purpose": "Inspect the import binding associated with the reported route.",
}


def test_action_schema_separates_read_and_lifecycle() -> None:
    turn = DiagnosisReadProposal.model_validate(READ)
    assert turn.operation == "READ_DEVICE_CONFIG"
    with pytest.raises(ValidationError):
        DiagnosisReadProposal.model_validate({})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisReadProposal.model_validate(READ | {"reason": "Stop."})
    for field in ("case_id", "request_id", "initiator", "observation_id", "config_epoch"):
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            DiagnosisReadProposal.model_validate(READ | {field: "forged"})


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
