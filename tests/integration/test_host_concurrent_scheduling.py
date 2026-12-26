"""Deterministic scheduling interleavings at the production SDK transport."""

import asyncio
import json
import sqlite3
from collections import Counter
from time import time

import httpx
import pytest
from test_communication_runtime import allow, create, handoff, inform, pin, role, run
from test_hva_runtime import request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive
from test_runtime_p2a import ABSTAIN

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.exceptions import ModelCallFailed
from anthill.host.history import SCOPING, formal_reports
from anthill.host.inference import current_attempt
from anthill.host.instances import create_agent
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

FINISH = ("finish_diagnosis", {"results": ["R1"]})
CALL = BudgetResource.LLM_CALL


def hypotheses(count):
    return "update_hypothesis", {
        "hypotheses": [
            {"mechanism": f"Closure blocks path {i}.", "fault_targets": ["EXAMPLE"]}
            for i in range(count)
        ]
    }


@pytest.fixture
def store(tmp_path):
    return SQLiteDomainStore(tmp_path / "scheduler.db")


@pytest.fixture
def transport(monkeypatch):
    original = httpx.MockTransport.handle_async_request
    active, trace, counts = set(), [], Counter()

    def install(gate):
        async def send(self, wire):
            ctx = json.loads(json.loads(wire.content)["messages"][-1]["content"])
            if "capability" not in ctx:
                return await original(self, wire)
            attempt = current_attempt.get()
            actor = ctx["instance_handle"]
            assert attempt.authorized and actor not in active
            active.add(actor)
            counts[actor] += 1
            trace.append(("start", actor, len(active)))
            try:
                await gate(ctx, counts[actor], active)
                return await original(self, wire)
            finally:
                active.remove(actor)
                trace.append(("end", actor, len(active)))

        monkeypatch.setattr(httpx.MockTransport, "handle_async_request", send)
        return trace

    yield install
    assert not active


def terminal(store):
    assert not any(t.get_coro().__name__ == "_infer" for t in asyncio.all_tasks())
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        assert all(row["status"] == "DONE" and not row["turn"]
                   for row in tx.instances(CASE).values())
        events = tx.diagnosis_events(CASE)
        assert sum(e["kind"] in {"finished", "stopped"} for e in events) == 1
        ledger = tx.budget(CASE)[1]
        unknown = [e["turn"] for e in events if e["kind"] == "usage_uncertain"]
        assert sorted(unknown) == sorted(k for k, v in ledger.reservations.items() if v.get(CALL))
        return events, ledger


@pytest.mark.parametrize("limit", [0, -1, True, 1.5, "2"])
def test_positive_limit(limit):
    with pytest.raises(ContractViolation, match="max_concurrent_model_calls"):
        VerificationCaseApplication(environment=None, max_concurrent_model_calls=limit)


@pytest.mark.parametrize("limit", [1, 2, 4])
async def test_actual_overlap_and_refill(store, monkeypatch, transport, limit):
    full, progressed = asyncio.Event(), asyncio.Event()
    counts = Counter()
    commit = loop._commit_actions
    batches = []

    async def serial(*args, **kwargs):
        actor = args[2]
        assert not batches or batches[-1][0] == "end"
        batches.append(("start", actor))
        await commit(*args, **kwargs)
        batches.append(("end", actor))
        if actor == "A3" and counts[actor] == 2:
            progressed.set()

    monkeypatch.setattr(loop, "_commit_actions", serial)

    async def gate(ctx, n, active):
        if ctx["capability"] == HVA:
            if len(active) == limit:
                full.set()
            await full.wait()
            if limit > 1 and ctx["inbound"] == ["Q1"]:
                await progressed.wait()

    trace = transport(gate)

    def respond(ctx):
        actor = ctx["instance_handle"]
        counts[actor] += 1
        if ctx["capability"] == HVA:
            [rid] = ctx["inbound"]
            if rid == "Q2" and counts[actor] == 1:
                return [("query_topology", {"purpose": "Check links."})]
            return [inconclusive(rid, "No evidence."), WAIT]
        if counts[actor] == 1:
            return [hypotheses(4)]
        if counts[actor] == 2:
            return [request(f"H{i}", "Check path.") for i in range(1, 5)] + [WAIT]
        return [WAIT]

    async with asyncio.timeout(10):
        await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=limit)
    events, _ = terminal(store)
    assert max(n for _, _, n in trace) == limit
    assert len(batches) == 2 * sum(counts.values())
    if limit > 1:
        assert trace.index(("end", "A2", 0)) > max(
            i for i, (op, actor, _) in enumerate(trace) if actor == "A3" and op == "end"
        )
    active = set()
    peak = 0
    for event in events:
        if event["kind"] == "provider_request":
            actor = event["payload"]["actor"]
            assert actor not in active
            active.add(actor)
            peak = max(peak, len(active))
        elif event["kind"] in ("provider_response", "provider_failure"):
            active.remove(event["payload"]["actor"])
        elif event["kind"] == "quiescence":
            assert not active
    assert peak == limit and not active
    with store.transaction(write=False) as tx:
        assert {r["request_id"] for r in formal_reports(tx, CASE)} == {"Q1", "Q2", "Q3", "Q4"}


