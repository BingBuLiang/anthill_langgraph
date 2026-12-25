"""Offline SDK requests for task-scoped GDA and Scoping advisories."""

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_host_read_loop import window
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_scoping_handoff import PARTIAL, SCOPE
from test_verifier_pos_wink import _has_wink

from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CAPTURES = {"EXAMPLE": {"ip addr": "client\n" + "x" * 8200 + "\nnext\n", "ip route": "route\n"}}


@pytest.mark.parametrize("role", [SCOPE, GDA])
@pytest.mark.parametrize("mode", ["assist", "off"])
async def test_mixed_repeat_then_new_material(tmp_path, monkeypatch, role, mode):
    store = SQLiteDomainStore(tmp_path / "case.db")
    pair = [window(1, 1), read("ip route")]
    steps = iter([[read("ip addr")], pair, pair, [window(3, 3)], [WAIT]])
    contexts = []

    def respond(ctx):
        if ctx.get("handoff"):
            assert not _has_wink(ctx)
            return [PARTIAL]
        if ctx["capability"] != role:
            assert not _has_wink(ctx)
            return [WAIT]
        contexts.append(ctx)
        return next(steps, [WAIT])

    await run_captures(store, monkeypatch, respond, CAPTURES, root=role, pos_wink=mode)
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    shown = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    assert shown == ([4] if mode == "assist" else [])
    delivered = [e for e in log if e.get("pos_wink_delivered")]
    assert len(delivered) == len(shown)
    assert any(e.get("name") == "read_observation" and e.get("result", {}).get("text")
               == "next\n" for e in log if e["kind"] == "action")
    if mode == "off":
        assert not any("pos_wink" in e for e in log)
        return
    [mark] = [e["pos_wink"] for e in log if e.get("pos_wink", {}).get("attempted")]
    assert mark["trigger"] == "short_repeat"
    assert mark["precision"] == ("topology" if role == SCOPE else "diagnostic_task")
    wire = contexts[3]
    tip = (wire.get("pos_wink", {}).get("guidance")
           or wire["repetition_feedback"]["investigation_guidance"])
    assert ("topology" if role == SCOPE else "hypothesis") in tip
    assert "report" not in tip


async def test_required_handoff_preempts_reminder(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "case.db")
    steps = iter([[read("ip addr")], [window(1, 1)], [window(1, 1)]])

    def respond(ctx):
        assert not _has_wink(ctx)
        if ctx.get("handoff"):
            return [PARTIAL]
        return next(steps, [WAIT])

    _, wires, _ = await run_captures(
        store, monkeypatch, respond, CAPTURES, root=SCOPE, pos_wink="assist",
        quotas={BudgetResource.LLM_CALL: 9, BudgetResource.LLM_REGULAR_CALL: 3},
    )
    assert wires[3]["handoff"]


async def test_delegated_scoping_answers_only_its_request(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "case.db")
    contexts = []

    def respond(ctx):
        if ctx["capability"] == GDA:
            assert not _has_wink(ctx)
            if not contexts:
                return [("request", {"receiver": SCOPE, "instruction": "核实相邻链路。"}), WAIT]
            return [WAIT]
        contexts.append(ctx)
        if len(contexts) == 1:
            return [read("ip addr")]
        if len(contexts) in (2, 3):
            return [window(1, 1)]
        if len(contexts) == 4:
            return [("report", {"request_id": ctx["inbound"][0], "reason": "未确认链路。"}), WAIT]
        return [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURES, pos_wink="assist")
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [4]
    tip = (contexts[3].get("pos_wink", {}).get("guidance")
           or contexts[3]["repetition_feedback"]["investigation_guidance"])
    assert "报告" in tip and "交接" not in tip
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert any(e.get("name") == "report" and e.get("outcome") == "ACCEPTED" for e in log)


@pytest.mark.parametrize("role", [SCOPE, GDA, HVA])
@pytest.mark.parametrize("revisit", [True, False])
async def test_short_pos_history_without_identical_batches(tmp_path, monkeypatch, role, revisit):
    """Only a return to a previous range should prompt an early intervention."""
    store = SQLiteDomainStore(tmp_path / "case.db")
    captures = {"EXAMPLE": {"ip addr": "a\nb\nc\n", "ip route": "route\n"}}
    last = window(1, 1) if revisit else window(3, 3)
    steps = iter([[read("ip addr")], [window(1, 1)], [read("ip route")],
                  [window(2, 2)], [last]])
    contexts = []

    def respond(ctx):
        if ctx.get("handoff"):
            return [PARTIAL]
        if ctx["capability"] != role:
            if role == HVA:
                if not ctx["projection"].get("diagnostic_hypotheses"):
                    return [hypotheses(1)]
                if not contexts:
                    return [request("H1", "Check the route."), WAIT]
            return [WAIT]
        contexts.append(ctx)
        if role == HVA and len(contexts) == 6:
            return [inconclusive(ctx["inbound"][0], "Still missing a route."), WAIT]
        return next(steps, [WAIT])

    await run_captures(store, monkeypatch, respond, captures,
                       root=GDA if role == HVA else role, pos_wink="assist")
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    if not revisit:
        assert not any(_has_wink(ctx) for ctx in contexts)
        assert not any(e.get("pos_wink_delivered") for e in log)
        assert any(e.get("pos_wink", {}).get("suppressed") == "NEW_READ_TARGET" for e in log)
        return
    [event] = [e for e in log if e.get("pos_wink_delivered")]
    [mark] = [e["pos_wink"] for e in log
              if e["kind"] == "invoked" and e["turn"] == event["turn"]]
    assert mark["valid"] == 3 and mark["h"] == 0 and mark["window_kind"] == "early"
    assert mark["trigger"] == "Static" and "unscoreable" not in mark
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [6]
