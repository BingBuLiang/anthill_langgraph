"""Dynamic Scoping exposes bounded proposals and keeps inferences advisory."""

import pytest
from pydantic import ValidationError

from anthill.case.orchestration.dynamic_scoping import derive_path_goal, scoping_goal_key
from anthill.contracts.enums import NextAction
from anthill.contracts.scoping import ScopingGoal, ScopingTurn
from anthill.diagnosis.general_diagnosis.supervisor import DiagnosisTurn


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
    {"delegate_scoping": goal()},
    {"conclude": {"anchor": "CE"}},
    {"kind": "RETURN_RESULT", "summary": "Empty result.", "unresolved": []},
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
def test_scoping_rejects_recursive_dispatch_rca_and_unsupported_results(payload):
    with pytest.raises(ValidationError):
        ScopingTurn.model_validate(payload)


@pytest.mark.parametrize("payload", [
    {"kind": "READ_NETWORK", "device": "CE", "operation": "READ_LLDP_NEIGHBORS",
     "purpose": "Adjacency"},
    {"kind": "READ_CLI", "device": "CE", "command": "show version", "purpose": "Inventory"},
    {"kind": "LOAD_SKILL", "skill_id": "diagnostic.ospf"},
    {"kind": "INSPECT_EVIDENCE", "request": {"operation": "list_observations"}},
    {"kind": "RETURN_RESULT", "summary": "Still unknown", "unresolved": ["Adjacency"]},
])
def test_scoping_accepts_each_kind(payload):
    turn = ScopingTurn.model_validate(payload)
    assert turn.model_dump(mode="json")["kind"] == payload["kind"]
    assert ScopingTurn.model_json_schema()["discriminator"]["propertyName"] == "kind"


@pytest.mark.parametrize("payload", [
    {},
    {"kind": "UNKNOWN"},
    {"read_network": {"device": "CE"}},
    {"kind": "LOAD_SKILL", "skill_id": "diagnostic.ospf", "return_result": {"summary": "x"}},
    {"kind": "READ_CLI", "device": "CE", "command": "show version", "purpose": "Inventory",
     "operation": "READ_LLDP_NEIGHBORS"},
])
def test_scoping_rejects_missing_unknown_legacy_and_combined_actions(payload):
    with pytest.raises(ValidationError):
        ScopingTurn.model_validate(payload)


def test_ref_order_and_source_ids_do_not_create_a_new_goal():
    first = ScopingGoal.model_validate(goal() | {"boundary_devices": ["CE", "ISP"]})
    second = ScopingGoal.model_validate(goal() | {
        "boundary_devices": ["isp", "ce"], "observation_refs": ["obs:latest"],
    })
    assert scoping_goal_key(first) == scoping_goal_key(second)
