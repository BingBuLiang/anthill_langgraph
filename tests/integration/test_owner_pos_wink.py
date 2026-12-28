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


@pytest.mark.parametrize("confirmed", [True, False])
async def test_q37_ledger_replay(tmp_path, monkeypatch, confirmed):
    if not confirmed:
        from dataclasses import replace

        from anthill.host import loop

        read_inputs = loop._read_inputs

        def without_confirmation(*args, **kwargs):
            return {turn: replace(row, confirmed_feedback=frozenset())
                    for turn, row in read_inputs(*args, **kwargs).items()}

        monkeypatch.setattr(loop, "_read_inputs", without_confirmation)

    # Q37 SDK 0042–0057, with abbreviated notes and a local observation for E1.
    devices = ["BJHQ_CSR1000V_GW_01", "CORE_SW_01", "CORE_SW_02", "FW_01", "FW_02"]
    updates = [
        {"device": device, "feature": "STATIC_ROUTE" if index else "NAT",
         "status": "INVESTIGATED", "refs": ["E1"], "note": "Checked configuration."}
        for index, device in enumerate(devices)
    ]
    ledger = ("update_ledger", {"updates": updates})
    steps = iter([[read("ip addr")],
                  [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})],
                  *([[ledger]] * 15), [hypotheses(2)], [WAIT]])
    store = SQLiteDomainStore(tmp_path / "ledger.db")
    captures = {device: {"ip addr": "client\n"} for device in ["EXAMPLE", *devices]}
    _, wires, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), captures, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    writes = [e for e in log if e["kind"] == "action" and e.get("name") == "update_ledger"]
    assert [e["feedback"]["status"] for e in writes] == ["UPDATED"] + ["UNCHANGED"] * 14
    [failed] = [e for e in log if e["kind"] == "action" and e.get("name") == "update_hypothesis"]
    assert failed["feedback"]["status"] == "FAILED"
    assert failed["runtime_facts"]["cognition_changed"] is False
    assert any(e.get("reason_code") == "EXECUTION_LOOP_STALLED" for e in log)
    marks = [e["pos_wink"] for e in log if "pos_wink" in e]
    assert [m["last_sample"] for m in marks[2:4]] == ["CONFIRMED_PROGRESS"] * 2
    assert [m["last_sample"] for m in marks[4:18]] == ["CONFIRMED_IDLE"] * 14
    assert not marks[4]["candidate"]
    if confirmed:
        assert marks[5]["trigger"] == "short_repeat"
        assert marks[5]["attempted"]
    else:
        assert marks[5]["suppressed"] == "MISSING_WRITE_FEEDBACK"
        # Unconfirmed writes cannot justify a PoS pattern. Host can still
        # report its independent counter without claiming a specific result.
        assert not any("pos_wink" in w for w in wires[:8])
        for count, wire in enumerate(wires[8:18], 5):
            wink = wire["pos_wink"]
            assert wink["no_progress_rounds"] == count
            assert "pattern" not in wink
            assert wink["facts"] == ["No new investigation progress has been confirmed."]
            assert "different investigation strategy" in wink["guidance"]
        assert all(m["host_triggered"] and not m["candidate"] for m in marks[8:18])
    assert sum(bool(e.get("pos_wink_delivered")) for e in log) == (13 if confirmed else 10)
    assert marks[17]["valid"] == 8
    assert marks[17]["pattern"] == "Static"
    assert marks[17]["s"] == 1 and marks[17]["h"] == 0


