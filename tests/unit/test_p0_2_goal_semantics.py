from anthill.contracts.goals import VerificationGoalProposal


def test_goal_retains_scope_without_requiring_a_classification():
    proposal = VerificationGoalProposal(
        question="Check scope", purpose="DISCOVER_DEPENDENCY",
        assessment_scope="CE interface", parent_goal_ref="goal:old",
    )
    goal = proposal.bind(goal_id="goal:new", case_id="case:1", diagnosis_revision=1,
                         requested_scope_ref="scope:1", evaluation_context_ref="context:1")
    assert goal.question == proposal.question
    assert goal.assessment_scope == "CE interface"
    assert goal.parent_goal_ref == "goal:old"


def test_causal_scope_can_be_expressed_independently():
    goal = VerificationGoalProposal(
        question="A caused B", purpose="DISCOVER_DEPENDENCY", causal_scope="SOLE_CAUSE",
    )
    assert goal.causal_scope == "SOLE_CAUSE"
    assert goal.assessment_scope is None
