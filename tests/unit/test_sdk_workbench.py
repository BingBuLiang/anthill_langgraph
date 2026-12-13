import json

from anthill.workbench.projection import project_request


def test_current_report_and_handoff_survive_history_selection_once():
    report = {
        "report_ref": "REPORT:1",
        "target_version": 1,
        "status": "SUPPORTED",
        "rationale": "independent reason",
    }
    handoff = {
        "primitive": "HANDOFF",
        "message_id": "communication:1",
        "payload": {"limitations": ["source unavailable"]},
    }
    current = {
        "context_pack": {"verification_reports": [report], "initial_handoff": handoff},
        "feedback": report,
    }
    assistant = {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "v",
                "function": {
                    "name": "verify",
                    "arguments": '{"purpose":"challenge"}',
                },
            }
        ],
    }
    tool = {
        "role": "tool",
        "tool_call_id": "v",
        "content": json.dumps(
            {
                "verification_feedback": report,
                "handoff": handoff,
                "executed": True,
            }
        ),
    }
    for prefix in ([], [assistant, tool]):
        messages = project_request([*prefix, {"role": "user"}], current)
        wire = json.dumps(messages)
        assert wire.count("independent reason") == wire.count("source unavailable") == 1
        if prefix:
            assert messages[0] == assistant
            result = json.loads(messages[1]["content"])
            assert (
                result["executed"] and result["verification_feedback"]["report_ref"] == "REPORT:1"
            )
            assert "rationale" not in result["verification_feedback"]
    assert current["feedback"] == report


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


def test_delivery_cannot_reuse_proof_for_modified_public_content():
    import pytest

    from anthill.contracts.errors import ContractViolation
    from anthill.host.structured import ModelDelivery

    delivery = ModelDelivery("diagnosis.general", "turn", lambda *_: None)
    host = {
        "context_pack": {},
        "evidence_working_set": [
            {
                "observation_id": "obs:x",
                "receipt_id": "private",
                "stream": "stdout",
                "start_byte": 0,
                "end_byte": 3,
                "text": "abc",
            }
        ],
    }
    messages = delivery.bind_projection([{"role": "user"}], host, ())
    assert "private" not in messages[-1]["content"]
    assert delivery.current_material(messages) == (host, ())
    messages[-1]["content"] = messages[-1]["content"].replace("abc", "xyz")
    with pytest.raises(ContractViolation, match="MODEL_WIRE_HISTORY_CHANGED"):
        delivery.current_material(messages)
