"""Deterministic investigation checkpoints over explicit A.3 snapshots."""

from datetime import timedelta

import pytest
from test_p4_a_1_open_goal_and_assessments import NOW, _case_and_scope, _host_env, _open_goal
from test_p4_a_3_assessment_projection import assignment, record, snapshot

from anthill.case.orchestration.assessment_projection import project_assessment
from anthill.case.orchestration.assessment_stop import finish_assessment
from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.goals import InspectEvidenceAction
from anthill.contracts.network import READ_CLI, ReadRequest
from anthill.diagnosis.hypothesis_verification.investigation import InvestigationProgressTracker


def test_distinct_known_gaps_can_share_one_basis_but_aliases_cannot_reset_progress():
    grant = assignment(causal_scope=None, statement="The target condition holds.")
    first = record(grant, "first", 1, status="UNDETERMINED")
    second = record(grant, "second", 2, status="UNDETERMINED")
    tracker = InvestigationProgressTracker(3, 8, lambda _, origin: origin)

    def assess(rows):
        aggregate = project_assessment(grant, rows, snapshot(rows))
        tracker.checkpoint(aggregate, rows, adjudicated=True)
        return tracker.snapshot(aggregate, {})

    rows = (first, second)
    assert assess(rows).completed_cycles == 0
    rows += (record(grant, "first", 3, previous=first, span_refs=("span:shared",)),)
    assert assess(rows).material_progress_cycles == 1
    rows += (record(grant, "second", 4, previous=second, span_refs=("span:shared",)),)
    assert assess(rows).material_progress_cycles == 2
    progress = tracker.snapshot(project_assessment(grant, rows, snapshot(rows)), {})
    for revision in range(5, 8):
        rows += (record(grant, f"alias {revision}", revision, span_refs=("span:shared",)),)
        progress = assess(rows)
    assert progress.material_progress_cycles == 2
    assert progress.assessment_stop is not None
    assert progress.assessment_stop.reason_code == "INVESTIGATION_NO_PROGRESS"
    assert progress.consecutive_no_progress == 3


def test_progress_tracks_new_grounded_revisions_and_ignores_expiry_and_replay():
    grant = assignment()
    tracker = InvestigationProgressTracker(3, 8, lambda _, origin: origin)
    first = record(grant, "whole", 1, direct=True, status="PROVISIONAL")
    revised = record(grant, "whole", 2, direct=True, status="REFUTED", previous=first)

    def assess(rows, *missing, adjudicated=True):
        projected = project_assessment(grant, rows, snapshot(rows, *missing))
        tracker.checkpoint(projected, rows, adjudicated=adjudicated)
        return tracker.snapshot(projected, {})

    assert assess((first,)).recent_changes == ("PROVISIONAL:whole",)
    rows = (first, revised)
    assert assess(rows).recent_changes == ("REFUTED:whole",)
    progress = assess(rows)
    assert progress.consecutive_no_progress == 1
    expired = assess(rows, *revised.grounding_span_refs, adjudicated=False)
    assert expired.material_progress_cycles == progress.material_progress_cycles
    assert expired.consecutive_no_progress == 1


def test_incomplete_chains_are_bounded_independently_from_model_calls():
    grant = assignment()
    assessment = project_assessment(grant, (), snapshot(()))
    tracker = InvestigationProgressTracker(2, 4, lambda _, origin: origin)
    action = InspectEvidenceAction.model_validate({
        "kind": "INSPECT_EVIDENCE", "request": {"operation": "get_evidence", "evidence_id": "ev"},
    })
    for i in range(7):
        tracker.action(action, f"evidence action {i}")
        tracker.checkpoint(assessment, (), adjudicated=False)
    assert tracker.snapshot(assessment, {}).consecutive_no_progress == 1
    tracker.action(action, "evidence action 7")
    progress = tracker.snapshot(assessment, {})
    assert progress.consecutive_no_progress == 2
    assert progress.assessment_stop is not None
    assert progress.assessment_stop.reason_code == "INVESTIGATION_NO_PROGRESS"


def test_current_sufficiency_and_assignment_resource_stop_can_coexist():
    grant = assignment(causal_scope=None, statement="The target condition holds.")
    row = record(grant, "fact", 1, direct=True)
    current = project_assessment(grant, (row,), snapshot((row,)))
    stop = finish_assessment(current, None, "DEADLINE_REACHED")
    assert stop is not None
    assert current.status == "SUPPORTED"
    assert stop.kind == "RESOURCE"
    expired = project_assessment(grant, (row,), snapshot((row,), *row.grounding_span_refs))
    expired_stop = finish_assessment(expired, stop, "DEADLINE_REACHED")
    assert expired_stop is not None
    assert expired_stop.kind == "RESOURCE"
    assert expired_stop.reason_code == "DEADLINE_REACHED"


def test_host_reports_local_read_quota_while_case_can_still_fund_other_assignments():
    case, scope = _case_and_scope()
    goal = _open_goal(case.case_id, scope.scope_id)
    setup, _, budget, permission = _host_env(case=case, scope=scope, goal=goal)
    budget.release("lease:1")
    grant = issue_verification_assignment(
        goal=goal, case=case, requested_scope=scope, active_scope=scope, granted_scope=scope,
        requested_operations=(), host_authorized_operations={READ_CLI},
        installed_operations={READ_CLI}, case_budget=budget,
        quotas={BudgetResource.NETWORK_READ: 1},
        assignment_ref="assignment:a4", authorization_ref="authority:a4",
        budget_lease_ref="lease:a4", now=NOW, deadline=NOW + timedelta(minutes=1),
        wall_time_seconds=60, observation_operations={READ_CLI}, allow_decisive_claims=False,
    )
    host = VerificationHost(
        case=case, active_scope=scope, diagnosis_revision=goal.diagnosis_revision,
        assignments={grant.assignment_ref: grant}, budget=budget, permissions=permission,
        runtime=setup.runtime, evaluation_for=setup.evaluation_for, now=setup.now,
    )
    host.begin(grant)
    request = ReadRequest(
        case_id=case.case_id, request_id="read:a4", device="CE", operation=READ_CLI,
        args={"command": "show ip ospf interface json"}, task_ref=grant.assignment_ref,
    )
    host.charge_read(grant, request)
    with pytest.raises(BudgetExceeded, match="NETWORK_READ_ASSIGNMENT_EXHAUSTED"):
        host.charge_read(grant, request)
    host.close(grant)
    assert budget.used[BudgetResource.NETWORK_READ] == 1
    assert budget.available(BudgetResource.NETWORK_READ) == 4
