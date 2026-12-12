"""Assignment granularity regressions through native SDK, Host, and SQLite."""

import json
from asyncio import CancelledError
from hashlib import sha256

import httpx
import pytest
from test_runtime_p01 import SCOPING, completion, events, run_case, tools_reply

from gda_fixtures import material_index, sdk_feedback

from anthill.diagnosis.agents.workbench import material_ranges
from anthill.case.sqlite_store import SQLiteDomainStore
from anthill.contracts.enums import BudgetResource, CaseStatus

CLI = {"device": "CE", "command": "show interface brief", "purpose": "Inspect local interfaces"}
HYPOTHESIS = {
    "ref": "local:h",
    "mechanism": "Interface state may explain the symptom",
    "rationale": "Check the local path first",
}


def verification_report(payload, window, judgment, rationale, gap=None):
    assert window in material_ranges(payload)
    return tools_reply("report", {
        "status": judgment, "rationale": rationale,
        "basis_refs": [window["source_ref"]],
        "unresolved": [gap] if gap else [],
    })






async def test_terminal_abstain_preserves_explicit_unresolved_condition(tmp_path, monkeypatch):
    unresolved = "The local interface state remains unknown."

    def provider(request):
        wire = json.loads(request.content)
        if "tools" not in wire:
            return completion(content=SCOPING)
        payload = json.loads(wire["messages"][-1]["content"])
        if not payload["committed_hypothesis_refs"]:
            return tools_reply("propose_hypotheses", {"hypotheses": [HYPOTHESIS]})
        assert payload["final_turn"]
        return tools_reply("abstain", {"reason": "A material condition is unknown.", "unresolved": [unresolved]})

    result, _ = await run_case(tmp_path, monkeypatch, provider, quotas={BudgetResource.LLM_CALL: 3})
    assert result.status is CaseStatus.ABSTAINED, result.diagnosis_trace[-5:]
    [stop] = events(result, "diagnosis_stopped")
    assert stop["terminal_action"] == "ABSTAIN"
    assert result.diagnosis_result.proposal.limitations == (unresolved,)
    assert stop["terminal_response"] == "accepted"
