"""Dynamic Scoping exposes bounded proposals and keeps inferences advisory."""

import pytest
from pydantic import ValidationError

from anthill.case.orchestration.dynamic_scoping import scoping_goal_key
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


def test_diagnosis_delegation_is_an_exclusive_continue_action():
    turn = {"hypotheses": [], "critical_unknowns": [], "action": {"kind": "DELEGATE_SCOPING", "goal": goal()}}
    assert DiagnosisTurn.model_validate(turn).next_action is NextAction.DELEGATE_SCOPING
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(turn | {"action": {
            "kind": "DELEGATE_SCOPING", "goal": goal(),
            "request": {"operation": "list_observations"},
        }})


@pytest.mark.parametrize("payload", [
    {"delegate_scoping": goal()},
    {"conclude": {"anchor": "CE"}},
    {"return_result": {"summary": "Empty result.", "unresolved": []}},
    {"return_result": {
        "summary": "Unknown validity", "unresolved": ["Which VLAN?"],
        "answered": True, "relation_refs": ["R1"],
    }},
    {"return_result": {
        "summary": "Candidate", "unresolved": ["Which VLAN?"],
        "candidates": [{
            "source_object": {"object_type": "DEVICE", "identity": {"device": "CE"}},
            "target_object": {"object_type": "DEVICE", "identity": {"device": "ISP"}},
            "interpretation": "Possible shared VLAN",
            "conditions": ["Configuration must be effective"],
        }],
    }},
])
def test_scoping_rejects_recursive_dispatch_rca_and_unsupported_results(payload):
    with pytest.raises(ValidationError):
        ScopingTurn.model_validate(payload)


def test_ref_order_and_source_ids_do_not_create_a_new_goal():
    first = ScopingGoal.model_validate(goal() | {"boundary_devices": ["CE", "ISP"]})
    second = ScopingGoal.model_validate(goal() | {
        "boundary_devices": ["isp", "ce"], "observation_refs": ["obs:latest"],
    })
    assert scoping_goal_key(first) == scoping_goal_key(second)
