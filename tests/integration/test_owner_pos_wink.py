"""Offline SDK requests for task-scoped GDA and Scoping advisories."""

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_scoping_handoff import PARTIAL, SCOPE
from test_verifier_pos_wink import _has_wink, window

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
    assert any(
        e.get("name") == "read_observation"
        and e["feedback"].get("segments", [{}])[0].get("text") == "next\n"
        for e in log
        if e["kind"] == "action"
    )
    if mode == "off":
        assert not any("pos_wink" in e for e in log)
        return
    [mark] = [e["pos_wink"] for e in log if e.get("pos_wink", {}).get("attempted")]
    assert mark["trigger"] == "short_repeat"
    assert mark["precision"] == ("topology" if role == SCOPE else "diagnostic_task")
    wire = contexts[3]
    tip = (
        wire.get("pos_wink", {}).get("guidance")
        or wire["repetition_feedback"]["investigation_guidance"]
    )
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
        store,
        monkeypatch,
        respond,
        CAPTURES,
        root=SCOPE,
        pos_wink="assist",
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
    tip = (
        contexts[3].get("pos_wink", {}).get("guidance")
        or contexts[3]["repetition_feedback"]["investigation_guidance"]
    )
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
    steps = iter([[read("ip addr")], [window(1, 1)], [read("ip route")], [window(2, 2)], [last]])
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

    await run_captures(
        store, monkeypatch, respond, captures, root=GDA if role == HVA else role, pos_wink="assist"
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    if not revisit:
        assert not any(_has_wink(ctx) for ctx in contexts)
        assert not any(e.get("pos_wink_delivered") for e in log)
        assert any(e.get("pos_wink", {}).get("suppressed") == "NEW_READ_TARGET" for e in log)
        return
    [event] = [e for e in log if e.get("pos_wink_delivered")]
    [mark] = [e["pos_wink"] for e in log if e["kind"] == "invoked" and e["turn"] == event["turn"]]
    assert mark["valid"] == 3 and mark["h"] == 0 and mark["window_kind"] == "early"
    assert mark["trigger"] == "Static" and "unscoreable" not in mark
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [6]


@pytest.mark.parametrize("case", ["stable", "wait", "report", "reassigned", "task", "owner"])
async def test_gda_wink_with_stable_outbound(tmp_path, monkeypatch, case):
    """A real in-flight verification is not a priority message or an action by this owner."""
    from anthill.host import loop

    store = SQLiteDomainStore(tmp_path / "pending.db")
    contexts = []
    changed = []
    infer = loop._infer

    async def before_dispatch(prepared, attempt, invoke):
        if case in {"report", "reassigned", "task", "owner"} and "pos_wink" in prepared.context:
            [rid] = prepared.context["outbound"]
            with store.transaction() as tx:
                caller, callee = tx.relations(CASE)[rid]
                if case == "report":
                    sequence = tx.record(
                        CASE,
                        kind="system",
                        actor=caller,
                        reason_code="REQUEST_CLOSED",
                    )
                    tx.enqueue(CASE, caller, sequence)
                elif case == "reassigned":
                    before = tx.instances(CASE)[callee]
                    assert tx.change_status(CASE, callee, before["status"], "DONE")
                    replacement = tx.add_instance(
                        CASE,
                        before["capability"],
                        fingerprint=before["fingerprint"],
                        task_id=before["task_id"],
                        hypothesis_id=before["hypothesis_id"],
                    )
                    tx.reassign_request(CASE, rid, callee, replacement)
                    sequence = tx.record(
                        CASE,
                        kind="request_reassigned",
                        request_id=rid,
                        message_id=rid,
                        actor=replacement,
                        previous_actor=callee,
                        active_recovery=True,
                        reason_code="EXECUTION_LOOP_STALLED",
                    )
                    tx.enqueue(CASE, replacement, sequence)
                else:
                    # Simulate only the concurrent view used by the send-time advisory guard.
                    check = prepared.wink_current
                    name = "instances" if case == "task" else "execution"
                    original = getattr(type(tx), name)

                    def changed_context(latest, case_id):
                        prior = original(latest, case_id)
                        if case == "owner":
                            return callee, prior[1]
                        return {**prior, caller: {**prior[caller], "task_id": "Other task"}}

                    def guarded():
                        with monkeypatch.context() as patch:
                            patch.setattr(type(tx), name, changed_context)
                            return check()

                    prepared.wink_current = guarded
            changed.append(prepared.turn)
        return await infer(prepared, attempt, invoke)

    monkeypatch.setattr(loop, "_infer", before_dispatch)

    def respond(ctx):
        if ctx["capability"] == HVA:
            return [WAIT]
        contexts.append(ctx)
        step = len(contexts)
        if step == 1:
            return [hypotheses(1)]
        if step == 2:
            return [read("ip addr")]
        if step == 3:
            return [request("H1", "Check the route.")]
        if 4 <= step <= 6:
            assert ctx["outbound"]
        if step in {4, 5} and case != "wait":
            return [window(1, 1)]
        return [WAIT]

    await run_captures(
        store,
        monkeypatch,
        respond,
        CAPTURES,
        pos_wink="assist",
    )
    assert len(contexts) >= (4 if case == "wait" else 6)
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == (
        [6] if case == "stable" else []
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert sum(bool(e.get("pos_wink_delivered")) for e in log) == (case == "stable")
    if case not in {"stable", "wait"}:
        assert changed
        expected = {
            "report": "NEW_PENDING_INPUT",
            "reassigned": "REQUEST_SET_CHANGED",
            "task": "ACTOR_ASSIGNMENT_CHANGED",
            "owner": "OWNER_CHANGED",
        }
        assert any(
            e.get("pos_wink_suppression") == expected[case] for e in log if e.get("turn") in changed
        )


@pytest.mark.parametrize("case", ["duplicate", "new_range", "mixed", "empty"])
async def test_repeated_unchanged_evidence_wink(tmp_path, monkeypatch, case):
    store = SQLiteDomainStore(tmp_path / "evidence.db")
    contexts = []
    same = "record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]}
    change = {
        "duplicate": [same],
        "new_range": [("record_evidence", {"observation_id": "O1", "line_ranges": [[2, 2]]})],
        "mixed": [same, window(2, 2)],
        "empty": [("record_evidence", {"observation_id": "O1", "line_ranges": []})],
    }[case]
    initial = change if case == "empty" else [same]
    steps = iter([[read("ip addr")], initial, initial, change, [WAIT]])

    def respond(ctx):
        contexts.append(ctx)
        return next(steps, [WAIT])

    await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "first\nsecond\n"}}, pos_wink="assist"
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    receipts = [
        e["feedback"]["status"]
        for e in log
        if e.get("name") == "record_evidence"
        and e["kind"] == "action"
        and e["outcome"] == "EXECUTED"
    ]
    assert len(receipts) == 3
    advised = [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)]
    assert advised == ([5] if case == "duplicate" else [])
    if case == "duplicate":
        assert receipts == ["RECORDED", "UNCHANGED", "UNCHANGED"]
        [delivery] = [e for e in log if e.get("pos_wink_delivered")]
        mark = next(
            e["pos_wink"] for e in log if e["kind"] == "invoked" and e["turn"] == delivery["turn"]
        )
        assert mark["trigger"] == "repeated_unchanged_evidence"