@pytest.mark.parametrize("mode", [
    "report", "cancel", "revise", "failure", "early_failure", "denied", "replace_cancel", "replace_revise",
])
async def test_overlapping_delegation(store, monkeypatch, transport, mode):
    replacing = mode.startswith("replace_")
    mode = mode.removeprefix("replace_")
    replaced = asyncio.Event()
    committed = asyncio.Event()
    original = loop._commit_actions
    owner_views = []

    async def after(*args, **kwargs):
        await original(*args, **kwargs)
        if (mode == "report" and args[2] == "A2") or len(owner_views) == 3:
            committed.set()

    monkeypatch.setattr(loop, "_commit_actions", after)
    if mode == "early_failure":
        commit_model = loop._commit_model

        def signal(*args, **kwargs):
            result = commit_model(*args, **kwargs)
            if args[2].actor == "A2":
                committed.set()
            return result

        monkeypatch.setattr(loop, "_commit_model", signal)
    if mode == "denied":
        check = runtime.validate_runtime_input

        def validate(db, case, wire, *args, **kwargs):
            if wire["capability"] == HVA:
                raise PermissionDenied("revoked")
            check(db, case, wire, *args, **kwargs)

        monkeypatch.setattr(runtime, "validate_runtime_input", validate)

    async def gate(ctx, n, active):
        if replacing:
            if ctx["instance_handle"] == "A3" and n == 1:
                replaced.set()
                await committed.wait()
            elif ctx["capability"] == GDA and n == 3:
                await replaced.wait()
        elif mode in {"report", "early_failure"}:
            if ctx["capability"] == HVA:
                await owner_started.wait()
            elif n == 3:
                owner_started.set()
                await committed.wait()
        elif ctx["capability"] == HVA:
            await committed.wait()

    owner_started = asyncio.Event()
    trace = transport(gate)

    def respond(ctx):
        if ctx["capability"] == HVA:
            if not ctx["inbound"]:
                return [WAIT]
            if replacing and ctx["instance_handle"] == "A2":
                return [("read_observation", {"observation": "O99", "purpose": "Verify output."})]
            if mode in {"failure", "early_failure"}:
                return httpx.Response(503)
            return [inconclusive("Q1", "No support."), WAIT]
        owner_views.append(ctx)
        if len(owner_views) == 1:
            return [hypotheses(1)]
        if len(owner_views) == 2:
            return [request("H1", "Check first version.")]
        if len(owner_views) == 3:
            if mode == "cancel":
                return [("cancel_request", {"request_id": "Q1"}), WAIT]
            if mode == "revise":
                [created] = owner_views[1]["projection"]["feedback"][0]["hypotheses"]
                ref = created["ref"]
                return [("update_hypothesis", {"hypotheses": [
                    {"ref": ref, "mechanism": "Changed path."}]}), WAIT]
        return [WAIT]

    async with asyncio.timeout(10):
        await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2)
    events, ledger = terminal(store)
    if mode in {"failure", "early_failure", "denied"}:
        if mode == "early_failure":
            assert trace.index(("end", "A2", 1)) < trace.index(("end", "A1", 0), 4)
        if mode == "denied":
            assert any(e["kind"] == "agent_failed" and e["actor"] == "A2" for e in events)
        else:
            assert not any(e["kind"] == "agent_failed" for e in events)
            assert [e["attempt"] for e in events if e["kind"] == "retry"] == [2, 3]
            assert [e["request_id"] for e in events if e["kind"] == "closed"] == ["Q1"]
        assert any(e.get("system", {}).get("outcome") == "FAILED"
                   for view in owner_views for e in view["events"])
        if mode == "denied":
            assert all(actor != "A2" for _, actor, _ in trace)
            assert len(ledger.released) == 1
        return
    [report] = [e for e in events if e.get("name") == "report"]
    if replacing:
        [move] = [e for e in events if e["kind"] == "request_reassigned"]
        assert report["actor"] == move["actor"] == "A3"
        assert not owner_views[2]["events"]
    if mode == "cancel":
        assert report["reason_code"] == "REQUEST_CLOSED"
        return
    assert report["outcome"] == "ACCEPTED"
    if mode == "report":
        assert not owner_views[2]["events"]
        [incoming] = owner_views[3]["events"]
        assert incoming["message"]["request_id"] == "Q1"
        assert sum(incoming["sequence"] in e["confirmed"] for e in events
                   if e["kind"] == "delivery") == 1
    else:
        [revision] = [e for e in events if e.get("name") == "update_hypothesis"
                      and e["feedback"]["hypotheses"][0]["outcome"] == "REVISED"]
        assert revision["feedback"]["hypotheses"][0]["ref"].endswith("@2")
        with store.transaction(write=False) as tx:
            [old] = formal_reports(tx, CASE)
            assert old["hypothesis"].endswith("@1")


