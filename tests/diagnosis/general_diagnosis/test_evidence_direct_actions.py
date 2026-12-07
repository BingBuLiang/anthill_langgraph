import pytest
from pydantic import ValidationError

from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisProposal,
    VerifyOpenAction,
)


def test_verify_open_delegates_without_granting_authority():
    schema = DiagnosisProposal.model_json_schema()
    mapping = schema["properties"]["action"]["discriminator"]["mapping"]
    assert mapping["VERIFY_OPEN"] == "#/$defs/VerifyOpenAction"
    assert "VERIFY_FORMAL" not in mapping
    assert "CONCLUDE" in mapping
    raw = {
        "kind": "VERIFY_OPEN", "goal": {"mode": "premise", "question": "Does CE have the selected route?"},
        "targets": [{"device": "CE"}],
    }
    assert isinstance(DiagnosisProposal.model_validate({"action": raw}).action, VerifyOpenAction)
    with pytest.raises(ValidationError, match="authorization_ref"):
        DiagnosisProposal.model_validate({"action": {**raw, "authorization_ref": "fabricated"}})