async def test_wink_records_previous_sample_separately_from_trigger(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "samples.db")
    steps = iter([[read("ip addr")], [window(1, 1)], [window(1, 1)], [WAIT]])
    await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, pos_wink="assist"
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    marks = [e["pos_wink"] for e in log if "pos_wink" in e]
    assert marks[1]["last_sample"] == "NEW_MATERIAL"
    assert marks[3]["last_sample"] == "CONFIRMED_IDLE"
    assert marks[3]["excluded_counts"]["NEW_MATERIAL"] == 1
    assert marks[3]["valid"] == 2 and marks[3]["h"] is None
    assert "CONFIRMED_IDLE" not in marks[3]["excluded_counts"]


async def test_confirmed_reused_search_page(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "search.db")
    search = (
        "search_observations",
        {
            "observation_ids": ["O1"],
            "query": "client",
            "purpose": "Check client address.",
        },
    )
    steps = iter([[read("ip addr")], [search], [search], [WAIT]])
    _, contexts, _ = await run_captures(
        store,
        monkeypatch,
        lambda _: next(steps, [WAIT]),
        CAPTURES,
        pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    assert [
        e["feedback"]["status"]
        for e in log
        if e.get("name") == "search_observations" and e["kind"] == "action"
    ] == [
        "SUCCEEDED",
        "UNCHANGED",
    ]
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == [4]