@pytest.mark.parametrize("mode", ["last", "unknown", "known", "cancel", "deadline"])
async def test_exit_with_live_slots(store, monkeypatch, transport, mode):
    # Make the owner's last FINISH eligible just before a second ready instance.
    commit, prepare = loop._commit_actions, loop._prepare_turn
    release = asyncio.Event()
    blocked = asyncio.Event()
    owner = asyncio.current_task()
    attempts = []
    finish_returned = asyncio.Event()
    infer = loop._infer

    async def observe(prepared, *args):
        outcome = await infer(prepared, *args)
        if prepared.actor == "A1" and len(attempts) == 3:
            finish_returned.set()
        return outcome

    monkeypatch.setattr(loop, "_infer", observe)

    async def provision(*args, **kwargs):
        await commit(*args, **kwargs)
        if args[2] == "A1" and len(attempts) == 1:
            with store.transaction() as tx:
                create_agent(tx, CASE, args[5].get(SCOPING))

    def admit(*args, **kwargs):
        attempts.append(args[2])
        if args[2] == "A2" and mode == "last":
            release.set()
        return prepare(*args, **kwargs)

    monkeypatch.setattr(loop, "_commit_actions", provision)
    monkeypatch.setattr(loop, "_prepare_turn", admit)

    async def gate(ctx, n, active):
        if ctx["capability"] == GDA and n == 2:
            await release.wait()
            if mode in ("cancel", "deadline"):
                await blocked.wait()
        elif ctx["capability"] == SCOPING:
            release.set()
            if mode == "cancel":
                owner.cancel()
            if mode == "deadline":
                monkeypatch.setattr(loop, "time", lambda: float("inf"))
            if mode == "known":
                # Complete both replies before the Host chooses the earlier slot.
                await finish_returned.wait()
            else:
                await blocked.wait()

    trace = transport(gate)

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [("query_topology", {"purpose": "Check links."}), WAIT]
        return [ABSTAIN] if len(attempts) == 1 else [FINISH]

    try:
        async with asyncio.timeout(10):
            result, _ = await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2,
                                       quotas={CALL: 2 if mode == "last" else 3})
    except asyncio.CancelledError:
        assert mode == "cancel"
    else:
        assert mode != "cancel"
        if mode == "deadline":
            assert result.termination["reason_code"] == "CASE_DEADLINE_REACHED"
        else:
            assert result.status == "ABSTAINED"
    events, ledger = terminal(store)
    assert attempts == ["A1", "A1", "A2"]
    assert not any(e["kind"] == "budget_blocked" for e in events)
    assert sum(e["kind"] == "invoked" for e in events) == (2 if mode == "last" else 3)
    assert max(n for _, _, n in trace) == (1 if mode == "last" else 2)
    assert ledger.remaining(CALL) == 0
    assert ledger.used[CALL] == {"last": 2, "known": 3, "unknown": 2,
                                 "cancel": 1, "deadline": 1}[mode]
    assert not any(e["kind"] in {"response", "action", "delivery", "material_delivered"}
                   and e.get("actor") == "A2" for e in events)
    if mode != "last":
        assert any(e["kind"] == "late_return" and e["actor"] == "A2" for e in events)
    if mode == "known":
        finish = next(i for i, e in enumerate(events) if e["kind"] == "finished")
        assert any(e["kind"] == "provider_response" and e["payload"]["actor"] == "A2"
                   for e in events[finish:])
    loop.recover_terminal(store, CASE)
    assert terminal(store) == (events, ledger)


