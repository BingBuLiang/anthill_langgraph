"""Tests of display semantics using the existing terminal snapshot contract."""

import json
from xml.etree import ElementTree as ET

import pytest

from anthill.case import diagnosis_graph_export as exporter
from anthill.case.diagnosis_graph_svg import render_svg
from anthill.case.diagnosis_visualization import DiagnosisGraphSnapshot, edge, node, ref
from anthill.case.orchestration.explanation_graph import project_causal_links
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.case import CaseRecord, ReportedSymptom
from anthill.contracts.diagnosis import DiagnosisDecisionProposal, DiagnosisResult, FaultAnchor
from anthill.contracts.enums import CaseStatus, DiagnosisDecision
from anthill.contracts.explanation import (
    ExplanationEdge,
    ExplanationEdgeKind,
    ExplanationGraphSummary,
    ExplanationNode,
)
from anthill.entrypoints.cli import main

CASE = "case:visualization"
SELECTED = ("H1", "H2")


def relation(kind, source_kind, source, target_kind, target, applicability="CURRENT"):
    return ExplanationEdge(
        kind=ExplanationEdgeKind(kind),
        source_kind=source_kind,
        source=source,
        target_kind=target_kind,
        target=target,
        applicability=applicability,
    )


@pytest.fixture
def snapshot():
    nodes = (
        ExplanationNode(kind="hypothesis", id="H1", status="SUPPORTED"),
        ExplanationNode(kind="hypothesis", id="H2", status="SUPPORTED"),
        ExplanationNode(kind="hypothesis", id="H3", status="PROPOSED"),
        ExplanationNode(kind="finding", id="F1", status="TRUE"),
        ExplanationNode(kind="finding", id="F2", status="FALSE"),
        ExplanationNode(kind="evidence", id="E1", label="VRRP <状态> & archive \x01"),
        ExplanationNode(kind="evidence", id="unused"),
        ExplanationNode(kind="critical_unknown", id="CU1", status="OPEN", label="采样是否同步？"),
        ExplanationNode(kind="candidate_interpretation", id="I1", label="Archive comparison"),
        ExplanationNode(kind="candidate_interpretation", id="I2", label="Comparison context"),
        ExplanationNode(kind="goal_assessment", id="historical", status="SUPPORTED"),
        ExplanationNode(
            kind="goal_assessment",
            id="verify-mechanism",
            status="UNDETERMINED",
            label="Advertisement may be classified as self-originated and discarded",
            payload={
                "assessment": {
                    "tier": 3,
                    "causal_scope": "POSSIBLE_CAUSE",
                    "limitations": ["Receive path was outside the archive coverage."],
                },
                "hypothesis_refs": ["H1"],
            },
        ),
    )
    edges = (
        relation("SUPPORTS", "finding", "F1", "hypothesis", "H1"),
        relation("SUPPORTS", "finding", "F1", "hypothesis", "H2"),
        relation("WEAKENS", "finding", "F2", "hypothesis", "H1"),
        relation("GROUNDED_IN", "finding", "F1", "evidence", "E1"),
        relation("GROUNDED_IN", "finding", "F2", "evidence", "E1"),
        relation("DEPENDS_ON", "hypothesis", "H1", "critical_unknown", "CU1"),
        relation("INDICATES", "candidate_interpretation", "I1", "hypothesis", "H2"),
        relation("INDICATES", "goal_assessment", "historical", "hypothesis", "H2", "HISTORICAL"),
        relation(
            "DERIVED_FROM", "candidate_interpretation", "I1", "candidate_interpretation", "I2"
        ),
        relation(
            "DERIVED_FROM", "candidate_interpretation", "I2", "candidate_interpretation", "I1"
        ),
        relation("GROUNDED_IN", "finding", "F1", "evidence", "missing"),
        relation("ALTERNATIVE_TO", "hypothesis", "H3", "hypothesis", "H1"),
    )
    graph = ExplanationGraphSummary(
        case_id=CASE,
        revision=2,
        evidence_version="ev-version",
        nodes=nodes,
        edges=edges,
    )
    result = DiagnosisResult(
        case_id=CASE,
        case_revision=4,
        proposal=DiagnosisDecisionProposal(
            decision=DiagnosisDecision.CONCLUDE,
            case_revision=3,
            scope_revision=2,
            evidence_version="ev-version",
            selected_hypotheses=SELECTED,
        ),
        localization={"H1": "Vlanif120 duplicate configured IP", "H2": "Secondary finding"},
        mechanisms={"H1": "Advertisement may be classified as self-originated and discarded"},
        evidence_versions={},
    )
    return DiagnosisGraphSnapshot(
        graph=graph,
        case={
            "case_id": CASE,
            "status": CaseStatus.COMPLETED,
            "revision": 4,
            "task": {
                "goal": {
                    "symptoms": [
                        {
                            "symptom_id": "S1",
                            "description": "Reported dual master",
                            "source": "USER_REPORTED",
                        }
                    ],
                }
            },
        },
        terminal={
            "status": "COMPLETED",
            "epistemic_state": {
                "hypotheses": [
                    {"ref": "H1", "assessment": "SUPPORTED", "explanation_status": "INCOMPLETE"},
                ]
            },
            "l5_input": {
                "case_id": CASE,
                "case_revision": 4,
                "scope_revision": 2,
                "evidence_version": "ev-version",
            },
        },
        result=result,
        terminal_sequence=9,
    )


