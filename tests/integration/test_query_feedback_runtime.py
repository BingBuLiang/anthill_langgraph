"""Exercise registered query feedback through the real offline Runtime."""

import json

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from test_runtime_evaluation import CASE, WAIT
from test_structural_assertions_k4 import structural_case


async def test_query_feedback_runtime_and_budget(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "query-feedback.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            return [("query_topology", {"purpose": "Inspect topology"})]
        if len(wires) == 2:
            return [("query_topology", {"purpose": "Inspect topology", "address": "bad"})]
        return [WAIT]

    await structural_case(store, monkeypatch, respond, submitted=wires)
    with store.transaction(write=False) as tx:
        events = [e for e in tx.diagnosis_events(CASE)
                  if e["kind"] == "action" and e["name"] == "query_topology"]
        used = tx.budget(CASE)[1].used[BudgetResource.EVIDENCE_ACCESS]
    assert len(events) == 2
    success, invalid = events
    assert success["feedback"] == {"status": "SUCCEEDED", "nodes": [], "edges": [], "truncated": False}
    assert len(success["runtime_facts"]["selection_version"]) == 64
    assert invalid["feedback"]["status"] == "FAILED"
    assert invalid["feedback"]["errors"][0]["path"] == "address"
    assert "runtime_facts" not in invalid
    assert used == 1
    tool_messages = [json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"]
    assert success["feedback"] in tool_messages
    assert "selection_version" not in json.dumps(tool_messages)
    invalid_messages = [json.loads(m["content"]) for m in wires[2]["messages"] if m["role"] == "tool"]
    assert invalid["feedback"] in invalid_messages