async def test_ledger_note_change_and_failed_write_are_not_idle(tmp_path, monkeypatch):
    def ledger(note):
        return "update_ledger", {"updates": [
            {"device": "EXAMPLE", "feature": "NAT", "status": "INVESTIGATED",
             "refs": ["E1"], "note": note}
        ]}

    first, revised = ledger("Checked."), ledger("New finding.")
    steps = iter([[read("ip addr")],
                  [("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})],
                  [first], [first], [revised], [revised, hypotheses(2)], [WAIT]])
    store = SQLiteDomainStore(tmp_path / "revised.db")
    await run_captures(store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES,
                       pos_wink="assist")
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    writes = [e for e in log if e["kind"] == "action" and e.get("name", "").startswith("update_")]
    assert [e["feedback"]["status"] for e in writes] == [
        "UPDATED", "UNCHANGED", "UPDATED", "UNCHANGED", "FAILED",
    ]
    marks = [e["pos_wink"] for e in log if "pos_wink" in e]
    assert [m["last_sample"] for m in marks[3:7]] == [
        "CONFIRMED_PROGRESS", "CONFIRMED_IDLE", "CONFIRMED_PROGRESS", "MIXED_BATCH",
    ]
    assert not any(m["candidate"] for m in marks)


async def test_persistent_search_wink_until_new_material(tmp_path, monkeypatch):
    from anthill.host import loop

    # Exercise 101 Wink deliveries under a finite test budget. The production
    # cutoff is tested separately with both assist and off in test_lookup_progress.
    monkeypatch.setattr(loop, "NO_PROGRESS_LIMIT", 102)
    store = SQLiteDomainStore(tmp_path / "persistent.db")
    search = ("search_observations", {
        "observation_ids": ["O1"], "query": "absent", "purpose": "Check client address.",
    })
    steps = iter([[read("ip addr")], *([[search]] * 102), [read("ip route")], [WAIT]])
    submitted = []
    _, contexts, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, pos_wink="assist",
        quotas={BudgetResource.NETWORK_READ: None, BudgetResource.LLM_CALL: 120},
        submitted=submitted,
    )
    assert len(contexts) == 106
    assert [i for i, ctx in enumerate(contexts, 1) if _has_wink(ctx)] == list(range(4, 105))
    for body in submitted[3:104]:
        assert sum(m["content"].count('"pos_wink"') for m in body["messages"]
                   if m.get("content")) == 1
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    marks = [e["pos_wink"] for e in log if e["kind"] == "invoked"]
    assert marks[3]["trigger"] == "short_repeat"
    assert all(m["trigger"] == "short_repeat" for m in marks[3:104])
    assert [e["no_progress_rounds"] for e in log if e.get("no_progress_rounds")] == list(
        range(1, 102)
    )
    assert marks[104]["last_sample"] == "NEW_MATERIAL" and "active" not in marks[104]
    assert sum(bool(e.get("pos_wink_delivered")) for e in log) == 101


async def test_wink_changes_pattern_and_survives_provider_retry(tmp_path, monkeypatch):
    import httpx

    store = SQLiteDomainStore(tmp_path / "switch.db")
    same = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})
    steps = iter([[read("ip addr")], [same], [window(1, 1)], [window(1, 1)],
                  httpx.Response(503, json={"error": {"code": "unavailable"}}),
                  [same], [same], [WAIT]])
    _, contexts, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
    marks = [e["pos_wink"] for e in log if e["kind"] == "invoked"]
    assert marks[4]["trigger"] == "short_repeat"
    assert marks[6]["trigger"] == "repeated_unchanged_evidence"
    assert contexts[4]["pos_wink"] == contexts[5]["pos_wink"]
    assert marks[5]["h"] == 1 and not _has_wink(contexts[6])
    assert contexts[7]["pos_wink"] != contexts[5]["pos_wink"]
    assert sum(bool(e.get("pos_wink_delivered")) for e in log) == 2


async def test_active_evidence_wink_replaced_by_search_wink(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "replace.db")
    same = ("record_evidence", {"observation_id": "O1", "line_ranges": [[1, 1]]})
    search = ("search_observations", {
        "observation_ids": ["O1"], "query": "absent", "purpose": "Check another route.",
    })
    steps = iter([[read("ip addr")], [same], [same], [same], [search], [search], [WAIT]])
    _, contexts, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        marks = [e["pos_wink"] for e in tx.diagnosis_events(CASE) if e["kind"] == "invoked"]
    assert marks[4]["trigger"] == "repeated_unchanged_evidence"
    assert marks[5]["active"] == marks[4]["active"]
    assert marks[6]["trigger"] == "short_repeat"
    previous, carried, updated = [ctx["pos_wink"] for ctx in contexts[4:7]]
    assert previous["pattern"] == carried["pattern"] == "repeated_unchanged_evidence"
    assert previous["guidance"] == carried["guidance"] != updated["guidance"]
    assert [wink["no_progress_rounds"] for wink in (previous, carried, updated)] == [2, 0, 1]
    assert updated["pattern"] == "short_repeat"


async def test_hard_guard_preempts_active_wink(tmp_path, monkeypatch):
    from anthill.host import loop

    store = SQLiteDomainStore(tmp_path / "guard.db")
    evaluate = loop.evaluate_pos_wink

    def guarded(*args, **kwargs):
        mark, tip = evaluate(*args, **kwargs)
        if mark.get("round") == 3:
            assert tip and mark["candidate"]
            return evaluate(*args, **{**kwargs, "hard_guard": True})
        return mark, tip

    monkeypatch.setattr(loop, "evaluate_pos_wink", guarded)
    steps = iter([[read("ip addr")], [window(1, 1)], [window(1, 1)], [window(1, 1)], [WAIT]])
    _, contexts, _ = await run_captures(
        store, monkeypatch, lambda _: next(steps, [WAIT]), CAPTURES, pos_wink="assist",
    )
    with store.transaction(write=False) as tx:
        marks = [e["pos_wink"] for e in tx.diagnosis_events(CASE) if e["kind"] == "invoked"]
    assert marks[3]["active"]["trigger"] == "short_repeat"
    assert marks[3]["suppressed"] == "HARD_GUARD"
    assert not _has_wink(contexts[3]) and _has_wink(contexts[4])
