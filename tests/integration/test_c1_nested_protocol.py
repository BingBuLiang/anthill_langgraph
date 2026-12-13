"""Nested free-text delegations, with an execution boundary race on the leaf."""

from collections import Counter

import pytest
from test_runtime_evaluation import CASE, GDA, HVA, WAIT, diagnose

from anthill.host import dispatch
from anthill.infrastructure.storage.sqlite_store import SQLiteDomainStore

LEAF = "diagnosis.scoping"
NOTE = "A plain-language lead; it makes no claim of observed evidence."


@pytest.mark.parametrize("expire_after_wire", (False, True))
async def test_nested_actual_requests_return_to_their_caller_not_the_root(
    tmp_path, monkeypatch, expire_after_wire,
):
    store = SQLiteDomainStore(tmp_path / "nested.db")
    counts = Counter()
    actors = {}
    original_time = dispatch.time

    def respond(ctx):
        cap = ctx["capability"]
        actor = ctx["instance_handle"]
        actors[cap] = actor
        counts[cap] += 1
        if cap == GDA:
            assert NOTE not in str(ctx)
            if counts[cap] == 1:
                return [("request", {
                    "receiver": HVA, "content": "Read the preliminary note.",
                }), WAIT]
            return [WAIT]
        if cap == HVA:
            if counts[cap] == 1:
                return [("request", {"receiver": LEAF, "content": "Check a local source."}), WAIT]
            found = next(e for e in ctx["events"] if "message" in e or "system" in e)
            if expire_after_wire:
                assert found["system"]["outcome"] == "TIMEOUT"
                assert NOTE not in str(ctx)
            else:
                assert found["message"]["sender"] == actors[LEAF]
                assert found["message"]["receiver"] == actor
                assert found["message"]["content"] == NOTE
            monkeypatch.setattr(dispatch, "time", original_time)
            return [("report", {"content": "No independent factual conclusion."})]
        assert cap == LEAF and ctx["events"][0]["message"]["sender"] == actors[HVA]
        if expire_after_wire:
            # Fault injection at the real dispatch deadline check, not a synthetic report.
            with store.transaction(write=False) as tx:
                deadline = tx.instances(CASE)[actor]["deadline"]
            def clock():
                return deadline + 0.01
            monkeypatch.setattr(dispatch, "time", clock)
        return [("report", {"content": NOTE})]

    _, wires = await diagnose(store, monkeypatch, respond)
    with store.transaction(write=False) as tx:
        rows = tx.instances(CASE)
        assert len(rows) == 3 and not tx.relations(CASE)
        closes = {e["actor"]: e["outcome"] for e in tx.diagnosis_events(CASE)
                  if e["kind"] == "closed"}
        assert closes == {actors[HVA]: "REPORTED", actors[LEAF]: (
            "TIMEOUT" if expire_after_wire else "REPORTED"
        )}
        assert len({ctx["instance_handle"] for ctx in wires}) == 3
