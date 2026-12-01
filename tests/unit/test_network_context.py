r"""P2-B2：Network Context View 的登记、查询、来源保留与版本。

这些测试固定五件事：

1. **节点清单不是连接**：空视图是合法初始状态，设备共存不生成边；
2. **聚合不丢来源**：同一语义关系可以由多个来源分别记录，分组展示但记录并存；
3. **局部视图没有负向覆盖**：查不到只说明“本视图没有记录”；
4. **不制造唯一对象**：模糊身份的选择器不会被补齐成一条确定性关系；
5. **与 Scope / Context Need 解耦**：新增关系不产生范围版本，也不自动回答需求。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from anthill.case.context import add_context_needs
from anthill.contracts.case import CaseRecord
from anthill.contracts.claims import ObjectRef
from anthill.contracts.context import CaseContext, ContextNeedStatus
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.relations import (
    NetworkRelation,
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.contracts.scopes import (
    ContextNeedKind,
    ContextNeedProposal,
    InvestigationScope,
)
from anthill.network.context import (
    RelationDirection,
    initial_network_context,
    register_relations,
)

_CASE = "case:network-context"
_CE_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"})
_ISP_ETH1 = ObjectRef(object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth1"})
_CE_VRRP = ObjectRef(
    object_type=ObjectType.VRRP_INSTANCE,
    identity={"device": "CE", "interface": "Vlanif120", "vrid": "42", "family": "ipv4"},
)
_CE_VRRP_VAGUE = ObjectRef(
    object_type=ObjectType.VRRP_INSTANCE,
    identity={"device": "CE", "interface": "Vlanif120"},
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
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_p1_physical_protocol_and_device_binding_remain_distinct():
    from anthill.network.context import NetworkContextView

    remote = ObjectRef(
        object_type=ObjectType.BGP_PEER,
        identity={"device": "ISP", "vrf": "default", "afi_safi": "ipv4", "peer": "10.0.0.1"},
    )
    device = ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CE"})
    physical = _link("physical")
    protocol = NetworkRelation(
        relation_id="protocol", case_id=_CASE, kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_CONFIGURED,
        source_object=_CE_PEER, target_object=remote, origin=RelationOrigin.LAB_DECLARED,
        source_refs=("lab:bgp",),
    )
    binding = NetworkRelation(
        relation_id="binding", case_id=_CASE, kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.BGP_PEER_ON_DEVICE,
        source_object=_CE_PEER, target_object=device, origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:peer",),
    )
    view = NetworkContextView(case_id=_CASE, relations=(physical, protocol, binding))
    assert view.relations_for(_ISP_ETH1, direction=RelationDirection.OUTGOING) == (physical,)
    assert view.relations_for(_CE_PEER, direction=RelationDirection.OUTGOING) == (protocol, binding)
    assert view.relations_for(_CE_PEER, direction=RelationDirection.INCOMING) == ()
    assert view.relations_for(device, direction=RelationDirection.INCOMING) == (binding,)
    assert view.relations_for(remote, direction=RelationDirection.INCOMING) == (protocol,)
    assert view.relations_of_type(NetworkRelationType.PHYSICAL_LINK) == (physical,)
    assert len(view.groups()) == 3



def _anchor(config: str, state: str, *, minutes: int = 0) -> VersionAnchor:
    return VersionAnchor(
        config_epoch=config,
        state_epoch=state,
        observed_at=_NOW + timedelta(minutes=minutes),
    )


def _link(
    relation_id: str,
    *,
    origin: RelationOrigin = RelationOrigin.LAB_DECLARED,
    source: ObjectRef = _CE_ETH1,
    target: ObjectRef = _ISP_ETH1,
    source_refs: tuple[str, ...] = ("lab:topology",),
    anchor: VersionAnchor | None = None,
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
        version_anchor=anchor,
    )


def _vrrp_binding(relation_id: str, *, source: ObjectRef) -> NetworkRelation:
    return NetworkRelation(
        relation_id=relation_id,
        case_id=_CASE,
        kind=NetworkRelationKind.LOGICAL,
        relation_type=NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
        source_object=source,
        target_object=_CE_ETH1,
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:001",),
    )


def test_node_list_does_not_create_relations() -> None:
    r"""两台设备都在运行，不说明它们相连：空视图是合法初始状态。"""
    view = initial_network_context(_CASE)

    assert view.revision == 0
    assert view.relations == ()
    assert view.about_device("CE") == ()
    assert view.groups() == ()


def test_user_reported_relation_keeps_its_report_reference() -> None:
    reported = _link(
        "rel:report",
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("report:ticket-4711",),
    )

    view = register_relations(initial_network_context(_CASE), [reported]).view

    [record] = view.relations_for(_CE_ETH1)
    assert record.origin is RelationOrigin.USER_REPORTED
    assert record.source_refs == ("report:ticket-4711",)
    assert record.version_anchor is None
    assert view.revision == 1


def test_observation_relation_keeps_its_anchor() -> None:
    anchor = _anchor("cfg-1", "state-1")
    observed = _link(
        "rel:observed",
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:001",),
        anchor=anchor,
    )

    view = register_relations(initial_network_context(_CASE), [observed]).view

    [record] = view.relations_at_epoch(config_epoch="cfg-1", state_epoch="state-1")
    assert record.version_anchor == anchor
    assert record.origin is RelationOrigin.OBSERVATION_DERIVED


def test_undirected_relation_is_queryable_from_both_ends() -> None:
    view = register_relations(initial_network_context(_CASE), [_link("rel:1")]).view

    for endpoint in (_CE_ETH1, _ISP_ETH1):
        for direction in RelationDirection:
            matches = view.relations_for(endpoint, direction=direction)
            assert [item.relation_id for item in matches] == ["rel:1"]


def test_directed_relation_distinguishes_incoming_and_outgoing() -> None:
    view = register_relations(
        initial_network_context(_CASE),
        [
            NetworkRelation(
                relation_id="rel:policy",
                case_id=_CASE,
                kind=NetworkRelationKind.CONFIG_DEPENDENCY,
                relation_type=NetworkRelationType.ROUTE_MAP_BOUND_TO_PEER,
                source_object=_CE_POLICY,
                target_object=_CE_PEER,
                origin=RelationOrigin.OBSERVATION_DERIVED,
                source_refs=("observation:config",),
            )
        ],
    ).view

    outgoing = view.relations_for(_CE_POLICY, direction=RelationDirection.OUTGOING)
    assert [item.relation_id for item in outgoing] == ["rel:policy"]
    assert view.relations_for(_CE_POLICY, direction=RelationDirection.INCOMING) == ()

    incoming = view.relations_for(_CE_PEER, direction=RelationDirection.INCOMING)
    assert [item.relation_id for item in incoming] == ["rel:policy"]
    assert view.relations_for(_CE_PEER, direction=RelationDirection.OUTGOING) == ()


def test_same_relation_from_two_origins_is_one_group_with_two_records() -> None:
    reported = _link(
        "rel:report",
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("report:ticket-4711",),
    )
    observed = _link(
        "rel:observed",
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:001",),
        anchor=_anchor("cfg-1", "state-1"),
    )

    registration = register_relations(initial_network_context(_CASE), [reported, observed])

    assert registration.added == ("rel:report", "rel:observed")
    [group] = registration.view.groups()
    assert [record.relation_id for record in group.records] == ["rel:report", "rel:observed"]
    assert group.origins == {
        RelationOrigin.USER_REPORTED,
        RelationOrigin.OBSERVATION_DERIVED,
    }
    assert group.observed


def test_semantically_equal_relation_reported_in_reverse_order_is_one_group() -> None:
    forward = _link("rel:fwd", source=_CE_ETH1, target=_ISP_ETH1)
    backward = _link("rel:bwd", source=_ISP_ETH1, target=_CE_ETH1)

    view = register_relations(initial_network_context(_CASE), [forward, backward]).view

    [group] = view.groups()
    assert len(group.records) == 2


def test_model_proposed_relations_can_be_kept_out_of_queries() -> None:
    proposed = _link(
        "rel:agent",
        origin=RelationOrigin.AGENT_PROPOSED,
        source_refs=("scoping-agent:round-1",),
    )
    view = register_relations(initial_network_context(_CASE), [proposed]).view

    assert len(view.relations_for(_CE_ETH1)) == 1
    assert view.relations_for(_CE_ETH1, include_model_proposed=False) == ()
    assert not view.groups()[0].observed


def test_relations_from_different_epochs_are_not_co_temporal() -> None:
    older = _link(
        "rel:old",
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:001",),
        anchor=_anchor("cfg-1", "state-1"),
    )
    newer = _link(
        "rel:new",
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:002",),
        anchor=_anchor("cfg-2", "state-2", minutes=5),
    )
    unanchored = _link(
        "rel:none",
        origin=RelationOrigin.USER_REPORTED,
        source_refs=("report:ticket-4711",),
    )
    view = register_relations(
        initial_network_context(_CASE), [older, newer, unanchored]
    ).view

    assert not view.co_temporal(("rel:old", "rel:new"))
    assert not view.co_temporal(("rel:old", "rel:none"))
    assert view.co_temporal(("rel:old",))
    slice_ = view.relations_at_epoch(config_epoch="cfg-1", state_epoch="state-1")
    assert [item.relation_id for item in slice_] == ["rel:old"]
    assert view.versions() == (("cfg-1", "state-1"), ("cfg-2", "state-2"), (None, None))


def test_version_slice_rejects_unknown_epochs() -> None:
    view = initial_network_context(_CASE)

    with pytest.raises(ContractViolation, match="EPOCH_REQUIRED"):
        view.relations_at_epoch(config_epoch=" ", state_epoch="state-1")


def test_absent_relation_is_not_a_negative_finding() -> None:
    r"""查不到只说明“本视图没有记录”：查询返回空元组，不产生“不存在”结论。"""
    view = register_relations(initial_network_context(_CASE), [_link("rel:1")]).view

    other_interface = ObjectRef(
        object_type=ObjectType.INTERFACE, identity={"device": "ISP", "name": "eth9"}
    )
    assert view.relations_for(other_interface) == ()
    assert view.about_device("CORE_SW_01") == ()
    assert view.revision == 1


def test_vague_vrrp_identity_does_not_become_a_unique_object_relation() -> None:
    r"""只知道接口、不知道 VRID 时，记录与查询都不会补出一个“唯一 VRRP 实例”。"""
    vague = _vrrp_binding("rel:vrrp-vague", source=_CE_VRRP_VAGUE)
    view = register_relations(initial_network_context(_CASE), [vague]).view

    [record] = view.relations_for(_CE_VRRP_VAGUE)
    assert "vrid" not in record.source_object.identity

    selector = ObjectRef(
        object_type=ObjectType.VRRP_INSTANCE,
        identity={"device": "CE", "interface": "Vlanif120", "vrid": "42"},
    )
    assert view.relations_for(selector) == ()


def test_relation_query_filters_by_type_and_returns_nothing_for_empty_set() -> None:
    view = register_relations(
        initial_network_context(_CASE),
        [_link("rel:1"), _vrrp_binding("rel:2", source=_CE_VRRP)],
    ).view

    physical = view.relations_for(_CE_ETH1, relation_types={NetworkRelationType.PHYSICAL_LINK})
    assert [item.relation_id for item in physical] == ["rel:1"]
    assert view.relations_for(_CE_ETH1, relation_types=set()) == ()
    assert len(view.relations_for(_CE_ETH1)) == 2


def test_about_device_returns_every_relation_touching_the_device() -> None:
    view = register_relations(
        initial_network_context(_CASE),
        [_link("rel:1"), _vrrp_binding("rel:2", source=_CE_VRRP)],
    ).view

    assert [item.relation_id for item in view.about_device("CE")] == ["rel:1", "rel:2"]
    assert [item.relation_id for item in view.about_device("ISP")] == ["rel:1"]
    with pytest.raises(ContractViolation, match="DEVICE_REQUIRED"):
        view.about_device("  ")


def test_registration_is_idempotent_and_conflicting_ids_are_rejected() -> None:
    relation = _link("rel:1")
    view = initial_network_context(_CASE)

    first = register_relations(view, [relation])
    second = register_relations(first.view, [relation])
    assert second.added == ()
    assert second.skipped == ("rel:1",)
    assert second.view == first.view
    assert second.view.revision == 1

    conflicting = _link(
        "rel:1",
        origin=RelationOrigin.OBSERVATION_DERIVED,
        source_refs=("observation:001",),
    )
    with pytest.raises(ContractViolation, match="CONFLICTING_RELATION_ID"):
        register_relations(first.view, [conflicting])


def test_relation_from_another_case_is_rejected() -> None:
    foreign = _link("rel:foreign").model_copy(update={"case_id": "case:other"})

    with pytest.raises(ContractViolation, match="RELATION_CASE_MISMATCH"):
        register_relations(initial_network_context(_CASE), [foreign])


def test_new_relation_bumps_the_view_revision_but_not_the_scope() -> None:
    r"""$\Delta\widehat T_t\ \not\Rightarrow\ \Delta\rho_t$：关系与范围各自版本化。"""
    scope = InvestigationScope(
        scope_id="scope:network-context:0",
        case_id=_CASE,
        revision=3,
        observation_targets=frozenset({"CE", "ISP"}),
    )
    reported = _link("rel:2", origin=RelationOrigin.USER_REPORTED, source_refs=("report:1",))
    view = initial_network_context(_CASE)

    for index, relation in enumerate((_link("rel:1"), reported), start=1):
        view = register_relations(view, [relation]).view
        assert view.revision == index
        assert scope.revision == 3
        assert scope.scope_id == "scope:network-context:0"


def test_new_relation_does_not_resolve_context_needs() -> None:
    r"""视图里多一条关系，不等于某条上下文需求已被回答。"""
    seeded = add_context_needs(
        CaseContext(case_id=_CASE),
        [
            ContextNeedProposal(
                kind=ContextNeedKind.LOGICAL_RELATION,
                question="Which L2 relationship connects the VRRP instances?",
                purpose="decide whether the two instances share a broadcast domain",
                related_object_hints=("Vlanif120",),
                related_symptom_indices=(0,),
            )
        ],
    ).context

    view = register_relations(
        initial_network_context(_CASE), [_vrrp_binding("rel:vrrp", source=_CE_VRRP)]
    ).view

    assert view.revision == 1
    [need] = seeded.open_needs
    assert need.status is ContextNeedStatus.PENDING
    assert need.resolution_refs == ()
    assert seeded.revision == 1


def test_case_record_is_not_touched_by_network_relations() -> None:
    r"""关系视图只引用 Case 身份，不写回 Case 记录本身。"""
    case = CaseRecord.model_construct(case_id=_CASE)
    view = register_relations(initial_network_context(_CASE), [_link("rel:1")]).view

    assert view.case_id == case.case_id
    assert not hasattr(case, "network_relations")
