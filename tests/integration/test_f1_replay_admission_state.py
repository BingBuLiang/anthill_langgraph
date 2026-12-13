"""Check that a forged span leaves the new cognition journal and material untouched."""

import json
import sqlite3

from test_runtime_p01 import READ_ROUTE, SCOPING, completion, events, run_case, tools_reply

from anthill.case.records import CaseStatus
from anthill.host.resources import BudgetResource


async def test_rejected_span_does_not_commit_domain_delta(tmp_path, monkeypatch):
    snapshots = []
    payloads = []
    tables = ("cases", "scopes", "topology_nodes", "topology_edges", "observations",
              "evidence", "topology_nodes", "topology_edges", "evidence_spans")

    def snapshot():
        with sqlite3.connect(tmp_path / "p01.db") as connection:
            return {table: sorted(connection.execute(f"SELECT * FROM {table}"))
                    for table in tables}

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payloads.append(json.loads(wire["messages"][-1]["content"]))
        if len(payloads) == 1:
            snapshots.append(snapshot())
            return tools_reply("hypothesize", {"hypotheses": [
                {"mechanism": "A local interface setting might suppress the route.",
                 "rationale": "Inspect the local route.", "fault_targets": ["CE"]},
                {"mechanism": "A different setting might suppress the route.",
                 "rationale": "Test an uncommitted reference.", "fault_targets": ["CE"],
                 "grounds": ["span:synthetic-not-committed"]},
            ]})
        if len(payloads) == 2:
            snapshots.append(snapshot())
            return tools_reply("read_network", READ_ROUTE)
        return tools_reply("abstain", {"reason": "The new read confirms only the local route."})

    result, store = await run_case(tmp_path, monkeypatch, provider)
    assert result.status is CaseStatus.ABSTAINED
    assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
    assert not events(result, "cognition_committed") and not result.context_pack.cognition_graph["nodes"]
    [rejected] = events(result, "diagnosis_turn_rejected")
    issue = rejected["admission_issue"]
    assert issue["code"] == "EVIDENCE_SPAN_NOT_FOUND" and not issue["committed"]
    assert issue["field_path"] == "hypotheses[1].basis_refs[0]"
    assert issue["invalid_refs"] == ["span:synthetic-not-committed"]
    feedback = payloads[1]["admission_feedback"]
    assert {key: feedback[key] for key in issue} == issue
    assert not feedback["committed_hypothesis_refs"]
    with store.transaction(write=False) as tx:
        [observation] = tx.observations(result.case_id)
        assert observation.operation == "READ_BGP_ROUTE"
        _, budget = tx.budget(result.case_id, "VERIFICATION")
        assert budget.used[BudgetResource.NETWORK_READ] == 1
        assert not budget.reservations
        assert [row["payload"] for row in tx.diagnosis_events(result.case_id)
                if row["kind"] == "diagnosis_turn_rejected"] == [rejected]
