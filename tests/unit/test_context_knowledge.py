"""KP-01 through KP-05: the real pool and typed journal, no provider or network."""

import json
from copy import deepcopy
from datetime import UTC, datetime

import pytest

from anthill.agents.general_diagnosis.terminal import ConcludeAction
from anthill.context.cognition import project_knowledge
from anthill.context.ledger import compact_ledger, investigation_view
from anthill.context.topology import focused_devices
from anthill.contracts.errors import ContractViolation
from anthill.evidence.observations import ObservationRecord, ObservationStatus, RawOutputRef
from anthill.evidence.pool import EvidenceSpan
from anthill.reasoning.graph import EpistemicState
from anthill.reasoning.records import (
    BoundRef,
    Claim,
    CognitionCommit,
    Hypothesis,
    Producer,
    Relation,
    RelationKind,
)
from anthill.topology.pool import AddEdge, TopologyPool, UpsertNode
from anthill.topology.query import select_topology
from anthill.topology.versions import topology_version

CASE = "case:view"
GDA, HVA = "diagnosis.general", "diagnosis.verifier"
OWNER = Producer(role=GDA, instance_handle="gda")
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def source(key, *, raw=False):
    number = {"negative":1,"one":2,"two":3,"wrong":4}[key]
    obs = ObservationRecord(
        case_id=CASE, observation_id=f"O{number}", request_id=key,
        device="fixture", operation="READ_CLI" if raw else "LOOKUP",
        status=ObservationStatus.SUCCEEDED, collected_at=NOW,
        payload={"output": "PRIVATE RAW BODY"},
        raw_archive_status="AVAILABLE",
        raw_output_refs=(RawOutputRef(stream="stdout", digest="a" * 64,
                                      captured_bytes=100, capture_complete=True),),
    )
    span = EvidenceSpan(
        device=obs.device, command="display", origin="UNKNOWN",
        captured_bytes=100, capture_complete=True, truncated=False,
        coverage={"domain": "fixture"}, version=obs.version,
        initiator=None, executor=None,
        span_id=f"E{number}", observation_id=obs.observation_id, stream="stdout",
        start_byte=6, end_byte=12, blob_digest="a" * 64, slice_digest="b" * 64,
    )
    return obs, span


def link(src, dst, relation: RelationKind = "GROUNDS", version: str | int = 1):
    return Relation(
        producer=OWNER, source=BoundRef(ref=src, version=version),
        target=BoundRef(ref=dst, version=1), relation=relation,
        reason=None if relation == "GROUNDS" else "An explicit judgment.",
    )


def commit(state, call, **items):
    state.record_cognition(CognitionCommit(
        case_id=CASE, producer=OWNER, invocation=call, tool_call_id=call,
        request_digest=call, **items,
    ))


@pytest.fixture
def snapshot():
    pool = TopologyPool(case_id=CASE)
    for key in ("a", "b", "c", "restricted"):
        pool.apply(UpsertNode(id=key, type="object", basis="observed",
                              sources=["span:secret" if key == "restricted" else "span:known"]))
    pool.apply(AddEdge(source="a", target="b", relation="possible", basis="unresolved",
                       note="Unverified endpoint", sources=["task:question"]))
    pool.apply(AddEdge(source="b", target="c", relation="possible", basis="inferred",
                       sources=["span:known"]))
    topo = "topology:edge:e1"
    fact = source("negative")
    pin = version = "E1"
    sources = {pin: fact, "E2": source("one", raw=True), "E3": source("two", raw=True)}
    state = EpistemicState(task_id="T0", case_id=CASE)
    commit(state, "create",
           hypotheses=[Hypothesis(ref=f"hyp:{n}", version=1, mechanism=f"Candidate {n}",
                                  producer=OWNER) for n in (1, 2, 3)],
           claims=[Claim(ref=f"claim:{n}", version=1, statement=f"Premise {n}",
                         producer=OWNER) for n in (1, 2, 3, 4)],
           explanations={"hyp:1": "Working explanation."},
           relations=[
               link("claim:1", "hyp:1", "SUPPORTS"), link("claim:2", "hyp:1", "REFUTES"),
               link("claim:1", "hyp:2"), link("claim:3", "claim:1"), link("claim:1", "claim:3"),
               link("E1", "claim:3", version=version),
               link("E2", "claim:2", version="E2"),
               link("E3", "claim:4", version="E3"),
               link(topo, "claim:2", version=topology_version(pool.citation_basis()[topo])),
           ])
    reviews, results = {}, {}
    for n in (1, 2):
        target = f"hyp:{n}@1"
        reviews[f"m:{n}", target] = {
            "hypothesis": target, "verdict": "SUPPORTED", "coverage": "FULL_MECHANISM",
            "reason": "Agent assessment.", "references": ["claim:1@1"], "source_pins": (pin,),
        }
        results[f"R{n}"] = ConcludeAction.model_validate({
            "summary": f"Saved diagnosis {n}.", "hypothesis": target, "reports": [f"m:{n}"],
            "locations": [{"device": "fixture", "object": "record", "fault_kind": "OPERATIONAL",
                           "references": ["claim:1@1"]}],
            "explained_symptoms": [{"symptom": "s", "explanation": "Observed consequence."}],
        })
    return dict(topology=select_topology(pool, lambda ref, basis: ref != "span:secret"), state=state, can_view=lambda _: True,
                evidence_index=sources.get, evaluations=reviews, results=results)


