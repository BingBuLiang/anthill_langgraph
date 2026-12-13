"""Exercise the production relation derivation and the Case-local projected semantics."""

from datetime import UTC, datetime, timedelta

import pytest
from fixtures.config_evidence import SAMPLE_BGP_RAW, produce_config_material

from anthill.host.budget import BudgetLedger
from anthill.workbench.context_pack import build_context_pack
from anthill.network.inventory import AttestedInventory, EndpointAlias
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.workbench.views import ContextPackFocus
from anthill.evidence.status import ObservationStatus
from anthill.network.read_types import ObjectType
from anthill.network.reads import ReadRequest
from anthill.topology.relations import NetworkRelationType
from anthill.host.scopes import InvestigationScope
from anthill.topology.details import (
    TopologyEdgeDetail,
)
from anthill.evidence.interpreter import ObservationInterpreter
from anthill.evidence.ledger import InMemoryEvidenceLedger, InvalidationKind
from anthill.evidence.observation_records import ObservationRecord
from anthill.network.capabilities import containerlab_capabilities
from anthill.topology.pool import TopologyPool
from anthill.network.derivation import relations_from_observation_evidence
from anthill.network.frr import READ_LLDP_NEIGHBORS
from anthill.topology.query import TopologySelection, select_topology

CASE = "case:projection"
NOW = datetime(2026, 11, 26, tzinfo=UTC)
EPOCHS = ContextEpochs(config_epoch="C1", state_epoch="S1")


def lldp(device, port, peer, peer_port, *, suffix="", observed_at=NOW, state="S1"):
    oid = f"obs:{device}{suffix}"
    request = ReadRequest(
        request_id=f"req:{device}{suffix}",
        case_id=CASE,
        device=device,
        operation=READ_LLDP_NEIGHBORS,
    )
    payload = {
        "device": device, "completeness": "COMPLETE",
        "adjacencies": [{
            "local_device": device, "local_interface": port,
            "remote_device": peer, "remote_interface": peer_port,
        }],
    }
    return ObservationRecord(
        observation_id=oid,
        request_id=request.request_id,
        case_id=CASE,
        device=device,
        operation=READ_LLDP_NEIGHBORS,
        status=ObservationStatus.SUCCEEDED,
        collected_at=observed_at,
        payload=payload | {"config_epoch": "C1", "state_epoch": state},
        request=request,
    )


def inventory(*aliases, ref="inventory:laboratory", devices=frozenset("ABC")):
    return AttestedInventory(
        source_ref=ref,
        lab_name="laboratory",
        devices=devices,
        config_epoch="C1",
        endpoint_aliases=tuple(
            EndpointAlias(
                observation_id=obs.observation_id,
                reporter=obs.device,
                reported_device=reported,
                reported_interface=port,
                device=target,
                interface=port,
            )
            for obs, reported, port, target in aliases
        ),
    )


def project_lldp(observations, inventories=(), epochs=EPOCHS, *, devices=None):
    capabilities = containerlab_capabilities()
    interpreter = ObservationInterpreter(capabilities)
    ledger = InMemoryEvidenceLedger()
    relations = []
    for observation in observations:
        records = interpreter.interpret_result(observation.request, observation).records
        for record in records:
            ledger.append_once(record)
        relations.extend(relations_from_observation_evidence(observation, records).relations)
    view = TopologyPool(case_id=CASE).ingest(relations)
    return view, select_topology(
        topology=view,
        observations=observations,
        ledger=ledger,
        capabilities=capabilities,
        epochs=epochs,
        inventories=inventories,
        devices=devices,
    )


def detail(projection: TopologySelection, ref: str) -> TopologyEdgeDetail:
    return next(edge.summary for edge in projection.edges if edge.summary.id == ref)