def test_explicit_causal_assessment_projection(snapshot):
    record = ExplanationNode(
        kind="assessment_record", id="a1", status="SUPPORTED",
        payload={"applicability": "CURRENT", "binding_current": True, "proposal": {"causal_link": {
            "source_ref": "H1", "target_ref": "S1", "mechanism": "packet loss",
            "basis_relations": [{"source_ref": "E1", "relation": "SUPPORTS", "explanation": "observed"}],
        }}},
    )
    graph = snapshot.graph
    symptom = ReportedSymptom(symptom_id="S1", description="Reported dual master")

    def use_assessment(assessment):
        nodes = (*graph.nodes, assessment)
        symptom_nodes, links = project_causal_links(nodes, (symptom,))
        snapshot.graph = graph.model_copy(update={
            "nodes": (*nodes, *symptom_nodes), "edges": (*graph.edges, *links),
        })

    use_assessment(record)
    view = snapshot.view("fault_causal")
    assert len(view["edges"]) == 1
    assert view["edges"][0]["relation"] == "CAUSES"
    assert view["edges"][0]["original_edge"]["mechanism"] == "packet loss"
    use_assessment(record.model_copy(update={"payload": {**record.payload, "binding_current": False}}))
    assert not snapshot.view("fault_causal")["edges"]
    use_assessment(record.model_copy(update={"payload": {**record.payload, "applicability": "HISTORICAL"}}))
    assert not snapshot.view("fault_causal")["edges"]


def test_reasoning_slice_follows_each_original_direction_and_keeps_limits(snapshot):
    original = snapshot.graph.model_dump_json()
    view = snapshot.view("diagnostic_reasoning")
    nodes = {item["id"]: item for item in view["nodes"]}
    assert "evidence:unused" not in nodes and "hypothesis:H3" in nodes
    assert list(nodes).count("evidence:E1") == 1
    assert nodes["critical_unknown:CU1"]["status"] == "OPEN"
    assert nodes["hypothesis:H2"]["details"]["result_role"] == "ACCEPTED_RCA"
    support = next(link for link in view["edges"] if link["relation"] == "SUPPORTS")
    assert support["source"] == "finding:F1"
    assert support["original_edge"]["source_kind"] == "finding"
    assert any(
        link["relation"] == "WEAKENS" and link["target"] == "hypothesis:H1"
        for link in view["edges"]
    )
    assert (
        next(link for link in view["edges"] if link["source"] == "goal_assessment:historical")[
            "status"
        ]
        == "HISTORICAL"
    )
    assert any(item["kind"] == "missing_reference" for item in view["limitations"])
    assert snapshot.graph.model_dump_json() == original
    snapshot.invalidations["E1"] = [{"reason": "Source superseded before the stop event"}]
    view = snapshot.view("diagnostic_reasoning")
    assert all(
        link["status"] == "HISTORICAL" for link in view["edges"] if link["source"] == "evidence:E1"
    )
    assert any(item["kind"] == "evidence_invalidation" for item in view["limitations"])