def test_scoping_current_authorized_topology_only(snapshot):
    snapshot["evidence_index"] = lambda _: pytest.fail("Scoping must not expand E–C–H")
    view = project_knowledge("diagnosis.scoping", **snapshot)
    assert set(view) == {"topology"}
    graph = view["topology"]
    assert [node["id"] for node in graph["nodes"]] == ["a", "b", "c"]
    assert [edge["id"] for edge in graph["edges"]] == ["e1", "e2"]
    assert set(graph["edges"][0]) == {"id", "source", "relation", "target"}
    assert "secret" not in json.dumps(view)


def test_focus_requires_visible_unambiguous_ownership_and_device():
    pool = TopologyPool(case_id=CASE)
    for device, source in [("B", "E1"), ("C", "E2"), ("D", "E1")]:
        pool.apply(UpsertNode(id=device, type="router", basis="observed", sources=[source]))
    for port, owner, source in [
        ("visible", "B", "E1"), ("hidden-node", "C", "E1"),
        ("hidden-owner", None, "E1"), ("hidden-owner", "B", "E2"),
        ("ambiguous", "B", "E1"), ("ambiguous", "C", "E1"),
        ("missing", "A", "E1"), ("unreadable", "D", "E1"),
    ]:
        pool.apply(UpsertNode(id=port, type="interface", basis="observed", sources=[source],
                              note="Interface identity" if owner is None else "Interface ownership",
                              properties={"device": owner} if owner else {}))
    visible = select_topology(pool, lambda ref, basis: ref == "E1")
    assert "device" not in visible.nodes["hidden-owner"].properties
    assert "C" not in visible.nodes
    readable = {"A", "B", "C"}
    assert focused_devices(visible, {"visible"}, set(), readable) == {"B"}
    ports = {"hidden-node", "hidden-owner", "ambiguous", "missing", "unreadable"}
    assert not focused_devices(visible, ports, {"C"}, readable)
    assert "A" not in visible.nodes


def test_gda_no_display_caps_no_loss_of_existing_results(snapshot):
    extra = [Claim(ref=f"claim:x{i}", version=1, statement="A finding.", producer=OWNER)
             for i in range(65)]
    commit(snapshot["state"], "more", claims=extra,
           relations=[edge for c in extra for edge in (link("E1", c.ref, version="E1"), link(c.ref, "hyp:3"))])
    view = project_knowledge(GDA, **snapshot)
    assert len(view["cognition"]["nodes"]) == 72
    assert len(view["cognition"]["relations"]) == 139
    assert [e["hypothesis"] for e in view["cognition"]["evaluations"]] == ["hyp:1@1", "hyp:2@1"]
    assert [r["result_ref"] for r in view["results"]] == ["R1", "R2"]
    assert [r["summary"] for r in view["results"]] == ["Saved diagnosis 1.", "Saved diagnosis 2."]
    assert not view["cognition"]["unavailable_dependencies_of"]
    assert json.dumps(view) == json.dumps(project_knowledge(GDA, **snapshot))


def test_hva_shares_full_graph_regardless_of_assignment(snapshot):
    snapshot["can_view"] = lambda pin: not pin.startswith("topology:node:c@")
    view = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)
    assert "results" not in view and view["topology"]["scope"] == "assignment_authorized"
    assert [edge["id"] for edge in view["topology"]["edges"]] == ["e1"]
    graph = view["cognition"]
    assert graph == project_knowledge(GDA, **snapshot)["cognition"]
    assert view == project_knowledge(HVA, **snapshot)
    assert view == project_knowledge(HVA, targets=["hyp:2@1"], **snapshot)
    assert [n["ref"] for n in graph["nodes"]] == [
        "claim:1", "claim:2", "claim:3", "claim:4", "hyp:1", "hyp:2", "hyp:3",
    ]
    assert graph["nodes"][4]["rationale"] == "Working explanation."
    assert len(graph["relations"]) == 9
    assert {"SUPPORTS", "REFUTES", "GROUNDS"} == {e["relation"] for e in graph["relations"]}
    assert [e["message_id"] for e in graph["evaluations"]] == ["m:1", "m:2"]
    assert {r["observation_id"] for r in view["evidence_index"]} == {"O1", "O2", "O3"}


