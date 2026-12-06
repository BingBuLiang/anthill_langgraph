"""Dynamic Scoping exposes bounded proposals and keeps inferences advisory."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from anthill.case.budget import BudgetLedger
from anthill.case.orchestration import scoping_runner
from anthill.case.orchestration.dynamic_scoping import (
    ScopingLimits,
    derive_path_goal,
    scoping_goal_key,
)
from anthill.contracts.enums import BudgetResource, NextAction
from anthill.contracts.scoping import ScopingGoal, ScopingReturnResult
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn


def test_scoping_availability_accounts_for_case_usage_and_parent_protection_once():
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    raw = BudgetResource.MODEL_RAW_BYTES
    budget = BudgetLedger({scan: 196608, raw: 196608}, used={scan: 97369, raw: 700})
    scoped = scoping_runner._ScopingPass.__new__(scoping_runner._ScopingPass)
    scoped.runner = SimpleNamespace(session=SimpleNamespace(budget=budget))
    scoped.limits = ScopingLimits(max_raw_bytes=1000)
    scoped.initial_budget = {raw: 200}
    scoped.case_reserve = {scan: 49152}
    scoped.parent = None
    assert budget.available(scan) == 99239
    assert scoped.scoping_availability(scan) == 50087
    assert scoped.scoping_availability(raw) == 500
    budget.reserve("other", {scan: 5000})
    assert scoped.scoping_availability(scan) == 45087

    budget.reserve("parent", {scan: 80000})
    assignment = SimpleNamespace(budget=SimpleNamespace(lease_ref="parent"))
    host = SimpleNamespace(
        resource_usage=lambda _: {scan.value: 20000},
        remaining_budget=lambda _: {scan.value: 60000},
    )
    scoped.parent = assignment, host
    scoped.initial_parent_usage = {scan.value: 10000}
    scoped.case_reserve = {}
    scoped.parent_reserve = {scan: 5000}
    assert budget.available(scan) == 14239
    assert scoped.scoping_availability(scan) == 55000


def goal() -> dict:
    return {
        "objective": "Find the relevant adjacency.",
        "known_objects": [{"object_type": "DEVICE", "identity": {"device": "CE"}}],
        "structural_unknowns": ["Where is the adjacent interface?"],
        "expected_result": "Reported interfaces.",
        "boundary_devices": ["CE"],
    }


@pytest.mark.parametrize(("field", "value"), [
    ("objective", "  "),
    ("known_objects", []),
    ("structural_unknowns", []),
    ("boundary_devices", []),
    ("case_id", "case:foreign"),
])
def test_scoping_goal_requires_structural_fields_and_excludes_host_authority(field, value):
    with pytest.raises(ValidationError):
        ScopingGoal.model_validate(goal() | {field: value})


def test_path_derivation_requires_unambiguous_compatible_objects():
    peer = {"object_type": "BGP_PEER", "identity": {"device": "CE", "peer": "192.0.2.1"}}
    prefix = {"object_type": "PREFIX_LIST", "identity": {"device": "ISP", "name": "P"}}
    assert derive_path_goal(ScopingGoal.model_validate(goal() | {"known_objects": [peer, prefix]})) is None
    prefix["identity"]["device"] = "CE"
    result = derive_path_goal(ScopingGoal.model_validate(goal() | {"known_objects": [peer, prefix]}))
    assert result and result.target_prefix_list == "P" and result.policy_stage is None
    assert derive_path_goal(ScopingGoal.model_validate(goal() | {
        "known_objects": [peer, prefix, prefix],
    })) is None


def test_diagnosis_delegation_is_an_exclusive_continue_action():
    proposal = {key: value for key, value in goal().items() if key != "expected_result"}
    turn = {"hypotheses": [], "critical_unknowns": [], "action": {"kind": "DELEGATE_SCOPING", "goal": proposal}}
    assert DiagnosisTurn.model_validate(turn).next_action is NextAction.DELEGATE_SCOPING
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(turn | {"action": {
            "kind": "DELEGATE_SCOPING", "goal": proposal,
            "request": {"operation": "list_observations"},
        }})


@pytest.mark.parametrize("payload", [
    {"kind": "RETURN_RESULT", "summary": "Invalid sufficiency.", "sufficiency": "COMPLETE"},
    {"kind": "RETURN_RESULT", "summary": "Unknown validity", "unresolved": ["Which VLAN?"],
        "answered": True, "relation_refs": ["R1"],
    },
    {"kind": "RETURN_RESULT", "summary": "Candidate", "unresolved": ["Which VLAN?"],
        "candidates": [{
            "source_object": {"object_type": "DEVICE", "identity": {"device": "CE"}},
            "target_object": {"object_type": "DEVICE", "identity": {"device": "ISP"}},
            "interpretation": "Possible shared VLAN",
            "conditions": ["Configuration must be effective"],
        }],
    },
])
def test_scoping_rejects_unsupported_results(payload):
    with pytest.raises(ValidationError):
        ScopingReturnResult.model_validate(payload)


def test_unrelated_relation_cannot_answer_a_structural_goal():
    from anthill.case.orchestration.dynamic_scoping import build_scoping_result
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.enums import ObjectType
    from anthill.contracts.relations import (
        RelationInput,
    TopologySource,
        NetworkRelationType,
        RelationOrigin,
    )
    from anthill.contracts.scoping import ScopingReturnResult

    def link(device):
        return RelationInput(
                   case_id="case:1",
                   relation_type=NetworkRelationType.PHYSICAL_LINK,
                   source_object=ObjectRef(
                object_type=ObjectType.INTERFACE, identity={"device": device, "name": "eth1"},
            ),
                   target_object=ObjectRef(
                object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"},
            ),
                   material=TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=("obs:1",)),
               )

    returned = ScopingReturnResult(
        kind="RETURN_RESULT",
        summary="A link was observed", sufficiency="SUFFICIENT",
    )

    def result(relation):
        return build_scoping_result(
            delegation_id="d", goal=ScopingGoal.model_validate(goal()), returned=returned,
            stop_reason="RETURN_RESULT", model_calls=1, case_revision=1, scope_revision=1,
            topology_refs=("topology:edge:example",),
            relevant_topology=relation.source_object.identity["device"] == "CE",
            lead_refs=(),
            observation_operations={}, new_evidence=(),
            new_spans=(), budget_used={}, allow_raw=True, local_access_available=True,
        )
    assert result(link("OTHER")).outcome != "ANSWERED"
    assert result(link("CE")).outcome == "ANSWERED"


def test_ref_order_and_source_ids_do_not_create_a_new_goal():
    first = ScopingGoal.model_validate(goal() | {"boundary_devices": ["CE", "ISP"]})
    second = ScopingGoal.model_validate(goal() | {
        "boundary_devices": ["isp", "ce"], "observation_refs": ["obs:latest"],
    })
    assert scoping_goal_key(first) == scoping_goal_key(second)


def test_topology_identity_preserves_vrrp_namespace_and_requires_family():
    from anthill.network.context import canonical_object
    from anthill.contracts.claims import ObjectRef
    from anthill.contracts.enums import ObjectType
    from anthill.contracts.errors import ContractViolation

    locator = {"device": "ce", "interface": "eth0", "vrid": "17", "family": "ipv4"}
    first = canonical_object(ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=locator | {"vrf": "blue"}))
    second = canonical_object(ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=locator | {"vrf": "red"}))
    assert first.identity == locator | {"device": "CE", "vrf": "blue"}
    assert second.identity == locator | {"device": "CE", "vrf": "red"}
    assert first != second
    with pytest.raises(ContractViolation, match="family"):
        canonical_object(ObjectRef(
            object_type=ObjectType.VRRP_INSTANCE,
            identity={key: value for key, value in locator.items() if key != "family"},
        ))