def test_direct_evidence_conclusion_renders_without_findings(snapshot):
    snapshot.graph = snapshot.graph.model_copy(update={
        "nodes": tuple(n for n in snapshot.graph.nodes if n.kind != "finding"),
        "edges": (
            relation("GROUNDED_IN", "hypothesis", "H1", "evidence", "E1"),
        ),
    })
    anchor = FaultAnchor(
        hypothesis_ref="H1", kind="CONFIGURATION", device="edge-b",
        localization="policy-7", evidence_ref="E1", contribution="filtering",
    )
    snapshot.result = snapshot.result.model_copy(update={
        "proposal": snapshot.result.proposal.model_copy(update={
            "selected_hypotheses": ("H1",), "anchors": (anchor,),
        }),
        "evidence_ids": ("E1",),
    })
    view = snapshot.view("diagnostic_reasoning")
    ids = {item["id"] for item in view["nodes"]}
    assert "hypothesis:H1" in ids and "evidence:E1" in ids
    assert not any(identity.startswith("finding:") for identity in ids)
    assert any(
        link["source"] == "evidence:E1" and link["target"] == "hypothesis:H1"
        for link in view["edges"]
    )


def test_causal_view_uses_reported_symptom_and_compound_scope_without_inferred_edges(snapshot):
    reasoning = snapshot.view("diagnostic_reasoning")
    causal = snapshot.view("fault_causal")
    assert reasoning["result_refs"] == causal["result_refs"]
    assert reasoning["snapshot"] == causal["snapshot"]
    assert causal["edges"] == []
    statuses = {item["id"]: item["status"] for item in causal["nodes"]}
    assert statuses["hypothesis:H1"] == "SUPPORTED"
    assert statuses["goal_assessment:verify-mechanism"] == "UNDETERMINED"
    assert statuses["reported_symptom:S1"] == "USER_REPORTED"
    assert statuses["display:causal-gap"] == "UNESTABLISHED"


def test_export_is_deterministic_ignores_judge_and_escapes_xml(snapshot):
    for view_type in exporter.VIEWS:
        expected = snapshot.view(view_type)
        svg = render_svg(expected)
        snapshot.terminal["judge"] = {"support-index-v2": 0.99}
        assert snapshot.view(view_type) == expected
        assert render_svg(snapshot.view(view_type)) == svg
        document = ET.fromstring(svg)
        if view_type == "diagnostic_reasoning":
            assert "&lt;状态&gt; &amp; archive" in svg
            assert "\x01" not in svg
            assert any("VRRP <状态> & archive" in text for text in document.itertext())


def test_version_mismatch_is_rejected(snapshot):
    snapshot.terminal["l5_input"]["evidence_version"] = "different-version"
    with pytest.raises(ValueError, match="versions differ"):
        snapshot.__post_init__()


def test_abstention_uses_reported_candidates_and_leaves_unreferenced_hypotheses_out(snapshot):
    snapshot.result = None
    snapshot.case["status"] = "ABSTAINED"
    snapshot.terminal["partial_diagnosis"] = {"candidate_hypotheses": ["H1", "missing-H"]}
    view = snapshot.view("diagnostic_reasoning")
    assert view["result_refs"]["accepted_rcas"] == []
    assert view["result_refs"]["reported_candidates"] == [
        ref("hypothesis", "H1"),
        ref("hypothesis", "missing-H"),
    ]
    ids = {item["id"] for item in view["nodes"]}
    assert "hypothesis:H1" in ids and "hypothesis:H2" not in ids
    assert "hypothesis:missing-H" not in ids
    snapshot.terminal["partial_diagnosis"] = {}
    view = snapshot.view("diagnostic_reasoning")
    assert len(view["nodes"]) == 1
    assert any(item["kind"] == "missing_anchor" for item in view["limitations"])


