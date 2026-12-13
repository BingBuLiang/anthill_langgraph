"""Non-authoritative address association holds independently of graph binding."""
from datetime import UTC, datetime

from anthill.network.object_ref import ObjectRef
from anthill.evidence.epochs import ContextEpochs
from anthill.network.reads import READ_CLI, ReadRequest
from anthill.evidence.observation_records import ObservationRecord
from anthill.topology.relations import NetworkRelationType, RouteNextHopRef, TopologySource
from anthill.evidence.ledger import InMemoryEvidenceLedger
from anthill.network.capabilities import containerlab_capabilities
from anthill.topology.pool import TopologyPool
from anthill.topology.query import select_topology

CASE = "case:weak-associations"
EPOCHS = ContextEpochs(config_epoch="c", state_epoch="s")


def _material(device, name="seen", state="s"):
    ref = f"obs:{device}:{name}"
    request = ReadRequest(request_id=f"read:{device}:{name}", case_id=CASE, device=device,
                          operation=READ_CLI, args={"command": "show ip interface brief"})
    return ObservationRecord(
        observation_id=ref, request_id=request.request_id, case_id=CASE, device=device,
        operation=READ_CLI, status="SUCCEEDED", collected_at=datetime.now(UTC),
        payload={"config_epoch": "c", "state_epoch": state}, request=request,
    ), TopologySource(origin="OBSERVATION_DERIVED", refs=(ref,))


def _port(device, name):
    return ObjectRef(object_type="INTERFACE", identity={"device": device, "name": name})


def _graph(addresses):
    a, sa = _material("A", "rib")
    graph = TopologyPool(case_id=CASE)
    origin = graph.put_node(_port("A", "eth0"), sa)
    report = graph.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, origin.id, RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="A", prefix="0.0.0.0/0", routing_context="default",
        next_hop="192.0.2.5", out_interface="eth0",
    ), sa)
    observations = [a]
    nodes = {}
    for device, context, state in addresses:
        ident, identity_source = _material(device, "identity")
        addr, address_source = _material(device, "address", state)
        node = graph.put_node(_port(device, "eth1"), identity_source)
        values = {"address": "192.0.2.5/30", "family": "ipv4"}
        if context is not None:
            values["routing_context"] = context
        graph.nodes[node.id] = node.model_copy(update={
            "attributes": {"ip_addresses": [values]},
            "attribute_sources": {"ip_addresses": (address_source,)},
        })
        observations.extend((ident, addr))
        nodes[device] = node.id

    def project(permits=None, epochs=EPOCHS):
        return select_topology(
            topology=graph, observations=observations, ledger=InMemoryEvidenceLedger(),
            capabilities=containerlab_capabilities(), epochs=epochs, permits=permits,
        )

    return graph, report, origin, nodes, project


def test_unknown_scope_and_current_address_sources_are_checked_without_citation():
    graph, report, _, nodes, project = _graph([("B", None, "s"), ("C", "default", "old")])
    before = graph.model_dump_json()
    selected = project()
    view = selected.reference_associations(report.id)
    assert view.match_status == "ONE_ADDRESS_MATCH" and view.resolution == "UNRESOLVED"
    [match] = view.matches
    assert match.endpoint.identity == {"device": "B", "name": "eth1"}
    assert match.endpoint_ref == nodes["B"] and match.reported_address == "192.0.2.5/30"
    assert match.basis == "ADDRESS_EQUALITY" and match.endpoint_routing_context is None
    assert match.scope_status == "UNKNOWN"
    assert match.address_observation_refs == ("obs:B:address",)
    assert view.report_observation_refs == ("obs:A:rib",)
    assert selected.reference_associations(report.id, limit=0).omitted_matches == 1
    assert selected.reference_associations(report.id + "@not-a-graph-version") is None
    assert not (row := project(
        lambda observation: observation.observation_id != "obs:B:address"
    ).reference_associations(report.id)).matches
    assert row.match_status == "NO_VISIBLE_MATCH"
    assert project(lambda o: o.device != "A").reference_associations(report.id) is None
    assert graph.model_dump_json() == before
    assert "version_ref" not in view.model_dump_json()
    assert set(selected.citation_basis()) == {report.id, *graph.nodes}


