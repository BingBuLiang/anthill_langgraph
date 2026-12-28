"""Offline boundary checks through SQLite and the real SDK request builder."""

import pytest
from test_ca_a_structural_discovery import read, run_captures
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, inconclusive
from test_verifier_pos_wink import _has_wink, window

from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

CAPTURES = {"EXAMPLE": {"ip addr": "alpha\nbeta\ngamma\n"}}


@pytest.mark.parametrize("backlog", [False, True])
async def test_gda_backlog_preempts_same_ready_wink(tmp_path, monkeypatch, backlog):
    store = SQLiteDomainStore(tmp_path / "backlog.db")
    seen = []

    def respond(ctx):
        assert ctx["capability"] == GDA
        seen.append(ctx)
        step = len(seen)
        if step == 1:
            return [read("ip addr")]
        if step == 3 and backlog:
            actor = ctx["instance_handle"]
            with store.transaction() as tx:
                for reason in ("FIRST_TEST_NOTICE", "SECOND_TEST_NOTICE"):
                    sequence = tx.record(CASE, kind="system", actor=actor, reason_code=reason)
                    tx.enqueue(CASE, actor, sequence)
        return [window(1, 1)] if step in (2, 3) else [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURES, pos_wink="assist", inbox_capacity=1)
    assert seen[3]["backlog"] == int(backlog)
    assert len(seen[3]["events"]) == int(backlog)
    if backlog:
        assert seen[3]["events"][0]["system"]["reason_code"] == "FIRST_TEST_NOTICE"
    assert _has_wink(seen[3]) is not backlog

    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
    invocation = [e for e in journal if e["kind"] == "invoked" and e["actor"] == "A1"][3]
    mark = invocation["pos_wink"]
    assert mark["priority_reason"] == ("BACKLOG" if backlog else None)
    assert mark["candidate"] is not backlog
    assert any(e.get("pos_wink_delivered") for e in journal) is not backlog


async def test_hva_does_not_join_same_assessment_across_requests(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "assignments.db")
    seen = []
    assigned = False

    def respond(ctx):
        nonlocal assigned
        if ctx["capability"] == GDA:
            if not ctx["projection"].get("diagnostic_hypotheses"):
                return [hypotheses(1)]
            if not assigned:
                assigned = True
                return [request("H1", "First scope."), request("H1", "Second scope."), WAIT]
            return [WAIT]
        assert ctx["capability"] == HVA
        [rid] = ctx["inbound"]
        seen.append((rid, ctx))
        step = sum(r == rid for r, _ in seen)
        if step == 1:
            return [read("ip addr")]
        if step in (2, 3, 4):
            # Within one request no repeated selector, but across requests all three
            # observations and all three assessments are the same.
            line = step - 1
            cursor = ("query_topology", {"limit": step, "purpose": "Check topology."})
            return [window(line, line), cursor]
        return [inconclusive(rid, "Insufficient evidence."), WAIT]

    def annotate(ctx, payload):
        if ctx["capability"] == HVA and payload["choices"][0]["message"]["tool_calls"][0][
            "function"
        ]["name"] == "read_observation":
            payload["choices"][0]["message"]["content"] = (
                "<assessment>local path unclear</assessment><gap>return path not observed</gap>"
            )

    await run_captures(
        store, monkeypatch, respond, CAPTURES, pos_wink="assist", wire_reply=annotate,
    )
    assert [rid for rid, _ in seen] == ["Q1"] * 5 + ["Q2"] * 5
    [actor] = {ctx["instance_handle"] for _, ctx in seen}
    assert not any(_has_wink(ctx) for _, ctx in seen)
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
    invocations = [e for e in journal if e["kind"] == "invoked" and e["actor"] == actor]
    scopes = {
        rid: {e["pos_wink"]["scope"] for e in invocations
              if e.get("bindings", {}).get("report") == rid and "scope" in e["pos_wink"]}
        for rid in ("Q1", "Q2")
    }
    assert len(scopes["Q1"]) == len(scopes["Q2"]) == 1
    assert scopes["Q1"].isdisjoint(scopes["Q2"])
    assert not any(e["pos_wink"].get("trigger") == "stalled_investigation" for e in invocations)
    assert sum(e.get("name") == "report" and e["outcome"] == "ACCEPTED"
               for e in journal if e["kind"] == "action") == 2