def test_renderer_distinguishes_explicit_causal_links_and_conditions(snapshot):
    view = snapshot.view("fault_causal")
    view["nodes"] = [
        node("fixture", "rule", "ROOT_CAUSE", "Inbound policy rejects target prefix", "SUPPORTED"),
        node("fixture", "advertised", "CONDITION", "Peer advertises target prefix", "SUPPORTED"),
        node("fixture", "and", "CONDITION", "AND · advertisement and policy apply", "SUPPORTED"),
        node("fixture", "reject", "MECHANISM", "Target route rejected", "SUPPORTED"),
        node("fixture", "rib", "STATE", "Selected route absent", "SUPPORTED"),
        node("fixture", "fallback", "CONDITION", "No alternate route", "SUPPORTED"),
        node("fixture", "forward", "STATE", "No forwarding path", "SUPPORTED"),
        node("fixture", "symptom", "SYMPTOM", "Reported client unreachable", "USER_REPORTED"),
    ]
    original = {"authority": "agent", "producer_ref": "fixture:verification"}
    view["edges"] = [
        edge(f"fixture:{source}", f"fixture:{target}", relation, status=status, original=original)
        for source, target, relation, status in (
            ("rule", "and", "REQUIRED_CONDITION", "SUPPORTED"),
            ("advertised", "and", "REQUIRED_CONDITION", "SUPPORTED"),
            ("and", "reject", "JOINTLY_CAUSES", "SUPPORTED"),
            ("reject", "rib", "CAUSES", "SUPPORTED"),
            ("rib", "forward", "CONTRIBUTES_TO", "SUPPORTED"),
            ("fallback", "forward", "REQUIRED_CONDITION", "SUPPORTED"),
            ("forward", "symptom", "CAUSES", "UNKNOWN"),
        )
    ]
    document = ET.fromstring(render_svg(view))
    arrows = {
        p.attrib["id"]: p.attrib["marker-end"]
        for p in document.iter()
        if "data-relation" in p.attrib
    }
    assert len(arrows) == 7
    for link in view["edges"]:
        expected = {
            "REQUIRED_CONDITION": "condition",
        }.get(link["relation"], "causal" if link["status"] == "SUPPORTED" else "causal_candidate")
        assert arrows[link["id"]] == f"url(#arrow-{expected})"


def test_offline_export_reads_terminal_sqlite_and_keeps_other_view_on_error(
    snapshot,
    tmp_path,
    monkeypatch,
):
    case = CaseRecord.model_validate(
        {
            "case_id": CASE,
            "task": {
                "question": "Reported dual master",
                "goal": {
                    "symptoms": [{"symptom_id": "S1", "description": "Reported dual master"}],
                },
                "readable_devices": ["device"],
                "allowed_operations": ["READ_TEST"],
            },
        }
    )
    database = tmp_path / "state.sqlite3"
    store = SQLiteDomainStore(database)
    terminal = {
        **snapshot.terminal,
        "status": "ABSTAINED",
        "partial_diagnosis": {"candidate_hypotheses": ["H1"]},
        "explanation_graph": snapshot.graph.model_dump(mode="json"),
    }
    event = {"kind": "diagnosis_stopped", "payload": terminal}
    with store.transaction() as tx:
        tx.create(case)
        running = case.advance(CaseStatus.RUNNING)
        tx.replace(running, case.revision)
        tx.replace(running.advance(CaseStatus.ABSTAINED), running.revision)
        tx.append_diagnosis_event(CASE, 1, event)
    original_database = database.read_bytes()
    assert main(["resume", "--export-graphs", "--case-id", CASE, "--state-db", str(database),
                 "--graph-dir", str(tmp_path)]) == 0
    original_renderer = exporter.render_svg

    def fail_reasoning(view):
        if view["view_type"] == "diagnostic_reasoning":
            raise ValueError("render failure")
        return original_renderer(view)

    monkeypatch.setattr(exporter, "render_svg", fail_reasoning)
    errors = exporter.export_graphs(database, CASE, tmp_path)
    assert errors == {"diagnostic_reasoning": "ValueError: render failure"}
    assert not any(tmp_path.glob("diagnostic_reasoning_graph.*"))
    assert (tmp_path / "fault_causal_graph.svg").is_file()
    manifest = json.loads((tmp_path / exporter.MANIFEST).read_text())
    assert manifest["errors"] == errors and set(manifest["exports"]) == {"fault_causal"}
    assert database.read_bytes() == original_database
