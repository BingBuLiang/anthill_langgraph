import pytest
from pydantic import ValidationError

from anthill.contracts.goals import VerificationPlanProposal
from anthill.verification.plan_prompt import build_verification_plan_prompt
from anthill.verification.predicates import build_first_registry


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"discovery_intent": "   "},
        {"stopping_rationale": " "},
        {"discovery_intent": "discover peer", "stopping_rationale": "stop"},
        {"discovery_intent": "discover peer", "preferred_next_read": "command"},
        {"discovery_intent": "discover peer", "authorization_ref": "forged"},
    ],
)
def test_invalid_proposal_envelopes(fields) -> None:
    with pytest.raises(ValidationError):
        VerificationPlanProposal.model_validate({"goal_id": "goal", **fields})


def test_prompt_uses_registered_predicates_and_proposal_schema() -> None:
    prompt = build_verification_plan_prompt(build_first_registry())
    assert '"EXISTS": {"args"' in prompt
    assert '"POLICY_EVALUATES_TO": {"args"' in prompt
    assert '"RELATION_EXISTS": {"args"' not in prompt
    assert '"VerificationPlanProposal"' in prompt
    assert "preferred_next_read" not in prompt
