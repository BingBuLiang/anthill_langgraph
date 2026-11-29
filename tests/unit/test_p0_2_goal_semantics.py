import pytest
from pydantic import ValidationError

from anthill.contracts.goals import VerificationGoalProposal
def test_goal_retains_explicit_goal_semantics():
    proposal = VerificationGoalProposal(
        question="a AND b", purpose="DISCOVER_DEPENDENCY", assessment_tier=1,
        assessment_scope="ce interface", assessment_conjuncts=("a", "b"),
        parent_goal_ref="goal:old",
    )
    goal = proposal.bind(goal_id="goal:new", case_id="case:1", diagnosis_revision=1,
                         requested_scope_ref="scope:1", evaluation_context_ref="context:1")
    assert goal.assessment_conjuncts == ("a", "b")
    assert goal.assessment_scope == "ce interface"
    assert goal.parent_goal_ref == "goal:old"


def test_causal_strength_and_scope_must_be_explicit_together():
    common = dict(question="A caused B", purpose="DISCOVER_DEPENDENCY")
    with pytest.raises(ValidationError):
        VerificationGoalProposal(**common, assessment_tier=3, assessment_scope="incident")
    goal = VerificationGoalProposal(**common, assessment_tier=3, assessment_scope="incident",
                                    causal_scope="SOLE_CAUSE")
    assert goal.causal_scope == "SOLE_CAUSE"
    assert VerificationGoalProposal(**common).assessment_scope is None
