from ipaddress import IPv4Address, IPv4Network

import pytest

from anthill.contracts.claims import AtomicClaim, ClaimScope, ObjectRef
from anthill.contracts.enums import ObjectType, PredicateName, PrefixQuerySemantics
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
    # 身份模型多了一个可空选择子 `peer`；未设置时不出现在身份映射里。
    assert identity.peer is None
    assert identity.model_dump(mode="json", exclude_none=True) == ROUTE
    # 身份域（6 段）不含查询语义；证明/覆盖域（7 段）把语义作为判别维度。
    assert identity.domain != BgpRouteScope.model_validate(ROUTE).domain
    # /24 是真实网络前缀：EXACT_PREFIX 证明域必须与覆盖域逐字节一致。
    assert BgpRouteScope.model_validate(ROUTE).domain == identity.proof_domain(
        PrefixQuerySemantics.EXACT_PREFIX
    )
    dumped = identity.model_dump(mode="json", exclude_none=True)
    assert BgpRouteScope.model_validate(dumped).domain == (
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


# ------------------------------------------------ 路由视图：条件必填的 Peer


def test_adj_rib_route_requires_a_peer_selector() -> None:
    r"""逐 Peer 视图缺 peer 时报“缺身份键”，让调用方走对象发现而不是被判非法。"""
    ref = ObjectRef(
        object_type=ObjectType.BGP_ROUTE,
        identity=ROUTE | {"table": "adj_rib_in_pre_policy"},
    )

    with pytest.raises(IncompleteObjectIdentity) as exc_info:
        validate_object(ref)

    assert exc_info.value.missing_keys == frozenset({"peer"})


def test_loc_rib_rejects_a_peer_selector() -> None:
    r"""Loc-RIB 是最优路径选择结果，不隶属某个 Peer；带上 peer 是语义错误。"""
    ref = ObjectRef(
        object_type=ObjectType.BGP_ROUTE,
        identity=ROUTE | {"peer": "192.0.2.1"},
    )

    with pytest.raises(ContractViolation, match="best-path selection result"):
        validate_object(ref)


@pytest.mark.parametrize(
    "view",
    ["adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy"],
)
def test_every_per_peer_view_accepts_a_complete_identity(view) -> None:
    identity = validate_object(
        ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=ROUTE | {"table": view, "peer": "192.0.2.1"},
        )
    )

    assert isinstance(identity, BgpRouteIdentity)
    assert identity.table == view
    assert str(identity.peer) == "192.0.2.1"


def test_route_view_aliases_normalize_before_the_identity_check() -> None:
    r"""`adj-rib-in-pre-policy` 与 `adj_rib_in_pre_policy` 是同一个视图。"""
    identity = validate_object(
        ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=ROUTE | {"table": "Adj-RIB-In-Pre-Policy", "peer": "192.0.2.1"},
        )
    )

    assert identity.table == "adj_rib_in_pre_policy"


def test_route_view_domains_are_isolated_from_each_other() -> None:
    r"""视图进身份、进而进 domain：四个视图与两个 Peer 构成七个互不相等的域。

    这是负向证明的前提——若两个视图共享 domain，Loc-RIB 的"完整覆盖 + 闭域"
    证据就能被拿去证明 pre-policy 里不存在，反之亦然。
    """
    cases: list[dict[str, str]] = [ROUTE]
    cases.extend(
        ROUTE | {"table": view, "peer": peer}
        for view in ("adj_rib_out", "adj_rib_in_pre_policy", "adj_rib_in_post_policy")
        for peer in ("192.0.2.1", "192.0.2.2")
    )
    domains = {
        validate_object(ObjectRef(object_type=ObjectType.BGP_ROUTE, identity=case)).domain
        for case in cases
    }

    # 1 个 loc_rib + 3 个逐 Peer 视图 × 2 个 Peer = 7 个不同的域。
    assert len(domains) == 7
    # loc_rib 的域仍是扩展前的六段形状，历史证据继续匹配。
    assert (
        validate_object(ObjectRef(object_type=ObjectType.BGP_ROUTE, identity=ROUTE)).domain
        == '["BGP_ROUTE","CE","default","ipv4","loc_rib","192.0.2.0/24"]'
    )
    # 逐 Peer 视图把 Peer 纳入域，因此不同来源永远不会共用一个覆盖域。
    assert (
        validate_object(
            ObjectRef(
                object_type=ObjectType.BGP_ROUTE,
                identity=ROUTE | {"table": "adj_rib_in_pre_policy", "peer": "192.0.2.1"},
            )
        ).domain
        == '["BGP_ROUTE","CE","default","ipv4","adj_rib_in_pre_policy",'
        '"192.0.2.1","192.0.2.0/24"]'
    )


def test_claim_scope_table_must_match_the_identity_view() -> None:
    r"""I-2：scope 与身份对视图给出不同值时，命题非法。"""
    claim = AtomicClaim(
        predicate=PredicateName.EXISTS,
        subject=ObjectRef(
            object_type=ObjectType.BGP_ROUTE,
            identity=ROUTE | {"table": "adj_rib_in_post_policy", "peer": "192.0.2.1"},
        ),
        scope=ClaimScope(device="CE", table="loc_rib"),
    )

    with pytest.raises(ContractViolation, match="scope table conflicts with object identity"):
        ObjectSchemaRegistry().validate_claim(claim)
