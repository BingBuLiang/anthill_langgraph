"""Workbench material projection is distinct from SDK delivery authority."""

from anthill.workbench.projection import project_workbench


def test_current_workbench_keeps_evidence_identity_without_archive_payload():
    projected = project_workbench({
        "observation_summary": [{"observation_id": "o:1", "epochs": {"state": "private"}}],
        "evidence_summary": [
            {"observation_id": "o:1", "evidence_id": "raw:1", "subject_key": "s:1"},
            {"observation_id": "o:1", "evidence_id": "derived:1", "subject_key": "s:2"},
        ],
    })
    assert "evidence_lineage" not in projected and "private" not in str(projected)
    [source] = projected["observation_summary"]
    assert "epochs" not in source
    assert [row["evidence_id"] for row in projected["evidence_summary"]] == ["raw:1", "derived:1"]
    assert all("fact" not in row for row in projected["evidence_summary"])


def test_current_projection_keeps_stream_locators_and_route_context_without_minting_a_span():
    raw = {
        "observation_id": "obs:1",
        "device": "R",
        "command": "read",
        "raw_output_refs": [
            {"stream": stream, "captured_bytes": 8, "digest": "hidden", "capture_complete": True}
            for stream in ("stdout", "stderr")
        ],
    }
    route = {
        "id": "e1", "source": "R", "target": "peer", "relation": "route_via",
        "properties": {"prefix": "::/0", "egress": "eth0", "context": "blue"},
        "supports": [{"sources": ["span:1"], "basis": "unresolved"}],
    }
    view = project_workbench({"observation_summary": [raw], "topology": {"edges": [route]}})
    [source] = view["observation_summary"]
    assert source["observation_id"] == "obs:1"
    assert [row["stream"] for row in source["raw_output_refs"]] == ["stdout", "stderr"]
    assert "evidence_working_set" not in view and "materials" not in view
    assert view["topology"]["edges"] == [route]
