"""Corrections through serialized SDK requests, durable turns and real role menus."""

import json

import pytest
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive

from anthill.host.history import SCOPING
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


@pytest.mark.parametrize("role", [SCOPING, HVA])
@pytest.mark.parametrize("wait_first", [False, True])
async def test_correct_report_before_suspending(tmp_path, monkeypatch, role, wait_first):
    store = SQLiteDomainStore(tmp_path / "report.db")
    wires = []
    replies = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            if len(wires) == 1 and role == HVA:
                return [hypotheses(1)]
            if len(wires) == (2 if role == HVA else 1):
                ask = request("H1", "Verify") if role == HVA else (
                    "request", {"receiver": SCOPING, "instruction": "Check link"}
                )
                return [ask, WAIT]
            return [WAIT]
        assert ctx["capability"] == role and ctx["inbound"] == ["Q1"]
        replies.append(wires[-1])
        if len(replies) == 1:
            bad = ("report", {"request_id": "Q1"})
            return [("inform", {"receiver": GDA, "note": "Checking"})] + (
                [WAIT, bad] if wait_first else [bad, WAIT]
            )
        assert len(replies) == 2
        results = [json.loads(m["content"]) for m in wires[-1]["messages"] if m["role"] == "tool"]
        error = next(r for r in results if r["name"] == "report")
        assert error["outcome"] == "REJECTED"
        assert error["reason_code"] == (
            "COVERAGE_REQUIRED" if role == HVA else "REPORT_CONTENT_REQUIRED"
        )
        good = inconclusive("Q1", "No capture") if role == HVA else (
            "report", {"request_id": "Q1", "reason": "No link data"}
        )
        return [good, WAIT]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(replies) == 2
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert [(e["request_id"], e["outcome"]) for e in log if e["kind"] == "closed"] == [
            ("Q1", "REPORTED")
        ]
        assert [e["outcome"] for e in log if e.get("name") == "inform"] == ["ACCEPTED"]


@pytest.mark.parametrize("exhausted", [True, False])
async def test_report_correction_respects_budget_and_same_batch_closure(
    tmp_path, monkeypatch, exhausted
):
    from anthill.host.budget import BudgetResource

    store = SQLiteDomainStore(tmp_path / "limit.db")
    calls = []

    def respond(ctx):
        calls.append(ctx["capability"])
        if len(calls) == 1:
            return [("request", {"receiver": SCOPING, "instruction": "Check"}), WAIT]
        if ctx["capability"] == SCOPING:
            bad = ("report", {"request_id": "Q1"})
            good = ("report", {"request_id": "Q1", "reason": "Unknown"})
            return [bad, WAIT] if exhausted else [bad, good, good, WAIT]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, quotas={BudgetResource.LLM_CALL: 2 if exhausted else 8})
    assert calls.count(SCOPING) == 1
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert [e["outcome"] for e in events if e["kind"] == "closed"] == [
            "CANCELLED" if exhausted else "REPORTED"
        ]
        if exhausted:
            assert any(e.get("reason_code") == "BUDGET_EXHAUSTED" for e in events)