@pytest.mark.parametrize("precomputed", [False, True])
def test_restricted_basis_no_disclosure_or_claim_of_closure(snapshot, precomputed):
    if precomputed:
        from anthill.context.cognition import incoming_relations
        basis = snapshot["topology"].citation_basis()
        material = lambda ref: topology_version(basis[ref]) if ref in basis else None
        incoming = {"incoming": incoming_relations(snapshot["state"], material)}
    else:
        incoming = {}
    snapshot["can_view"] = lambda pin: not pin.startswith(("E", "claim:3"))
    snapshot["evidence_index"] = lambda _: pytest.fail("No authorized basis left to access")
    view = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot, **incoming)
    graph = view["cognition"]
    assert graph["unavailable_dependencies_of"] == [
        "claim:1@1", "claim:2@1", "claim:4@1", "hyp:1@1", "hyp:2@1",
    ]
    assert graph["evaluations"][0]["body_withheld"]
    assert any(node["version_ref"] == "hyp:1@1" for node in graph["nodes"])
    assert not view["evidence_index"]
    assert not any(s in json.dumps(view) for s in ("E2", "claim:3", "E1",
                                                  "Agent assessment."))


def test_reprojection_drops_old_reports_and_inapplicable_results(snapshot):
    before = project_knowledge(GDA, **snapshot)
    commit(snapshot["state"], "revise", hypotheses=[
        Hypothesis(ref="hyp:1", version=2, mechanism="Updated mechanism.", producer=OWNER),
    ])
    snapshot["can_view"] = lambda pin: pin != "R2"
    after = project_knowledge(GDA, **snapshot)
    assert "Candidate 1" not in json.dumps(after) and "Updated mechanism." in json.dumps(after)
    assert [r["message_id"] for r in after["cognition"]["evaluations"]] == ["m:2"]
    assert not after["results"]
    assert len(before["results"]) == 2 and "Candidate 1" in json.dumps(before)
    assert snapshot["state"].hypothesis_at("hyp:1", 1).mechanism == "Candidate 1"
    for forbidden in ("hyp:1@1", "hyp:1", "hyp:missing@1"):
        with pytest.raises(ContractViolation, match="REQUEST_TARGET_UNAVAILABLE"):
            project_knowledge(HVA, targets=[forbidden], **snapshot)


def test_negative_scope_and_span_index_do_not_duplicate_or_infer_body(snapshot):
    view = project_knowledge(GDA, **snapshot)
    assert len(view["evidence_index"]) == 3
    for index in view["evidence_index"]:
        assert index["byte_range"] == [6, 12] and "present" not in index
        assert "slice_digest" not in index and "fact" not in index
    assert not any(t in json.dumps(view) for t in ("PRIVATE RAW BODY", "private-reader",
                                                  "private-receipt"))


def test_fail_closed_on_wrong_case_and_wrong_source(snapshot):
    snapshot["evidence_index"] = lambda _: source("wrong", raw=True)
    view = project_knowledge(GDA, **snapshot)
    assert not view["evidence_index"] and view["cognition"]["unavailable_dependencies_of"]
    snapshot["topology"] = TopologyPool(case_id="cross-case")
    with pytest.raises(ContractViolation, match="CASE_MISMATCH"):
        project_knowledge(GDA, **snapshot)


def test_assignment_recheck_does_not_reuse_previous_grants_or_reviews(snapshot):
    old = project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)
    snapshot["can_view"] = lambda pin: pin not in {"hyp:1@1", "m:1", "m:2"}
    current = project_knowledge(HVA, targets=["hyp:2@1"], **snapshot)
    assert old["cognition"]["evaluations"] and not current["cognition"]["evaluations"]
    assert "hyp:1@1" not in json.dumps(current)
    assert "E2" in json.dumps(current)  # Still authorized independently of the revoked target.
    with pytest.raises(ContractViolation, match="REQUEST_TARGET_UNAVAILABLE"):
        project_knowledge(HVA, targets=["hyp:1@1"], **snapshot)