def test_same_remote_name_stays_local_until_attested_and_versions_are_rechecked():
    a = lldp("A", "a1", "shared-name", "b1")
    a2 = lldp("A", "a1", "shared-name", "b1", suffix="repeat")
    c = lldp("C", "c1", "shared-name", "b1")
    aliases = inventory((a, "shared-name", "b1", "B"), (a2, "shared-name", "b1", "B"))

    view, initial = project_lldp((a, a2, c))
    assert len(initial.edges) == 2
    assert {row.relation_type for row in view.edges.values()} == {NetworkRelationType.NEIGHBOR_REPORTED}
    assert all("device" not in view.endpoints(row)[1].identity for row in view.edges.values())
    _, resolved = project_lldp((a, a2, c), (aliases,))
    assert len(resolved.edges) == 2
    group = detail(resolved, next(iter(view.edges)))
    assert group.target_object.identity == {"device": "B", "name": "b1"}
    assert len({ref for row in group.sources for ref in row.observation_refs}) == 2
    assert group.sources[0].alias_refs == (aliases.source_ref,)
    assert view.endpoints(next(iter(view.edges.values())))[1].identity["reported_device"] == "SHARED-NAME"

    _, changed = project_lldp(
        (a, a2, c),
        (aliases,),
        ContextEpochs(
            config_epoch="C2",
            state_epoch="S2",
        ),
    )
    assert len(changed.edges) == 2
    restored = detail(changed, next(iter(view.edges)))
    assert "reported_device" in restored.target_object.identity
    assert not restored.sources[0].alias_refs
    assert restored.sources[0].applicability == "STALE"

    competing = inventory((a, "shared-name", "b1", "C"), ref="inventory:competing")
    _, ambiguous = project_lldp((a, a2), (aliases, competing))
    group = detail(ambiguous, next(iter(view.edges)))
    assert "reported_device" in group.target_object.identity
    assert "IDENTITY_CONFLICT" in group.sources[0].reasons
    assert set(group.sources[0].alias_refs) == {aliases.source_ref, competing.source_ref}


@pytest.mark.parametrize(
    ("reverse_port", "when", "state"),
    (("b1", NOW, "S1"), ("b1", NOW + timedelta(minutes=3), "S1"),
     ("b1", NOW, "S2"), ("b2", NOW, "S1")),
)
def test_directional_reports_keep_independent_sources(reverse_port, when, state):
    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", reverse_port, "A", "a1", observed_at=when, state=state)
    aliases = inventory((a, "B", "b1", "B"), (b, "A", "a1", "A"))
    view, projected = project_lldp((a, b), (aliases,))

    assert len(projected.edges) == 2
    projection = detail(projected, next(iter(view.edges)))
    assert projection.sources[0].observation_refs == (a.observation_id,)
    reverse = next(g.summary for g in projected.edges if g.summary.id != projection.id)
    assert reverse.source_object.identity["name"] == reverse_port
    assert reverse.sources[0].observation_refs == (b.observation_id,)
    assert reverse.sources[0].applicability == ("CURRENT" if state == "S1" else "STALE")


def test_reverse_transport_failure_does_not_create_reverse_link():
    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b1", "A", "a1").model_copy(update={"status": ObservationStatus.FAILED})
    view, projected = project_lldp((a, b), (inventory((a, "B", "b1", "B")),))
    assert len(projected.edges) == 1
    assert detail(projected, next(iter(view.edges))).sources[0].observation_refs == (a.observation_id,)


def test_current_config_conflict_preserves_both_sources_until_invalidation():
    raw = SAMPLE_BGP_RAW.replace(
        b"  neighbor 192.0.2.6 route-map FROM-ISP in\n",
        b"  neighbor 192.0.2.6 route-map FROM-ISP in\n  neighbor 192.0.2.6 route-map SECOND in\n",
    )
    observation, records = produce_config_material(raw, CASE, "obs:config", "CE")
    ledger = InMemoryEvidenceLedger()
    for row in records:
        ledger.append_once(row)
    relations = relations_from_observation_evidence(observation, records).relations
    first = next(
        row for row in relations if row.source_object.identity["policy_name"] == "FROM-ISP"
    )
    capabilities = containerlab_capabilities()
    view = TopologyPool(case_id=CASE).ingest(relations)
    first_ref = view.edge_id(
        first.relation_type, view.node_id(first.source_object), view.node_id(first.target_object),
    )

    def project() -> TopologyEdgeDetail:
        projected = select_topology(
            topology=TopologyPool(case_id=CASE).ingest(relations),
            observations=(observation,),
            ledger=ledger,
            invalidations=ledger.invalidations,
            capabilities=capabilities,
            epochs=EPOCHS,
        )
        return detail(projected, first_ref)

    group = project()
    assert len(group.sources) == 1 and len(group.sources[0].observation_refs) == 1
    assert len(group.conflicting_relation_refs) == 1
    case = CaseRecord(
        case_id=CASE,
        task=TaskContract(
            question="Which policy is bound to CE?",
            goal=DiagnosisGoal.single_symptom("Policy question", object_hints=("CE",)),
            readable_devices=frozenset({"CE"}),
            allowed_operations=frozenset({"READ_DEVICE_CONFIG"}),
        ),
    )
    view = TopologyPool(case_id=CASE).ingest(relations)
    pack = build_context_pack(
        case=case,
        scope=InvestigationScope(
            case_id=CASE,
            scope_id="scope:budget",
            revision=0,
            observation_targets=frozenset({"CE"}),
        ),
        network_view=view,
        ledger=ledger,
        capabilities=capabilities,
        budget=BudgetLedger({}),
        budget_stage="VERIFICATION",
        epochs=EPOCHS,
        observations=(observation,),
        focus=ContextPackFocus(topology_refs=(first_ref,), max_items=1),
        relation_projection=select_topology(
            topology=view,
            observations=(observation,),
            ledger=ledger,
            capabilities=capabilities,
            epochs=EPOCHS,
        ),
    )
    (visible,) = pack.topology.edges
    assert visible.conflicting_relation_refs == group.conflicting_relation_refs
    opposing = view.edges[group.conflicting_relation_refs[0]]
    ledger.mark_invalid(opposing.sources[0].refs[0], "withdrawn", kind=InvalidationKind.RELIABILITY)
    group = project()
    assert not group.conflicting_relation_refs


