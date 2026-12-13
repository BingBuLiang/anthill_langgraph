"""An investigation footprint is revision-bound and subject to the Task permissions."""

import pytest
from pydantic import ValidationError

from anthill.entrypoints.interpretation import draft_interpretation
from anthill.host.scope import initialize_scope, revise_scope
from anthill.case.records import TaskContract
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.network.read_types import InvestigationTarget
from anthill.host.scopes import ScopeExpansionRequest


def _task_and_scope():
    question = "Destination 10.9.9.9 is unreachable from CE."
    interpretation = draft_interpretation(question).require_goal()
    task = TaskContract(
        question=question,
        goal=interpretation.goal,
        readable_devices=frozenset({"CE", "ISP"}),
        excluded_fault_targets=frozenset({"ISP"}),
    )
    scope = initialize_scope(
        task=task,
        case_id="case:scope",
        known_topology=("CE", "ISP", "ORIGIN"),
        protocol_domains=(" BGP ", "bgp", ""),
    )
    return task, scope


def _request(scope, *devices, base_revision=None):
    return ScopeExpansionRequest(
        request_id="req:revise",
        goal_id="goal:diagnose",
        case_id=scope.case_id,
        current_scope_ref=scope.scope_id,
        base_revision=scope.revision if base_revision is None else base_revision,
        proposed_targets=tuple(InvestigationTarget(device=device) for device in devices),
        rationale="Inspect a comparison device.",
    )


def test_scope_expansion_keeps_comparison_device_out_of_fault_scope():
    task, scope = _task_and_scope()

    revised = revise_scope(scope, _request(scope, "ISP"), task=task)

    assert revised.revision == scope.revision + 1
    assert revised.observation_targets == {"CE", "ISP"}
    assert revised.fault_search_targets == {"CE"}
    assert revised.protocol_domains == {"bgp"}
    assert revised.ready and task.can_read("ISP")
    assert revise_scope(revised, _request(revised, "ISP"), task=task) is revised


def test_scope_expansion_rejects_unauthorized_and_stale_requests():
    task, scope = _task_and_scope()
    with pytest.raises(PermissionDenied, match="OUTSIDE_AUTHORIZED_SCOPE"):
        revise_scope(scope, _request(scope, "ORIGIN"), task=task)

    revised = revise_scope(scope, _request(scope, "ISP"), task=task)
    with pytest.raises(ContractViolation, match="SCOPE_REVISION_MISMATCH"):
        revise_scope(revised, _request(scope, "ISP"), task=task)


def test_scope_expansion_requires_targets():
    _, scope = _task_and_scope()
    with pytest.raises(ValidationError, match="proposed_targets"):
        _request(scope)
