from collections import Counter

import pytest

from anthill.host import loop, runtime
from anthill.host.history import material_delivered
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore
from anthill.reasoning.graph import load_task_graph
from test_runtime_evaluation import CASE, FACT, GDA, HVA, RECORD_SAMPLE, WAIT, append_observation, diagnose


async def test_claim_feedback_uses_canonical_delivery_pins_after_restart(tmp_path, monkeypatch):
    store = SQLiteDomainStore(tmp_path / "claim_delivery.db")
    run, dispatch = runtime.run_case, loop.dispatch
    interrupted = []
    turns = Counter()
    wires = []

    def stop_after_claim(tx, case, turn, ordinal, **kwargs):
        event = dispatch(tx, case, turn, ordinal, **kwargs)
        if event and event.get("name") == "update_claim" and event.get("feedback", {}).get("status") == "RECORDED" and not interrupted:
            interrupted.append(True)
            raise RuntimeError("restart after claim")
        return event

    async def restart(db, case, **kwargs):
        with monkeypatch.context() as fault:
            fault.setattr(loop, "dispatch", stop_after_claim)
            with pytest.raises(RuntimeError, match="restart after claim"):
                await run(db, case, **kwargs)
        return await run(SQLiteDomainStore(db.path), case, **kwargs | {"recover": True})

    monkeypatch.setattr(runtime, "run_case", restart)

    def respond(ctx):
        role = ctx["capability"]
        turns[role] += 1
        n = turns[role]
        if role == GDA:
            if n == 1:
                append_observation(store)
                return [RECORD_SAMPLE, ("update_hypothesis", {"hypotheses": [{"mechanism": "fault"}]})]
            if n == 2:
                return [("request", {"receiver": HVA, "hypothesis": "H1", "references": [FACT]}), WAIT]
            return [WAIT]
        wires.append(ctx)
        if n == 1:
            return [("update_claim", {"claims": [{"statement": "observed", "sources": ["E1"]}]})]
        if n == 2:
            return [("update_claim", {"claims": [{"ref": "C1@1", "statement": "corrected", "sources": ["E1"]}]})]
        return [WAIT]

    await diagnose(store, monkeypatch, respond)
    assert interrupted
    assert any("C1@1" in str(w["projection"]["feedback"]) for w in wires)
    with SQLiteDomainStore(store.path).transaction(write=False) as tx:
        actor = next(w["instance_handle"] for w in wires)
        state = load_task_graph(tx, CASE, actor)
        identity = state.communication_ids()["C1"]
        actions = [e for e in tx.diagnosis_events(CASE) if e.get("name") == "update_claim"]
        assert [a["feedback"]["status"] for a in actions] == ["RECORDED", "RECORDED"], actions
        delivered = material_delivered(tx, CASE, actor)
        assert {f"{identity}@1", f"{identity}@2"} <= delivered
        events = [e for e in tx.diagnosis_events(CASE) if e["kind"] == "material_delivered" and e["actor"] == actor]
        assert not any(pin.startswith("C1@") for e in events for pin in e["refs"])
        assert any(f"{identity}@1" in e["refs"] for e in events)
