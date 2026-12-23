# Deprecated: Retained for regression testing.
"""Root coverage review over the actual SDK wire, action journal and reopened SQLite."""

import asyncio

import httpx
import pytest
from test_ca_a_structural_discovery import query
from test_diagnosis_closure import close
from test_diagnostic_ledger import (
    actions,
    device_progress,
    handoff,
    item,
    ledger_rows,
    rows,
    scenario,
    topology,
    update,
)
from test_runtime_evaluation import CASE, GDA, WAIT
from test_runtime_p2a import ABSTAIN
from test_structural_assertions_k4 import SCOPING

from anthill.agents.registry import AgentRoleRegistry
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.instances import create_agent
from anthill.infrastructure.diagnosis_trace import terminal_ledger
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

FINISH = close("R1")


def script(*steps):
    scope = iter([[topology()], [query()], [handoff("B")]])
    general = iter(steps)

    def respond(ctx):
        return next(scope if ctx["capability"] == SCOPING else general)

    return respond


def snapshot(store):
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        return terminal_ledger(tx, CASE)


def reviews(store):
    with store.transaction(write=False) as tx:
        owner = tx.execution(CASE)[0]
        return [
            [e for _, e in read(CASE, owner) if e["kind"] == "coverage_review"]
            for read in (tx.pending, tx.confirmed)
        ]