def test_one_live_turn_per_actor(store):
    create(store, CASE)
    roles = AgentRoleRegistry([role("origin"), role("worker")])
    with store.transaction() as tx:
        for name in roles.ids():
            actor = create_agent(tx, CASE, roles.get(name)).agent_id
            tx.claim_turn(CASE, actor, "turn-" + actor)
            with pytest.raises(sqlite3.IntegrityError):
                tx.claim_turn(CASE, actor, "second-" + actor)
        assert len({row["turn"] for row in tx.instances(CASE).values()}) == 2


@pytest.mark.parametrize("interrupted,mixed", [
    ("owner", False), ("worker", False), ("external", False), ("worker", True),
])
async def test_multiple_live_recovery(store, interrupted, mixed):
    create(store, CASE)
    roles = AgentRoleRegistry([role("origin"), role("worker")])
    limits = {"deadline": time() + 60, "token_bound": 100}
    with store.transaction() as tx:
        calls = 3 if mixed else 2
        owner = loop.start(tx, CASE, "origin", roles, allow, limits,
                           {CALL: calls, BudgetResource.LLM_TOKEN: calls * 100})
        worker = create_agent(tx, CASE, roles.get("worker")).agent_id
        if mixed:
            unsent = create_agent(tx, CASE, roles.get("worker")).agent_id
            loop.reserve(tx, CASE, "unsent", 100)
            tx.claim_turn(CASE, unsent, "unsent")
            tx.record(CASE, kind="invoked", actor=unsent, turn="unsent", menu=["wait"], basis=None)
            loop.settle(tx, CASE, "unsent", None, dispatched=False)
        # Put the owner last in ready order, behind a reply eligible for resumption.
        tx.change_status(CASE, owner, "RUNNING", "RUNNING")
        for actor, turn in [(worker, "worker"), (owner, "owner")]:
            loop.reserve(tx, CASE, turn, 100)
            tx.claim_turn(CASE, actor, turn)
            tx.record(CASE, kind="invoked", actor=actor, turn=turn, menu=["wait"], basis=None)
            if turn == interrupted:
                if mixed:
                    loop.reserve(tx, CASE, "worker:capacity", 100)
                    loop.settle(tx, CASE, turn, None)
                    tx.record(CASE, kind="retry", actor=actor, turn=turn,
                              reservation="worker:capacity", attempt=2, reason_code="LLM_INPUT_LIMIT")
                continue
            loop.settle(tx, CASE, turn, 10)
            loop.record_reply(tx, CASE, actor, turn, {"role": "assistant", "tool_calls": [
                {"type": "function", "id": f"w{i}", "function": {"name": "wait", "arguments": "{}"}}
                for i in range(2)
            ]})
            loop.dispatch(tx, CASE, turn, 0, roles=roles, authorize=allow, resolve=pin)
        if interrupted == "external":
            tx.record(CASE, kind="external_started", actor=owner, turn="owner", ordinal=1,
                      name="read_cli")

    async def never(*args):
        pytest.fail("unexpected model replay")

    result = await loop.run_case(
        SQLiteDomainStore(store.path), CASE, roles=roles, root="origin", recover=True,
        limits=limits, quotas={}, invoke=never, authorize=allow, resolve=pin, project=None,
        max_concurrent_model_calls=2,
    )
    events, ledger = terminal(store)
    if mixed:
        assert set(ledger.released) == {"unsent"}
        assert set(ledger.reservations) == {"worker", "worker:capacity"}
        assert set(ledger.completed) == {"owner"}
        assert ledger.used[CALL] == 1 and ledger.remaining(CALL) == 0
    assert result["reason_code"] == {"owner": "PROVIDER_INTERRUPTED", "worker": "BUDGET_EXHAUSTED",
                                     "external": "TOOL_INTERRUPTED"}[interrupted]
    assert [(e["turn"], e["ordinal"]) for e in events if e["kind"] == "action"] == {
        "owner": [("worker", 0)], "worker": [("owner", 0), ("owner", 1)],
        "external": [("worker", 0), ("owner", 0)],
    }[interrupted]
    loop.recover_terminal(store, CASE)
    assert terminal(store) == (events, ledger)


