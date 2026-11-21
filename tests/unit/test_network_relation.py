r"""P2-B1：关系记录自身的类型、方向、端点与来源校验。

这些测试固定三件事：

1. **类别与类型一致**：`kind` 不能与 `relation_type` 的声明矛盾；
2. **端点受类型约束**：策略绑定不能记反，物理链路不能挂到 BGP 邻居上，
   报告连接只能用设备端点；
3. **语义键与记录身份分离**：无向关系的反向记录是同一语义，有向关系的反向不是。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
    relation_spec,
)

_CASE = "case:network-relation"
_CE_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"})
_ISP_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"})
_CE_VRRP = ObjectRef(
    object_type=ObjectType.VRRP_INSTANCE,
    identity={"device": "CE", "interface": "Vlanif120", "vrid": "42", "family": "ipv4"},
)
_CE_POLICY = ObjectRef(
    object_type=ObjectType.ROUTING_POLICY,
    identity={
        "device": "CE",
        "vrf": "default",
        "afi_safi": "ipv4",
        "stage": "import",
        "policy_name": "FROM-ISP",
    },
)
_CE_PEER = ObjectRef(
    object_type=ObjectType.BGP_PEER,
    identity={"device": "CE", "vrf": "default", "afi_safi": "ipv4", "peer": "10.0.0.2"},
)


def _link(
    relation_id: str,
    *,
    source: ObjectRef = _CE_ETH1,
    target: ObjectRef = _ISP_ETH1,
    origin: RelationOrigin = RelationOrigin.LAB_DECLARED,
    source_refs: tuple[str, ...] = ("lab:topology",),
) -> NetworkRelation:
    return NetworkRelation(
        relation_id=relation_id,
        case_id=_CASE,
        kind=NetworkRelationKind.PHYSICAL,
        relation_type=NetworkRelationType.PHYSICAL_LINK,
        source_object=source,
        target_object=target,
        origin=origin,
        source_refs=source_refs,
    )


def _binding(
    relation_id: str, *, source: ObjectRef, target: ObjectRef
) -> NetworkRelation:
    return NetworkRelation(
        relation_id=relation_id,
        case_id=_CASE,
        kind=NetworkRelationKind.CONFIG_DEPENDENCY,
        relation_type=NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,
        source_object=source,
        target_object=target,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:config",),
    )


def test_reported_connectivity_uses_devices_and_is_not_a_physical_link() -> None:
    r"""设备级报告关系与接口级物理链路是两种类型，端点类型也不同。"""
    reported = NetworkRelation(
        relation_id="rel:reported",
        case_id=_CASE,
        kind=NetworkRelationKind.UNSPECIFIED,
        relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
        source_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),
        target_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "ISP"}),
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("reported-context:0",),
    )

    assert not reported.directed
    assert reported.spec.kind is NetworkRelationKind.UNSPECIFIED
    # “用户说两台设备相连”不是“这两个端口物理直连”。
    assert reported.semantic_key != _link("rel:observed").semantic_key
    with pytest.raises(ValidationError, match="cannot use INTERFACE as source"):
        NetworkRelation(
            relation_id="rel:reported-on-port",
            case_id=_CASE,
            kind=NetworkRelationKind.UNSPECIFIED,
            relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
            source_object=_CE_ETH1,
            target_object=_ISP_ETH1,
            origin=RelationOrigin.USER_REPORTED,
            source_refs=("reported-context:0",),
        )


def test_kind_must_match_the_declared_relation_type() -> None:
    with pytest.raises(ValidationError, match="is a PHYSICAL relation, not LOGICAL"):
        NetworkRelation(
            relation_id="rel:1",
            case_id=_CASE,
            kind=NetworkRelationKind.LOGICAL,
            relation_type=NetworkRelationType.PHYSICAL_LINK,
            source_object=_CE_ETH1,
            target_object=_ISP_ETH1,
            origin=RelationOrigin.LAB_DECLARED,
            source_refs=("lab:topology",),
        )


def test_relation_rejects_endpoints_outside_the_spec() -> None:
    r"""`ROUTE_MAP_BOUND_TO_PEER` 的方向是“策略 → 邻居”，记反了必须失败。"""
    with pytest.raises(ValidationError, match="cannot use BGP_PEER as source"):
        _binding("rel:reversed", source=_CE_PEER, target=_CE_POLICY)
    with pytest.raises(ValidationError, match="cannot use ROUTING_POLICY as target"):
        _binding("rel:policy-into-policy", source=_CE_POLICY, target=_CE_POLICY)
    with pytest.raises(ValidationError, match="PHYSICAL_LINK cannot use BGP_PEER as source"):
        NetworkRelation(
            relation_id="rel:link-on-peer",
            case_id=_CASE,
            kind=NetworkRelationKind.PHYSICAL,
            relation_type=NetworkRelationType.PHYSICAL_LINK,
            source_object=_CE_PEER,
            target_object=_ISP_ETH1,
            origin=RelationOrigin.LAB_DECLARED,
            source_refs=("lab:topology",),
        )

    binding = _binding("rel:binding", source=_CE_POLICY, target=_CE_PEER)
    assert binding.directed
    assert binding.spec.kind is NetworkRelationKind.CONFIG_DEPENDENCY


def test_relation_needs_two_distinct_endpoints_and_traceable_refs() -> None:
    with pytest.raises(ValidationError, match="two distinct endpoints"):
        _link("rel:self", target=_CE_ETH1)
    with pytest.raises(ValidationError, match="source_refs must be non-blank"):
        _link("rel:blank", source_refs=(" ",))
    with pytest.raises(ValidationError, match="source_refs must be unique"):
        _link("rel:dup", source_refs=("lab:topology", "lab:topology"))


def test_endpoint_identity_values_must_not_be_blank() -> None:
    blank = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": " "})

    with pytest.raises(ValidationError, match="object identity values must not be blank"):
        _link("rel:blank-endpoint", source=blank)


def test_undirected_relation_is_the_same_semantic_relation_when_reversed() -> None:
    forward = _link("rel:fwd", source=_CE_ETH1, target=_ISP_ETH1)
    backward = _link("rel:bwd", source=_ISP_ETH1, target=_CE_ETH1)

    assert forward.semantic_key == backward.semantic_key
    assert forward.relation_id != backward.relation_id
    assert not forward.directed


def test_directed_relation_keeps_its_direction() -> None:
    vrrp_on_interface = NetworkRelation(
        relation_id="rel:vrrp",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
        source_object=_CE_VRRP,
        target_object=_CE_ETH1,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:vrrp",),
    )
    assert vrrp_on_interface.directed

    remote_peer = ObjectRef(
        object_type=ObjectType.BGP_PEER,
        identity={"device": "ISP", "vrf": "default", "afi_safi": "ipv4", "peer": "10.0.0.1"},
    )
    forward = NetworkRelation(
        relation_id="rel:peer-fwd",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_CONFIGURED,
        source_object=_CE_PEER,
        target_object=remote_peer,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:bgp",),
    )
    backward = NetworkRelation(
        relation_id="rel:peer-bwd",
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_CONFIGURED,
        source_object=remote_peer,
        target_object=_CE_PEER,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:bgp",),
    )
    # 同一对邻居，声明方向不同：语义键不同，不会被当成同一条“无向边”。
    assert forward.semantic_key != backward.semantic_key


def test_only_agent_proposed_is_marked_as_model_proposed() -> None:
    assert RelationOrigin.AGENT_PROPOSED.model_proposed
    assert not RelationOrigin.USER_REPORTED.model_proposed
    assert not RelationOrigin.LAB_DECLARED.model_proposed
    assert not RelationOrigin.OBSERVATION_DERIVED.model_proposed
    assert not RelationOrigin.CHECKER_DERIVED.model_proposed


def test_every_relation_type_declares_what_it_does_not_prove() -> None:
    for relation_type in NetworkRelationType:
        spec = relation_spec(relation_type)
        assert spec.caveat.strip()
        assert spec.source_types
        assert spec.target_types
