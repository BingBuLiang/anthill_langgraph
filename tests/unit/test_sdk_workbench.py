"""Workbench material projection is distinct from SDK delivery authority."""

import json

from anthill.workbench.projection import project_request, project_workbench


def test_current_workbench_keeps_evidence_identity_without_archive_payload():
    projected = project_workbench({
        "evidence_lineage": "private",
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


def test_partial_and_folded_streams_and_route_context():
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
        "id": "topology:edge:1",
        "relation_type": "ROUTE_NEXT_HOP",
        "target_object": {
            "observer": "R",
            "prefix": "::/0",
            "out_interface": "eth0",
            "next_hop": "fe80::1",
            "routing_context": "blue",
        },
        "resolution": "UNRESOLVED",
        "version_ref": "edge@1",
        "source_captures": ["obs:1"],
    }
    payload = {
        "context": {"observation_summary": [raw], "topology": {"edges": [route]}},
        "evidence_working_set": [
            {
                "observation_id": "obs:1",
                "stream": "stdout",
                "start_byte": 3,
                "end_byte": 6,
                "text": "abc",
                "receipt_id": "hidden",
                "evidence_ref": "span:1",
            }
        ],
    }
    wire = project_request([{"role": "user"}], payload)[0]["content"]
    assert (
        "hidden" not in wire
        and "observation_summary" not in wire
        and "evidence_working_set" not in wire
    )
    view = json.loads(wire)["context"]
    [item] = view["materials"]
    assert item["streams"]["stderr"]["availability"] == "RETRIEVABLE"
    assert item["streams"]["stdout"]["coverage"] == "PARTIAL"
    [edge] = view["topology"]["edges"]
    assert (edge["source"], edge["egress"], edge["routing_context"]) == ("R", "eth0", "blue")
    assert edge["destination_prefix"] == "::/0" and edge["next_hop"] == "fe80::1"
    assert edge["resolution"] == "UNRESOLVED" and edge["version_ref"] == "edge@1"
