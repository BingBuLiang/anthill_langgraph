"""The real SDK wire retains paired exchanges, without repeating resident raw text."""

import json

import pytest
from test_p2_material_visibility import MARKER, READ, READ_POLICY, Replay
from test_runtime_evaluation import CASE, WAIT, diagnose, feedback_from_wire

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.network.capabilities import CapabilityRegistry


@pytest.mark.parametrize("workbench", [True, False])
async def test_history_delivery_and_safe_span_guidance(tmp_path, monkeypatch, workbench):
    replay = Replay()
    store = SQLiteDomainStore(tmp_path / "native-history.sqlite3")
    wires = []
    pin = None

    def respond(ctx):
        nonlocal pin
        body = wires[-1]
        history = body["messages"][1:-1]
        if len(wires) == 1:
            assert not history
            return [READ]
        assert [message["role"] for message in history[:2]] == ["assistant", "tool"]
        calls = [call for message in history if message["role"] == "assistant"
                 for call in message.get("tool_calls", ())]
        results = [message for message in history if message["role"] == "tool"]
        assert [call["id"] for call in calls] == [event["tool_call_id"] for event in results]
        if len(wires) == 2:
            assert json.loads(calls[0]["function"]["arguments"]) == READ[1]
            assert calls[0]["function"]["name"] == "read_cli"
            assert sum((message.get("content") or "").count(MARKER) for message in body["messages"]) == 1
            read = feedback_from_wire(ctx, body)[0]["result"]
            pin = read["material_ref"]
            assert pin in ctx["workbench"]["material_refs"]
            if workbench:
                assert read["text_in_workbench"] and "text" not in read
                assert ctx["workbench"]["evidence_working_set"][0]["evidence_ref"] == pin
            else:
                assert MARKER in read["text"]
            return [("inspect_evidence", {"ref": pin}),
                    ("inspect_evidence", {"ref": "span:does-not-exist"})]
        if len(wires) == 3:
            errors = feedback_from_wire(ctx, body)
            assert len(errors) == 2
            for error in errors:
                assert error["reason_code"] == "EXCERPT_REQUIRES_AUTHORIZED_ARCHIVE"
                assert "restore_evidence" in error["guidance"] and "observation_id" in error["guidance"]
                assert pin not in error["guidance"] and "does-not-exist" not in error["guidance"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, environment=replay.environment(),
                   host_policy=READ_POLICY, capabilities=CapabilityRegistry(()),
                   allow_model_raw_output=True, workbench_enabled=workbench)
    assert replay.reads == 1 and len(wires) >= 3 and pin
    with store.transaction(write=False) as tx:
        delivered = [entry for entry in tx.diagnosis_events(CASE) if entry["kind"] == "material_delivered"]
        assert any(pin in entry.get("raw_spans", ()) for entry in delivered)
