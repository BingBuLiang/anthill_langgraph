"""C1 serial launch, response accounting and restart boundaries on the real SDK hook."""

import asyncio
import sqlite3
from contextlib import contextmanager

import httpx
import pytest
from test_ca_a_structural_discovery import RecordedInventory, query, read, run_captures
from test_provider_capacity import LIMIT
from test_runtime_evaluation import CASE, WAIT, diagnose

from anthill.contracts.errors import PermissionDenied
from anthill.host import loop, runtime
from anthill.host.budget import BudgetResource
from anthill.host.exceptions import ModelCallFailed
from anthill.host.inference import current_attempt
from anthill.infrastructure.agent_backends import structured_openai
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


def terminal(store):
    with store.transaction(write=False) as tx:
        assert not tx.relations(CASE)
        assert all(row["status"] == "DONE" and not row["turn"]
                   for row in tx.instances(CASE).values())
        return tx.diagnosis_events(CASE), tx.budget(CASE)[1]


@pytest.mark.parametrize("mode", [
    "unsent", "timeout", "late_timeout", "cancel", "failure", "unknown", "invalid",
])
async def test_transport_accounting(tmp_path, monkeypatch, mode):
    store = SQLiteDomainStore(tmp_path / "transport.db")
    wires = []
    if mode == "unsent":
        def reject(*args, **kwargs):
            raise PermissionDenied("changed")

        monkeypatch.setattr(runtime, "validate_runtime_input", reject)

    def respond(ctx):
        if mode == "cancel":
            raise asyncio.CancelledError
        if mode == "failure":
            return httpx.Response(503)
        return [WAIT]

    def mutate(ctx, payload):
        if mode == "unknown":
            payload.pop("usage")
        if mode == "invalid":
            payload["choices"] = []

    if mode == "timeout":
        transport = httpx.MockTransport.handle_async_request

        async def expire(self, request):
            if current_attempt.get():
                assert current_attempt.get().authorized
                raise httpx.ReadTimeout("offline", request=request)
            return await transport(self, request)

        monkeypatch.setattr(httpx.MockTransport, "handle_async_request", expire)
    if mode == "late_timeout":
        invoke = structured_openai.OpenAIStructuredModel.invoke

        async def timeout(*args):
            await invoke(*args)
            raise TimeoutError

        monkeypatch.setattr(structured_openai.OpenAIStructuredModel, "invoke", timeout)
    try:
        await diagnose(store, monkeypatch, respond, submitted=wires, wire_reply=mutate,
                       quotas={BudgetResource.LLM_CALL: 1})
    except asyncio.CancelledError:
        assert mode == "cancel"
    else:
        assert mode != "cancel"
    assert current_attempt.get() is None
    events, ledger = terminal(store)
    [turn] = [e["turn"] for e in events if e["kind"] == "invoked"]
    audits = [e for e in events if e.get("payload", {}).get("turn") == turn]
    assert len(wires) == int(mode not in ("unsent", "timeout"))
    assert all(e["payload"]["reservation"] == turn and e["payload"]["attempt"] == 1
               for e in audits)
    assert [e["kind"] for e in audits] == (
        ([] if mode == "unsent" else ["provider_request"])
        + ["provider_response" if mode in ("unknown", "late_timeout") else "provider_failure"]
    )
    if mode == "unsent":
        assert audits[0]["payload"]["stage"] == "BEFORE_DISPATCH"
        assert turn in ledger.released
    elif mode in ("invalid", "late_timeout"):
        assert ledger.completed[turn][BudgetResource.LLM_TOKEN] == 25
        assert audits[-1]["payload"]["usage_tokens"] == 25
    else:
        assert turn in ledger.reservations
        assert [e["turn"] for e in events if e["kind"] == "usage_uncertain"] == [turn]
    if mode == "late_timeout":
        assert any(e.get("reason_code") == "TIMEOUT" for e in events)
    if mode != "unknown":
        assert not any(e["kind"] in {"action", "delivery", "material_delivered"} for e in events)