def test_expiring_inventory_attestation_leaves_the_observed_endpoint_untouched():
    a = lldp("A", "a1", "B", "b1")
    supplied = inventory((a, "B", "b1", "B"))
    expiring = supplied.model_copy(
        update={
            "endpoint_aliases": (
                supplied.endpoint_aliases[0].model_copy(
                    update={"valid_until": NOW + timedelta(seconds=1)}
                ),
            )
        }
    )
    view, _ = project_lldp((a,))
    capabilities = containerlab_capabilities()
    ledger = InMemoryEvidenceLedger()
    assert a.request is not None
    for evidence in ObservationInterpreter(capabilities).interpret_result(a.request, a).records:
        ledger.append_once(evidence)

    def at(time):
        return (
            select_topology(
                topology=view,
                observations=(a,),
                ledger=ledger,
                capabilities=capabilities,
                inventories=(expiring,),
                epochs=EPOCHS,
                evaluated_at=time,
            )
            .edges[0]
            .summary.target_object.identity
        )

    assert at(NOW)["device"] == "B"
    assert at(NOW + timedelta(seconds=1)) == view.endpoints(next(iter(view.edges.values())))[1].identity


def test_distinct_observations_leave_simultaneity_unverified():
    from anthill.topology.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1", observed_at=NOW + timedelta(minutes=2))
    _, projection = project_lldp((a, b), (inventory((a, "B", "b1", "B"), (b, "C", "c1", "C")),))
    goal = PathQuery.model_validate({
        "kind": "STRUCTURAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "C"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "A"}},
    })
    partial = reconstruct_path(goal, projection)
    assert partial.completeness == "PARTIAL" and partial.paths[0].reaches_target
    assert partial.paths[0].root_observation_count == 2
    assert partial.operational_status == "UNVERIFIED"
    assert any(g.reason == "APPLICABILITY_GAP" for g in partial.gaps)
    assert all(hop.direction == "INVERSE_QUERY" for hop in partial.paths[0].hops)
    assert partial.paths[0].hops[0].original_source.identity["device"] == "B"
    limited = reconstruct_path(goal.model_copy(update={"max_hops": 1}), projection)
    assert limited.search_limited and not limited.paths[0].reaches_target
    assert any(gap.reason == "SEARCH_LIMIT_REACHED" for gap in limited.gaps)
    expired = reconstruct_path(goal, projection, deadline=0)
    assert expired.search_limited and expired.completeness == "UNKNOWN"
    assert expired.gaps[-1].reason == "DEADLINE_EXCEEDED"


def test_p1c_same_name_without_attestation_never_joins():
    from anthill.topology.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1")
    _, projection = project_lldp((a, b), (inventory((b, "C", "c1", "C")),))
    goal = PathQuery.model_validate({
        "kind": "STRUCTURAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "C"}},
    })
    partial = reconstruct_path(goal, projection)
    assert partial.completeness == "UNKNOWN" and not partial.paths
    assert any(gap.reason == "IDENTITY_GAP" for gap in partial.gaps)


