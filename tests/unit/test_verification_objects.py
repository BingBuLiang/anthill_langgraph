from ipaddress import IPv4Address, IPv4Network

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType, PredicateName
from anthill.contracts.errors import ContractViolation
from anthill.network.capabilities import BgpRouteScope
from anthill.verification.objects import (
    BgpPeerIdentity,
    BgpRouteIdentity,
    DeviceIdentity,
    IncompleteObjectIdentity,
    InterfaceIdentity,
    ObjectSchemaRegistry,
    RouteMapEntryIdentity,
    VrrpInstanceIdentity,
    validate_object,
)

ROUTE = {
    "device": "CE",
    "vrf": "default",
    "afi_safi": "ipv4",
    "table": "loc_rib",
    "prefix": "192.0.2.0/24",
}
PEER = {"device": "CE", "vrf": "default", "afi_safi": "ipv6", "peer": "192.0.2.1"}
RULE = {"device": "CE", "policy_name": "FROM-ISP", "sequence": "005"}
VRRP = {"device": "CE", "interface": "eth0", "vrid": "42", "family": "ipv4"}


def test_route_identity_normalizes_to_the_l2_scope() -> None:
    ref = ObjectRef(
        object_type=ObjectType.BGP_ROUTE,
        identity=ROUTE | {"table": "loc-rib", "afi_safi": "ipv4_unicast"},
    )
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ref,
        scope=ClaimScope(device="CE", vrf="default", afi_safi="ipv4", table="loc_rib"),
    )

    identity = ObjectSchemaRegistry().validate_claim(claim)

    assert isinstance(identity, BgpRouteIdentity)
    assert identity.prefix == IPv4Network("192.0.2.0/24")
    assert identity.model_dump(mode="json") == ROUTE
    assert identity.domain == BgpRouteScope.model_validate(ROUTE).domain
    assert BgpRouteScope.model_validate(identity.model_dump(mode="json")).domain == (
        BgpRouteScope.model_validate(ROUTE).domain
    )
    assert ref.identity["table"] == "loc-rib"


def test_identity_accepts_pre_instantiated_network_and_address_objects() -> None:
    route = BgpRouteIdentity(
        device="CE",
        vrf="default",
        afi_safi="ipv4",
        table="loc_rib",
        prefix=IPv4Network("192.0.2.0/24"),
    )
    peer = BgpPeerIdentity(
        device="CE",
        vrf="default",
        afi_safi="ipv4",
        peer=IPv4Address("192.0.2.1"),
    )
    assert route.prefix == IPv4Network("192.0.2.0/24")
    assert peer.peer == IPv4Address("192.0.2.1")


def test_bgp_peer_transport_and_route_family_can_differ() -> None:
    ref = ObjectRef(object_type=ObjectType.BGP_PEER, identity=PEER)

    identity = validate_object(ref, ClaimScope(device="CE", afi_safi="ipv6_unicast"))

    assert isinstance(identity, BgpPeerIdentity)
    assert identity.peer == IPv4Address("192.0.2.1")
    assert identity.afi_safi == "ipv6"


def test_route_map_sequence_and_vrrp_id_are_typed() -> None:
    rule = validate_object(ObjectRef(object_type=ObjectType.ROUTE_MAP_ENTRY, identity=RULE))
    instance = validate_object(ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=VRRP))

    assert isinstance(rule, RouteMapEntryIdentity)
    assert rule.sequence == 5
    assert isinstance(instance, VrrpInstanceIdentity)
    assert instance.vrid == 42


@pytest.mark.parametrize(
    ("object_type", "identity", "missing"),
    [
        (ObjectType.BGP_ROUTE, ROUTE, "prefix"),
        (ObjectType.BGP_PEER, PEER, "peer"),
        (ObjectType.ROUTE_MAP_ENTRY, RULE, "sequence"),
        (ObjectType.VRRP_INSTANCE, VRRP, "vrid"),
    ],
)
def test_missing_identity_fields_are_reported_for_discovery(object_type, identity, missing) -> None:
    ref = ObjectRef(
        object_type=object_type, identity={k: v for k, v in identity.items() if k != missing}
    )

    with pytest.raises(IncompleteObjectIdentity, match="missing object identity keys") as error:
        validate_object(ref)

    assert error.value.object_type is object_type
    assert error.value.missing_keys == {missing}