async def test_handoff_does_not_expand_an_older_menu(store, monkeypatch):
    create(store, CASE)
    changed = asyncio.Event()
    dispatch = loop.dispatch

    def observe(*args, **kwargs):
        event = dispatch(*args, **kwargs)
        if event["name"] == "handoff" and event["outcome"] == "ACCEPTED":
            changed.set()
        return event

    monkeypatch.setattr(loop, "dispatch", observe)

    async def respond(ctx, n, wire):
        # This scripted backend has its own mock SDK transport instead of check_wire.
        attempt = current_attempt.get()
        attempt.authorized = True
        attempt.launched.set_result(None)
        if ctx["capability"] == "origin":
            return [inform("worker")] if n == 1 else [handoff("worker")]
        if n == 1:
            assert ctx["owner"] == "A1"
            assert "handoff" not in {tool["function"]["name"] for tool in wire["tools"]}
            await changed.wait()
            return [handoff("origin"), WAIT]
        return [WAIT]

    async with asyncio.timeout(10):
        await run(store, respond, case_id=CASE, max_concurrent_model_calls=2)
    events, _ = terminal(store)
    assert [e["outcome"] for e in events if e.get("name") == "handoff"] == [
        "ACCEPTED", "REJECTED",
    ]
    with store.transaction(write=False) as tx:
        assert tx.execution(CASE)[0] == "A2"