def test_p1_observed_reciprocal_path_retains_sources_and_operational_uncertainty():
    from anthill.topology.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b1", "A", "a1")
    view, projection = project_lldp(
        (a, b), (inventory((a, "B", "b1", "B"), (b, "A", "a1", "A")),)
    )
    goal = PathQuery.model_validate({
        "kind": "STRUCTURAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "B"}},
    })
    result = reconstruct_path(goal, projection)
    assert result.completeness == "COMPLETE"
    assert result.operational_status == "UNVERIFIED"
    hop = result.paths[0].hops[0]
    assert hop.relation_type == "NEIGHBOR_REPORTED"
    hops = [path.hops[0] for path in result.paths]
    assert {h.direction for h in hops} == {"FORWARD", "INVERSE_QUERY"}
    assert {h.edge_refs for h in hops} == {(ref,) for ref in view.edges}
    assert {h.observation_refs for h in hops} == {(a.observation_id,), (b.observation_id,)}
    assert all(h.evidence_refs and h.alias_refs == ("inventory:laboratory",) for h in hops)
    assert all(p.root_observation_count == 1 for p in result.paths)

    missing = reconstruct_path(
        goal.model_copy(update={
            "target": ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "C"})
        }),
        projection,
    )
    assert missing.completeness == "PARTIAL" and not missing.paths[0].reaches_target
    assert any(gap.reason == "RELATION_GAP" for gap in missing.gaps)


def test_topology_query_cannot_expand_hidden_endpoints_or_cross_epochs():
    observation = lldp("A", "a1", "B", "b1")
    view, visible = project_lldp((observation,), devices=frozenset({"A", "B"}))
    ref = next(iter(view.edges))
    query = dict(mode="GET_NEIGHBORS", device="A", relation_type=None, offset=0,
                 edge_ref=None)
    [group] = visible.select_edges(**query)
    assert group.sources[0].edge_ref == ref
    assert group.sources[0].applicability == "CURRENT"
    _, narrow = project_lldp((observation,), devices=frozenset({"A"}))
    assert not narrow.select_edges(**query)
    assert ref not in narrow.citation_basis()
    _, changed = project_lldp(
        (observation,), epochs=ContextEpochs(config_epoch="C2", state_epoch="S2"),
        devices=frozenset({"A", "B"}),
    )
    assert not changed.select_edges(**query)
    assert ref not in changed.citation_basis()


def test_physical_paths_keep_alternatives_when_forwarding_is_unknown():
    from anthill.topology.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path

    a_to_b = lldp("A", "a1", "B", "b1")
    b_to_a = lldp("B", "b1", "A", "a1")
    a_to_c = lldp("A", "a2", "C", "c1", suffix=":c")
    c_to_a = lldp("C", "c1", "A", "a2", suffix=":a")
    c_to_b = lldp("C", "c2", "B", "b2", suffix=":b")
    b_to_c = lldp("B", "b2", "C", "c2", suffix=":c")
    unknown = lldp("A", "a3", "unattested", "x", suffix=":unknown")
    _, projection = project_lldp(
        (a_to_b, b_to_a, a_to_c, c_to_a, c_to_b, b_to_c, unknown),
        (inventory(
            (a_to_b, "B", "b1", "B"), (b_to_a, "A", "a1", "A"),
            (a_to_c, "C", "c1", "C"), (c_to_a, "A", "a2", "A"),
            (c_to_b, "B", "b2", "B"), (b_to_c, "C", "c2", "C"),
        ),),
    )
    goal = PathQuery.model_validate({
        "kind": "STRUCTURAL",
        "start": {"object_type": "DEVICE", "identity": {"device": "A"}},
        "target": {"object_type": "DEVICE", "identity": {"device": "B"}},
        "max_paths": 5,
    })
    physical = reconstruct_path(goal, projection)
    assert physical.completeness == "COMPLETE"
    assert any(a_to_b.observation_id in path.hops[0].observation_refs for path in physical.paths)
    assert any(c_to_b.observation_id in hop.observation_refs for path in physical.paths for hop in path.hops)
    assert physical.operational_status == "UNVERIFIED"
    assert not any(hop.end is not None and hop.end.identity.get("device") == "unattested"
                   for path in physical.paths for hop in path.hops)


