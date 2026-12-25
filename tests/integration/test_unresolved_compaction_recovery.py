"""Unresolved ledger details survive compressed input and interrupted execution."""

import json

import pytest
from test_ca_a_structural_discovery import query
from test_diagnostic_ledger import actions, item, rows, scenario, update
from test_ledger_c4 import FINISH, checked, workflow
from test_runtime_evaluation import CASE, GDA

from anthill.context.checkpoint import checkpoint
from anthill.host import loop, runtime
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore


async def test_unresolved_recall_after_compaction_and_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "unresolved.db")
    run, dispatch = runtime.run_case, loop.dispatch
    unresolved = item("B", "NAT", "UNRESOLVED", refs=["E1"],
                      note="Return translation remains unknown.")
    saved = []
    recalled = []
    phase = [0]
    target = []
    owner = []
    turns_ref = []

    def count(messages, tools):
        ctx = json.loads(messages[-1]["content"])
        if ctx.get("capability") == GDA:
            if phase[0] == 3:
                return 9000 if any(
                    "Return translation remains unknown." in str(m)
                    for m in messages[:-1]
                ) else 100
            view = ctx["projection"]
            device = next((r for r in view["diagnostic_ledger"] if r["device"] == "B"), {})
            features = device.get("features", ())
            if any(f.get("status") == "UNRESOLVED" for f in features):
                details = any(f.get("status") == "UNRESOLVED" and f.get("note") for f in features)
                if phase[0] == 1:
                    return 9000 if details else 100
                return 100
        return 100

    def interrupt(tx, case, turn, ordinal, **kwargs):
        if ordinal and tx.actions(case, turn)[0]["name"] == "update_ledger":
            if any(r["status"] == "UNRESOLVED" for r in tx.ledger_entries(case, "T0")):
                raise RuntimeError("interrupt after unresolved update")
        return dispatch(tx, case, turn, ordinal, **kwargs)

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", interrupt)
            with pytest.raises(RuntimeError, match="interrupt after unresolved update"):
                await run(db, case, **kwargs)
        assert rows(SQLiteDomainStore(db.path))[1] == unresolved
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def attempt(n, ctx):
        view = ctx["projection"]
        if n == 0:
            with store.transaction(write=False) as tx:
                saved.append(tx.saved_result(CASE, "R1"))
            assert saved[0]
            phase[0] = 1
            return [update(unresolved), query()]
        if n == 1:
            device = next(r for r in view["diagnostic_ledger"] if r["device"] == "B")
            assert device["features"] == [{"feature": "NAT", "status": "UNRESOLVED"}]
            assert device["omitted_details"]["notes"] >= 1
            assert device["omitted_details"]["refs"] >= 1
            target.append(view["feedback"][0]["turn"])
            phase[0] = 3
            return [query()]
        if n == 2:
            phase[0] = 2
            with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
                actor = next(e["actor"] for e in actions(store, "update_ledger")
                             if e["turn"] == target[0])
                owner.append(actor)
                assert target[0] in checkpoint(tx, CASE, actor, decision_mode=True)["folded"]
            return [("recall_context", {"ref": "history", "purpose": "Review unresolved NAT."})]
        if n == 3:
            history = view["feedback"][0]["result"]["history"]
            turns = [r["ref"] for r in history
                     if any(a["name"] == "update_ledger" for a in r["actions"])]
            turns_ref.append(turns[-1])
            return [("recall_context", {"ref": turns_ref[0], "purpose": "Review unresolved NAT."})]
        if n == 4:
            result = view["feedback"][0]["result"]
            recalled.extend(a for a in result["actions"] if a["name"] == "update_ledger")
            assert result["ref"] == turns_ref[0]
            assert unresolved in recalled[0]["arguments"]["updates"]
            return [FINISH]
        return [FINISH]

    result, _, _ = await scenario(
        store, monkeypatch, workflow(attempt, initial=[update(checked())]),
        provider_options={"provider_input_token_count": count},
    )
    assert recalled, (result, actions(store), rows(store))
    assert rows(store) == [checked(), unresolved]
    assert result.diagnostic_decision == "complete"
    assert [a["outcome"] for a in actions(store, "finish_diagnosis")] == ["ACCEPTED"]
    with SQLiteDomainStore(store.path, read_only=True).transaction(write=False) as tx:
        assert target[0] in checkpoint(tx, CASE, owner[0], decision_mode=True)["folded"]
        assert tx.saved_result(CASE, "R1") == saved[0]
