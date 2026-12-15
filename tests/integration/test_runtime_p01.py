"""A single production Case/SDK path for scope, evidence and versioned handoff regressions."""


import pytest
from test_runtime_evaluation import (
    CASE,
    GDA,
    diagnose,
)

from anthill.host.resources import BudgetResource
from anthill.case.records import CaseStatus
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

SCOPING = "diagnosis.scoping"
HANDOFF = ("handoff", {"receiver": GDA, "content": "Continue the investigation."})


@pytest.mark.parametrize("finish_reason", ["stop", "length", "content_filter", "function_call"])
async def test_incomplete_tool_response_is_never_executed(tmp_path, monkeypatch, finish_reason):
    store = SQLiteDomainStore(tmp_path / "incomplete.db")

    def wire_reply(ctx, payload):
        [choice] = payload["choices"]
        choice["finish_reason"] = finish_reason
        if finish_reason == "stop":
            choice["message"] = {"role": "assistant", "content": "I have handed over."}

    result, wires = await diagnose(
        store,
        monkeypatch,
        lambda ctx: [HANDOFF],
        root=SCOPING,
        wire_reply=wire_reply,
    )
    assert result.status == CaseStatus.STOPPED
    expected_calls = {"stop": 4, "length": 2}.get(finish_reason, 1)
    if finish_reason == "stop":
        assert [w["handoff"]["attempt"] for w in wires[1:]] == [1, 2, 3]
        assert result.termination["reason_code"] == "HANDOFF_ATTEMPTS_EXHAUSTED"
    assert len(wires) == expected_calls
    with store.transaction(write=False) as tx:
        assert tx.handoff_count(CASE) == 0 and len(tx.instances(CASE)) == 1
        assert not [e for e in tx.diagnosis_events(CASE) if e["kind"] == "action"]
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == expected_calls
