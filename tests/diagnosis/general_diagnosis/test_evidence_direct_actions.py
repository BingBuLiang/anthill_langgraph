import pytest
from pydantic import ValidationError

from anthill.diagnosis.general_diagnosis.supervisor import (
    DiagnosisProposal,
    VerifyFormalAction,
    VerifyOpenAction,
)


@pytest.mark.parametrize(("kind", "action_type"), [
    ("VERIFY_OPEN", VerifyOpenAction),
    ("VERIFY_FORMAL", VerifyFormalAction),
])
def test_verification_actions_delegate_without_granting_authority(kind, action_type):
    schema = DiagnosisProposal.model_json_schema()
    mapping = schema["properties"]["action"]["discriminator"]["mapping"]
    assert mapping[kind] == f"#/$defs/{action_type.__name__}"
    assert "CONCLUDE" in mapping
    raw = {
        "kind": kind, "goal": {"mode": "premise", "question": "Does CE have the selected route?"},
        "targets": [{"device": "CE"}],
    }
    if kind == "VERIFY_FORMAL":
        with pytest.raises(ValidationError, match="requested_operation"):
            DiagnosisProposal.model_validate({"action": raw})
        raw["requested_operation"] = "READ_BGP_ROUTE"
    assert isinstance(DiagnosisProposal.model_validate({"action": raw}).action, action_type)
    with pytest.raises(ValidationError, match="authorization_ref"):
        DiagnosisProposal.model_validate({"action": {**raw, "authorization_ref": "fabricated"}})