@pytest.mark.parametrize(
    ("object_type", "identity", "field", "invalid"),
    [
        (ObjectType.BGP_ROUTE, ROUTE, "prefix", "192.0.2.0"),
        (ObjectType.BGP_ROUTE, ROUTE, "prefix", "192.0.2.1/24"),
        (ObjectType.BGP_ROUTE, ROUTE, "prefix", "2001:db8::/32"),
        (ObjectType.BGP_ROUTE, ROUTE, "afi_safi", "vpnv4"),
        (ObjectType.BGP_ROUTE, ROUTE, "table", "adj_rib_in"),
        (ObjectType.BGP_PEER, PEER, "peer", "neighbor.invalid"),
        (ObjectType.BGP_PEER, PEER, "vrf", " "),
        (ObjectType.ROUTE_MAP_ENTRY, RULE, "sequence", "1.5"),
        (ObjectType.ROUTE_MAP_ENTRY, RULE, "sequence", "0"),
        (ObjectType.VRRP_INSTANCE, VRRP, "vrid", "0"),
        (ObjectType.VRRP_INSTANCE, VRRP, "vrid", "256"),
        (ObjectType.VRRP_INSTANCE, VRRP, "family", "vpnv4"),
    ],
)
def test_invalid_identity_values_rejected(object_type, identity, field, invalid) -> None:
    ref = ObjectRef(object_type=object_type, identity=identity | {field: invalid})

    with pytest.raises(ContractViolation, match=field):
        validate_object(ref)


def test_device_identity_is_just_the_device() -> None:
    r"""`DEVICE` 与 `INTERFACE` 是两种身份：设备身份不包含接口名。"""
    device = ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"})

    identity = validate_object(device)
    assert isinstance(identity, DeviceIdentity)
    assert identity.device == "CE"
    assert "name" not in identity.model_dump()

    # 设备身份不接受接口键：那是另一类对象。
    with pytest.raises(ContractViolation, match="unexpected object identity keys: name"):
        validate_object(
            ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE", "name": "eth1"})
        )


def test_identity_rejects_state_fields_and_incomplete_objects() -> None:
    peer_with_state = ObjectRef(
        object_type=ObjectType.BGP_PEER, identity=PEER | {"session_state": "Established"}
    )
    with pytest.raises(ContractViolation, match="unexpected object identity keys: session_state"):
        validate_object(peer_with_state)

    # 接口必须带 name：只有 device 的 INTERFACE 是选择器，不是完整身份。
    interface = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE"})
    with pytest.raises(IncompleteObjectIdentity, match="missing object identity keys: name"):
        validate_object(interface)
    assert validate_object(
        ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"})
    ) == InterfaceIdentity(device="CE", name="eth1")


@pytest.mark.parametrize(
    ("field", "value"),
    [("device", "PE"), ("vrf", "blue"), ("afi_safi", "ipv6"), ("table", "adj_rib_in")],
)
def test_claim_scope_cannot_disagree_with_identity(field, value) -> None:
    ref = ObjectRef(object_type=ObjectType.BGP_ROUTE, identity=ROUTE)
    scope = ClaimScope.model_validate({"device": "CE"} | {field: value})

    with pytest.raises(ContractViolation, match=f"claim scope {field} conflicts"):
        validate_object(ref, scope)


def test_claim_scope_can_omit_dimensions_and_cannot_change_vrrp_family() -> None:
    ref = ObjectRef(object_type=ObjectType.VRRP_INSTANCE, identity=VRRP)

    assert validate_object(ref, ClaimScope(device="CE")) == validate_object(ref)
    with pytest.raises(ContractViolation, match="claim scope afi_safi conflicts"):
        validate_object(ref, ClaimScope(device="CE", afi_safi="ipv6"))
