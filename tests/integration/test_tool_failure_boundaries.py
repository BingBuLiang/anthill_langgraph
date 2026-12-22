"""Inject faults around the real read reservation, gateway and durable commit."""

import json
import sqlite3

import pytest
from test_p30_nested_resource_budget import READ, ReadEnvironment
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.host import dispatch, executor, loop, runtime
from anthill.host.budget import BudgetResource
from anthill.infrastructure.storage.sqlite_store import DomainTransaction, SQLiteDomainStore
from anthill.network.gateway import GatekeepingReadGateway


@pytest.mark.parametrize("mode", ["before", "timeout", "value", "type", "lookup", "storage", "late", "restart"])
async def test_external_read_boundary(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "read.db")
    env = ReadEnvironment()
    wires = []
    read = GatekeepingReadGateway.read

    async def faulty_read(self, request, **kwargs):
        if mode == "before":
            raise ValueError("private preflight")
        result = await read(self, request, **kwargs)
        if mode == "timeout":
            raise TimeoutError("private timeout")
        if mode == "late":
            monkeypatch.setattr(dispatch, "time", lambda: float("inf"))
        return result

    monkeypatch.setattr(GatekeepingReadGateway, "read", faulty_read)
    if mode in {"value", "type", "lookup", "storage"}:

        def fail(tx, record):
            if mode == "storage":
                raise sqlite3.OperationalError("private database")
            raise {"value": ValueError, "type": TypeError, "lookup": KeyError}[mode]("private publish")

        monkeypatch.setattr(DomainTransaction, "register_observation", fail)
    if mode == "restart":
        run = runtime.run_case

        def interrupt(*args):
            raise RuntimeError("interrupted after read")

        async def restart(db, case, **kwargs):
            with monkeypatch.context() as fault:
                fault.setattr(loop, "complete_external", interrupt)
                with pytest.raises(RuntimeError, match="interrupted after read"):
                    await run(db, case, **kwargs)
            kwargs["recover"] = True
            return await run(SQLiteDomainStore(db.path), case, **kwargs)

        monkeypatch.setattr(runtime, "run_case", restart)

    result, _ = await diagnose(
        store,
        monkeypatch,
        lambda ctx: [READ] if len(wires) == 1 else [WAIT],
        environment=env,
        submitted=wires,
    )
    assert len(env.backend.calls) == (0 if mode == "before" else 1)
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        resource = BudgetResource.NETWORK_READ
        pending = [key for key, usage in ledger.reservations.items() if usage.get(resource)]
        assert not tx.relations(CASE)
        if mode in {"restart", "timeout"}:
            assert len(pending) == 1 and ledger.used.get(resource, 0) == 0
        else:
            assert not pending
            assert ledger.used.get(resource, 0) == int(mode != "before")
        if mode in {"value", "type", "lookup", "storage"}:
            assert not tx.observations(CASE) and not tx.spans(CASE)
        if mode == "late":
            assert any(e["kind"] == "late_return" for e in tx.diagnosis_events(CASE))
        if mode == "timeout":
            assert any(e.get("reservation") == pending[0] for e in tx.diagnosis_events(CASE))
        if mode in {"storage", "restart", "late"}:
            assert len(wires) == 1
            assert (
                result.termination["reason_code"]
                == {
                    "storage": "STORAGE_ERROR",
                    "restart": "TOOL_INTERRUPTED",
                    "late": "CASE_DEADLINE_REACHED",
                }[mode]
            )
        else:
            [receipt] = [
                json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"
            ]
            assert receipt["outcome"] == "FAILED"
            assert "private" not in str(receipt)
            if mode in {"value", "type", "lookup"}:
                assert receipt["reason_code"] == "TOOL_ERROR" and "observation_id" not in str(receipt)
            if mode == "timeout":
                assert "dispatched" in receipt["guidance"]