def test_path_no_physical_connectivity_for_logical_configuration():
    from anthill.topology.paths import PathQuery
    from anthill.topology.relations import RelationInput, RelationOrigin, TopologySource
    from anthill.network.path_reconstruction import reconstruct_path

    def endpoint(kind, device, **identity):
        return ObjectRef(object_type=kind, identity={"device": device, **identity})

    graph = TopologyPool(case_id=CASE)
    declared = TopologySource(origin=RelationOrigin.LAB_DECLARED, refs=("lab:configuration",))
    pairs = (
        (NetworkRelationType.VLAN_CONFIGURED_ON_INTERFACE,
         endpoint("VLAN", "A", vlan_id="120"), endpoint("INTERFACE", "A", name="eth1")),
        (NetworkRelationType.VRRP_INSTANCE_ON_INTERFACE,
         endpoint("VRRP_INSTANCE", "A", interface="eth1", vrid="3", family="ipv4"),
         endpoint("INTERFACE", "A", name="eth1")),
        (NetworkRelationType.BGP_PEER_CONFIGURED,
         endpoint("BGP_PEER", "A", vrf="default", afi_safi="ipv4", peer="192.0.2.2"),
         endpoint("BGP_PEER", "B", vrf="default", afi_safi="ipv4", peer="192.0.2.1")),
    )
    graph = graph.ingest(tuple(
        RelationInput(case_id=CASE, relation_type=kind, source_object=left,
                      target_object=right, material=declared)
        for kind, left, right in pairs
    ))
    goal = PathQuery(kind="STRUCTURAL", start=endpoint("DEVICE", "A"), target=endpoint("DEVICE", "B"))

    def path(topology):
        selection = select_topology(
            topology=topology, observations=(), ledger=InMemoryEvidenceLedger(),
            capabilities=containerlab_capabilities(), epochs=EPOCHS,
        )
        return reconstruct_path(goal, selection)

    absent = path(graph)
    assert absent.completeness == "UNKNOWN" and not absent.paths
    graph = graph.ingest((RelationInput(
        case_id=CASE, relation_type=NetworkRelationType.PHYSICAL_LINK, material=declared,
        source_object=endpoint("INTERFACE", "A", name="eth1"),
        target_object=endpoint("INTERFACE", "B", name="eth1"),
    ),))
    found = path(graph)
    assert found.paths and found.paths[0].reaches_target
    assert found.operational_status == "UNVERIFIED"


def test_path_state_budget_and_required_target(monkeypatch):
    from pydantic import ValidationError

    from anthill.topology.paths import PathQuery
    from anthill.network import path_reconstruction

    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1")
    c = lldp("C", "c2", "A", "a2")
    _, selection = project_lldp((a, b, c), (inventory(
        (a, "B", "b1", "B"), (b, "C", "c1", "C"), (c, "A", "a2", "A"),
    ),))
    start = ObjectRef(object_type="DEVICE", identity={"device": "A"})
    with pytest.raises(ValidationError, match="target_prefix_list"):
        PathQuery(kind="STRUCTURAL", start=start, target_prefix_list="not-an-endpoint")
    with pytest.raises(ValidationError, match="Provide a structural target"):
        PathQuery(kind="STRUCTURAL", start=start)
    goal = PathQuery(
        kind="STRUCTURAL", start=start, target=ObjectRef(object_type="DEVICE", identity={"device": "X"}),
    )
    monkeypatch.setattr(path_reconstruction, "_MAX_STATES", 1)
    limited = path_reconstruction.reconstruct_path(goal, selection)
    assert limited.search_limited and limited.states_examined == 1
    assert limited.completeness in {"PARTIAL", "UNKNOWN"}
    assert "SEARCH_LIMIT_REACHED" in {gap.reason for gap in limited.gaps}


