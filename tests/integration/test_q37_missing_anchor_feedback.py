"""Replay the archived Q37 CONCLUDE through the native SDK and inspect actual tool feedback."""

from json import loads
import os
from pathlib import Path
import sqlite3

import pytest
from pydantic import ValidationError

from anthill.case.decision import TERMINAL_PROPOSAL
from anthill.host.validation import validation_detail
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

from test_runtime_evaluation import CASE, GDA, WAIT, diagnose, feedback_from_wire


@pytest.mark.parametrize("workbench", [False, True])
async def test_archived_anchor_wire_is_not_accepted_as_a_location(tmp_path, monkeypatch, workbench):
    trace = os.environ.get("ANTHILL_Q37_ANCHOR_TRACE")
    if not trace:
        pytest.skip("Set ANTHILL_Q37_ANCHOR_TRACE to replay the archived Q37 proposal.")
    archive = (Path(trace) / "state.sqlite3").resolve()
    with sqlite3.connect(archive.as_uri() + "?mode=ro&immutable=1", uri=True) as db:
        actor, reply = db.execute("""
            SELECT actor, reply FROM model_turns WHERE reply IS NOT NULL
            ORDER BY rowid LIMIT 1 OFFSET 35
        """).fetchone()
        reports = {
            ref: mid for mid, pins in db.execute("SELECT message_id, pins FROM messages WHERE primitive='REPORT'")
            for ref in loads(pins) if ref.startswith("v:")
        }
    [call] = loads(reply)["tool_calls"]
    function = call["function"]
    original = loads(function["arguments"])
    assert actor == GDA and function["name"] == "propose_result" and original["kind"] == "CONCLUDE"
    for selected in original["selected"]:
        selected["reports"] = list(dict.fromkeys(reports[ref] for ref in selected.pop("evaluations")))
    anchor = original["selected"][0]["anchors"][0]
    assert (anchor["kind"], anchor["fault_kind"]) == ("CONFIGURATION", "MISSING")
    assert anchor["entry"] == "rule name to_internet" and anchor["expected_spec"]

    from test_q1_result_contract import _archived_save_args, _flatten_archived_result
    _flatten_archived_result(original)
    original = _archived_save_args(original)
    assert original["anchors"] == [anchor] and "locations" not in original
    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    wires = []

    def respond(context):
        if len(wires) == 1:
            return [("save_diagnosis", original)]
        if len(wires) == 2:
            [feedback] = feedback_from_wire(context, wires[-1])
            assert feedback["outcome"] == "REJECTED" and feedback["result"]["status"] == "REJECTED"
            assert "result" not in feedback["result"]
            assert feedback["reason_code"] == "INVALID_ACTION"
            paths = {item["field_path"] for item in feedback["detail"]}
            assert "locations" in paths
            assert "selected[0].anchors[0].entry" not in paths
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench)
    assert len(wires) >= 2
    with SQLiteDomainStore(tmp_path / "state.sqlite3", read_only=True).transaction(write=False) as tx:
        reply, [action] = tx.history(CASE, GDA)[0]
        assert loads(reply["tool_calls"][0]["function"]["arguments"]) == original
        assert action["outcome"] == "REJECTED" and action["result"]["status"] == "REJECTED"
        assert "result" not in action["result"]
        assert not any(e["kind"] == "result_proposed" for e in tx.diagnosis_events(CASE))
        assert tx.get(CASE).diagnosis_result is None

def test_location_feedback_names_the_invalid_field_without_configuration_rules():
    location = {
        "device": "EXAMPLE", "object": "global but not a configuration command",
        "fault_kind": "MISSING", "references": ["span:example"],
    }
    deposit = {
        "kind": "CONCLUDE", "summary": "Check the selected location.",
        "basis": ["span:example"], "explained_symptoms": [
            {"symptom": "symptom-1", "explanation": "State change."},
        ],
        "hypothesis": "hyp:target@1", "reports": ["m:independent"], "locations": [location],
    }
    schema = TERMINAL_PROPOSAL.json_schema()

    def feedback():
        with pytest.raises(ValidationError) as rejected:
            TERMINAL_PROPOSAL.validate_python(deposit)
        return {r["field_path"]: r for r in validation_detail(rejected.value, schema, redact_unknown=True)}

    assert TERMINAL_PROPOSAL.validate_python(deposit).kind == "CONCLUDE"
    location["references"] = []
    assert set(feedback()) == {"locations[0].references"}
    location["references"] = ["span:example"]
    location["fault_kind"] = "unsupported"
    assert set(feedback()) == {"locations[0].fault_kind"}
    location["fault_kind"] = "MISSING"
    deposit["kind"] = "unsupported"
    assert set(feedback()) == {"kind"}
