"""Use both Q37 SDK prefixes and the real archive/receipt/decision path."""

import json
from argparse import Namespace
from pathlib import Path

import pytest

from anthill.case.diagnosis_trace import recover_diagnosis_trace
from anthill.case.sqlite_store import SQLiteDomainStore


ROOT = Path(__file__).resolve().parents[2]
CLIENT = "EMPLOYEE_WIFI_CLIENT02"


@pytest.mark.parametrize(("run_id", "prefix", "old_rejections"), [
    ("20261209-100302-Q37", 15, 5),
    ("20261209-101038-Q37", 20, 6),
])
@pytest.mark.parametrize("decision", ["partial", "abstain"])
async def test_q37_stalled_prefix_can_submit_a_grounded_response(
    run_id, prefix, old_rejections, decision, tmp_path, monkeypatch,
):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    from ctbench_p2_inputs import sdk_record, user_payload
    from run_p3_stabilization_replay import replay

    archive = ROOT / ".anthill/ctbench" / run_id
    if not (archive / "state.sqlite3").is_file():
        pytest.skip(f"Historical SDK, SQLite and raw archive for {run_id} required")
    original = json.loads((archive / f"{run_id}.json").read_text())
    assert original["status"] == "STOPPED"
    assert original["diagnosis_result"] is None
    assert original["termination"]["trigger"] == "NO_PROGRESS"
    assert original["termination"]["stop_code"] == "DIAGNOSIS_ADMISSION_RETRY_EXHAUSTED"
    assert original["termination"]["interaction_error"] == "PARTIAL_SUBSTANTIVE_BASIS_REQUIRED"
    rejected = [event for event in original["diagnosis_trace"] if event["kind"] == "diagnosis_turn_rejected"]
    assert len(rejected) == old_rejections
    historical = sdk_record(archive, prefix + 1, "request")["body"]
    assert {tool["function"]["name"] for tool in historical["tools"]} == {"respond"}
    original_payload = user_payload(historical)
    assert not original_payload.get("evidence_working_set")
    assert not original_payload["context_pack"].get("retained_spans")
    assert not original_payload["context_pack"].get("epistemic_state", {}).get("hypotheses")

    def continuation(wire, turn):
        payload = user_payload(wire)
        assert payload["required_stop"] == "NO_PROGRESS"
        assert "respond" in payload["available_tools"]
        assert set(payload["available_tools"]) <= {"look", "respond"}
        assert not payload["context_pack"].get("epistemic_state", {}).get("hypotheses")
        if decision == "abstain":
            return [("respond", {
                "decision": "abstain", "summary": "The captures do not establish a fault mechanism.",
                "unresolved": ["Actual forwarding and the downstream cause remain unverified."],
            })]
        [route] = [row for row in payload["evidence_working_set"]
                   if row["device"] == CLIENT and row.get("command") == "ip route"]
        assert "default via 10.1.110.254 dev eth0" in route["text"]
        fields = {
            "decision": "partial",
            "summary": "The captured client routing table lists a default route via 10.1.110.254 on eth0. "
                       "A missing default entry in that table cannot explain its state at collection time.",
            "unresolved": ["Whether the gateway forwards this traffic remains unverified."],
            "basis": [route["evidence_ref"]],
        }
        if turn == 1:
            return [("respond", {**fields, "basis": [f"ev:{route['observation_id']}:raw-cli"]})]
        if turn == 2:
            issue = payload["admission_feedback"]
            assert issue["code"] == "EVIDENCE_QUOTE_REQUIRED"
            assert "abstain" in issue["resubmission"]
            assert "observe" not in issue["resubmission"]
            [look] = [tool["function"] for tool in wire["tools"] if tool["function"]["name"] == "look"]
            restore = look["parameters"]["properties"]["request"]
            assert restore["properties"]["operation"]["const"] == "restore"
            assert restore["properties"]["byte_range"]["type"] == "array"
            assert set(restore["required"]) == {"operation", "observation_ids", "stream", "byte_range"}
            return [("look", {"request": {
                "operation": "restore", "observation_ids": [route["observation_id"]], "stream": "stdout",
                "byte_range": [route["start_byte"], route["end_byte"]],
            }})]
        return [("respond", fields)]

    directory = tmp_path / "replay"
    result = await replay(Namespace(
        archive=archive, run_dir=directory,
        model=sdk_record(archive, prefix, "request")["body"]["model"],
        stop_after=prefix, continuation=continuation, disable_query_reuse=False,
        capture_root=ROOT / "CTBench_question/37",
    ))
    assert result.diagnostic_decision == decision
    assert result.termination["trigger"] == "NO_PROGRESS"
    assert result.termination["terminal_response"] == "accepted"
    assert result.diagnosis_result.proposal.selected_hypotheses == ()
    assert not any(event["kind"] == "verification_started" for event in result.diagnosis_trace)
    assert result.termination["verification_budget_used"]["NETWORK_READ"] == (
        original["termination"]["verification_budget_used"]["NETWORK_READ"]
    )
    recovered = recover_diagnosis_trace(SQLiteDomainStore(directory / "state.sqlite3"), result.case_id)
    assert recovered["diagnosis_result"] == result.diagnosis_result.model_dump(mode="json")
    if decision == "partial":
        [binding] = result.diagnosis_result.basis_bindings
        [source] = binding.sources
        assert source.span is not None and source.citation_receipt_ids
        assert source.span.retained_by.startswith("diagnosis.general:")