@pytest.mark.parametrize("cut,k,resume_k", [(False, 2, 2), (True, 2, 2), (True, 4, 1)])
async def test_storage_failure_and_serial_external_read(store, monkeypatch, transport, cut, k, resume_k):
    from test_p30_nested_resource_budget import READ, ReadEnvironment

    from anthill.network.gateway import GatekeepingReadGateway

    env = ReadEnvironment()
    owner_waiting, reading, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read, dispatch, run_case = GatekeepingReadGateway.read, loop.dispatch, runtime.run_case
    owners = []

    async def gate(ctx, n, active):
        if ctx["capability"] == HVA:
            await owner_waiting.wait()
        elif n == 3:
            owner_waiting.set()
            await reading.wait()
            if cut:
                await asyncio.Event().wait()

    trace = transport(gate)

    async def in_read(self, *args, **kwargs):
        reading.set()
        if not cut:
            await returned.wait()
        with store.transaction(write=False) as tx:
            turn = tx.instances(CASE)["A1"]["turn"]
            assert turn and tx.turn(CASE, turn)[1] is None
        return await read(self, *args, **kwargs)

    async def observe(*args):
        outcome = await infer(*args)
        if args[0].actor == "A1" and reading.is_set():
            returned.set()
        return outcome

    infer = loop._infer
    monkeypatch.setattr(loop, "_infer", observe)
    monkeypatch.setattr(GatekeepingReadGateway, "read", in_read)

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if reading.is_set() and ordinal == 1:
            raise sqlite3.OperationalError("after tool commit")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **options):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(sqlite3.OperationalError, match="after tool commit"):
                await run_case(db, case, **options)
        assert trace[-1] == ("end", "A1", 0)
        with db.transaction(write=False) as tx:
            rows = tx.instances(case)
            assert tx.turn(case, rows["A1"]["turn"])[1] is None
            assert len(tx.actions(case, rows["A2"]["turn"])) == 1
        assert options["max_concurrent_model_calls"] == k
        options.update(recover=True, max_concurrent_model_calls=resume_k)
        return await run_case(SQLiteDomainStore(db.path), case, **options)

    if cut:
        monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        if ctx["capability"] == HVA:
            return [READ, inconclusive("Q1", "No evidence."), WAIT]
        owners.append(ctx)
        if len(owners) == 1:
            return [hypotheses(1)]
        if len(owners) == 2:
            return [request("H1", "Investigate.")]
        return [WAIT]

    async with asyncio.timeout(10):
        result, _ = await diagnose(
            store, monkeypatch, respond, environment=env, max_concurrent_model_calls=k,
            quotas={BudgetResource.NETWORK_READ: 1},
        )
    events, _ = terminal(store)
    assert len(env.backend.calls) == 1
    assert [e["kind"] for e in events if e.get("name") == "read_cli"] == [
        "external_started", "action",
    ]
    assert sum(e.get("name") == "report" for e in events) == int(not cut)
    if cut:
        assert result.termination["reason_code"] == "PROVIDER_INTERRUPTED"
        assert sum(op == "start" for op, _, _ in trace) == 4
    else:
        assert returned.is_set()