async def test_recovered_same_boundary_preserves_wink_without_redispatch(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    seen = []
    cut = []
    rechecked = []
    run_case = runtime.run_case
    infer = loop._infer

    async def interrupt(prepared, attempt, invoke):
        if "pos_wink" in prepared.context:
            cut.append(prepared)
            raise RuntimeError("test cut after prepare, before model launch")
        return await infer(prepared, attempt, invoke)

    async def restart(db, case, **options):
        with monkeypatch.context() as patch:
            patch.setattr(loop, "_infer", interrupt)
            with pytest.raises(RuntimeError, match="test cut after prepare"):
                await run_case(db, case, **options)
        recovered = SQLiteDomainStore(db.path)
        [prepared] = cut
        with recovered.transaction(write=False) as tx:
            actor = prepared.actor
            task = tx.instances(case)[actor]["task_id"]
            invocation = tx.invocation(case, prepared.turn)
            previous = invocation["pos_wink"]
            rounds = invocation.get("no_progress_rounds", 0)
            assert previous["attempted"] and previous["boundary"]
            history = tx.history(case, actor)
            inputs = loop._read_inputs(tx, case, actor, history)
            mark, advisory = loop.evaluate_pos_wink(
                tx, case, actor, task, prepared.context,
                [tool["function"]["name"] for tool in prepared.menu], history, inputs,
                prepared.resolve, available=loop._available, progress=loop._batch_progress,
                no_progress_rounds=rounds, host_triggered=rounds >= loop.READ_BLOCK_ROUNDS,
            )
            assert advisory == prepared.context["pos_wink"]
            assert mark["active"] == previous["active"]
            rechecked.append(mark)
        return await run_case(recovered, case, **{**options, "recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        seen.append(ctx)
        step = len(seen)
        if step == 1:
            return [read("ip addr")]
        return [window(1, 1)] if step in (2, 3) else [WAIT]

    await run_captures(store, monkeypatch, respond, CAPTURES, pos_wink="assist")
    # Recovery cannot prove the prepared provider attempt was never dispatched.
    # The existing budget-safety policy stops it rather than relaunching a model.
    assert len(cut) == 1 and len(seen) == 3
    assert not any(_has_wink(ctx) for ctx in seen)
    [again] = rechecked
    assert not again["candidate"]
    assert again["last_sample"] == "MISSING_RECEIPT"
    with store.transaction(write=False) as tx:
        journal = tx.diagnosis_events(CASE)
    [original] = [e for e in journal if e.get("pos_wink", {}).get("attempted")]
    assert original["turn"] == cut[0].turn
    assert not any(e.get("pos_wink_delivered") for e in journal)
    assert any(e["kind"] == "stopped" and e["reason_code"] == "PROVIDER_INTERRUPTED"
               for e in journal)

@pytest.mark.parametrize("initial", ["gda", "scoping"])
async def test_mixed_cli_batches_do_not_change_owner_provider_wire(tmp_path, monkeypatch, initial):
    """The new HVA-only path cannot change another role's menu, quota or model input."""
    import json
    from re import sub

    from test_scoping_handoff import PARTIAL, SCOPE

    role = GDA if initial == "gda" else SCOPE
    captures = {"EXAMPLE": {
        "ip addr": "one\ntwo\n", "ip route": "three\nfour\n", "ip neigh show dev eth0": "",
    }}
    commands = [read(command) for command in captures["EXAMPLE"]]

    async def run(mode):
        store = SQLiteDomainStore(tmp_path / f"{mode}.db")
        submitted = []
        n = 0

        def respond(ctx):
            nonlocal n
            if ctx.get("handoff"):
                return [PARTIAL]
            if ctx["capability"] != role:
                return [WAIT]
            n += 1
            return commands if n <= 5 else [WAIT]

        with monkeypatch.context() as patch:
            result, wire, reads = await run_captures(
                store, patch, respond, captures, root=role, pos_wink=mode, submitted=submitted,
            )
        assert n >= 6
        assert not any(_has_wink(ctx) for ctx in wire)
        with store.transaction(write=False) as tx:
            journal = tx.diagnosis_events(CASE)
            budget = tx.budget(CASE)[1]
            metered = {key: budget.remaining(key) for key in budget.limits}
        assert not any(e.get("pos_wink", {}).get("trigger_detail") for e in journal)
        assert not any(e.get("pos_wink_delivered") for e in journal)
        ids = {}

        def replace(match):
            return ids.setdefault(match[0], f"<id-{len(ids) + 1}>")

        normalized = [
            sub(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])|m:[A-Za-z0-9_-]{12}|\d{4}-\d\d-\d\dT[0-9:.]+(?:Z|\+00:00)",
                replace, json.dumps(row, sort_keys=True))
            for row in submitted
        ]
        return normalized, metered, reads, result.status

    assert await run("off") == await run("assist")