async def test_internal_value_error_is_not_invalid_input(tmp_path, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise ValueError("private invariant")

    monkeypatch.setattr(executor, "query_structure", fail)
    wires = []
    await diagnose(
        SQLiteDomainStore(tmp_path / "internal.db"),
        monkeypatch,
        lambda ctx: [("query_topology", {"purpose": "Check links."})] if len(wires) == 1 else [WAIT],
        submitted=wires,
    )
    [row] = [json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"]
    assert row["reason_code"] == "TOOL_ERROR" and row["outcome"] == "FAILED"
    assert "private invariant" in caplog.text and "private" not in str(row)


@pytest.mark.parametrize("mode", ["valid", "stale", "unknown", "denied", "budget", "alias_budget"])
async def test_explicit_topology_evidence_feedback(tmp_path, monkeypatch, mode):
    from test_runtime_evaluation import RECORD_SAMPLE, append_observation
    from test_structural_assertions_k4 import SCOPING, interface, record_nodes

    from anthill.evidence import anchors, sources

    store = SQLiteDomainStore(tmp_path / "evidence.db")
    wires = []

    def respond(ctx):
        if len(wires) == 1:
            append_observation(store)
            return [RECORD_SAMPLE]
        if len(wires) == 2:
            if mode == "stale":
                monkeypatch.setattr(anchors, "observation_fresh", lambda *a: False)
            if mode == "denied":
                monkeypatch.setattr(sources, "authorized_stdout", lambda *a: False)
            ref = {"unknown": "E999", "alias_budget": "O1"}.get(mode, "E1")
            return [record_nodes([ref], interface())]
        if "handoff" in ctx:
            return [("handoff", {"receiver": "GDA", "references": []})]
        return [WAIT]

    await diagnose(
        store,
        monkeypatch,
        respond,
        submitted=wires,
        root=SCOPING,
        quotas={BudgetResource.ARCHIVE_SCAN_BYTES: 19 if "budget" in mode else 1024},
    )
    row = next(
        json.loads(m["content"])
        for m in wires[2]["messages"]
        if m["role"] == "tool" and json.loads(m["content"]).get("name") == "record_topology"
    )
    if "budget" in mode:
        assert row["reason_code"] == "BUDGET_EXHAUSTED" and "record_evidence" not in str(row)
    elif mode == "stale":
        assert row["reason_code"] == "EVIDENCE_VERSION_MISMATCH"
    elif mode == "valid":
        assert row["result"]["status"] == "UPDATED"
    else:
        assert row["result"]["errors"][0]["code"] == "SOURCE_UNAVAILABLE"
    with store.transaction(write=False) as tx:
        assert bool(tx.topology(CASE).nodes) == (mode == "valid")


async def test_reopen_after_saved_write_before_delivery(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "saved.db")
    wires = []
    run = runtime.run_case
    invoke = loop._invoke

    async def interrupt(*args):
        if wires:
            raise RuntimeError("before next dispatch")
        return await invoke(*args)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "_invoke", interrupt)
            with pytest.raises(RuntimeError, match="before next dispatch"):
                await run(db, case, **kwargs)
        kwargs["recover"] = True
        return await run(SQLiteDomainStore(db.path), case, **kwargs)

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        if len(wires) == 1:
            return [("save_diagnosis", {"kind": "ABSTAIN", "reason": "Insufficient evidence"})]
        [event] = ctx["projection"]["feedback"]
        assert event["result"] == "R1" and event["status"] == "SAVED"
        return [("finish_diagnosis", {"results": ["R1"]})]

    await diagnose(store, monkeypatch, respond, submitted=wires)
    assert len(wires) == 2
    with store.transaction(write=False) as tx:
        log = tx.diagnosis_events(CASE)
        assert sum(e.get("name") == "save_diagnosis" for e in log) == 1
        assert any(e["kind"] == "finished" for e in log)


async def test_public_communication_repairs(tmp_path, monkeypatch):
    from anthill.host.history import SCOPING, VERIFIER

    wires = []
    actions = [
        ("request", {"receiver": "bad"}),
        ("inform", {"receiver": SCOPING}),
        ("inform", {"receiver": VERIFIER, "note": "No assignment"}),
        ("inform", {"receiver": SCOPING, "note": "Status"}),
        ("request", {"receiver": SCOPING, "instruction": "Check"}),
        ("cancel_request", {"request_id": "Q2"}),
        ("cancel_request", {"request_id": "Q1"}),
        ("cancel_request", {"request_id": "Q1"}),
    ]
    store = SQLiteDomainStore(tmp_path / "communication.db")
    await diagnose(
        store,
        monkeypatch,
        lambda ctx: actions if len(wires) == 1 else [WAIT],
        submitted=wires,
    )
    rows = [
        json.loads(m["content"])
        for wire in wires[1:]
        for m in wire["messages"]
        if m["role"] == "tool"
    ]

    assert "Scoping or HVA" in str(rows[0])
    assert "note or references" in str(rows[1])
    assert rows[2]["reason_code"] == "TARGET_UNAVAILABLE"
    assert rows[3]["delivery_status"] == "PENDING"
    assert rows[5]["detail"][0]["open_requests"] == ["Q1"]
    assert rows[6]["outcome"] == "ACCEPTED"
    assert rows[7]["detail"][0]["open_requests"] == []
    assert "retry" not in str(rows[7])
    with store.transaction(write=False) as tx:
        assert all(row["capability"] != VERIFIER for row in tx.instances(CASE).values())


@pytest.mark.parametrize("exception", [TimeoutError, ValueError])
async def test_adapter_failure_is_not_evidence(tmp_path, monkeypatch, exception, caplog):
    env = ReadEnvironment()
    store = SQLiteDomainStore(tmp_path / "adapter.db")
    wires = []

    async def broken(request):
        raise exception("private adapter failure")

    monkeypatch.setattr(env.backend, "read", broken)
    await diagnose(
        store, monkeypatch, lambda ctx: [READ] if len(wires) == 1 else [WAIT],
        environment=env, submitted=wires,
    )
    [row] = [json.loads(m["content"]) for m in wires[1]["messages"] if m["role"] == "tool"]
    assert row["outcome"] == "EXECUTED"
    assert row["result"]["status"] == ("TIMED_OUT" if exception is TimeoutError else "FAILED")
    assert "Absence is unproven" in row["result"]["guidance"]
    assert "private adapter" not in str(row)
    if exception is ValueError:
        assert "private adapter failure" in caplog.text
    with store.transaction(write=False) as tx:
        assert tx.budget(CASE)[1].used[BudgetResource.NETWORK_READ] == 1
        assert not tx.spans(CASE)


@pytest.mark.parametrize("delegated", [False, True])
async def test_publication_error_before_restart(tmp_path, monkeypatch, delegated, caplog):
    from test_p30_nested_resource_budget import SCOPE, delegate

    store = SQLiteDomainStore(tmp_path / "restart.db")
    env, wires = ReadEnvironment(), []
    run, invoke = runtime.run_case, loop._invoke
    register = DomainTransaction.register_observation

    def fail(tx, record):
        register(tx, record)
        raise TypeError("private publication error")

    async def interrupt(*args):
        if env.backend.calls:
            raise RuntimeError("before next delivery")
        return await invoke(*args)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "_invoke", interrupt)
            fault.setattr(DomainTransaction, "register_observation", fail)
            with pytest.raises(RuntimeError, match="before next delivery"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **{**kwargs, "recover": True})

    def respond(ctx):
        if not env.backend.calls:
            return [delegate(SCOPE), WAIT] if delegated and len(wires) == 1 else [READ]
        return [WAIT]

    monkeypatch.setattr(runtime, "run_case", restart)
    await diagnose(store, monkeypatch, respond, submitted=wires, environment=env)
    assert len(env.backend.calls) == 1
    assert "private publication error" in caplog.text and "private publication error" not in str(wires)
    assert "TOOL_ERROR" in str(wires[-1]["messages"])
    with store.transaction(write=False) as tx:
        ledger = tx.budget(CASE)[1]
        assert ledger.used[BudgetResource.NETWORK_READ] == 1
        assert not ledger.reservations and not tx.observations(CASE) and not tx.spans(CASE)
        events = tx.diagnosis_events(CASE)
        [read] = [e for e in events if e.get("name") == "read_cli" and e["kind"] == "action"]
        assert read["outcome"] == "FAILED" and read["reason_code"] == "TOOL_ERROR"
        assert [e["outcome"] for e in events if e["kind"] == "closed"] == (["FAILED"] if delegated else [])
        assert any(e["kind"] == "agent_failed" for e in events) == delegated
