"""Identity and source isolation for explicitly supplied topology facts."""

from anthill.network.object_ref import ObjectRef
from anthill.network.objects import ObjectSchemaRegistry
from anthill.network.read_types import ObjectType


def test_vlan_object_identity_is_registered_and_validated() -> None:
    registry = ObjectSchemaRegistry()
    ref = ObjectRef(object_type=ObjectType.VLAN, identity={"device": "CE", "vlan_id": "100"})

    identity = registry.validate_object(ref)

    assert identity.device == "CE"
    assert identity.vlan_id == 100
