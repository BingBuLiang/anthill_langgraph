"""The OPEN topology variants and exact route supports share the current SQLite graph."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from anthill.case.sqlite_schema import SCHEMA_VERSION
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, DiagnosisGoal, TaskContract
from anthill.contracts.claims import ObjectRef
from anthill.contracts.enums import ObjectType
from anthill.contracts.errors import ContractViolation
from anthill.contracts.evidence import VersionAnchor
from anthill.contracts.relations import (
    NetworkRelationType,
    OpenTopologyObject,
    OpenTopologyRelation,
    RelationOrigin,
    RouteHintItem,
    RouteHintValue,
    TopologyProducer,
    TopologySource,
    TopologyValidation,
    object_fingerprint,
)
from anthill.network.context import TopologyPool, semantic_attributes, topology_id

CASE = "case:k3-graph-test"
TABLE = "route_hints:default"
DECLARED = TopologySource(origin=RelationOrigin.USER_REPORTED, refs=("test:report",))


def _route_source(observation: str, start: int) -> TopologySource:
    locators = tuple(
        f"cli-topology-v1:obs:{observation}:{'a' * 64}:{left}:{right}"
        for left, right in [(243, 268), (start, start + 102)]
    )
    return TopologySource(origin=RelationOrigin.OBSERVATION_DERIVED, refs=locators)


def _captured(prefix: str, source: TopologySource, *, hop: str | None = None) -> RouteHintItem:
    return RouteHintItem(
        value=RouteHintValue(
            prefix=prefix, routing_context="default", out_interface="Vlanif202", next_hop=hop,
        ),
        sources=(source,),
    )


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


def _verified(source: TopologySource, ref: str, index: int) -> TopologySource:
    return TopologySource(
        origin=RelationOrigin.AGENT_PROPOSED, refs=(ref,),
        producer=TopologyProducer(
            actor="diagnosis.scoping:d", delegation_id="d", invocation="d:2",
            tool_call_id="call-route", index=index,
        ),
        validation=TopologyValidation(
            rule="cli_route_record:v1", locators=source.refs,
            fields=("prefix", "routing_context", "next_hop", "out_interface"),
        ),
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
    anchor = lambda _: None  # noqa: E731
    original = _route_source("original", 425)
    sibling = _route_source("original", 4279)
    first = _captured("0.0.0.0/0", original, hop="10.1.200.5")
    second = _captured("10.1.200.4/30", sibling)
    seeded = graph.ingest((), attributes=[
        (_interface(), {TABLE: [first.model_dump(mode="json", exclude_none=True)]}, original),
        (_interface(), {TABLE: [second.model_dump(mode="json", exclude_none=True)]}, sibling),
    ], locate=anchor)
    nid = seeded.node_id(_interface())
    saved = seeded.nodes[nid]
    assert len(saved.sources) == 2 and TABLE not in saved.attribute_sources
    witness = first.model_copy(update={"sources": (_verified(original, "span:first", 0),)})
    assert seeded.put_route_hint(nid, TABLE, witness) == saved
    assert seeded.put_route_hint(nid, TABLE, first) == saved

    # Only the tested row is absent; the sibling and its own source remain.
    missing = graph.ingest((), attributes=[
        (_interface(), {TABLE: [second.model_dump(mode="json", exclude_none=True)]}, sibling),
    ], locate=anchor)
    restored = missing.put_route_hint(nid, TABLE, witness)
    assert restored.attributes[TABLE][0] == saved.attributes[TABLE][1]
    assert restored.sources == (sibling,)
    assert restored.attributes[TABLE][1]["sources"][0]["origin"] == "AGENT_PROPOSED"
    assert missing.put_route_hint(
        nid, TABLE, first.model_copy(update={"sources": (_verified(original, "span:overlap", 1),)}),
    ) == restored

    independently_observed = _verified(_route_source("new-observation", 425), "span:second", 2)
    before = missing.fingerprints()
    semantics = semantic_attributes(restored)
    updated = missing.put_route_hint(
        nid, TABLE, first.model_copy(update={"sources": (independently_observed,)}),
    )
    assert missing.fingerprints() != before
    assert semantic_attributes(updated) == semantics
    assert updated.attributes[TABLE][0] == restored.attributes[TABLE][0]
    assert len(updated.attributes[TABLE][1]["sources"]) == 2
    with pytest.raises(ContractViolation, match="ROUTE_CONTEXT_MISMATCH"):
        missing.put_route_hint(nid, "route_hints:blue", witness)


def test_new_topology_graph_reopens_from_v14_sqlite_and_v13_files_are_untouched(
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
    material = _verified(_route_source("original", 425), "span:actual", 1)
    iface = graph.put_node(_interface(), material)
    obj = graph.put_node(_open("blue"), material)
    graph.put_edge(
        "OPEN", iface.id, obj.id, material,
        open_semantics=OpenTopologyRelation(label="reports_contract", scope={"vrf": "blue"}),
    )
    graph.put_route_hint(
        iface.id, TABLE, _captured("0.0.0.0/0", material, hop="10.1.200.5"),
    )
    with store.transaction() as tx:
        tx.create(CaseRecord(case_id=CASE, task=task))
        tx.replace_topology(TopologyPool(case_id=CASE), graph)
    with SQLiteDomainStore(path, read_only=True).transaction(write=False) as tx:
        assert tx.topology(CASE) == graph
        assert tx.topology(CASE).fingerprints() == graph.fingerprints()
    with sqlite3.connect(path) as db:
        assert db.execute("pragma user_version").fetchone() == (SCHEMA_VERSION,) == (14,)

    legacy = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(legacy) as db:
        db.execute("create table archived_evidence (data text)")
        db.execute("insert into archived_evidence values ('existing bytes')")
        db.execute("pragma user_version=13")
    before = legacy.read_bytes()
    for read_only in (True, False):
        with pytest.raises(ContractViolation, match="version 13; expected 14"):
            SQLiteDomainStore(legacy, read_only=read_only)
        assert legacy.read_bytes() == before


def test_parser_snapshot_with_definitely_newer_version_replaces_only_its_own_list() -> None:
    initial_time = datetime(2026, 1, 1, tzinfo=UTC)

    def locate(ref: str) -> VersionAnchor:
        return VersionAnchor(
            observed_at=initial_time + (timedelta(seconds=1) if ":new:" in ref else timedelta()),
            config_epoch="test", state_epoch="test", version_scope="CORE/public-route-table",
        )

    graph = TopologyPool(case_id=CASE)
    for mark, gateway in (("old", "10.1.200.1"), ("new", "10.1.200.5")):
        src = _route_source(mark, 425)
        value = _captured("0.0.0.0/0", src, hop=gateway)
        graph = graph.ingest((), attributes=[
            (_interface(), {TABLE: [value.model_dump(mode="json", exclude_none=True)]}, src),
        ], locate=locate)
    nid = graph.node_id(_interface())
    rows = semantic_attributes(graph.nodes[nid])[TABLE]
    assert [row["next_hop"] for row in rows] == ["10.1.200.5"]
