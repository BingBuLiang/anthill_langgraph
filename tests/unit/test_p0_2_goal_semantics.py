import pytest
from pydantic import ValidationError

from anthill.contracts.goals import VerificationGoalProposal
from anthill.diagnosis.general_diagnosis.supervisor import VerifyFormalAction, VerifyOpenAction


@pytest.mark.parametrize("action_type", [VerifyOpenAction, VerifyFormalAction])
def test_action_retains_explicit_goal_semantics(action_type):
    fields = dict(question="a AND b", targets=({"device": "ce"},),
                  assessment_tier=1, assessment_scope="ce interface",
                  assessment_conjuncts=("a", "b"), parent_goal_ref="goal:old")
    if action_type is VerifyFormalAction:
        fields["requested_operation"] = "read"
    action = action_type(**fields)
    proposal = VerificationGoalProposal(
        question=action.question, purpose="DISCOVER_DEPENDENCY",
        **{name: getattr(action, name) for name in (
            "assessment_tier", "assessment_scope", "assessment_conjuncts", "parent_goal_ref"
        )},
    )
    goal = proposal.bind(goal_id="goal:new", case_id="case:1", diagnosis_revision=1,
                         requested_scope_ref="scope:1", evaluation_context_ref="context:1")
    assert goal.assessment_conjuncts == ("a", "b")
    assert goal.assessment_scope == "ce interface"
    assert goal.parent_goal_ref == "goal:old"


def test_causal_strength_and_scope_must_be_explicit_together():
    common = dict(question="A caused B", targets=({"device": "ce"},))
    with pytest.raises(ValidationError):
        VerifyOpenAction(**common, assessment_tier=3, assessment_scope="incident")
    action = VerifyOpenAction(**common, assessment_tier=3, assessment_scope="incident",
                              causal_scope="SOLE_CAUSE")
    assert action.causal_scope == "SOLE_CAUSE"
    assert VerifyOpenAction(**common).assessment_scope is None
