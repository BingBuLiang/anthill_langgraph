"""Render the committed node and relation types without inventing causal links."""

from xml.etree import ElementTree

from anthill.infrastructure.diagnosis_graph_svg import render_svg
from anthill.infrastructure.diagnosis_graph_svg import cognition_svg_view


def test_svg_keeps_graph_types_and_escapes_evidence_labels():
    snapshot = {
        "case_id": "case:render",
        "status": "ABSTAINED",
        "task_scope": {"readable_devices": ["CE"]},
        "diagnosis_result": {"proposal": {"unresolved": ["The peer path remains unknown."]}},
        "material_locators": {"ev:1": {"observation_id": "obs:1"}},
        "cognition_graph": {
            "nodes": [
                {"kind": "evidence", "ref": "ev:1"},
                {"kind": "claim", "ref": "claim:1", "statement": "VLAN <状态> & archive"},
                {"kind": "hypothesis", "ref": "hyp:1", "mechanism": "Candidate mechanism"},
            ],
            "relations": [
                {"source": {"ref": "ev:1"}, "target": {"ref": "claim:1"}, "relation": "SUPPORTS"},
                {"source": {"ref": "topology:node:CE"}, "target": {"ref": "hyp:1"},
                 "relation": "GROUNDS"},
            ],
        },
    }
    view = cognition_svg_view(snapshot)
    assert [row["role"] for row in view["nodes"]] == ["EVIDENCE", "CLAIM", "HYPOTHESIS"]
    assert [row["relation"] for row in view["edges"]] == ["SUPPORTS"]
    svg = render_svg(view)
    root = ElementTree.fromstring(svg)
    assert "VLAN <状态> & archive" in " ".join(root.itertext())
    assert "topology:node:CE" in svg
    assert "CAUSES" not in svg


def test_empty_terminal_graph_is_valid_svg():
    view = cognition_svg_view({
        "case_id": "case:empty", "status": "ABSTAINED", "task_scope": {},
        "material_locators": {}, "cognition_graph": {"nodes": [], "relations": []},
    })
    root = ElementTree.fromstring(render_svg(view))
    assert "ABSTAINED" in " ".join(root.itertext())
