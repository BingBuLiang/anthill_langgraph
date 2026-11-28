"""Regression coverage for assignment-local premise dependency revisions."""

from test_p4_a_1_open_goal_and_assessments import _case_and_scope, _host_env, _open_goal
from test_p4_a_3_assessment_aggregation import assignment, record, snapshot

from anthill.case.orchestration.assessment_aggregation import aggregate_assessment
from anthill.contracts.goals import EvaluateAction


def test_admission_revises_dependencies_and_rejects_cycles():
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    host, grant, _, _ = _host_env(case=case, scope=scope, goal=goal)
    host.begin(grant)
    def submit(statement, dependencies=()):
        return host.admit(grant, EvaluateAction.model_validate({
            "kind": "EVALUATE", "assessments": [{
            "statement": statement, "assessment": "UNRESOLVED", "tier": 3,
            "causal_scope": "ACTUAL_FAULT_CONTRIBUTION", "conclusion_scope": "link",
            "requires_premise_refs": list(dependencies), "explanation": "Pending evidence.",
        }]}))
    try:
        a = submit("First premise").accepted_assessments[0]
        b = submit("Second premise").accepted_assessments[0]
        revised = submit("First premise", (b.premise_id,))
        assert not revised.rejected_assessments
        revised_a = revised.accepted_assessments[0]
        assert revised_a.premise_id == a.premise_id
        assert revised_a.previous_assessment_ref == a.assessment_id
        cycle = submit("Second premise", (a.premise_id,))
        assert cycle.rejected_assessments[0].code == "INVALID_PREMISE_DEPENDENCY"
        invalid = submit("First premise", ("premise:foreign",))
        assert invalid.rejected_assessments[0].code == "INVALID_PREMISE_DEPENDENCY"
        removed = submit("First premise")
        assert removed.accepted_assessments[0].previous_assessment_ref == revised_a.assessment_id
    finally:
        host.close(grant)


def test_dependency_revision_rechecks_composite_and_preserves_atomic_evidence():
    grant = assignment(tier=1, statement="Target holds.")
    atom = record(grant, "atom", 1)
    target = record(grant, "target", 2, statement=grant.goal.question)
    condition = record(grant, "condition", 3, status="UNRESOLVED")
    revised = record(grant, "target", 4, previous=target, statement=grant.goal.question,
                     requires_premise_refs=("condition",))
    rows = (atom, target, condition, revised)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.premise_states["atom"] == "SUPPORTED"
    assert result.premise_states["target"] == "UNRESOLVED"
    assert result.status != "REFUTED"
    assert target.assessment_id not in result.basis_assessment_refs


def test_later_supported_dependency_is_evaluated_before_revised_premise():
    grant = assignment(tier=1, statement="Target holds.")
    target = record(grant, "target", 1, statement=grant.goal.question)
    condition = record(grant, "condition", 2)
    revised = record(grant, "target", 3, previous=target, statement=grant.goal.question,
                     requires_premise_refs=("condition",))
    rows = (target, condition, revised)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.premise_states["target"] == "SUPPORTED"
    assert result.status == "SUPPORTED"
    assert target.assessment_id not in result.basis_assessment_refs
    assert revised.assessment_id in result.basis_assessment_refs


def test_changed_dependency_does_not_inherit_old_composite_judgment():
    grant = assignment(tier=1, statement="Target holds.")
    condition = record(grant, "condition", 1)
    target = record(grant, "target", 2, statement=grant.goal.question,
                    requires_premise_refs=("condition",))
    extra = record(grant, "extra", 3)
    revised = record(grant, "condition", 4, previous=condition,
                     requires_premise_refs=("extra",))
    rows = (condition, target, extra, revised)
    result = aggregate_assessment(grant, rows, snapshot(rows))
    assert result.premise_states["extra"] == "SUPPORTED"
    assert result.premise_states["target"] == "UNRESOLVED"
    assert target.assessment_id not in result.basis_assessment_refs
