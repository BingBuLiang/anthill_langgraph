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
from anthill.network.context import TopologyPool
from anthill.contracts.relations import (
    RelationInput,
    TopologySource,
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
) -> RelationInput:
    return RelationInput(
               case_id=_CASE,
               relation_type=NetworkRelationType.PHYSICAL_LINK,
               source_object=source,
               target_object=target,
               material=TopologySource(origin=origin, refs=source_refs),
           )


def _binding(
    relation_id: str, *, source: ObjectRef, target: ObjectRef
) -> RelationInput:
    return RelationInput(
               case_id=_CASE,
               relation_type=NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,
               source_object=source,
               target_object=target,
               material=TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=("observation:config",)),
           )


def test_reported_connectivity_uses_devices_and_is_not_a_physical_link() -> None:
    r"""设备级报告关系与接口级物理链路是两种类型，端点类型也不同。"""
    reported = RelationInput(
                   case_id=_CASE,
                   relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
                   source_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"}),
                   target_object=ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "ISP"}),
                   material=TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("reported-context:0",)),
               )

    assert not relation_spec(reported.relation_type).directed
    assert relation_spec(reported.relation_type).kind is NetworkRelationKind.UNSPECIFIED
    # “用户说两台设备相连”不是“这两个端口物理直连”。
    assert reported.relation_type != _link("rel:observed").relation_type
    with pytest.raises(ValidationError, match="REPORTED_CONNECTIVITY requires DEVICE"):
        RelationInput(
            case_id=_CASE,
            relation_type=NetworkRelationType.REPORTED_CONNECTIVITY,
            source_object=_CE_ETH1,
            target_object=_ISP_ETH1,
            material=TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("reported-context:0",)),
        )


def test_kind_and_direction_derive_from_the_relation_type() -> None:
    assert relation_spec(NetworkRelationType.PHYSICAL_LINK).kind is NetworkRelationKind.PHYSICAL
    assert not relation_spec(NetworkRelationType.PHYSICAL_LINK).directed
    assert "kind" not in RelationInput.model_fields


def test_relation_rejects_endpoints_outside_the_spec() -> None:
    r"""`ROUTE_MAP_BOUND_TO_PEER` 的方向是“策略 → 邻居”，记反了必须失败。"""
    with pytest.raises(ValidationError, match="requires"):
        _binding("rel:reversed", source=_CE_PEER, target=_CE_POLICY)
    with pytest.raises(ValidationError, match="requires"):
        _binding("rel:policy-into-policy", source=_CE_POLICY, target=_CE_POLICY)
    with pytest.raises(ValidationError, match="PHYSICAL_LINK requires"):
        RelationInput(
            case_id=_CASE,
            relation_type=NetworkRelationType.PHYSICAL_LINK,
            source_object=_CE_PEER,
            target_object=_ISP_ETH1,
            material=TopologySource(origin=RelationOrigin.LAB_DECLARED, refs=("lab:topology",)),
        )

    binding = _binding("rel:binding", source=_CE_POLICY, target=_CE_PEER)
    assert relation_spec(binding.relation_type).directed
    assert relation_spec(binding.relation_type).kind is NetworkRelationKind.CONFIG_DEPENDENCY


def test_relation_needs_two_distinct_endpoints_and_traceable_refs() -> None:
    with pytest.raises(ValidationError, match="distinct endpoints"):
        _link("rel:self", target=_CE_ETH1)
    with pytest.raises(ValidationError, match="references must be unique and non-blank"):
        _link("rel:blank", source_refs=(" ",))
    with pytest.raises(ValidationError, match="references must be unique and non-blank"):
        _link("rel:dup", source_refs=("lab:topology", "lab:topology"))


def test_endpoint_identity_values_must_not_be_blank() -> None:
    blank = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": " "})

    with pytest.raises(ValidationError, match="endpoint identities must be non-blank"):
        _link("rel:blank-endpoint", source=blank)


def test_undirected_relation_is_the_same_semantic_relation_when_reversed() -> None:
    original = _link("a")
    reverse = _link("b", source=_ISP_ETH1, target=_CE_ETH1)
    graph = TopologyPool(case_id=_CASE).ingest((original, reverse))
    assert len(graph.edges) == 1 and len(graph.nodes) == 2


def test_directed_relation_keeps_its_direction() -> None:
    graph = TopologyPool(case_id=_CASE).ingest((_binding("a", source=_CE_POLICY, target=_CE_PEER),))
    [edge] = graph.edges.values()
    assert graph.endpoints(edge) == (_CE_POLICY, _CE_PEER)
    assert graph.edge_id(edge.relation_type, edge.target, edge.source) != edge.id
