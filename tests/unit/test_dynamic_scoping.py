"""Dynamic Scoping exposes bounded proposals and keeps inferences advisory."""

from functools import partial
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from anthill.host.budget import BudgetLedger
from anthill.host.scoping_budget import ScopingLimits, scoping_availability
from anthill.workbench.scoping import handoff_evidence_card
from anthill.host.resources import BudgetResource
from anthill.agents.scoping.actions import InitialScopingHandoff
from anthill.host.scoping_records import ScopingGoal
from anthill.agents.general_diagnosis.supervisor import DiagnosisTurn



def test_handoff_card_is_only_a_bounded_index_of_applicable_resident_evidence():
    base = {
        "device": "CE",
        "command": "show ip route",
        "stream": "stdout",
        "epoch_match": "MATCH",
        "text": "test observation",
        "source_ref": "receipt:private",
    }
    stale = base | {"evidence_ref": "E1", "epoch_match": "MISMATCH"}
    invalid = [stale, base | {"evidence_ref": "E2", "text_lossy": True},
               base | {"evidence_ref": "E3", "stream": "stderr"},
               base | {"evidence_ref": "E4", "text": ""}]
    assert handoff_evidence_card(invalid, "Which route is reported?") is None

    valid = [base | {"evidence_ref": f"E{i}"} for i in range(5, 14)]
    card = handoff_evidence_card([*invalid, valid[0], *valid], "Which route is reported?")
    assert card["question"] == "Which route is reported?"
    assert card["delivered"] == [{
        "device": "CE", "command": "show ip route",
        "source_refs": ["E5", "E6", "E7", "E8", "E9", "E10"],
    }]
    assert "receipt:" not in str(card) and "test observation" not in str(card)
    assert handoff_evidence_card(valid, "长" * 769)["question"] == "Use the original user task and its scope above."


def test_scoping_availability_accounts_for_case_usage_and_parent_protection_once():
    scan = BudgetResource.ARCHIVE_SCAN_BYTES
    raw = BudgetResource.MODEL_RAW_BYTES
    budget = BudgetLedger({scan: 196608, raw: 196608}, used={scan: 97369, raw: 700})
    limits = ScopingLimits(max_raw_bytes=1000, case_reserve=((scan, 49152),), parent_reserve=((scan, 5000),))
    available = partial(
        scoping_availability, case=budget, limits=limits, initial_usage={raw.value: 200}, parent=None,
        scoping_only=False, role_limit=lambda _: None, model_calls_remaining=lambda: None,
    )
    assert budget.available(scan) == 99239
    assert available(scan) == 50087
    assert available(raw) == 500
    budget.reserve("other", {scan: 5000})
    assert available(scan) == 45087

    budget.reserve("parent", {scan: 80000})
    assignment = SimpleNamespace(budget=SimpleNamespace(lease_ref="parent"))
    host = SimpleNamespace(
        resource_usage=lambda _: {scan.value: 20000},
        remaining_budget=lambda _: {scan.value: 60000},
    )
    available = partial(available, parent=(assignment, host), initial_usage={scan.value: 10000})
    assert budget.available(scan) == 14239
    assert available(scan) == 55000


def test_scoping_unbounded_case_still_obeys_actual_provider_cap():
    calls = BudgetResource.LLM_CALL
    assert scoping_availability(
        calls, case=BudgetLedger({calls: None}), limits=ScopingLimits(max_calls=None),
        initial_usage={}, parent=None, scoping_only=True,
        role_limit=lambda _: None, model_calls_remaining=lambda: 3,
    ) == 3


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
    ("structural_unknowns", []),
    ("case_id", "case:foreign"),
])
def test_scoping_goal_requires_structural_fields_and_excludes_host_authority(field, value):
    with pytest.raises(ValidationError):
        ScopingGoal.model_validate(goal() | {field: value})


@pytest.mark.parametrize("optional", ["known_objects", "boundary_devices"])
def test_scoping_goal_allows_open_structural_investigation(optional):
    assert getattr(ScopingGoal.model_validate(goal() | {optional: []}), optional) == ()


def test_diagnosis_delegation_is_an_exclusive_continue_action():
    proposal = {"question": "Where is the adjacent interface?", "purpose": "Find the relevant adjacency."}
    turn = {"action": {"kind": "DELEGATE_SCOPING", **proposal}}
    assert DiagnosisTurn.model_validate(turn).action.kind == "DELEGATE_SCOPING"
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate({"action": turn["action"] | {
            "goal": proposal | {"boundary_devices": ["CE"]},
        }})
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        DiagnosisTurn.model_validate(turn | {"action": {
            "kind": "DELEGATE_SCOPING", **proposal,
            "request": {"operation": "search", "observation_ids": ["obs:1"], "query": "vrrp"},
        }})


def test_unrelated_relation_cannot_answer_a_structural_goal():
    from anthill.communication.scoping import build_scoping_result
    from anthill.network.object_ref import ObjectRef
    from anthill.network.read_types import ObjectType
    from anthill.topology.relations import (
        RelationInput,
    TopologySource,
        NetworkRelationType,
        RelationOrigin,
    )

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

    returned = InitialScopingHandoff(
        kind="HANDOFF", handoff_readiness="SUFFICIENT",
        network_context=[dict(statement="A link was observed", epistemic_status="OBSERVED", source_refs=["ev:1"])],
    )

    def result(relation):
        return build_scoping_result(
            delegation_id="d", goal=ScopingGoal.model_validate(goal()), returned=returned,
            stop_reason="SUBMITTED", model_calls=1, case_revision=1, scope_revision=1,
            topology_refs=("topology:edge:example",),
            relevant_topology=relation.source_object.identity["device"] == "CE",
            observation_operations={}, new_evidence=(),
            new_spans=(), budget_used={},
        )
    assert result(link("OTHER")).outcome != "ANSWERED"
    assert result(link("CE")).outcome == "ANSWERED"


def test_topology_identity_preserves_vrrp_namespace_and_requires_family():
    from anthill.topology.pool import canonical_object
    from anthill.network.object_ref import ObjectRef
    from anthill.network.read_types import ObjectType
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