def test_path_refuses_proposal_only_and_preserves_independent_current_support():
    from anthill.topology.paths import PathKind, PathQuery
    from anthill.topology.relations import RelationOrigin, TopologySource
    from anthill.network.path_reconstruction import reconstruct_path

    source = lldp("A", "a1", "B", "b1")
    aliases = inventory((source, "B", "b1", "B"))
    capabilities = containerlab_capabilities()
    evidence, = ObservationInterpreter(capabilities).interpret_result(source.request, source).records
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(evidence)
    derivation = relations_from_observation_evidence(source, (evidence,))
    view = TopologyPool(case_id=CASE).ingest(derivation.relations)
    edge, = view.edges.values()
    view.put_edge(
        edge.relation_type, edge.source, edge.target,
        TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=(f"observation:{source.observation_id}",)),
    )
    goal = PathQuery(
        kind=PathKind.STRUCTURAL,
        start=ObjectRef(object_type="DEVICE", identity={"device": "A"}),
        target=ObjectRef(object_type="DEVICE", identity={"device": "B"}),
    )

    def selection():
        return select_topology(
            topology=view, observations=(source,), ledger=ledger,
            capabilities=capabilities, epochs=EPOCHS, inventories=(aliases,),
        )

    current = selection()
    path = reconstruct_path(goal, current)
    assert path.completeness == "COMPLETE" and path.paths[0].reaches_target
    assert path.paths[0].hops[0].origin == RelationOrigin.OBSERVATION_DERIVED
    ledger.mark_invalid(evidence.evidence_id, "withdrawn", kind=InvalidationKind.RELIABILITY)
    proposal_only = selection()
    [visible] = proposal_only.select_edges(
        mode="GET_RELATIONS", device="A", relation_type=None, offset=0, edge_ref=None,
    )
    assert [item.origin for item in visible.sources] == [RelationOrigin.AGENT_PROPOSED]
    path = reconstruct_path(goal, proposal_only)
    assert path.completeness == "UNKNOWN" and not path.paths
    assert {gap.reason for gap in path.gaps} == {"EVIDENCE_GAP", "APPLICABILITY_GAP", "RELATION_GAP"}
    assert next(g for g in path.gaps if g.reason == "APPLICABILITY_GAP").evidence_refs == (evidence.evidence_id,)
    assert path.operational_status == "UNVERIFIED"


def test_proposed_alias_cannot_veto_independently_supported_path():
    from anthill.topology.paths import PathQuery
    from anthill.topology.relations import RelationOrigin, TopologySource
    from anthill.network.path_reconstruction import reconstruct_path

    observed = lldp("A", "a1", "reported-name", "b1")
    other = lldp("A", "a1", "reported-name", "b1", suffix="alternate")
    aliases = inventory((observed, "reported-name", "b1", "B"), (other, "reported-name", "b1", "C"))
    capabilities = containerlab_capabilities()
    evidence, = ObservationInterpreter(capabilities).interpret_result(observed.request, observed).records
    ledger = InMemoryEvidenceLedger()
    ledger.append_once(evidence)
    graph = TopologyPool(case_id=CASE).ingest(relations_from_observation_evidence(
        observed, (evidence,),
    ).relations)
    edge, = graph.edges.values()
    graph.put_edge(
        edge.relation_type, edge.source, edge.target,
        TopologySource(origin=RelationOrigin.AGENT_PROPOSED, refs=(f"observation:{other.observation_id}",)),
    )
    projection = select_topology(
        topology=graph, observations=(observed, other), ledger=ledger,
        capabilities=capabilities, epochs=EPOCHS, inventories=(aliases,),
    )
    displayed = detail(projection, edge.id)
    assert displayed.target_object.identity["device"] == "B"
    supported, proposed = displayed.sources
    assert supported.origin == RelationOrigin.OBSERVATION_DERIVED
    assert proposed.origin == RelationOrigin.AGENT_PROPOSED
    assert "UNQUALIFIED_IDENTITY_CONFLICT" in proposed.reasons
    for target, completeness in (("B", "COMPLETE"), ("C", "PARTIAL")):
        result = reconstruct_path(PathQuery(
            kind="STRUCTURAL", start=ObjectRef(object_type="DEVICE", identity={"device": "A"}),
            target=ObjectRef(object_type="DEVICE", identity={"device": target}),
        ), projection)
        assert result.completeness == completeness
        assert all(hop.origin == RelationOrigin.OBSERVATION_DERIVED for path in result.paths for hop in path.hops)
        assert any(path.reaches_target for path in result.paths) == (target == "B")