async def test_cancel_inside_launch_window(store, monkeypatch):
    send = httpx.AsyncClient.send
    scheduler = asyncio.current_task()
    wires = []

    async def stalled(self, *args, **kwargs):
        if current_attempt.get():
            scheduler.cancel()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Even a transport trying to continue must not get a late grant.
                pass
        return await send(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", stalled)
    with pytest.raises(asyncio.CancelledError):
        await diagnose(store, monkeypatch, lambda ctx: [WAIT], submitted=wires,
                       max_concurrent_model_calls=2)
    events, ledger = terminal(store)
    assert not wires and len(ledger.released) == 1
    assert not any(e["kind"] == "provider_request" for e in events)
    assert any(e["kind"] == "provider_failure" and e["payload"]["stage"] == "BEFORE_DISPATCH"
               for e in events)


@pytest.mark.parametrize("k,restart", [(1, False), (2, False), (4, False), (4, True)])
async def test_same_batch_cancel_only_created_request(store, monkeypatch, k, restart):
    menus = []
    if restart:
        run_case, dispatch = runtime.run_case, loop.dispatch

        def interrupt(tx, case, turn, ordinal, **kwargs):
            if ordinal == 1 and tx.actions(case, turn)[0]["name"] == "request":
                raise sqlite3.OperationalError("after REQUEST")
            return dispatch(tx, case, turn, ordinal, **kwargs)

        async def resume(db, case, **options):
            with monkeypatch.context() as fault:
                fault.setattr(loop, "dispatch", interrupt)
                with pytest.raises(sqlite3.OperationalError, match="after REQUEST"):
                    await run_case(db, case, **options)
            options.update(recover=True, max_concurrent_model_calls=1)
            return await run_case(SQLiteDomainStore(db.path), case, **options)

        monkeypatch.setattr(runtime, "run_case", resume)

    def respond(ctx):
        if len(menus) == 1:
            return [hypotheses(1)]
        if len(menus) == 2:
            assert "cancel_request" not in menus[-1]
            return [request("H1", "Check path."), ("cancel_request", {"request_id": "Q2"}),
                    ("cancel_request", {"request_id": "Q1"}), WAIT]
        assert not ctx["inbound"]
        return [WAIT]

    await diagnose(store, monkeypatch, respond, menus=menus, max_concurrent_model_calls=k)
    events, _ = terminal(store)
    assert [e["request_id"] for e in events if e.get("name") == "request"] == ["Q1"]
    assert [e["outcome"] for e in events if e.get("name") == "cancel_request"] == [
        "REJECTED", "ACCEPTED",
    ]


async def test_duplicate_wire_hook_after_authorization(store, monkeypatch):
    send = httpx.AsyncClient.send
    rejected = []

    async def duplicate(self, request, **kwargs):
        response = await send(self, request, **kwargs)
        if attempt := current_attempt.get():
            assert attempt.launched.done()
            [hook] = self.event_hooks["request"]
            with pytest.raises(ModelCallFailed, match="DUPLICATE_MODEL_DISPATCH"):
                await hook(request)
            rejected.append(attempt.turn)
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", duplicate)
    async with asyncio.timeout(10):
        await diagnose(store, monkeypatch, lambda ctx: [WAIT], max_concurrent_model_calls=2)
    events, ledger = terminal(store)
    assert rejected and len(rejected) == len(set(rejected)) == ledger.used[CALL]
    for kind in ("provider_request", "provider_response"):
        assert [e["payload"]["turn"] for e in events if e["kind"] == kind] == rejected


@pytest.mark.parametrize("limit", [4, 5])
@pytest.mark.parametrize("sibling_first", [False, True])
async def test_contended_capacity_retry(store, monkeypatch, transport, limit, sibling_first):
    from test_ca_a_structural_discovery import query, read, run_captures
    from test_provider_capacity import LIMIT

    started, done, retry = asyncio.Event(), asyncio.Event(), asyncio.Event()
    commit = loop._commit_actions
    owner_calls = 0

    async def provision(*args, **kwargs):
        await commit(*args, **kwargs)
        if args[2] == "A1" and owner_calls == 2:
            with store.transaction() as tx:
                create_agent(tx, CASE, args[5].get(SCOPING))
        if args[2] == "A2":
            done.set()

    monkeypatch.setattr(loop, "_commit_actions", provision)

    async def gate(ctx, n, active):
        if ctx["capability"] == SCOPING:
            started.set()
            if not sibling_first:
                await retry.wait()
        elif n == 3:
            await (done if sibling_first else started).wait()
        elif n == 4:
            retry.set()

    trace = transport(gate)

    def respond(ctx):
        nonlocal owner_calls
        if ctx["capability"] == GDA:
            owner_calls += 1
            if owner_calls == 1:
                return [read("ip addr")]
            if owner_calls == 2:
                return [query()]
            if owner_calls == 3:
                return httpx.Response(400, json={"error": LIMIT})
        return [WAIT]

    async with asyncio.timeout(10):
        result, _, reads = await run_captures(
            store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "local sample\n"}},
            max_concurrent_model_calls=2, quotas={CALL: limit, BudgetResource.NETWORK_READ: 1},
        )
    events, ledger = terminal(store)
    assert len(reads) == 1 and max(n for _, _, n in trace) == 2
    assert ledger.remaining(CALL) == 0
    requests = [e["payload"]["reservation"] for e in events if e["kind"] == "provider_request"]
    assert len(requests) == len(set(requests)) == limit
    assert ledger.used[CALL] + len(ledger.reservations) == limit
    original = requests[2]
    assert original in ledger.reservations
    assert [e["reservation"] for e in events if e["kind"] == "retry"] == (
        [original + ":capacity"] if limit == 5 else []
    )
    if limit == 5:
        assert requests[-1] == original + ":capacity" and requests[-1] in ledger.completed
    else:
        assert result.termination["reason_code"] == "BUDGET_EXHAUSTED"
