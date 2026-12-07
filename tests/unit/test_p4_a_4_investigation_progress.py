"""Deterministic investigation checkpoints over explicit A.3 snapshots."""

from datetime import timedelta

import pytest
from test_p4_a_1_open_goal_and_assessments import NOW, _case_and_scope, _host_env, _open_goal

from anthill.case.orchestration.verification_admission import issue_verification_assignment
from anthill.case.orchestration.verification_host import VerificationHost
from anthill.contracts.enums import BudgetResource
from anthill.contracts.errors import BudgetExceeded
from anthill.contracts.network import READ_CLI, ReadRequest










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
