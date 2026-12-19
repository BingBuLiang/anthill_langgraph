"""Deterministic scheduling interleavings at the production SDK transport."""

import asyncio
import json
import sqlite3
from collections import Counter
from time import time

import httpx
import pytest
from test_communication_runtime import allow, create, handoff, inform, pin, role, run
from test_hva_runtime import hypotheses, request
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose, inconclusive
from test_runtime_p2a import ABSTAIN

from anthill.agents.registry import AgentRoleRegistry
from anthill.contracts.errors import ContractViolation, PermissionDenied
from anthill.entrypoints.application import VerificationCaseApplication
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.history import SCOPING, formal_reports
from anthill.host.inference import current_attempt
from anthill.host.instances import create_agent
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

FINISH = ("finish_diagnosis", {"results": ["R1"]})
CALL = BudgetResource.LLM_CALL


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

    async def serial(*args):
        actor = args[2]
        assert not batches or batches[-1][0] == "end"
        batches.append(("start", actor))
        await commit(*args)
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
                return [("query_topology", {})]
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


@pytest.mark.parametrize("mode", ["report", "cancel", "revise", "failure", "denied"])
async def test_overlapping_delegation(store, monkeypatch, transport, mode):
    committed = asyncio.Event()
    original = loop._commit_actions
    owner_views = []

    async def after(*args):
        await original(*args)
        if (mode == "report" and args[2] == "A2") or len(owner_views) == 3:
            committed.set()

    monkeypatch.setattr(loop, "_commit_actions", after)
    if mode == "denied":
        check = runtime.validate_runtime_input

        def validate(db, case, wire, *args, **kwargs):
            if wire["capability"] == HVA:
                raise PermissionDenied("revoked")
            check(db, case, wire, *args, **kwargs)

        monkeypatch.setattr(runtime, "validate_runtime_input", validate)

    async def gate(ctx, n, active):
        if mode == "report":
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
            if mode == "failure":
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
                [ref] = owner_views[1]["projection"]["feedback"][0]["result"]["hypotheses"]
                return [("revise_hypothesis", {"ref": ref, "mechanism": "Changed path."}), WAIT]
        return [WAIT]

    async with asyncio.timeout(10):
        await diagnose(store, monkeypatch, respond, max_concurrent_model_calls=2)
    events, ledger = terminal(store)
    if mode in {"failure", "denied"}:
        assert any(e["kind"] == "agent_failed" and e["actor"] == "A2" for e in events)
        assert any(e.get("system", {}).get("outcome") == "FAILED"
                   for view in owner_views for e in view["events"])
        if mode == "denied":
            assert all(actor != "A2" for _, actor, _ in trace)
            assert len(ledger.released) == 1
        return
    [report] = [e for e in events if e.get("name") == "report"]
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
        [revision] = [e for e in events if e.get("name") == "revise_hypothesis"]
        assert revision["result"]["current"].endswith("@2")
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

    async def provision(*args):
        await commit(*args)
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
            return [("query_topology", {}), WAIT]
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


@pytest.mark.parametrize("interrupted", ["owner", "worker", "external"])
async def test_multiple_live_recovery(store, interrupted):
    create(store, CASE)
    roles = AgentRoleRegistry([role("origin"), role("worker")])
    limits = {"deadline": time() + 60, "token_bound": 100}
    with store.transaction() as tx:
        owner = loop.start(tx, CASE, "origin", roles, allow, limits,
                           {CALL: 2, BudgetResource.LLM_TOKEN: 200})
        worker = create_agent(tx, CASE, roles.get("worker")).agent_id
        # Put the owner last in ready order, behind a reply eligible for resumption.
        tx.change_status(CASE, owner, "RUNNING", "RUNNING")
        for actor, turn in [(worker, "worker"), (owner, "owner")]:
            loop.reserve(tx, CASE, turn, 100)
            tx.claim_turn(CASE, actor, turn)
            tx.record(CASE, kind="invoked", actor=actor, turn=turn, menu=["wait"], basis=None)
            if turn == interrupted:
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


@pytest.mark.parametrize("cut", [False, True])
async def test_storage_failure_and_serial_external_read(store, monkeypatch, transport, cut):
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
        return await run_case(SQLiteDomainStore(db.path), case, **options | {"recover": True})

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
            store, monkeypatch, respond, environment=env, max_concurrent_model_calls=2,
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