def test_evidence_revision_cannot_silently_rebind_an_old_edge(snapshot):
    lookup = snapshot["evidence_index"]
    snapshot["evidence_index"] = lambda p: source("wrong") if p == "E1" else lookup(p)
    view = project_knowledge(GDA, **snapshot)
    assert "claim:3@1" in view["cognition"]["unavailable_dependencies_of"]
    assert not any(row["version_ref"] == "E1" for row in view["evidence_index"])
    assert not any(r["source"]["ref"] == "E1" for r in view["cognition"]["relations"])


@pytest.mark.parametrize("precomputed", [False, True])
@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("retracted", [False, True])
def test_projection_separates_effective_and_active_dependencies(snapshot, precomputed, stale, retracted):
    from anthill.context.cognition import incoming_relations

    state, topology = snapshot["state"], snapshot["topology"]
    topo = "topology:edge:e1"
    version = topology_version(topology.citation_basis()[topo])
    ground = link(topo, "claim:4", version="obsolete" if stale else version)
    loop1 = link("claim:cycle1", "claim:cycle2")
    loop2 = link("claim:cycle2", "claim:cycle1")
    support = link("claim:cycle1", "hyp:3", "SUPPORTS")
    commit(state, "projection-cycles", claims=[
        Claim(ref=ref, version=1, statement="Cycle", producer=OWNER)
        for ref in ("claim:cycle1", "claim:cycle2")
    ], relations=[ground, loop1, loop2, support])
    if retracted:
        state.retract(loop2.ref, OWNER.instance_handle, "withdrawn")
    material = lambda ref: (topology_version(topology.citation_basis()[ref])
                            if ref in topology.citation_basis() else ref if ref.startswith("E") else None)
    kwargs = {"incoming": incoming_relations(state, material)} if precomputed else {}
    view = project_knowledge(HVA, **snapshot, **kwargs)
    rows = {row["ref"] for row in view["cognition"]["relations"]}
    limited = set(view["cognition"]["unavailable_dependencies_of"])
    assert (ground.ref in rows) is not stale
    assert ("claim:4@1" in limited) is stale
    assert support.ref not in rows and loop1.ref not in rows and loop2.ref not in rows
    assert "hyp:3@1" in limited and "claim:cycle2@1" in limited
    assert ("claim:cycle1@1" in limited) is not retracted
    assert loop1.ref not in json.dumps(view) and loop2.ref not in json.dumps(view)


@pytest.mark.parametrize("level", [0, 1, 2])
def test_empty_ledger_array_at_each_compaction_level(level):
    entries = investigation_view(
        [], delivered=set(), assigned={}, request=None,
        graph={"nodes": [], "relations": []}, evidence=[],
    )
    view = {"diagnostic_ledger": entries, "source_revision": {"presentation": {}}}
    original = deepcopy(view)
    result = compact_ledger(view, level)
    assert result["diagnostic_ledger"] == []
    assert result["source_revision"]["presentation"] == (
        {} if level == 0 else {"ledger_level": level}
    )
    assert view == original


@pytest.mark.parametrize("level", [0, 1, 2])
def test_ledger_compaction_preserves_open_items_and_counts_omissions(level):
    view = {
        "source_revision": {"presentation": {"existing": 3}, "version": 9},
        "diagnostic_ledger": [
            {"device": "A", "status": "INVESTIGATED", "note": "device note",
             "refs": ["E1"], "features": [
                 {"feature": "routing", "status": "PENDING", "note": "open note",
                  "refs": ["E2"], "unavailable_refs": ["E3"], "withheld_refs": 2},
                 {"feature": "nat", "status": "INVESTIGATED", "note": "done"},
                 {"feature": "vpn", "status": "IRRELEVANT"},
             ]},
            {"device": "B", "status": "PENDING", "features": []},
        ],
    }
    original = deepcopy(view)
    result = compact_ledger(view, level)
    assert view == original
    if level == 0:
        assert result == original
        return
    assert result["source_revision"] == {
        "version": 9, "presentation": {"existing": 3, "ledger_level": level}
    }
    features = [{"feature": "routing", "status": "PENDING"}]
    if level == 1:
        features += [{"feature": "nat", "status": "INVESTIGATED"},
                     {"feature": "vpn", "status": "IRRELEVANT"}]
    expected = {"device": "A", "status": "INVESTIGATED", "features": features,
                "omitted_details": {"notes": 3, "refs": 5}}
    if level == 2:
        expected["omitted_features"] = {"INVESTIGATED": 1, "IRRELEVANT": 1}
    assert result["diagnostic_ledger"] == [expected, {"device": "B", "status": "PENDING"}]