def test_open_association_is_citable_in_authorized_queries_without_path_or_address_semantics():
    from pydantic import ValidationError

    from anthill.topology.paths import PathKind, PathQuery
    from anthill.topology.relations import OpenTopologyObject, OpenTopologyRelation, TopologySource
    from anthill.topology.versions import project_topology_material
    from anthill.network.path_reconstruction import reconstruct_path

    reporter = lldp("A", "a1", "B", "b1")
    peer = lldp("B", "b1", "A", "a1")
    sources = TopologySource(
        origin="AGENT_PROPOSED",
        refs=(f"observation:{reporter.observation_id}", f"observation:{peer.observation_id}"),
    )
    graph = TopologyPool(case_id=CASE)
    device_a = graph.put_node(ObjectRef(object_type="DEVICE", identity={"device": "A"}), sources)
    device_b = graph.put_node(ObjectRef(object_type="DEVICE", identity={"device": "B"}), sources)
    open_target = graph.put_node(OpenTopologyObject(
        object_type="OPEN", domain_type="tunnel_monitor", identity={"device": "B", "local_id": "72"},
        scope={"vrf": "blue"},
    ), sources)
    graph.nodes[open_target.id] = open_target.model_copy(update={
        "attributes": {"open:probe_address": "192.0.2.8"},
        "attribute_sources": {"open:probe_address": (sources,)},
    })
    by_scope = [
        graph.put_edge(
            "OPEN", device_a.id, device_b.id, sources,
            open_semantics=OpenTopologyRelation(label="tenant_peer_association", scope={"vrf": vrf}),
        )
        for vrf in ("red", "blue")
    ]
    graph.put_edge(
        "OPEN", device_a.id, open_target.id, sources,
        open_semantics=OpenTopologyRelation(label="monitored_by", scope={"vrf": "blue"}),
    )
    with pytest.raises(ValidationError):
        OpenTopologyRelation(label="PHYSICAL_LINK")

    def project(devices=frozenset({"A", "B"})):
        return select_topology(
            topology=graph, observations=(reporter, peer), ledger=InMemoryEvidenceLedger(),
            capabilities=containerlab_capabilities(), epochs=EPOCHS, devices=devices,
        )

    visible = project()
    for mode in ("GET_RELATIONS", "GET_NEIGHBORS"):
        filtered = visible.select_edges(
            mode=mode, device="A", relation_type="open:tenant-peer-association", offset=0, edge_ref=None,
        )
        assert {row.id for row in filtered} == {edge.id for edge in by_scope}
        assert {row.open_semantics.scope["vrf"] for row in filtered} == {"red", "blue"}
        assert all(row.relation_type == "OPEN" and row.directed for row in filtered)
        assert all(row.source_object == device_a.object and row.target_object == device_b.object for row in filtered)
    assert not visible.select_edges(
        mode="GET_DEPENDENCIES", device="A", relation_type=None, offset=0, edge_ref=None,
    )
    assert not project(frozenset({"A"})).select_edges(
        mode="GET_RELATIONS", device="A", relation_type=None, offset=0, edge_ref=None,
    )
    assert visible.find_interface_address("192.0.2.8", None, None) == []
    result = reconstruct_path(PathQuery(kind=PathKind.STRUCTURAL, start=device_a.object,
                                        target=device_b.object), visible)
    assert result.completeness == "UNKNOWN" and not result.paths
    view = {
        "nodes": [node.model_dump(mode="json") for node in visible.nodes if node.id == open_target.id],
        "edges": [row.summary.model_dump(mode="json") for row in visible.edges],
    }
    project_topology_material(view)
    assert view["nodes"][0]["open_attribute_support"] == {
        "open:probe_address": [{"origin": "AGENT_PROPOSED"}],
    }
    assert all(
        row["source_origins"] == ["AGENT_PROPOSED"] and row["relationship_guarantee"] == "OPEN_ASSOCIATION"
        and "sources" not in row
        for row in view["edges"]
    )


