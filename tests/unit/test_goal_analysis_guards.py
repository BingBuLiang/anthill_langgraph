import pytest
from test_p4_a_1_open_goal_and_assessments import _case_and_scope, _host_env, _open_goal

from anthill.contracts.errors import ContractViolation
from anthill.contracts.goals import GoalAnalysis


@pytest.mark.parametrize("assigned,analysis", [
    ({"assessment_scope": "assigned scope"},
     {"assessment_tier": 1, "assessment_scope": "other scope"}),
    ({"causal_scope": "SOLE_CAUSE"},
     {"assessment_tier": 3, "assessment_scope": "incident",
      "causal_scope": "ACTUAL_FAULT_CONTRIBUTION"}),
    ({"assessment_conjuncts": ("a", "b")},
     {"assessment_tier": 1, "assessment_scope": "incident",
      "assessment_conjuncts": ("a", "c")}),
    ({"assessment_tier": 1, "assessment_scope": "incident"},
     {"assessment_tier": 1, "assessment_scope": "incident",
      "assessment_conjuncts": ("a", "b")}),
])
def test_goal_analysis_preserves_each_assigned_constraint(assigned, analysis):
    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=_open_goal())
    assignment = assignment.model_copy(update={"goal": _open_goal().model_copy(update=assigned)})
    host.authorize_turn = lambda _: None
    with pytest.raises(ContractViolation, match="GOAL_ANALYSIS_CONFLICTS_WITH_ASSIGNED_GOAL"):
        host.admit_goal_analysis(assignment, GoalAnalysis(**analysis, rationale="Assigned goal"))
    assert host.goal_analysis(assignment) is None


def test_goal_analysis_can_fill_missing_fields_and_revise_rationale():
    case, scope = _case_and_scope()
    host, assignment, _, _ = _host_env(case=case, scope=scope, goal=_open_goal())
    host.authorize_turn = lambda _: None
    analysis = GoalAnalysis(assessment_tier=3, assessment_scope="incident",
                            causal_scope="ACTUAL_FAULT_CONTRIBUTION", rationale="Cause")
    host.admit_goal_analysis(assignment, analysis)
    host.admit_goal_analysis(assignment, analysis)
    assert host.goal_analysis(assignment) == analysis
    assert host.goal_analysis_history(assignment) == (analysis,)
    host.admit_goal_analysis(assignment, GoalAnalysis(rationale="Changed"))
    revised = analysis.model_copy(update={"rationale": "Changed"})
    assert host.goal_analysis(assignment) == revised
    assert host.goal_analysis_history(assignment) == (analysis, revised)
