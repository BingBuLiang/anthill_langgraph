"""Workbook evidence rendering and canonical topology identity."""

import pytest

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