def test_observer_local_context_distinction_and_separate_competing_actual_proofs():
    graph, report, origin, nodes, project = _graph([
        ("A", "blue", "s"), ("B", "blue", "s"), ("C", "default", "s"), ("D", None, "s"),
    ])
    sel = project()
    full = sel.reference_associations(report.id, limit=10)
    assert full.match_status == "MULTIPLE_ADDRESS_MATCHES"
    assert [x.scope_status for x in full.matches] == [
        "LOCAL_LABELS_DIFFER_UNVERIFIED", "LOCAL_LABELS_EQUAL_UNVERIFIED", "UNKNOWN",
        "INCOMPATIBLE_LOCAL_CONTEXT",
    ]
    narrow = sel.reference_associations(report.id, limit=1)
    assert len(narrow.matches) == 1 and narrow.omitted_matches == 3
    assert narrow.match_status == full.match_status and narrow.resolution == "UNRESOLVED"
    graph.put_edge(NetworkRelationType.REFERENCE_BINDING, origin.id, nodes["B"], TopologySource(
        origin="OBSERVATION_DERIVED", refs=("obs:A:rib", "obs:B:address"),
    ), resolves=report.id)
    p = project()
    assert p.reference_associations(report.id) is None
    assert next(r.summary for r in p.edges if r.summary.id == report.id).resolution == "RESOLVED"
    graph.put_edge(NetworkRelationType.REFERENCE_BINDING, origin.id, nodes["C"], TopologySource(
        origin="OBSERVATION_DERIVED", refs=("obs:A:rib", "obs:C:address"),
    ), resolves=report.id)
    p = project()
    assert p.reference_associations(report.id) is None
    assert next(r.summary for r in p.edges if r.summary.id == report.id).resolution == "AMBIGUOUS"
    p = project(lambda o: o.observation_id not in {"obs:B:address", "obs:C:address"})
    projected = p.reference_associations(report.id)
    assert projected.resolution == "UNRESOLVED" and projected.omitted_matches == 0
    assert {r.endpoint.identity["device"] for r in projected.matches} == {"A", "D"}



def test_versioned_relation_detail_uses_current_and_actual_delivered_version(tmp_path):
    import pytest

    from anthill.topology.inspection import inspect_topology
    from anthill.evidence.references import ReferenceIssue
    from anthill.topology.versions import topology_version
    from anthill.topology.requests import QueryTopologyAction

    graph, report, origin, nodes, project = _graph([("B", None, "s")])
    erased, expired = False, False

    def selection():
        return project((lambda o: o.device != "A") if erased else None,
                       ContextEpochs(config_epoch="c", state_epoch="later") if expired else EPOCHS)

    delivered = {}

    def get(ref):
        return inspect_topology(
            QueryTopologyAction(mode="GET_RELATION_DETAIL", relation_ref=ref),
            offset=0, device=None, devices=frozenset({"A", "B"}), relations=selection,
            path_query=None, delivered=delivered, cursor=str,
        )

    first_version = f"{report.id}@{topology_version(selection().citation_basis()[report.id])}"
    saved = get(report.id)
    assert saved["edges"][0]["version_ref"] == first_version
    # A correctly guessed current digest has not by itself been delivered.
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_NOT_DELIVERED"):
        get(first_version)
    delivered[report.id] = {saved["edges"][0]["version_ref"].rsplit("@", 1)[1]}
    assert get(first_version)["edges"][0]["resolution"] == "UNRESOLVED"

    graph.put_edge(NetworkRelationType.REFERENCE_BINDING, origin.id, nodes["B"], TopologySource(
        origin="OBSERVATION_DERIVED", refs=("obs:A:rib", "obs:B:address"),
    ), resolves=report.id)
    new = get(report.id)["edges"][0]
    assert new["resolution"] == "RESOLVED" and new["version_ref"] != first_version
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_STALE"):
        get(first_version)
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_NOT_DELIVERED"):
        get(new["version_ref"])
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_WRONG_TYPE"):
        get(f"{nodes['B']}@fake")

    expired = True
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_STALE"):
        get(first_version)
    expired, erased = False, True
    with pytest.raises(ReferenceIssue, match="TOPOLOGY_OUTSIDE_SCOPE"):
        get(first_version)
    unknown = get("topology:edge:" + "0" * 32 + "@" + "0" * 64)
    assert unknown["gap"] == "NO_MATCH_IN_VISIBLE_KNOWLEDGE" and not unknown["edges"]
    # Without any earlier write of delivery, a concealed actual ref is no more visible
    # than a made-up one. New actor state does not inherit this role's known versions.
    delivered = {}
    concealed = get(first_version)
    assert concealed == unknown
