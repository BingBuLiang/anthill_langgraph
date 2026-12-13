"""Workbook evidence rendering and canonical topology identity."""

import pytest

from anthill.workbench.scoping import handoff_evidence_card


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
