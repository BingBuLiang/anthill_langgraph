"""The OPEN topology variants and exact route supports share the current SQLite graph."""

import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.infrastructure.storage.sqlite_schema import SCHEMA_VERSION
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.case.records import CaseRecord, DiagnosisGoal, TaskContract
from anthill.network.object_ref import ObjectRef
from anthill.network.read_types import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.topology.relations import (
    NetworkRelationType,
    OpenTopologyObject,
    OpenTopologyRelation,
    RelationOrigin,
    RouteNextHopRef,
    TopologySource,
    object_fingerprint,
)
from anthill.topology.pool import TopologyPool, semantic_attributes, topology_id

CASE = "case:k3-graph-test"
DECLARED = TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("test:report",))


def _route_source(observation: str, start: int) -> TopologySource:
    locators = tuple(
        f"cli-topology-v1:obs:{observation}:{'a' * 64}:{left}:{right}"
        for left, right in [(243, 268), (start, start + 102)]
    )
    return TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=locators)


def _interface() -> ObjectRef:
    return ObjectRef(
        object_type=ObjectType.INTERFACE, identity={"device": "CORE", "name": "Vlanif202"},
    )


def _device() -> ObjectRef:
    return ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "CORE"})


def _open(vrf: str, label: str = "tenant-contract") -> OpenTopologyObject:
    return OpenTopologyObject(
        object_type="OPEN", domain_type=label, identity={"device": "core", "local_id": "10"},
        scope={"vrf": vrf},
    )


def test_open_topology_keeps_domain_scope_direction_and_existing_canonical_identity() -> None:
    graph = TopologyPool(case_id=CASE)
    device = graph.put_node(_device(), DECLARED)
    assert device.id == topology_id("node", CASE, object_fingerprint(_device()))
    blue = graph.put_node(_open("blue"), DECLARED)
    assert graph.put_node(_open("blue", "TENANT_CONTRACT"), DECLARED).id == blue.id
    green = graph.put_node(_open("green"), DECLARED)
    assert blue.id != green.id
    check = OpenTopologyRelation(label="reports-contract", scope={"area": "blue"})
    edge = graph.put_edge("OPEN", device.id, blue.id, DECLARED, open_semantics=check)
    assert edge.directed and edge.relation_label == "open:reports_contract"
    assert edge.id != graph.put_edge(
        "OPEN", blue.id, device.id, DECLARED, open_semantics=check,
    ).id
    assert edge.id != graph.put_edge(
        "OPEN", device.id, blue.id, DECLARED,
        open_semantics=OpenTopologyRelation(label="reports_contract", scope={"area": "green"}),
    ).id
    assert graph.semantic_key(edge.id)[0] == edge.semantic_relation
    peer = graph.put_node(
        ObjectRef(object_type=ObjectType.DEVICE, identity={"device": "PEER"}), DECLARED,
    )
    kind = NetworkRelationType.REPORTED_CONNECTIVITY
    known = graph.put_edge(kind, peer.id, device.id, DECLARED)
    assert known.id == topology_id("edge", CASE, kind, *sorted((device.id, peer.id)))
    assert "open_semantics" not in known.model_dump()
    assert known == graph.put_edge(kind, device.id, peer.id, DECLARED)
    with pytest.raises(ValueError, match="canonical endpoints"):
        graph.put_edge(kind, blue.id, device.id, DECLARED)
    with pytest.raises(ValueError, match="distinct endpoints"):
        graph.put_edge("OPEN", blue.id, blue.id, DECLARED, open_semantics=check)
    with pytest.raises(ValueError, match="endpoint"):
        reporter = graph.put_node(ObjectRef(
            object_type=ObjectType.INTERFACE,
            identity={"reporter": "CORE", "reported_device": "UNCONFIRMED", "name": "eth0"},
        ), DECLARED)
        graph.put_edge("OPEN", blue.id, reporter.id, DECLARED, open_semantics=check)
    assert TopologyPool.model_validate_json(graph.model_dump_json()) == graph


def test_open_contracts_cannot_shadow_canonical_type_or_fabricate_owner() -> None:
    with pytest.raises(ValidationError, match="canonical"):
        OpenTopologyRelation(label="physical-link")
    with pytest.raises(ValidationError, match="canonical"):
        _open("blue", "interface")
    with pytest.raises(ValidationError, match="scope qualifier"):
        OpenTopologyRelation(label="reports_contract", scope={"device": "HIDDEN"})
    for owner in ("UNRESOLVED_AGG", "192.0.2.9"):
        with pytest.raises(ValidationError):
            OpenTopologyObject(
                object_type="OPEN", domain_type="track",
                identity={"device": owner, "local_id": "1"},
            )
    assert "OPEN" not in ObjectType.__members__
    assert "OPEN" not in NetworkRelationType.__members__
    assert DECLARED.model_dump(mode="json") == {"origin": "USER_REPORTED", "refs": ["test:report"]}