@pytest.mark.parametrize("stage", ["settle", "record_reply", "dispatch"])
async def test_storage_cut_and_resume(tmp_path, monkeypatch, stage):
    store = SQLiteDomainStore(tmp_path / "resume.db")
    run, original = runtime.run_case, getattr(loop, stage)
    wires = []

    def cut(*args, **kwargs):
        if stage == "dispatch" and args[3] == 0:
            return original(*args, **kwargs)
        raise sqlite3.OperationalError("cut")

    async def restart(db, case, **options):
        with monkeypatch.context() as fault:
            fault.setattr(loop, stage, cut)
            with pytest.raises(sqlite3.OperationalError, match="cut"):
                await run(db, case, **options)
        with db.transaction(write=False) as tx:
            turn = tx.instances(case)[tx.execution(case)[0]]["turn"]
            assert turn and len(tx.actions(case, turn)) == int(stage == "dispatch")
            assert (tx.turn(case, turn)[1] is not None) == (stage == "dispatch")
            assert (turn in tx.budget(case)[1].completed) == (stage != "settle")
            assert sum(e["kind"] == "provider_response" and e["payload"].get("turn") == turn
                       for e in tx.diagnosis_events(case)) == int(stage != "settle")
        return await run(SQLiteDomainStore(db.path), case, **options | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)
    result, _ = await diagnose(store, monkeypatch, lambda ctx: [query(), WAIT], submitted=wires,
                               quotas={BudgetResource.LLM_CALL: 1})
    assert len(wires) == 1
    events, ledger = terminal(store)
    assert [e["ordinal"] for e in events if e["kind"] == "action"] == (
        [0, 1] if stage == "dispatch" else []
    )
    if stage != "dispatch":
        assert result.termination["reason_code"] == "PROVIDER_INTERRUPTED"
    assert sum(e["kind"] == "usage_uncertain" for e in events) == int(stage == "settle")
    loop.recover_terminal(store, CASE)
    assert terminal(store) == (events, ledger)


@pytest.mark.parametrize("mode", ["before", "provider", "terminal"])
@pytest.mark.parametrize("k", [1, 4])
async def test_capacity_attempt_keys_and_recovery(tmp_path, monkeypatch, mode, k):
    store = SQLiteDomainStore(tmp_path / "retry.db")
    run, check, commit = runtime.run_case, structured_openai.check_wire_size, loop._commit_model
    wires = []
    depth = 0
    transaction = SQLiteDomainStore.transaction

    @contextmanager
    def tracked(*args, **kwargs):
        nonlocal depth
        with transaction(*args, **kwargs) as tx:
            depth += 1
            try:
                yield tx
            finally:
                depth -= 1

    request = RecordedInventory.request

    async def device(*args, **kwargs):
        assert depth == 0
        return await request(*args, **kwargs)

    monkeypatch.setattr(RecordedInventory, "request", device)
    monkeypatch.setattr(SQLiteDomainStore, "transaction", tracked)

    def limit(*args):
        if mode == "before" and len(wires) == 2 and current_attempt.get().number == 1:
            raise ModelCallFailed("LLM_INPUT_LIMIT", stage="BEFORE_DISPATCH")
        check(*args)

    def respond(ctx):
        assert depth == 0
        if len(wires) == 1:
            return [read("ip addr")]
        if len(wires) == 2:
            return [query()]
        if len(wires) == 3 and mode != "before":
            return httpx.Response(400, json={"error": LIMIT})
        return [WAIT]

    def interrupt(db, case, prepared, outcome, *args, **kwargs):
        if outcome.number == 2:
            raise sqlite3.OperationalError("before audit")
        return commit(db, case, prepared, outcome, *args, **kwargs)

    async def restart(db, case, **options):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "_commit_model", interrupt)
            with pytest.raises(sqlite3.OperationalError, match="before audit"):
                await run(db, case, **options)
        if mode == "terminal":
            with db.transaction() as tx:
                loop.terminate(tx, case, tx.execution(case)[0], "CANCELLED")
        return await run(SQLiteDomainStore(db.path), case, **options | {"recover": True})

    monkeypatch.setattr(structured_openai, "check_wire_size", limit)
    monkeypatch.setattr(runtime, "run_case", restart)
    _, _, reads = await run_captures(
        store, monkeypatch, respond, {"EXAMPLE": {"ip addr": "sample\n"}}, submitted=wires,
        max_concurrent_model_calls=k,
    )
    events, ledger = terminal(store)
    assert len(reads) == 1 and len(wires) == (3 if mode == "before" else 4)
    turn = [e["turn"] for e in events if e["kind"] == "invoked"][-1]
    keys = [turn] if mode == "before" else [turn, f"{turn}:capacity"]
    assert [e["turn"] for e in events if e["kind"] == "usage_uncertain"] == keys
    assert set(ledger.reservations) == set(keys)
    assert [(e["kind"], e["payload"]["attempt"], e["payload"]["reservation"])
            for e in events if e.get("payload", {}).get("turn") == turn] == (
        ([] if mode == "before" else [("provider_request", 1, turn)])
        + [("provider_failure", 1, turn), ("provider_request", 2, keys[-1])]
    )
    loop.recover_terminal(store, CASE)
    assert terminal(store) == (events, ledger)
