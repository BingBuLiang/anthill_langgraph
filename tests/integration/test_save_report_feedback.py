"""Check independent-review repair hints in actual save_diagnosis tool replies."""

import pytest
from test_runtime_evaluation import FACT, GDA, HVA, INSPECT, WAIT, append_observation, diagnose
from test_save_diagnosis_interface import _request, _save

from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("explicit", [False, True])
async def test_save_distinguishes_missing_old_and_partial_review(tmp_path, monkeypatch, explicit):
    store = SQLiteDomainStore(tmp_path / "reports.db")
    targets, reports = [], []
    turn = 0

    def attempt():
        name, args = _save(targets[-1])
        if explicit:
            args["reports"] = [reports[-1] if reports else "m:not-a-report"]
        return [(name, args)]

    def respond(ctx):
        nonlocal turn
        if ctx["capability"] == HVA:
            if any("message" in event for event in ctx["events"]):
                return [INSPECT]
            return [("report", {"request_id": ctx["inbound"][0], "reviews": [{
                "target_ref": targets[-1], "coverage": "PARTIAL", "verdict": "PROVISIONAL",
                "reason": "Only the local state was observed.", "references": [FACT],
            }]}), WAIT]

        assert ctx["capability"] == GDA
        turn += 1
        rows = ctx["workbench"]["feedback"]
        reports.extend(e["message"]["message_id"] for e in ctx["events"]
                       if e.get("message", {}).get("primitive") == "REPORT")
        if turn == 1:
            append_observation(store)
            return [("record_hypotheses", {"hypotheses": [{
                "mechanism": "The forwarding state is closed.", "fault_targets": ["EXAMPLE"],
            }]}), INSPECT]
        if turn in (2, 5):
            targets.extend(rows[0]["result"]["hypotheses"])
            return attempt()
        if turn == 4:
            assert len(reports) == 1
            edit = {"ref": targets[-1], "mechanism": "A lock blocks forwarding."}
            return [("revise_hypothesis", edit)]
        if turn == 7:
            assert len(reports) == 2
            return attempt()
        if turn in (3, 6, 8):
            row = rows[0]
            assert row["outcome"] == "REJECTED" and not ctx["workbench"].get("submitted_results")
            [issue] = row["result"]["errors"]
            expected = {
                3: ("No applicable independent HVA REPORT", "wait for the REPORT"),
                6: ("different version", "current version"),
                8: ("only PARTIAL", "unresolved"),
            }
            assert all(part in issue["guidance"] for part in expected[turn]), issue
            assert issue["field"] == ("reports[0]" if explicit and turn != 8 else "reports")
            if turn != 8:
                return _request(targets[-1])
        return [WAIT]

    result, _ = await diagnose(store, monkeypatch, respond)
    assert turn >= 8 and result.diagnosis_result is None
    assert not any(event["kind"] == "result_proposed" for event in result.diagnosis_trace)
