r"""P2-B3：从 $\eta$ 与观测派生关系记录。

这些测试固定五件事：

1. **只有明确的连接陈述才成边**：节点清单、对象线索、意图假设都不生成关系；
2. **形制不明就留缺口**：单端、多端无顺序线索、没有连接词，都记 `DerivationGap`；
3. **报告连接与物理链路是两种关系**：设备级陈述得到 `DEVICE` 端点与
   `REPORTED_CONNECTIVITY`，不生成接口级 `PHYSICAL_LINK`；
4. **执行失败不是“没有邻接”**：非 `SUCCEEDED` 的观测既不产生关系，也不产生负向结论；
5. **来源与版本随记录走**：同一条观测重放幂等，不同观测各自留记录；
   缺一个 Epoch 不丢观测时间，但跨版本组合仍不被自动允许。
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from anthill.contracts.case import ReportedContextItem, ReportedContextKind
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import (
    CoverageCompleteness,
    EvidenceOrigin,
    NegativeProofStatus,
    ObjectType,
    ObservationStatus,
)
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import Coverage, EvidenceRecord, VersionAnchor
from anthill.contracts.relations import (
    NetworkRelationKind,
    NetworkRelationType,
    RelationOrigin,
)
from anthill.evidence.observations import ObservationRecord
from anthill.network.capabilities import READ_BGP_PEER_STATUS
from anthill.network.context import initial_network_context, register_relations
from anthill.network.derivation import (
    ADJACENCY_PAYLOAD_KEY,
    DerivationGapReason,
    relations_from_bgp_peer_evidence,
    relations_from_observation,
    relations_from_observation_evidence,
    relations_from_reported_context,
)

_CASE = "case:network-derivation"
_DEVICES = frozenset({"CLIENT", "CE", "ISP", "ORIGIN", "SERVER"})
_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _hint(statement: str, *, kind: ReportedContextKind = ReportedContextKind.TOPOLOGY_HINT):
    return ReportedContextItem(kind=kind, statement=statement, source_text=statement)


def _reported(*statements: str):
    return relations_from_reported_context(
        case_id=_CASE,
        reported_context=tuple(_hint(statement) for statement in statements),
        known_devices=_DEVICES,
    )


def _observation(
    *,
    observation_id: str = "obs:1",
    payload: dict | None = None,
    status: ObservationStatus = ObservationStatus.SUCCEEDED,
    error_code: str | None = None,
    device: str = "CE",
    operation: str = "READ_LLDP_NEIGHBOR",
) -> ObservationRecord:
    return ObservationRecord(
        observation_id=observation_id,
        request_id=f"request:{observation_id}",
        case_id=_CASE,
        device=device,
        operation=operation,
        status=status,
        collected_at=_NOW,
        payload={} if payload is None else payload,
        error_code=error_code,
    )


def _peer(
    peer: str = "192.0.2.2",
    *,
    remote_as: int = 65001,
    state: str = "Established",
) -> dict:
    return {"peer": peer, "remote_as": remote_as, "state": state}


def _peer_payload(*peers: dict, completeness: str = "COMPLETE") -> dict:
    return {
        "vrf": "default",
        "afi_safi": "ipv4-unicast",
        "peers": list(peers),
        "total_peers": len(peers),
        "displayed_peers": len(peers),
        "completeness": completeness,
        "config_epoch": "cfg-1",
        "state_epoch": "state-1",
    }


def _peer_evidence(
    observation: ObservationRecord,
    *,
    evidence_id: str | None = None,
    observation_id: str | None = None,
    case_id: str = _CASE,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id=evidence_id or f"ev:{observation.observation_id}:bgp-peer",
        observation_id=observation_id or observation.observation_id,
        case_id=case_id,
        subject_key="CE/default/ipv4",
        fact={"peer_count": 1},
        coverage=Coverage(
            domain="CE/default/ipv4",
            completeness=CoverageCompleteness.COMPLETE,
            negative_proof=NegativeProofStatus.UNKNOWN,
        ),
        version=VersionAnchor(
            config_epoch="cfg-1", state_epoch="state-1", observed_at=_NOW
        ),
        origin=EvidenceOrigin.OBSERVED_STATE,
        parser_version="frr/1",
    )


def _adjacency(
    local_device: str = "CE",
    local_interface: str = "eth1",
    remote_device: str = "ISP",
    remote_interface: str = "eth1",
) -> dict[str, str]:
    return {
        "local_device": local_device,
        "local_interface": local_interface,
        "remote_device": remote_device,
        "remote_interface": remote_interface,
    }


def _payload(*entries: dict[str, str], config: str | None = "cfg-1",
             state: str | None = "state-1") -> dict:
    payload: dict = {ADJACENCY_PAYLOAD_KEY: list(entries)}
    if config is not None:
        payload["config_epoch"] = config
    if state is not None:
        payload["state_epoch"] = state
    return payload


# ----------------------------------------------------------- reported context


def test_node_inventory_alone_creates_no_relations() -> None:
    derivation = _reported()

    assert derivation.relations == ()
    assert derivation.gaps == ()
    assert initial_network_context(_CASE).revision == 0


def test_a_plain_link_statement_becomes_a_user_reported_relation() -> None:
    derivation = _reported("The Linux host named client is directly connected to router CE.")

    (relation,) = derivation.relations
    assert relation.origin is RelationOrigin.USER_REPORTED
    assert relation.relation_type is NetworkRelationType.REPORTED_CONNECTIVITY
    # 用户没有说明连接层次：这是 UNSPECIFIED，不是物理链路。
    assert relation.kind is NetworkRelationKind.UNSPECIFIED
    assert relation.source_refs == ("reported-context:0",)
    assert relation.case_id == _CASE
    # 用户没有给出网络版本：没有锚点，而不是“与所有版本兼容”。
    assert relation.version_anchor is None
    assert derivation.gaps == ()


def test_device_level_statement_uses_device_identity_not_an_interface() -> None:
    derivation = _reported("The Linux host named client is directly connected to router CE.")

    (relation,) = derivation.relations
    # 端点标识整台设备，不是“缺接口名的接口”：两种身份语义不能混用。
    assert relation.source_object.object_type is ObjectType.DEVICE
    assert relation.target_object.object_type is ObjectType.DEVICE
    assert relation.source_object.identity == {"device": "CLIENT"}
    assert relation.target_object.identity == {"device": "CE"}


def test_reported_connectivity_is_not_an_interface_level_physical_link() -> None:
    derivation = _reported("Router CE is directly connected to router ISP.")

    (relation,) = derivation.relations
    assert relation.relation_type is not NetworkRelationType.PHYSICAL_LINK
    # 设备级端点查询不到接口级记录，也不会被接口选择器误命中。
    view = register_relations(initial_network_context(_CASE), derivation.relations).view
    interface_selector = ObjectRef(
        object_type=ObjectType.INTERFACE, identity={"device": "CE", "name": "eth1"}
    )
    assert view.relations_for(interface_selector) == ()
    assert view.relations_for(relation.source_object) == (relation,)


def test_only_topology_hints_are_turned_into_relations() -> None:
    statement = "The Linux host named client is connected to router CE."
    derivation = relations_from_reported_context(
        case_id=_CASE,
        reported_context=(_hint(statement, kind=ReportedContextKind.OBJECT_HINT),),
        known_devices=_DEVICES,
    )

    assert derivation.relations == ()
    # 不是连接陈述，因此也不是“缺口”：它本来就不该成为关系。
    assert derivation.gaps == ()


def test_chain_without_an_ordering_cue_stays_a_gap() -> None:
    derivation = _reported("Routers CE, ISP, and ORIGIN are all connected.")

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.AMBIGUOUS_ENDPOINT
    assert "CE, ISP, ORIGIN" in gap.detail


def test_chain_with_an_ordering_cue_yields_adjacent_pairs_only() -> None:
    derivation = _reported("Routers CE, ISP, and ORIGIN are connected in that order.")

    pairs = [(relation.source_object.identity["device"],
              relation.target_object.identity["device"]) for relation in derivation.relations]
    # 只有相邻两对：不补 CE—ORIGIN 这条“首尾相连”的边。
    assert pairs == [("CE", "ISP"), ("ISP", "ORIGIN")]
    assert [relation.relation_id for relation in derivation.relations] == [
        "relation:reported:0:0",
        "relation:reported:0:1",
    ]


def test_the_rest_of_a_chained_sentence_is_parsed_separately() -> None:
    derivation = _reported(
        "Routers CE, ISP, and ORIGIN are connected in that order, "
        "and router ORIGIN is directly connected to the Linux host named server."
    )

    pairs = [(relation.source_object.identity["device"],
              relation.target_object.identity["device"]) for relation in derivation.relations]
    assert pairs == [("CE", "ISP"), ("ISP", "ORIGIN"), ("ORIGIN", "SERVER")]


def test_unknown_names_are_not_promoted_into_endpoints() -> None:
    derivation = _reported("The firewall named nginx is connected to router FW9.")

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.NO_KNOWN_ENDPOINT
    assert "matched devices: none" in gap.detail


def test_one_endpoint_or_no_connection_word_is_a_gap() -> None:
    single = _reported("Router CE is connected to the outside world.")
    (single_gap,) = single.gaps
    assert single_gap.reason is DerivationGapReason.SINGLE_ENDPOINT
    assert single.relations == ()

    no_claim = _reported("Routers CE and ISP sit in the same rack.")
    (claim_gap,) = no_claim.gaps
    assert claim_gap.reason is DerivationGapReason.NO_CONNECTIVITY_CLAIM


def test_parallel_clauses_are_parsed_separately() -> None:
    derivation = _reported(
        "Router CE is connected to router ISP, "
        "and router ORIGIN is connected to the server named server."
    )

    pairs = [(relation.source_object.identity["device"],
              relation.target_object.identity["device"]) for relation in derivation.relations]
    assert pairs == [("CE", "ISP"), ("ORIGIN", "SERVER")]


def test_repeated_pair_inside_one_statement_is_recorded_once() -> None:
    derivation = _reported(
        "Router CE is connected to router ISP, and router ISP is connected to router CE."
    )

    assert len(derivation.relations) == 1


def test_reported_relations_need_a_case() -> None:
    with pytest.raises(ContractViolation, match="CASE_REQUIRED"):
        relations_from_reported_context(
            case_id=" ", reported_context=(), known_devices=_DEVICES
        )


# ------------------------------------------------------------------ observation


def test_successful_observation_yields_an_observed_relation_with_its_anchor() -> None:
    derivation = relations_from_observation(
        _observation(payload=_payload(_adjacency("ce", "eth1", "isp", "eth1")))
    )

    (relation,) = derivation.relations
    assert relation.origin is RelationOrigin.OBSERVATION_DERIVED
    assert relation.source_refs == ("observation:obs:1",)
    assert relation.source_object.identity == {"device": "CE", "name": "eth1"}
    assert relation.target_object.identity == {"device": "ISP", "name": "eth1"}
    assert relation.version_anchor is not None
    assert relation.version_anchor.config_epoch == "cfg-1"
    assert relation.version_anchor.state_epoch == "state-1"
    assert relation.version_anchor.observed_at == _NOW
    assert derivation.gaps == ()


def test_failed_observation_is_a_gap_not_an_absence_proof() -> None:
    derivation = relations_from_observation(
        _observation(
            payload=_payload(_adjacency()),
            status=ObservationStatus.TIMED_OUT,
            error_code="timeout",
        )
    )

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.OBSERVATION_NOT_SUCCEEDED
    assert gap.source_ref == "observation:obs:1"
    # 执行失败不会改动视图，也不会留下“没有邻接”的记录。
    view = register_relations(initial_network_context(_CASE), derivation.relations).view
    assert view.revision == 0


def test_empty_adjacency_list_reports_nothing_and_proves_nothing() -> None:
    derivation = relations_from_observation(_observation(payload=_payload()))

    assert derivation.relations == ()
    assert derivation.gaps == ()
    assert initial_network_context(_CASE).relations == ()


def test_malformed_entry_is_kept_as_a_gap_while_valid_entries_survive() -> None:
    derivation = relations_from_observation(
        _observation(
            payload=_payload(
                _adjacency(),
                {"local_device": "CE", "local_interface": "eth2"},
            )
        )
    )

    assert len(derivation.relations) == 1
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.MALFORMED_ADJACENCY
    assert "adjacencies[1]" in gap.detail


def test_payload_without_adjacency_list_is_a_gap() -> None:
    derivation = relations_from_observation(
        _observation(payload={"neighbors": [_adjacency()], "config_epoch": "cfg-1"})
    )

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.MALFORMED_ADJACENCY
    assert "'adjacencies'" in gap.detail


def test_mutual_observations_group_but_keep_two_records() -> None:
    first = relations_from_observation(_observation(payload=_payload(_adjacency())))
    second = relations_from_observation(
        _observation(
            observation_id="obs:2",
            device="ISP",
            payload=_payload(_adjacency("ISP", "eth1", "CE", "eth1")),
        )
    )

    view = initial_network_context(_CASE)
    for derivation in (first, second):
        view = register_relations(view, derivation.relations).view

    assert view.revision == 2
    (group,) = view.groups()
    assert len(group.records) == 2
    assert group.origins == frozenset({RelationOrigin.OBSERVATION_DERIVED})
    assert [record.source_refs for record in group.records] == [
        ("observation:obs:1",),
        ("observation:obs:2",),
    ]


def test_replaying_the_same_observation_is_idempotent() -> None:
    derivation = relations_from_observation(_observation(payload=_payload(_adjacency())))

    view = register_relations(initial_network_context(_CASE), derivation.relations).view
    replay = register_relations(view, derivation.relations)

    assert replay.added == ()
    assert replay.skipped == ("relation:observation:obs:1:0",)
    assert replay.view.revision == 1


def test_missing_epoch_keeps_the_observation_time_and_the_known_dimension() -> None:
    derivation = relations_from_observation(
        _observation(payload=_payload(_adjacency(), config="cfg-1", state=None))
    )

    (relation,) = derivation.relations
    # 缺 state 不丢锚点：观测时间与已知的配置版本仍然保留。
    assert relation.version_anchor is not None
    assert relation.version_anchor.observed_at == _NOW
    assert relation.version_anchor.config_epoch == "cfg-1"
    assert relation.version_anchor.state_epoch is None
    view = register_relations(initial_network_context(_CASE), derivation.relations).view
    assert view.versions() == (("cfg-1", None),)
    # 半锚点不能被当成“版本一致”：跨记录组合仍然不可确认。
    assert view.co_temporal([relation.relation_id]) is True
    assert view.relations_at_epoch(config_epoch="cfg-1", state_epoch="state-1") == ()


def test_observation_without_any_epoch_still_records_when_it_was_made() -> None:
    derivation = relations_from_observation(
        _observation(payload=_payload(_adjacency(), config=None, state=None))
    )

    (relation,) = derivation.relations
    assert relation.version_anchor is not None
    assert relation.version_anchor.observed_at == _NOW
    assert relation.version_anchor.config_epoch is None
    assert relation.version_anchor.state_epoch is None


def test_partial_anchors_are_not_co_temporal() -> None:
    first = relations_from_observation(
        _observation(payload=_payload(_adjacency(), config="cfg-1", state=None))
    )
    second = relations_from_observation(
        _observation(
            observation_id="obs:2",
            payload=_payload(_adjacency("ISP", "eth1", "CE", "eth1")),
        )
    )

    view = initial_network_context(_CASE)
    for derivation in (first, second):
        view = register_relations(view, derivation.relations).view

    assert view.versions() == (("cfg-1", None), ("cfg-1", "state-1"))
    ids = [first.relations[0].relation_id, second.relations[0].relation_id]
    assert view.co_temporal(ids) is False


# ------------------------------------------------------------- BGP peer evidence


def test_bgp_peer_listing_derives_peer_on_device_with_evidence_sources() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS, payload=_peer_payload(_peer())
    )
    evidence = _peer_evidence(observation)

    derivation = relations_from_bgp_peer_evidence(observation, (evidence,))

    (relation,) = derivation.relations
    assert relation.kind is NetworkRelationKind.LOGICAL
    assert relation.relation_type is NetworkRelationType.BGP_PEER_ON_DEVICE
    assert relation.origin is RelationOrigin.OBSERVATION_DERIVED
    assert relation.source_object.object_type is ObjectType.BGP_PEER
    assert relation.source_object.identity == {
        "device": "CE",
        "vrf": "default",
        "afi_safi": "ipv4",
        "peer": "192.0.2.2",
    }
    # 目标只能是“这台设备”，不能把邻居 IP 当成远端设备身份。
    assert relation.target_object == ObjectRef(
        object_type=ObjectType.DEVICE, identity={"device": "CE"}
    )
    assert relation.source_refs == (evidence.evidence_id,)
    assert relation.version_anchor == evidence.version
    assert derivation.gaps == ()


def test_each_bgp_peer_gets_its_own_relation() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS,
        payload=_peer_payload(_peer("192.0.2.2"), _peer("192.0.2.6")),
    )
    evidence = _peer_evidence(observation)

    derivation = relations_from_bgp_peer_evidence(observation, (evidence,))

    assert [relation.source_object.identity["peer"] for relation in derivation.relations] == [
        "192.0.2.2",
        "192.0.2.6",
    ]
    assert len({relation.relation_id for relation in derivation.relations}) == 2


def test_bgp_peer_listing_without_evidence_is_a_gap_not_a_relation() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS, payload=_peer_payload(_peer())
    )

    derivation = relations_from_observation_evidence(observation, ())

    # 观测 ID 可以展示，但不能冒充关系来源。
    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.NO_EVIDENCE
    assert gap.source_ref == "observation:obs:1"


def test_bgp_peer_relations_refuse_evidence_from_another_observation() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS, payload=_peer_payload(_peer())
    )
    foreign = _peer_evidence(observation, observation_id="obs:other")

    with pytest.raises(ContractViolation, match="OBSERVATION_MISMATCH"):
        relations_from_bgp_peer_evidence(observation, (foreign,))


def test_bgp_peer_relations_refuse_evidence_from_another_case() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS, payload=_peer_payload(_peer())
    )
    foreign = _peer_evidence(observation, case_id="case:other")

    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        relations_from_bgp_peer_evidence(observation, (foreign,))


def test_malformed_bgp_peer_listing_is_a_gap_not_an_empty_peer_set() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS,
        payload={"vrf": "default", "afi_safi": "ipv4-multicast", "peers": []},
    )
    evidence = _peer_evidence(observation)

    derivation = relations_from_bgp_peer_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.MALFORMED_PEER_LISTING
    assert "afi_safi" in gap.detail


def test_empty_bgp_peer_listing_yields_no_relation_and_no_absence_claim() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS, payload=_peer_payload()
    )
    evidence = _peer_evidence(observation)

    derivation = relations_from_bgp_peer_evidence(observation, (evidence,))

    assert derivation.relations == ()
    assert derivation.gaps == ()


def test_failed_bgp_peer_observation_is_not_an_absence_proof() -> None:
    observation = _observation(
        operation=READ_BGP_PEER_STATUS,
        payload=_peer_payload(_peer()),
        status=ObservationStatus.TIMED_OUT,
        error_code="timeout",
    )
    evidence = _peer_evidence(observation)

    derivation = relations_from_bgp_peer_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.OBSERVATION_NOT_SUCCEEDED


def test_unified_entry_uses_evidence_refs_for_adjacency_relations() -> None:
    observation = _observation(payload=_payload(_adjacency()))
    evidence = _peer_evidence(observation, evidence_id="ev:obs:1:lldp")

    derivation = relations_from_observation_evidence(observation, (evidence,))

    (relation,) = derivation.relations
    assert relation.relation_type is NetworkRelationType.PHYSICAL_LINK
    assert relation.source_refs == ("ev:obs:1:lldp",)
    assert derivation.gaps == ()


def test_unified_entry_refuses_unknown_operations() -> None:
    observation = _observation(payload={"neighbors": []})
    evidence = _peer_evidence(observation)

    derivation = relations_from_observation_evidence(observation, (evidence,))

    assert derivation.relations == ()
    (gap,) = derivation.gaps
    assert gap.reason is DerivationGapReason.NO_DERIVATION_RULE
    assert "READ_LLDP_NEIGHBOR" in gap.detail


# ------------------------------------------------- reported + observed together


def test_reported_and_observed_links_are_not_merged_into_one_edge() -> None:
    reported = _reported("Router CE is directly connected to router ISP.")
    observed = relations_from_observation(
        _observation(payload=_payload(_adjacency("CE", "eth1", "ISP", "eth1")))
    )

    view = initial_network_context(_CASE)
    for derivation in (reported, observed):
        view = register_relations(view, derivation.relations).view

    # 模糊（设备级）与具体（接口级）是两个语义键：不因“同一对设备”而合并。
    assert view.revision == 2
    assert len(view.groups()) == 2

    reported_id = reported.relations[0].relation_id
    observed_id = observed.relations[0].relation_id
    # 用户报告没有版本，观测有版本：不能直接组合成“当前已验证路径”。
    assert view.co_temporal([reported_id, observed_id]) is False
    assert [relation.relation_id for relation in
            view.relations_at_epoch(config_epoch="cfg-1", state_epoch="state-1")] == [observed_id]


def test_derived_relations_do_not_resolve_context_needs() -> None:
    derivation = _reported("Router CE is directly connected to router ISP.")

    view = register_relations(initial_network_context(_CASE), derivation.relations).view

    assert view.revision == 1
    # 视图没有需求状态：关系存在不代表某条 Context Need 被回答。
    assert not hasattr(view, "needs")