def test_inline_routes_prune_only_affected_support_and_project_no_private_locators():

    from anthill.topology.inspection import inspect_topology
    from anthill.topology.requests import QueryTopologyAction
    from anthill.topology.relations import SourcedRouteObservation, RouteObservation, TopologySource
    from anthill.topology.versions import project_topology_material

    first = lldp("A", "a1", "B", "b1")
    second = lldp("A", "a1", "B", "b1", suffix="later")
    first_id, second_id = first.observation_id, second.observation_id
    first_line = f"cli-topology-v1:{first_id}:{'a' * 64}:0:10"
    second_line = f"cli-topology-v1:{second_id}:{'b' * 64}:0:10"
    initial = TopologySource(origin="OBSERVATION_DERIVED", refs=(first_line,))
    parsed = TopologySource(origin="OBSERVATION_DERIVED", refs=(second_line,))
    graph = TopologyPool(case_id=CASE)
    node = graph.put_node(ObjectRef(object_type="INTERFACE", identity={"device": "A", "name": "a1"}), parsed)
    for prefix, material in (("0.0.0.0/0", initial), ("192.0.2.0/24", parsed)):
        graph.put_route_observation(node.id, SourcedRouteObservation(
            value=RouteObservation(prefix=prefix, routing_context="default", out_interface="a1"),
            sources=(material,),
        ))

    proposal = TopologySource(
        origin="AGENT_PROPOSED", refs=("span:route-wrapper",),
        producer=dict(actor="private-actor", delegation_id="delegation", invocation="invocation",
                      tool_call_id="tool", index=0),
    )
    graph.nodes[node.id] = graph.nodes[node.id].model_copy(update={
        "attributes": {"open:observed_route": "203.0.113.0/24"},
        "attribute_sources": {"open:observed_route": (proposal,)},
    })

    def project(*, first_available):
        sources = {second_line: second_id}
        if first_available:
            sources[first_line] = sources["span:route-wrapper"] = first_id
        return select_topology(
            topology=graph, observations=(first, second), ledger=InMemoryEvidenceLedger(),
            capabilities=containerlab_capabilities(), epochs=EPOCHS, raw_material=sources.get,
        )

    full = project(first_available=True)
    surviving = project(first_available=False)
    assert {row.summary.target_object.prefix for row in full.edges} == {
        "0.0.0.0/0", "192.0.2.0/24",
    }
    assert [row.summary.target_object.prefix for row in surviving.edges] == ["192.0.2.0/24"]
    assert surviving.nodes[0].id == full.nodes[0].id == node.id
    assert surviving.citation_basis() != full.citation_basis()
    view = {"edges": [row.summary.model_dump(mode="json") for row in full.edges]}
    view["nodes"] = [row.model_dump(mode="json") for row in full.nodes]
    assert "open:observed_route" in str(view)
    assert "open:observed_route" not in str(surviving.nodes)
    project_topology_material(view)
    assert "span:route-wrapper" not in str(view) and "private-actor" not in str(view)
    assert first_line not in str(view) and second_line not in str(view)

    feedback = inspect_topology(QueryTopologyAction(
        operation="query_topology", mode="GET_RELATIONS", device="A",
        relation_type="ROUTE_NEXT_HOP",
    ), offset=0, device="A", devices=frozenset({"A"}), relations=lambda: full,
        path_query=None, delivered={}, cursor=str)
    assert {row["target_object"]["prefix"] for row in feedback["edges"]} == {
        "0.0.0.0/0", "192.0.2.0/24",
    }
    assert "private-actor" not in str(feedback) and first_line not in str(feedback)

def test_separate_configuration_captures_do_not_create_a_slot_conflict():
    ledger = InMemoryEvidenceLedger()
    graph = TopologyPool(case_id=CASE)
    observations = []
    for name in ("FIRST", "SECOND"):
        raw = SAMPLE_BGP_RAW.replace(b"FROM-ISP", name.encode())
        observation, records = produce_config_material(raw, CASE, f"obs:{name}", "CE")
        observations.append(observation)
        for row in records:
            ledger.append_once(row)
        graph = graph.ingest(relations_from_observation_evidence(observation, records).relations)
    selection = select_topology(
        topology=graph, observations=tuple(observations), ledger=ledger,
        capabilities=containerlab_capabilities(), epochs=EPOCHS,
    )
    bindings = [group.summary for group in selection.edges
                if group.summary.source_object.identity.get("policy_name") in {"FIRST", "SECOND"}]
    assert {binding.source_object.identity["policy_name"] for binding in bindings} == {"FIRST", "SECOND"}
    assert all(not binding.conflicting_relation_refs for binding in bindings)
    assert {source.observation_refs for binding in bindings for source in binding.sources} == {
        ("obs:FIRST",), ("obs:SECOND",),
    }


def test_three_reports_across_three_links_keep_exact_roots():
    from anthill.topology.paths import PathQuery
    from anthill.network.path_reconstruction import reconstruct_path
    a = lldp("A", "a1", "B", "b1")
    b = lldp("B", "b2", "C", "c1", observed_at=NOW + timedelta(seconds=5))
    c = lldp("C", "c2", "D", "d1", observed_at=NOW + timedelta(seconds=10))
    aliases = inventory((a, "B", "b1", "B"), (b, "C", "c1", "C"), (c, "D", "d1", "D"), devices=frozenset("ABCD"))
    _, projection = project_lldp((a, b, c), (aliases,), devices=frozenset("ABCD"))
    result = reconstruct_path(PathQuery(
        kind="STRUCTURAL", start=ObjectRef(object_type="DEVICE", identity={"device": "A"}),
        target=ObjectRef(object_type="DEVICE", identity={"device": "D"}),
    ), projection)
    assert result.operational_status == "UNVERIFIED"
    [path] = result.paths
    assert path.root_observation_count == 3
    assert [hop.observation_refs for hop in path.hops] == [(row.observation_id,) for row in (a, b, c)]