@pytest.mark.parametrize("stage", ["before", "pending", "confirmed"])
async def test_restart_review(tmp_path, monkeypatch, stage):
    store = SQLiteDomainStore(tmp_path / "restart.db")
    run, dispatch = runtime.run_case, loop.dispatch

    def interrupt(tx, case, turn, ordinal, **kwargs):
        prior = tx.actions(case, turn)
        if stage == "pending" and prior and prior[-1].get("reason_code") == "COVERAGE_REVIEW":
            raise RuntimeError(stage)
        if stage == "confirmed" and reviews(store)[1]:
            raise RuntimeError(stage)
        event = dispatch(tx, case, turn, ordinal, **kwargs)
        if stage == "before" and event.get("reason_code") == "COVERAGE_REVIEW":
            raise RuntimeError(stage)
        return event

    async def restart(store, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match=stage):
                await run(store, case, **kwargs)
        assert snapshot(store) is None
        assert list(map(len, reviews(store))) == [stage == "pending", stage == "confirmed"]
        return await run(SQLiteDomainStore(store.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    respond = script(
        [update(item(status="IRRELEVANT", note="Outside scope"), item("B", "NAT")), ABSTAIN],
        [close("R999")],
        [FINISH, update(item("B", "NAT", "IRRELEVANT", note="Outside scope")), FINISH, WAIT],
        [
            update(item("B", "NAT", note="reopened"),
                   item("B", "VPN", "UNRESOLVED", note="Tunnel unknown")),
            ("save_diagnosis", dict(ABSTAIN[1], reason="Still missing return path.")),
        ],
        [close("R2")],
    )
    result, wires, _ = await scenario(store, monkeypatch, respond)
    assert len(wires) == 8
    assert result.status == "ABSTAINED"
    assert [a.get("reason_code") for a in actions(store, "finish_diagnosis")] == [
        "FINISH_PROPOSAL_REQUIRED",
        "COVERAGE_REVIEW",
        "REVIEW_PENDING",
        None,
    ]
    [review] = [e["system"] for c in wires for e in c["events"] if "system" in e]
    assert device_progress(review["open_items"]) == [item("B", "NAT")]
    assert reviews(store) == [[], [review]]
    audit = snapshot(store)
    assert audit == {
        "case_id": CASE,
        "status": "ABSTAINED",
        "reason": "ABSTAINED",
        "results": ["R2"],
        "tasks": {"T0": ledger_rows(store)},
    }
    assert rows(store)[1] == item("B", "NAT", refs=[], note="reopened")
    loop.recover_terminal(SQLiteDomainStore(store.path), CASE)
    assert snapshot(store) == audit
    with store.transaction(write=False) as tx:
        events = tx.diagnosis_events(CASE)
        assert sum(e["kind"] == "finished" for e in events) == 1
        assert sum(e["kind"] == "invoked" for e in events) == len(wires)
        assert tx.budget(CASE)[1].used[BudgetResource.LLM_CALL] == len(wires)


@pytest.mark.parametrize("failure", ["budget", "provider", "cancel"])
async def test_undelivered_terminal(tmp_path, monkeypatch, failure):
    store = SQLiteDomainStore(tmp_path / "stop.db")
    options = {"quotas": {BudgetResource.LLM_CALL: 5}} if failure == "budget" else {}
    respond = script([ABSTAIN], [FINISH, WAIT])

    def fail(ctx):
        if any(e.get("system", {}).get("kind") == "coverage_review" for e in ctx["events"]):
            if failure == "cancel":
                raise asyncio.CancelledError
            return httpx.Response(500)
        return respond(ctx)

    try:
        await scenario(store, monkeypatch, fail, **options)
    except asyncio.CancelledError:
        assert failure == "cancel"
    assert list(map(len, reviews(store))) == [1, 0]
    audit = snapshot(store)
    assert audit and audit["status"] == "STOPPED" and audit["results"] == []
    assert audit["tasks"] == {"T0": [item(refs=[], note="", scope="DEVICE", item_id="I1")]}
    assert (
        audit["reason"]
        == {"budget": "BUDGET_EXHAUSTED", "provider": "PROVIDER_ERROR", "cancel": "CANCELLED"}[
            failure
        ]
    )


@pytest.mark.parametrize("budget", [70_000, 43_000, 41_000, 40_000])
async def test_review_capacity(tmp_path, monkeypatch, budget):
    store = SQLiteDomainStore(tmp_path / "capacity.db")
    limit = budget + len(AgentRoleRegistry.from_package().get(GDA).instructions.encode())
    sizes = []
    transport = httpx.MockTransport.handle_async_request

    async def capture(self, request):
        sizes.append(len(await request.aread()))
        return await transport(self, request)

    monkeypatch.setattr(httpx.MockTransport, "handle_async_request", capture)
    features = [item("B", f"Candidate {i:03}") for i in range(60)]
    respond = script(
        [update(item(status="IRRELEVANT", note="Outside scope"), *features), ABSTAIN],
        [FINISH], [FINISH],
    )
    _, wires, _ = await scenario(
        store, monkeypatch, respond, provider_options={"max_input_bytes": limit}
    )
    audit = snapshot(store)
    assert max(sizes) <= limit and audit and audit["tasks"]["T0"] == ledger_rows(store)
    if budget == 40_000:
        assert audit["reason"] == "CONTEXT_BLOCKED" and list(map(len, reviews(store))) == [1, 0]
        return
    [review] = [e["system"] for e in wires[-1]["events"]]
    assert audit["results"] == ["R1"]
    assert device_progress(review["open_items"]) == features
    ledger = wires[-1]["projection"]["diagnostic_ledger"]
    device = ledger["DEVICE"]["B"]
    if budget < 70_000:
        assert ledger["open_count"] == 60
        assert device["omitted_features"] == {"PENDING": 37}
        assert list(map(len, reviews(store))) == [0, 1]
        features = features[:23]
    assert device["features"] == [
        {"item_id": f"I{i}", "feature": r["feature"], "status": r["status"]}
        for i, r in enumerate(features, 2)
    ]


async def test_only_root_open_items_trigger(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "tasks.db")
    turn = loop._turn
    other = []

    async def provision(db, case, actor, row, roles, *args, **kwargs):
        if row["capability"] == GDA and not other:
            with db.transaction() as tx:
                tx.add_task(case, "T1", ())
                other.append(create_agent(tx, case, roles.get(GDA), task_id="T1").agent_id)
        return await turn(db, case, actor, row, roles, *args, **kwargs)

    monkeypatch.setattr(loop, "_turn", provision)
    root = script(
        [
            update(
                item(status="IRRELEVANT", note="Outside scope"),
                item("B", "NAT", "UNRESOLVED", note="Mapping unknown"),
                item("B", "PBR", "IRRELEVANT", note="Outside scope"),
            ),
            ABSTAIN,
        ],
        [FINISH],
    )

    def respond(ctx):
        if ctx["instance_handle"] in other:
            return [update(item("B", "NAT")), FINISH, WAIT]
        return root(ctx)

    await scenario(store, monkeypatch, respond)
    assert reviews(store) == [[], []]
    audit = snapshot(store)
    assert audit and audit["results"] == ["R1"]
    assert audit["tasks"]["T1"][1]["status"] == "PENDING"
    assert audit["tasks"]["T0"][1]["status"] == "UNRESOLVED"
    assert audit["tasks"]["T0"][2]["status"] == "IRRELEVANT"
    assert actions(store, "finish_diagnosis")[0]["reason_code"] == "POLICY_DENIED"


async def test_before_handoff(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "early.db")
    await scenario(
        store, monkeypatch, lambda ctx: [topology()], quotas={BudgetResource.LLM_CALL: 1}
    )
    audit = snapshot(store)
    assert audit and audit["tasks"] == {} and not audit["results"]


async def test_empty_task(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "empty.db")

    def respond(ctx):
        if ctx["capability"] == SCOPING:
            return [handoff()]
        return [FINISH] if ctx["projection"]["feedback"] else [ABSTAIN]

    await scenario(store, monkeypatch, respond)
    audit = snapshot(store)
    assert audit and audit["tasks"] == {"T0": []} and audit["results"] == ["R1"]
    assert reviews(store) == [[], []]


async def test_suspension_is_not_terminal(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "wait.db")
    quiescence = loop._quiescence
    suspended = []

    def check(tx, case, owner, limits):
        if tx.instances(case)[owner]["status"] == "SUSPENDED":
            suspended.append(owner)
            assert terminal_ledger(tx, case) is None
        return quiescence(tx, case, owner, limits)

    monkeypatch.setattr(loop, "_quiescence", check)
    await scenario(store, monkeypatch, script([WAIT], [WAIT]))
    assert suspended and reviews(store) == [[], []]
