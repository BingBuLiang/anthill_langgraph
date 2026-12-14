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
async def test_missing_anchor_reports_only_the_invalid_entry(tmp_path, monkeypatch, workbench):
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

    store = SQLiteDomainStore(tmp_path / "state.sqlite3")
    wires = []

    def respond(context):
        if len(wires) == 1:
            return [(function["name"], original)]
        if len(wires) == 2:
            [feedback] = feedback_from_wire(context, wires[-1])
            assert feedback["outcome"] == "REJECTED" and "result" not in feedback
            assert feedback["reason_code"] == "INVALID_ACTION"
            [issue] = feedback["detail"]
            assert issue["field_path"] == "selected[0].anchors[0].entry"
            assert issue["actual_value"] == anchor["entry"]
            assert "MISSING" in issue["requirement"]
            for key in ("requirement", "next_step"):
                assert "null" in issue[key] and "expected_spec" in issue[key]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires, workbench_enabled=workbench)
    assert len(wires) >= 2
    with SQLiteDomainStore(tmp_path / "state.sqlite3", read_only=True).transaction(write=False) as tx:
        reply, [action] = tx.history(CASE, GDA)[0]
        assert loads(reply["tool_calls"][0]["function"]["arguments"]) == original
        assert action["outcome"] == "REJECTED" and "result" not in action
        assert not any(e["kind"] == "result_proposed" for e in tx.diagnosis_events(CASE))
        assert tx.get(CASE).diagnosis_result is None

def test_only_requirements_for_selected_anchor_type_are_reported():
    deposit = {
        "kind": "CONCLUDE", "summary": "Check the selected anchor.",
        "basis": ["span:example"], "explained_symptoms": [
            {"symptom": "symptom-1", "explanation": "State change.", "hypotheses": ["hyp:target@1"]},
        ],
        "selected": [{
            "hypothesis": "hyp:target@1", "reports": ["m:independent"], "anchors": [{
                "kind": "CONFIGURATION", "device": "EXAMPLE", "object": "global",
                "entry": "existing command", "evidence": "span:example", "fault_kind": "MISSING",
            }],
        }],
    }
    schema = TERMINAL_PROPOSAL.json_schema()

    def feedback():
        with pytest.raises(ValidationError) as rejected:
            TERMINAL_PROPOSAL.validate_python(deposit)
        return {r["field_path"]: r for r in validation_detail(rejected.value, schema, redact_unknown=True)}

    prefix = "selected[0].anchors[0]."
    both = feedback()
    assert set(both) == {prefix + "entry", prefix + "expected_spec"}
    assert both[prefix + "entry"]["actual_value"] == "existing command"
    assert both[prefix + "expected_spec"]["actual_value"] == "<omitted>"
    anchor = deposit["selected"][0]["anchors"][0]
    anchor["kind"] = "NON_CONFIGURATION"
    wrong_kind = feedback()
    assert set(wrong_kind) == {prefix + "fault_kind"}
    assert wrong_kind[prefix + "fault_kind"]["actual_value"] == "MISSING"
    anchor.pop("fault_kind")
    assert TERMINAL_PROPOSAL.validate_python(deposit).kind == "CONCLUDE"
    deposit["kind"] = "unsupported"
    wrong_action = feedback()
    assert set(wrong_action) == {"kind"} and wrong_action["kind"]["actual_value"] == "unsupported"