def test_repair_one_route_preserves_siblings_and_progress_while_sources_version() -> None:
    graph = TopologyPool(case_id=CASE)
    original = _route_source("original", 425)
    sibling = _route_source("original", 4279)
    kind = NetworkRelationType.ROUTE_NEXT_HOP
    first = RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="CORE", routing_context="default",
        prefix="0.0.0.0/0", next_hop="10.1.200.5", out_interface="Vlanif202",
    )
    second = RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="CORE", routing_context="default",
        prefix="10.1.200.4/30", out_interface="Vlanif202",
    )
    node = graph.put_node(_interface(), sibling)
    other = graph.put_edge(kind, node.id, second, sibling)
    saved = graph.put_edge(kind, node.id, first, original)
    assert graph.put_edge(kind, node.id, first, original) == saved

    missing = TopologyPool(case_id=CASE)
    missing.put_node(_interface(), sibling)
    assert missing.put_edge(kind, node.id, second, sibling) == other
    restored = missing.put_edge(kind, node.id, first, original)
    assert missing.edges[other.id] == other and restored.id == saved.id
    assert restored.sources == (original,)
    assert missing.put_edge(kind, node.id, first, original) == restored
    independent = _route_source("new-observation", 425)
    before = missing.fingerprints()
    updated = missing.put_edge(kind, node.id, first, independent)
    assert missing.fingerprints() != before and semantic_attributes(updated) == semantic_attributes(restored)
    assert len(updated.sources) == 2 and missing.edges[other.id] == other
    assert not missing.nodes[node.id].attributes


def test_new_topology_graph_reopens_from_current_sqlite_and_v14_files_are_untouched(
    tmp_path: Path,
) -> None:
    path = tmp_path / "case.sqlite3"
    store = SQLiteDomainStore(path)
    question = "Inspect test topology"
    task = TaskContract(
        question=question, goal=DiagnosisGoal.single_symptom(question),
        readable_devices=frozenset({"CORE"}),
    )
    graph = TopologyPool(case_id=CASE)
    material = _route_source("original", 425)
    iface = graph.put_node(_interface(), material)
    obj = graph.put_node(_open("blue"), material)
    graph.put_edge(
        "OPEN", iface.id, obj.id, material,
        open_semantics=OpenTopologyRelation(label="reports_contract", scope={"vrf": "blue"}),
    )
    graph.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, iface.id, RouteNextHopRef(
        kind="RIB_NEXT_HOP", observer="CORE", routing_context="default",
        prefix="0.0.0.0/0", next_hop="10.1.200.5", out_interface="Vlanif202",
    ), material)
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE, task=task))
        tx.replace_topology(TopologyPool(case_id=CASE), graph)
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.topology(CASE) == graph
        assert tx.topology(CASE).fingerprints() == graph.fingerprints()
    with sqlite3.connect(path) as db:
        assert db.execute("pragma user_version").fetchone() == (SCHEMA_VERSION,) == (24,)

    legacy = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy) as db:
        db.execute("create table archived_evidence (data text)")
        db.execute("insert into archived_evidence values ('existing bytes')")
        db.execute("pragma user_version=14")
    before = legacy.read_bytes()
    for read_only in (True, False):
        with pytest.raises(ContractViolation, match=f"version 14; expected {SCHEMA_VERSION}"):
            SQLiteDomainStore(legacy, read_only=read_only)
        assert legacy.read_bytes() == before


def test_reported_rib_changes_retain_independent_original_facts() -> None:
    graph = TopologyPool(case_id=CASE)
    values = []
    for mark, gateway in (("old", "10.1.200.1"), ("new", "10.1.200.5")):
        src = _route_source(mark, 425)
        node = graph.put_node(_interface(), src)
        target = RouteNextHopRef(
            kind="RIB_NEXT_HOP", observer="CORE", routing_context="default",
            prefix="0.0.0.0/0", next_hop=gateway, out_interface="Vlanif202",
        )
        values.append(graph.put_edge(NetworkRelationType.ROUTE_NEXT_HOP, node.id, target, src))
    assert len(graph.edges) == 2 and all(graph.edges[entry.id] == entry for entry in values)
    assert {edge.target.next_hop for edge in graph.edges.values()} == {
        "10.1.200.1", "10.1.200.5",
    }
