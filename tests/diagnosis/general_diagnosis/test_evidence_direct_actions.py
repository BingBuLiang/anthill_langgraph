import pytest
from pydantic import ValidationError

from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisProposal


@pytest.mark.parametrize("kind", ["VERIFY_OPEN", "VERIFY_FORMAL"])
def test_verification_actions_are_not_in_main_diagnosis_schema(kind):
    schema = DiagnosisProposal.model_json_schema()
    mapping = schema["properties"]["action"]["discriminator"]["mapping"]
    assert kind not in mapping
    assert "CONCLUDE" in mapping
    with pytest.raises(ValidationError):
        DiagnosisProposal.model_validate({"action": {"kind": kind}})
